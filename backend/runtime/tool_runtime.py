"""工具执行器组合：MCP 路由 + 非幂等效果账本（C-04 / M-01 / M-02 / FR-010 / RT-007）。

分层：

1. :class:`McpToolExecutor` —— 按工具名路由到 MCP HTTP 客户端（真实调用），
   未知工具明确返回 ``TOOL_NOT_FOUND``，不再静默成功；
2. :class:`GuardedToolExecutor` —— 在任意执行器外套一层
   :class:`runtime.effects.NonIdempotentWriteGuard`：写工具「崩溃/超时/取消后不重复写」，
   已成功的写直接回放结果，结果未知则返回 ``EFFECT_OUTCOME_UNKNOWN``；
3. :func:`build_mcp_executor` / :func:`build_tool_executor` —— 供 ``/v1/execute`` 与
   ``RuntimeTestExecutor`` 两条生产/测试执行路径共用，避免出现"测试接线了、生产没接线"。

工具授权口径（M-02）：
- ``tools.allowed`` 为 ``None``（未配置）→ 不做工具级限制；
- ``tools.allowed == []``（管理员意图"全部禁止"）→ **一个工具都不下发**，
  绝不再用 ``or None`` 把空列表变成"不限制"（fail-open）。
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from runtime.effects import EffectLedger, NonIdempotentWriteGuard
from runtime.flash_runner import MappingToolExecutor, ToolExecutor
from runtime.mcp_client import McpError, McpHttpClient
from runtime.types import ToolCall, ToolResult, ToolSpec
from shared.protocols.urls import redact_url

logger = logging.getLogger("flashagent.runtime.tools")

ALLOW_WRITE_TOOLS_ENV = "FA_ALLOW_WRITE_TOOLS"
MCP_URL_ENVS = ("FA_MCP_URL", "FA_MOCK_MCP_URL")

#: 老式工具规格替身没有 ``read_only_evidence`` 属性时用的哨兵（退回 ``read_only``）。
_NO_EVIDENCE_FIELD = object()


@dataclass(frozen=True, slots=True)
class ToolSemantics:
    """一批工具的「写/只读」判定结果（BLOCKER-1 的单一事实源）。

    判定规则（fail-closed）：

    - 任一来源说「写」→ ``write``（注解与声明冲突也算写，冲突不当只读）；
    - 所有来源都一致说「只读」且至少有一个来源给过证据 → ``read_only``；
    - 没有任何来源给出证据（或只有 ``None`` 这种"不知道"） → ``unverified``，
      与写工具同样对待（mock / 不进 Schema / 需要审批）。

    ``blocked`` = ``write | unverified``：Dry Run 的 mock 面、Schema 剔除面、
    效果账本与风险级审批都用这一个集合，避免「判断哪算写工具」出现第二份口径。
    """

    read_only: frozenset[str]
    write: frozenset[str]
    unverified: frozenset[str]

    @property
    def blocked(self) -> frozenset[str]:
        return self.write | self.unverified


def classify_tool_semantics(
    *,
    declared: Mapping[str, bool | None] | None = None,
    discovered: Iterable[ToolSpec] = (),
    builtin: Iterable[ToolSpec] = (),
    scope: Iterable[str] | None = None,
) -> ToolSemantics:
    """把「MCP 注解 + 调用方声明 + 内置工具 + 请求范围」合成写/只读判定。

    ``declared`` 的值为 ``None`` 表示调用方**没声明** ``read_only``（不是"只读"）；
    缺省值不能当成只读证据，否则「注解缺失 + 声明缺失」会被判成安全。

    ``discovered`` / ``builtin`` 里的 :class:`~runtime.types.ToolSpec` 按
    ``read_only_evidence`` **三态**投票（BLOCKER-R2-1）：``None`` = 该来源没表态，
    不投票；只有明确 ``True``/``False`` 才算证据。老式替身对象（没有该属性）退回
    按 ``read_only`` 投票，保持向后兼容。
    """
    evidence: dict[str, list[bool]] = {}
    for name, value in (declared or {}).items():
        if not name:
            continue
        evidence.setdefault(str(name), [])
        if value is not None:
            evidence[str(name)].append(bool(value))
    for source in (discovered, builtin):
        for spec in source:
            if not spec.name:
                continue
            evidence.setdefault(spec.name, [])
            vote = getattr(spec, "read_only_evidence", _NO_EVIDENCE_FIELD)
            if vote is _NO_EVIDENCE_FIELD:
                vote = spec.read_only
            if vote is None:
                # 没有表态的来源不投票：缺席不是「只读证据」。
                continue
            evidence[spec.name].append(bool(vote))
    for name in scope or ():
        evidence.setdefault(str(name), [])

    read_only: set[str] = set()
    write: set[str] = set()
    unverified: set[str] = set()
    for name, votes in evidence.items():
        if not votes:
            unverified.add(name)
        elif all(votes):
            read_only.add(name)
        else:
            write.add(name)
    return ToolSemantics(
        read_only=frozenset(read_only),
        write=frozenset(write),
        unverified=frozenset(unverified),
    )


def resolve_mcp_url() -> str:
    """MCP 端点只允许来自运行环境（不接受请求体里的任意 URL，避免 SSRF）。"""
    for name in MCP_URL_ENVS:
        value = (os.environ.get(name) or "").strip()
        if value:
            return value
    return ""


def write_tools_allowed() -> bool:
    return os.environ.get(ALLOW_WRITE_TOOLS_ENV, "").strip().lower() in {"1", "true", "yes"}


def resolve_authorized_tools(config: dict[str, Any] | None) -> frozenset[str] | None:
    """``tools.allowed`` 的严格语义（M-02）：``None`` 与 ``[]`` 必须区分。

    - 键不存在 / 值为 ``None`` → ``None``（不做工具级限制）；
    - 显式空列表 → ``frozenset()``（禁止全部工具）。
    """
    tools_conf = (config or {}).get("tools")
    if not isinstance(tools_conf, dict) or "allowed" not in tools_conf:
        return None
    allowed = tools_conf.get("allowed")
    if allowed is None:
        return None
    return frozenset(str(item) for item in allowed)


def resolve_denied_tools(config: dict[str, Any] | None) -> frozenset[str]:
    tools_conf = (config or {}).get("tools")
    if not isinstance(tools_conf, dict):
        return frozenset()
    denied = tools_conf.get("denied")
    if not denied:
        return frozenset()
    return frozenset(str(item) for item in denied)


class McpToolExecutor:
    """把工具调用路由到 MCP HTTP 端点（FR-010 生产路径）。"""

    def __init__(self, client: McpHttpClient, *, known_tools: Iterable[str] | None = None) -> None:
        self.client = client
        self.known_tools = set(known_tools) if known_tools is not None else None

    async def execute(self, call: ToolCall) -> ToolResult:
        if self.known_tools is not None and call.name not in self.known_tools:
            return ToolResult(
                call_id=call.id, name=call.name,
                content=f"未知工具: {call.name}", is_error=True, error_code="TOOL_NOT_FOUND",
            )
        try:
            return await self.client.call_tool(call)
        except McpError as exc:
            return ToolResult(
                call_id=call.id, name=call.name, content=str(exc),
                is_error=True, error_code="MCP_ERROR",
            )


class GuardedToolExecutor:
    """在任意执行器外包裹非幂等效果账本（C-04）。"""

    def __init__(
        self,
        inner: ToolExecutor,
        guard: NonIdempotentWriteGuard,
        *,
        write_tools: Iterable[str],
    ) -> None:
        self.inner = inner
        self.guard = guard
        self.write_tools = frozenset(write_tools)

    async def execute(self, call: ToolCall) -> ToolResult:
        if call.name not in self.write_tools:
            return await self.inner.execute(call)
        return await self.guard.execute_guarded(
            call, self.inner.execute, timeout_seconds=self.guard.default_timeout_seconds
        )


class CompositeToolExecutor:
    """按「首个不返回 TOOL_NOT_FOUND 的执行器」路由（MCP 优先，再问内置本地工具）。

    扩展点：内置工具（``runtime.local_tools``，如下一批的 ``local_exec``）通过
    ``build_tool_executor(extra_executors=[...])`` 接入，Runner 与
    ``/v1/execute`` 都不需要改动 —— 风险级审批闸门只看 ``ToolSpec.risk_level``。
    """

    def __init__(
        self, primary: ToolExecutor | None = None, extras: Iterable[ToolExecutor] = ()
    ) -> None:
        self.primary = primary
        self.extras = list(extras)

    async def execute(self, call: ToolCall) -> ToolResult:
        chain: list[ToolExecutor] = ([self.primary] if self.primary is not None else []) + self.extras
        last: ToolResult | None = None
        for executor in chain:
            result = await executor.execute(call)
            if result.error_code != "TOOL_NOT_FOUND":
                return result
            last = result
        if last is not None:
            return last
        return ToolResult(
            call_id=call.id, name=call.name, content=f"未知工具: {call.name}",
            is_error=True, error_code="TOOL_NOT_FOUND",
        )


def load_effect_ledger(state_dir: str | Path | None) -> EffectLedger:
    """账本落在 Runtime 状态目录（重启后仍生效）；无状态目录时退化为进程内账本。"""
    if not state_dir:
        return EffectLedger()
    return EffectLedger(Path(state_dir) / "effects.json")


def build_effect_guard(
    state_dir: str | Path | None,
    *,
    write_tools: Iterable[str],
    timeout_seconds: float = 30.0,
    session_key: str | None = None,
    idempotency_fields: Mapping[str, Iterable[str] | None] | None = None,
    no_dedupe_tools: Iterable[str] = (),
) -> NonIdempotentWriteGuard:
    write_names = frozenset(write_tools)
    return NonIdempotentWriteGuard(
        load_effect_ledger(state_dir),
        is_write=lambda name: name in write_names,
        default_timeout_seconds=timeout_seconds,
        # MAJOR-2：账本键 = 工具 + 规范化参数哈希 + 会话（不含 call id）。
        session_key=session_key,
        # N6：去重口径可显式声明（参数子集 / 关闭合并），默认仍是「全部参数 + 会话」。
        idempotency_fields=idempotency_fields,
        no_dedupe_tools=no_dedupe_tools,
    )


async def build_mcp_executor(
    *,
    mcp_url: str,
    timeout_seconds: float,
    requested_tools: Iterable[str] | None = None,
    write_approval: bool = False,
) -> tuple[McpHttpClient | None, McpToolExecutor | None, list[ToolSpec], set[str]]:
    """连接 MCP 并返回 ``(client, executor, discovered_specs, write_tool_names)``。

    ``write_approval=True`` 表示**本次执行已获人类批准**：MCP 请求会带
    ``X-MCP-Write-Approval: true``（MCP 服务端据此放行写工具）。未批准的执行一律
    不带该头 —— 审批因此有两层：Runtime 侧的风险级闸门（执行前），以及 MCP 侧的
    写审批头（即使闸门有 bug 也不会产生未授权副作用）。
    """
    if not mcp_url:
        return None, None, [], set()
    client = McpHttpClient(mcp_url, timeout_seconds=timeout_seconds, write_approval=write_approval)
    try:
        discovered = await client.list_tools()
    except McpError as exc:
        logger.warning("MCP 工具发现失败 url=%s error=%s", redact_url(mcp_url), exc)
        await client.aclose()
        return None, None, [], set()
    names = {spec.name for spec in discovered}
    if requested_tools is not None:
        names &= set(requested_tools)
    write_names = {spec.name for spec in discovered if not spec.read_only} & names
    return client, McpToolExecutor(client, known_tools=names), discovered, write_names


def build_tool_executor(
    *,
    handlers: dict[str, Callable[[dict[str, Any]], Any]] | None = None,
    mcp_executor: ToolExecutor | None = None,
    extra_executors: Iterable[ToolExecutor] = (),
    write_tools: Iterable[str] = (),
    state_dir: str | Path | None = None,
    effect_timeout_seconds: float = 30.0,
    session_key: str | None = None,
    idempotency_fields: Mapping[str, Iterable[str] | None] | None = None,
    no_dedupe_tools: Iterable[str] = (),
) -> ToolExecutor:
    """组装真正用于执行的 ToolExecutor（两条路径共用）。

    - ``mcp_executor`` 优先（真实 MCP 调用）；
    - ``extra_executors``：内置本地工具等非 MCP 执行器（按顺序兜底路由）；
    - 否则退化为 ``MappingToolExecutor(handlers)``（测试/本地 Mock）；
    - 统一在外层包 ``GuardedToolExecutor``，写工具永不重复执行
      （账本键含会话，键 = 工具 + 规范化参数哈希 + 会话）。
    """
    base: ToolExecutor = mcp_executor or MappingToolExecutor(handlers or {})
    extras = list(extra_executors)
    inner: ToolExecutor = (
        CompositeToolExecutor(base, extras) if extras else base
    )
    guard = build_effect_guard(
        state_dir,
        write_tools=write_tools,
        timeout_seconds=effect_timeout_seconds,
        session_key=session_key,
        idempotency_fields=idempotency_fields,
        no_dedupe_tools=no_dedupe_tools,
    )
    return GuardedToolExecutor(inner, guard, write_tools=write_tools)


def describe_excluded(excluded: dict[str, str]) -> str:
    return json.dumps(excluded, ensure_ascii=False, sort_keys=True)


__all__ = [
    "CompositeToolExecutor",
    "GuardedToolExecutor",
    "McpToolExecutor",
    "ToolSemantics",
    "build_effect_guard",
    "build_mcp_executor",
    "build_tool_executor",
    "classify_tool_semantics",
    "describe_excluded",
    "load_effect_ledger",
    "resolve_authorized_tools",
    "resolve_denied_tools",
    "resolve_mcp_url",
    "write_tools_allowed",
]
