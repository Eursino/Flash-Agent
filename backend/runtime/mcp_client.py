"""MCP 客户端（HTTP JSON-RPC 子集），用于工具发现与调用（FR-010）。

只实现 FlashAgent 需要的子集：initialize / tools/list / tools/call。
未授权工具在客户端过滤（不下发 Schema），服务端再校验一次。
"""

from __future__ import annotations

import itertools
import json
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx

from runtime.approvals import normalize_risk_level
from runtime.flash_runner import ToolExecutor
from runtime.tool_selector import ToolSelector
from runtime.types import ToolCall, ToolResult, ToolSpec
from shared.protocols.urls import redact_url

PROTOCOL_VERSION = "2025-06-18"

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
            meta = tool.get("_meta") or {}
            annotations = tool.get("annotations") or {}
            # BLOCKER-R2-1：注解**缺席 = 没表态**，不是「只读」。三态证据往下传，
            # 由 classify_tool_semantics 统一投票；无证据的工具按写处理（fail-closed）。
            evidence = read_only_hint(meta, annotations)
            read_only = bool(evidence) if evidence is not None else False
            # 需求 §2.4 工具分级（AUD-003/P0）：MCP 的 risk_level 是「是否需要审批」的
            # 唯一事实源；缺失时按 read_only 兜底（fail-closed，未知写工具仍需审批）。
            risk_level = normalize_risk_level(
                meta.get("risk_level") or annotations.get("riskLevel"),
                read_only=read_only,
            )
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
