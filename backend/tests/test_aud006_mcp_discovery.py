"""AUD-006：Console「发现工具」必须能用**配置里的 endpoint 本身**打通 MCP。

审计现象（真机）：``POST /api/v1/mcp-servers/{id}/discover`` 稳定 502
``MCP_DISCOVERY_FAILED``，而同一条 endpoint 从 Console 容器里直连 ``tools/list``
正常（mock-mcp 返回 4 个工具）。

根因：``runtime.mcp_client.McpHttpClient`` 把 endpoint 当「base_url」无条件再拼
``/mcp``。UI 输入框占位符与部署文档给的 endpoint 就是 ``http://host:8091/mcp``，
于是实际请求打到 ``…/mcp/mcp`` → 404 → McpError → 502。

本文件覆盖三层：

1. 纯函数：endpoint 归一（有路径用路径、无路径补 ``/mcp``、非法 URL 快速失败）；
2. 真实 HTTP：``McpHttpClient`` 对**进程内真实 mock-mcp**（uvicorn）做 tools/list；
3. 真 API 路径：不打桩 ``app.state.mcp_fetcher``，直接走 Console 路由的默认 fetcher，
   断言发现成功并返回 4 个工具（发现缓存版本 1、写工具自动升级风险级），以及
   错误 endpoint 的 502 诊断里带得动定位信息（不再是干巴巴的 ``McpError``）。
"""

from __future__ import annotations

import socket
import threading
import time
from typing import Any

import httpx
import pytest
import uvicorn

from mocks.mock_mcp import app as mock_mcp_app
from runtime.mcp_client import McpError, McpHttpClient, mcp_endpoint_url

EXPECTED_TOOLS = {"search_docs", "get_runtime_status", "create_ticket", "delete_ticket"}


# ---------------------------------------------------------------------------
# 进程内真实 mock-mcp（与 compose 里 mock-mcp 服务同一份 app）
# ---------------------------------------------------------------------------
class MockMcpServer:
    def __init__(self) -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = sock.getsockname()[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.endpoint = f"{self.base}/mcp"
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None

    def __enter__(self) -> "MockMcpServer":
        config = uvicorn.Config(
            mock_mcp_app, host="127.0.0.1", port=self.port,
            log_level="error", lifespan="off",
        )
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self._server.run, daemon=True)
        self._thread.start()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                if httpx.get(f"{self.base}/health", timeout=0.5).status_code == 200:
                    return self
            except Exception:  # noqa: BLE001
                time.sleep(0.05)
        raise RuntimeError("mock_mcp 启动超时")

    def __exit__(self, *exc: Any) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=10)


@pytest.fixture()
def mcp_server():
    with MockMcpServer() as server:
        yield server


# ---------------------------------------------------------------------------
# 1. endpoint 归一
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("endpoint", "expected"),
    [
        # 部署文档 / UI 占位符形态：endpoint 已是端点，**不得**再拼 /mcp（AUD-006 根因）
        ("http://mock-mcp:8091/mcp", "http://mock-mcp:8091/mcp"),
        ("http://mock-mcp:8091/mcp/", "http://mock-mcp:8091/mcp"),
        ("https://mcp.example.com/v1/mcp", "https://mcp.example.com/v1/mcp"),
        ("http://host:9100/api", "http://host:9100/api"),
        # 只给 host（历史记录/简写）：补默认 /mcp
        ("http://mock-mcp:8091", "http://mock-mcp:8091/mcp"),
        ("http://mock-mcp:8091/", "http://mock-mcp:8091/mcp"),
        ("  http://mock-mcp:8091/  ", "http://mock-mcp:8091/mcp"),
    ],
)
def test_mcp_endpoint_url_keeps_configured_path(endpoint: str, expected: str):
    assert mcp_endpoint_url(endpoint) == expected


@pytest.mark.parametrize("endpoint", ["", "   ", "mock-mcp:8091/mcp", "/mcp"])
def test_mcp_endpoint_url_rejects_non_url(endpoint: str):
    with pytest.raises(McpError):
        mcp_endpoint_url(endpoint)


# ---------------------------------------------------------------------------
# 2. 真实 HTTP：tools/list 打的就是配置的 endpoint
# ---------------------------------------------------------------------------
async def test_client_lists_tools_at_configured_endpoint(mcp_server):
    client = McpHttpClient(mcp_server.endpoint, timeout_seconds=5)
    try:
        assert client.rpc_url == mcp_server.endpoint, "endpoint 不得被二次拼接 /mcp"
        specs = await client.list_tools()
    finally:
        await client.aclose()
    assert {spec.name for spec in specs} == EXPECTED_TOOLS
    # 风险级由 MCP 的 _meta 提供（写工具仍需审批；缺失时由调用方 fail-closed 推导）
    assert {spec.name: spec.read_only for spec in specs}["create_ticket"] is False


