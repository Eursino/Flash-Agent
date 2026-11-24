"""MCP 客户端（HTTP JSON-RPC 子集），用于工具发现与调用（FR-010）。

只实现 FlashAgent 需要的子集：initialize / tools/list / tools/call。
未授权工具在客户端过滤（不下发 Schema），服务端再校验一次。
"""

from __future__ import annotations

import itertools
import json
from typing import Any
from urllib.parse import urlsplit

import httpx

from runtime.approvals import resolve_declared_risk
from runtime.flash_runner import ToolExecutor
from runtime.tool_selector import ToolSelector
from runtime.types import ToolCall, ToolResult, ToolSpec

PROTOCOL_VERSION = "2025-06-18"

#: 只配置 host（或 host 根路径）时补上的 JSON-RPC 路径；MCP 规范约定单一 HTTP 端点。
DEFAULT_RPC_PATH = "/mcp"


class McpError(RuntimeError):
    pass


def mcp_endpoint_url(endpoint: str) -> str:
    """把配置的 MCP endpoint 归一成**实际 POST JSON-RPC 的地址**（AUD-006）。

    ``fa_mcp_servers.endpoint`` 的语义是「MCP 端点本身」—— UI 输入框占位符就是
    ``http://127.0.0.1:9100/mcp``，部署文档同样写 ``http://mock-mcp:8091/mcp``。
    旧实现无条件再拼一次 ``/mcp``，于是 ``…:8091/mcp`` 变成 ``…:8091/mcp/mcp``，
    mock/真实网关都回 404 → Console「发现工具」稳定 502 ``MCP_DISCOVERY_FAILED``
    （同一端点人工直连却正常，正是审计 AUD-006 的现象）。

    规则：有路径就按用户配置的路径原样使用（endpoint 即端点）；只有「只有
    scheme://host[:port]」这种没有路径的写法才补默认的 ``/mcp``（兼容老记录/简写）。
    """
    text = str(endpoint or "").strip()
    if not text:
        raise McpError("MCP endpoint 未配置")
    parsed = urlsplit(text)
    if not parsed.scheme or not parsed.netloc:
        raise McpError("MCP endpoint 必须是 http(s) URL")
    if parsed.path.strip("/"):
        return text.rstrip("/")
    return text.rstrip("/") + DEFAULT_RPC_PATH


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
            raise McpError(f"MCP HTTP {response.status_code}（{self.rpc_url}）")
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
            # BLOCKER-1（fail-closed）：**没有元数据的工具不得被当成只读**。
            # 旧实现把 ``read_only`` 缺省成 True，于是任何不写 ``_meta`` 的第三方 MCP
            # 破坏性工具都能免审批直接执行（审查 P18 亲跑复现）。现在：
            # - 只声明 ``read_only``/``readOnlyHint`` 才按声明走；
            # - 完全没有风险元数据 → ``privileged``（最高风险）→ 必挂审批。
            declared_read_only: bool | None = None
            if "read_only" in meta:
                declared_read_only = bool(meta.get("read_only"))
            elif "readOnlyHint" in annotations:
                declared_read_only = bool(annotations.get("readOnlyHint"))
            read_only = declared_read_only is True
            risk_level = resolve_declared_risk(
                risk_value=meta.get("risk_level") or annotations.get("riskLevel"),
                read_only=declared_read_only,
            )
            specs.append(
                ToolSpec(
                    name=name,
                    description=tool.get("description", ""),
                    parameters=tool.get("inputSchema") or {"type": "object", "properties": {}},
                    read_only=read_only,
                    server=self.base_url,
                    risk_level=risk_level,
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
