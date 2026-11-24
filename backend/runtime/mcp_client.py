"""MCP 客户端（HTTP JSON-RPC 子集），用于工具发现与调用（FR-010）。

只实现 FlashAgent 需要的子集：initialize / tools/list / tools/call。
未授权工具在客户端过滤（不下发 Schema），服务端再校验一次。
"""

from __future__ import annotations

import itertools
import json
import logging
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx

from runtime.approvals import (
    RISK_PRIVILEGED,
    resolve_declared_risk,
    strict_bool,
)
from runtime.flash_runner import ToolExecutor
from runtime.tool_selector import ToolSelector
from runtime.types import ToolCall, ToolResult, ToolSpec
from shared.protocols.urls import redact_url

PROTOCOL_VERSION = "2025-06-18"

logger = logging.getLogger("flashagent.runtime.mcp_client")

#: 只配置 host（或 host 根路径）时补上的 JSON-RPC 路径；MCP 规范约定单一 HTTP 端点。
DEFAULT_RPC_PATH = "/mcp"

#: 允许的出站 scheme（m-5：旧实现不校验 scheme，``ftp://h:1/mcp`` 会原样通过，
#: 错误文案却写着「必须是 http(s) URL」——运维/前端据此误判配置合法）。
ALLOWED_SCHEMES = frozenset({"http", "https"})

#: 404 时的排查提示（M-2：前缀式旧配置在新语义下会 404，不能让运维无从下手）。
_NOT_FOUND_HINT = (
    "；提示：endpoint 必须是完整 JSON-RPC 端点（如 http://host:8091/mcp），"
    "有路径即按该路径请求（不再自动追加 /mcp）"
)


class McpError(RuntimeError):
    pass


def read_only_hint(meta: dict[str, Any], annotations: dict[str, Any]) -> bool | None:
    """从 MCP ``tools/list`` 的元数据里取「只读表态」，**三态**：True/False/None。

    审查 BLOCKER-R2-1：MCP 规范里 ``annotations.readOnlyHint`` 与 ``_meta`` 都是
    **可选**的 hint —— 服务端不给注解 = 它**没表态**，不等于「只读」。旧实现
    ``meta.get("read_only", annotations.get("readOnlyHint", True))`` 把缺席当只读，
    于是 Dry Run 在无注解服务器上真实写业务系统。这里返回 ``None`` 表示"没有证据"，
    由调用方按最高风险处理（mock / 审批），绝不默认成只读。

    取值归一：``bool`` 原样；``int/float`` 按真值；字符串只认
    ``true/1/yes/on`` 与 ``false/0/no/off``；其余（乱填的注解）一律 ``None``（fail-closed）。
    """
    for value in (
        (meta or {}).get("read_only"),
        (meta or {}).get("readOnlyHint"),
        (annotations or {}).get("readOnlyHint"),
        (annotations or {}).get("read_only"),
    ):
        flag = _as_flag(value)
        if flag is not None:
            return flag
    return None


