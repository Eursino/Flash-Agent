"""MCP 客户端（HTTP JSON-RPC 子集），用于工具发现与调用（FR-010）。

只实现 FlashAgent 需要的子集：initialize / tools/list / tools/call。
未授权工具在客户端过滤（不下发 Schema），服务端再校验一次。
"""

from __future__ import annotations

import itertools
import json
from typing import Any

import httpx

from runtime.flash_runner import ToolExecutor
from runtime.tool_selector import ToolSelector
from runtime.types import ToolCall, ToolResult, ToolSpec

PROTOCOL_VERSION = "2025-06-18"


class McpError(RuntimeError):
    pass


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
                f"{self.base_url}/mcp", json=payload, headers=self._headers()
            )
        except httpx.HTTPError as exc:
            raise McpError(f"MCP 连接失败: {exc}") from exc
        if response.status_code >= 400:
            raise McpError(f"MCP HTTP {response.status_code}")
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
            read_only = bool(
                meta.get("read_only", annotations.get("readOnlyHint", True))
            )
            specs.append(
                ToolSpec(
                    name=name,
                    description=tool.get("description", ""),
                    parameters=tool.get("inputSchema") or {"type": "object", "properties": {}},
                    read_only=read_only,
                    server=self.base_url,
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