async def test_client_host_only_endpoint_still_works(mcp_server):
    client = McpHttpClient(mcp_server.base, timeout_seconds=5)
    try:
        assert client.rpc_url == f"{mcp_server.base}/mcp"
        specs = await client.list_tools()
    finally:
        await client.aclose()
    assert {spec.name for spec in specs} == EXPECTED_TOOLS


async def test_wrong_path_reports_actionable_error(mcp_server):
    client = McpHttpClient(f"{mcp_server.base}/mcp/mcp", timeout_seconds=5)
    try:
        with pytest.raises(McpError) as excinfo:
            await client.list_tools()
    finally:
        await client.aclose()
    message = str(excinfo.value)
    assert "404" in message and "/mcp/mcp" in message, message


# ---------------------------------------------------------------------------
# 3. 真 API 路径：不打桩 fetcher，走默认发现链路
# ---------------------------------------------------------------------------
def _create_mcp_server(client, admin_headers, endpoint: str, name: str) -> str:
    created = client.post(
        "/api/v1/mcp-servers",
        json={
            "name": name,
            "transport": "http",
            "endpoint": endpoint,
            "risk_level": "read_only",
            "settings": {"allowed_tools": ["search_docs", "create_ticket"],
                         "call_timeout_ms": 5000},
        },
        headers=admin_headers,
    )
    assert created.status_code == 201, created.text
    return created.json()["data"]["id"]


def test_discover_api_uses_configured_endpoint(client, admin_headers, mcp_server):
    """AUD-006 的验收口径：**默认 fetcher** 都能把「endpoint 带 /mcp」的配置打通。"""
    client.app.state.mcp_fetcher = None  # 明确走 _default_mcp_fetcher
    server_id = _create_mcp_server(client, admin_headers, mcp_server.endpoint, "aud006-mcp")

    discovered = client.post(
        f"/api/v1/mcp-servers/{server_id}/discover", headers=admin_headers
    )
    assert discovered.status_code == 200, discovered.text
    data = discovered.json()["data"]
    assert data["tool_cache_version"] == 1
    assert {tool["name"] for tool in data["tools"]} == EXPECTED_TOOLS
    assert data["tool_cache_discovered_at"]
    # 发现到写工具 → 服务端风险级自动升级（需求 §2.4：写工具需审批）
    assert data["risk_level"] == "business_write"
    allowed = {tool["name"]: tool["allowed"] for tool in data["tools"]}
    assert allowed["search_docs"] is True
    assert allowed["create_ticket"] is True
    assert allowed["delete_ticket"] is False, "不在白名单的工具不得下发"


def test_discover_api_accepts_host_only_endpoint(client, admin_headers, mcp_server):
    client.app.state.mcp_fetcher = None
    server_id = _create_mcp_server(client, admin_headers, mcp_server.base, "aud006-mcp-root")
    discovered = client.post(
        f"/api/v1/mcp-servers/{server_id}/discover", headers=admin_headers
    )
    assert discovered.status_code == 200, discovered.text
    assert {tool["name"] for tool in discovered.json()["data"]["tools"]} == EXPECTED_TOOLS


def test_discover_api_failure_carries_diagnosis(client, admin_headers, mcp_server):
    """502 必须给出可定位的原因（审计 AUD-006 的次生问题：只报 ``McpError``）。"""
    client.app.state.mcp_fetcher = None
    server_id = _create_mcp_server(
        client, admin_headers, f"{mcp_server.base}/mcp/mcp", "aud006-mcp-bad"
    )
    failed = client.post(f"/api/v1/mcp-servers/{server_id}/discover", headers=admin_headers)
    assert failed.status_code == 502, failed.text
    body = failed.json()["error"]
    assert body["code"] == "MCP_DISCOVERY_FAILED"
    assert "404" in body["message"], body
    assert body["details"]["exception"] == "McpError"
    assert "404" in body["details"]["reason"]
    # 失败不得污染既有缓存
    listed = client.get(f"/api/v1/mcp-servers/{server_id}", headers=admin_headers)
    assert listed.json()["data"]["tool_cache_version"] == 0