def _as_flag(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in {"true", "1", "yes", "on"}:
        return True
    if text in {"false", "0", "no", "off"}:
        return False
    return None


#: 只读声明的等效键名（``_meta.read_only`` / ``annotations.read_only`` /
#: ``_meta.readOnlyHint`` / ``annotations.readOnlyHint``）。
_READ_ONLY_KEYS: tuple[str, ...] = ("read_only", "readOnlyHint")
#: 风险级声明的等效键名。
_RISK_LEVEL_KEYS: tuple[str, ...] = ("risk_level", "riskLevel")


def declared_read_only(
    *containers: Any,
) -> tuple[bool | None, bool]:
    """解析工具声明的只读性（R2 MINOR-N2：严格布尔 + 别名归一 + 冲突即不可信）。

    返回 ``(declared, malformed)``：

    - ``declared``：``True``/``False`` = 显式且类型正确的声明；``None`` = 未声明；
    - ``malformed``：声明了但类型不对（``"false"``/``1``/``None``）或**多个等效键
      互相矛盾** → 整条声明不可信，调用方必须按 ``privileged`` fail-closed。

    旧实现 ``bool(meta.get("read_only"))`` 会把 ``"false"`` 判成 True（只读）→
    免审批执行（审查 P02d/P10a 亲跑复现）。
    """
    values: list[bool] = []
    malformed = False
    for container in containers:
        if container is None:
            continue
        if not isinstance(container, Mapping):
            # 元数据本身不是对象（列表/字符串）：不可信，按「声明了但读不懂」处理。
            malformed = True
            continue
        for key in _READ_ONLY_KEYS:
            if key not in container:
                continue
            parsed = strict_bool(container.get(key))
            if parsed is None:
                malformed = True
            else:
                values.append(parsed)
    if len(set(values)) > 1:
        malformed = True
    if malformed:
        return None, True
    return (values[0] if values else None), False


def declared_risk_value(*containers: Any) -> tuple[str, bool]:
    """解析工具声明的风险级（别名归一；矛盾/非字符串 → 不可信）。"""
    values: list[str] = []
    malformed = False
    for container in containers:
        if container is None:
            continue
        if not isinstance(container, Mapping):
            malformed = True
            continue
        for key in _RISK_LEVEL_KEYS:
            if key not in container:
                continue
            value = container.get(key)
            if value is None or (isinstance(value, str) and not value.strip()):
                continue
            if not isinstance(value, str):
                malformed = True
                continue
            values.append(value.strip().lower())
    if len(set(values)) > 1:
        malformed = True
    if malformed:
        return "", True
    return (values[0] if values else ""), False


def mcp_endpoint_url(endpoint: str) -> str:
    """把配置的 MCP endpoint 归一成**实际 POST JSON-RPC 的地址**（AUD-006）。

    ``fa_mcp_servers.endpoint`` 的语义是「MCP 端点本身」—— UI 输入框占位符就是
    ``http://127.0.0.1:9100/mcp``，部署文档同样写 ``http://mock-mcp:8091/mcp``。
    旧实现无条件再拼一次 ``/mcp``，于是 ``…:8091/mcp`` 变成 ``…:8091/mcp/mcp``，
    mock/真实网关都回 404 → Console「发现工具」稳定 502 ``MCP_DISCOVERY_FAILED``
    （同一端点人工直连却正常，正是审计 AUD-006 的现象）。

    规则（**部署契约**，见 ``docs/deployment/05_runtime.md`` §2.4 与
    ``docs/deployment/07_config_secrets.md`` §3.2）：

    - 有路径 → 按用户配置的路径原样使用（endpoint 即端点），**不追加**任何东西；
    - 只有 ``scheme://host[:port]``（可带查询串）→ 补默认 ``/mcp``（兼容老记录/简写）；
    - scheme 只接受 ``http``/``https``；userinfo 原样保留（出站认证可能需要，但任何
      日志/审计/502 出口都必须先经 ``shared.protocols.urls.redact_url`` 脱敏）。

    语义变更影响 5 处调用点（``console/api/routes/resources.py`` 的
    ``_default_mcp_fetcher``、``runtime/tool_runtime.py`` 的 ``build_mcp_executor``、
    ``runtime/channel_tools.py``、``runtime/case_runner.py``、``runtime/test_executor.py``），
    逐点回归断言见 ``tests/test_aud006007_review_r2.py``。
    """
    text = str(endpoint or "").strip()
    if not text:
        raise McpError("MCP endpoint 未配置")
    parsed = urlsplit(text)
    if parsed.scheme.lower() not in ALLOWED_SCHEMES:
        raise McpError(
            f"MCP endpoint 必须是 http(s) URL（当前 scheme: {parsed.scheme or '空'}）"
        )
    if not parsed.netloc:
        raise McpError("MCP endpoint 必须是 http(s) URL")
    path = parsed.path.rstrip("/")
    if not path.strip("/"):
        # m-5：先剥离 query 再补默认路径，否则 ``http://h:1?token=abc`` 会被拼成
        # ``http://h:1?token=abc/mcp`` 这种不可解析的地址。
        path = DEFAULT_RPC_PATH
    return urlunsplit((parsed.scheme.lower(), parsed.netloc, path, parsed.query,
                       parsed.fragment))


class McpHttpClient:
    def __init__(
        self,
        base_url: str,
        *,
        client: httpx.AsyncClient | None = None,
        timeout_seconds: float = 10.0,
        allowed_tools: set[str] | None = None,
        write_approval: bool = False,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        # AUD-006：真正 POST 的地址只做一次归一（endpoint 已是 ``/mcp`` 时不再重复拼接）。
        self.rpc_url = mcp_endpoint_url(base_url)
        self._client = client
        self._owns_client = client is None
        self.timeout_seconds = timeout_seconds
        self.allowed_tools = allowed_tools
        self.write_approval = write_approval
        self._ids = itertools.count(1)
        self._initialized = False

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self.timeout_seconds)
        return self._client

    async def aclose(self) -> None:
        if self._client is not None and self._owns_client:
            await self._client.aclose()
            self._client = None

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.allowed_tools is not None:
            headers["X-MCP-Allowed-Tools"] = ",".join(sorted(self.allowed_tools))
        if self.write_approval:
            headers["X-MCP-Write-Approval"] = "true"
        return headers

    async def _rpc(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = {
            "jsonrpc": "2.0",
            "id": next(self._ids),
            "method": method,
            "params": params or {},
        }
        try:
            response = await self._http().post(
                self.rpc_url, json=payload, headers=self._headers()
            )
        except httpx.HTTPError as exc:
            raise McpError(f"MCP 连接失败: {exc}") from exc
        if response.status_code >= 400:
            # 审查 m-2：报文回显的是 ``rpc_url``，必须脱敏（userinfo / 查询串都可能
            # 带凭据）；404 额外带上「endpoint 语义」提示，让前缀式旧配置一眼可诊断。
            hint = _NOT_FOUND_HINT if response.status_code == 404 else ""
            raise McpError(
                f"MCP HTTP {response.status_code}（{redact_url(self.rpc_url)}）{hint}"
            )
        data = response.json()
        if "error" in data:
            raise McpError(f"MCP 错误: {data['error'].get('message')}")
        return data.get("result") or {}

    async def initialize(self) -> dict[str, Any]:
        result = await self._rpc(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "clientInfo": {"name": "flash-agent-runtime", "version": "0.1.0"},
                "capabilities": {},
            },
        )
        self._initialized = True
        return result

    async def list_tools(self) -> list[ToolSpec]:
        if not self._initialized:
            await self.initialize()
        result = await self._rpc("tools/list")
        specs: list[ToolSpec] = []
        for tool in result.get("tools") or []:
            name = tool.get("name")
            if not name:
                continue
            meta = tool.get("_meta")
            annotations = tool.get("annotations")
            # BLOCKER-R2-1：注解**缺席 = 没表态**，不是「只读」。三态证据往下传，
            # 由 classify_tool_semantics 统一投票；无证据的工具按写处理（fail-closed）。
            evidence = read_only_hint(
                meta if isinstance(meta, Mapping) else {},
                annotations if isinstance(annotations, Mapping) else {},
            )
            # BLOCKER-1（fail-closed）：**没有元数据的工具不得被当成只读**。
            # R2 MINOR-N2：声明解析必须是**严格布尔 + 别名归一**——``"false"``/``1``
            # 之类非布尔真值、等效键互相矛盾、元数据不是对象，一律按「不可信」处理
            # （``privileged``），绝不用 ``bool()`` 强转把它读成「只读」。
            declared_read_only_value, read_only_malformed = declared_read_only(
                meta, annotations
            )
            risk_value, risk_malformed = declared_risk_value(meta, annotations)
            if read_only_malformed or risk_malformed:
                logger.warning(
                    "MCP 工具 %s 风险元数据不可信（类型/别名冲突），按 privileged 处理",
                    name,
                )
                declared_read_only_value = None
                risk_level = RISK_PRIVILEGED
                # 声明不可信 → 只读证据同样不可信：三态归 None（不投票「只读」）。
                evidence = None
            else:
                risk_level = resolve_declared_risk(
                    risk_value=risk_value, read_only=declared_read_only_value
                )
            read_only = declared_read_only_value is True
            specs.append(
                ToolSpec(
                    name=name,
                    description=tool.get("description", ""),
                    parameters=tool.get("inputSchema") or {"type": "object", "properties": {}},
                    read_only=read_only,
                    server=self.base_url,
                    risk_level=risk_level,
                    read_only_evidence=evidence,
                )
            )
        return specs

    async def call_tool(self, call: ToolCall) -> ToolResult:
        result = await self._rpc("tools/call", {"name": call.name, "arguments": call.arguments})
        content_blocks = result.get("content") or []
        text = "\n".join(
            block.get("text", "") for block in content_blocks if isinstance(block, dict)
        )
        structured = result.get("structuredContent") or {}
        return ToolResult(
            call_id=call.id,
            name=call.name,
            content=text,
            is_error=bool(result.get("isError")),
            error_code=structured.get("error_code"),
        )

    def as_executor(self, selector: ToolSelector | None = None) -> "McpToolExecutor":
        return McpToolExecutor(self, selector)


class McpToolExecutor:
    """把 MCP 调用包装成 Runner 的 ToolExecutor。"""

    def __init__(self, client: McpHttpClient, selector: ToolSelector | None = None) -> None:
        self.client = client
        self.selector = selector or ToolSelector()

    async def execute(self, call: ToolCall) -> ToolResult:
        try:
            self.selector.guard(call.name)
        except PermissionError:
            return ToolResult(
                call_id=call.id, name=call.name, content="工具未授权，已拒绝执行",
                is_error=True, error_code="TOOL_NOT_AUTHORIZED",
            )
        try:
            return await self.client.call_tool(call)
        except McpError as exc:
            return ToolResult(
                call_id=call.id, name=call.name, content=str(exc),
                is_error=True, error_code="MCP_ERROR",
            )
