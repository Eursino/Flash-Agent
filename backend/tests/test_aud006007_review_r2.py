"""AUD-006/007 审查 R1（``code_review_report_aud006_007_r1.md``）的必修闭合验证。

R1 判定本卡三项验收全过，但 ``approved=false`` —— 2 项 MAJOR 未闭合（另 1 项安全
MINOR 属 ``security_issues=1``）。本文件逐项用**效果级**断言守护修复，不采信实现自述：

- **M-1 失败审计不落库**：``discover`` 失败时审计行写在请求事务里，``deps.get_db``
  在异常分支 ``rollback()`` → 审计面看不到任何失败（攻击者反复探测不可达/SSRF 目标
  可做到零痕迹）。修复口径：失败审计**独立提交**（``record_failure_audit_committed``），
  断言「发现失败 → 行在库 + API 可见 + 含失败原因」。
- **M-2 endpoint 语义变更缺部署契约/回归**：``mcp_endpoint_url`` 从「无条件拼 /mcp」
  改成「有路径即端点」，影响 5 处调用点。断言每处调用点都走同一口径（真 mock-mcp 的
  真 HTTP 发现），并把前缀形态的**预期**写死（原样请求 + 404 带可定位提示），同时断言
  部署文档已写明契约。
- **m-2（security_issues=1）**：URL 内嵌 ``user:pass@`` 与查询串不得进 502 报文、
  审计 ``detail`` 或 Runtime 日志 —— 旧实现只抹 ``?query``（PROBE-602g/h/i 实测口令明文）。
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from console.db.models import AuditEvent
from runtime.channel_tools import build_channel_tool_payloads
from runtime.case_runner import _build_handlers
from runtime.config_store import RuntimeStateStore
from runtime.mcp_client import McpError, McpHttpClient, mcp_endpoint_url
from runtime.test_executor import RuntimeTestExecutor
from runtime.tool_runtime import build_mcp_executor
from runtime.types import ToolSpec
from shared.protocols.urls import redact_url, redact_urls, url_has_userinfo
from tests.test_aud006_mcp_discovery import EXPECTED_TOOLS, MockMcpServer

ROOT = Path(__file__).resolve().parents[1]

#: 用于「不得出现在任何出口」的凭据样本。
LEAK_SECRET = "Sup3rS3cretPassw0rd"
LEAK_TOKEN = "access-token-9f8e7d"


@pytest.fixture()
def mcp_server():
    """进程内真实 mock-mcp（与 compose 的 mock-mcp 同一份 app，真 HTTP）。"""
    with MockMcpServer() as server:
        yield server


def _create_mcp_server(client, admin_headers, endpoint: str, name: str = "aud006r2-mcp") -> str:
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


def _audit_rows(app, action: str, outcome: str) -> list[AuditEvent]:
    with app.state.session_factory() as db:
        rows = db.scalars(
            select(AuditEvent)
            .where(AuditEvent.action == action, AuditEvent.outcome == outcome)
            .order_by(AuditEvent.created_at, AuditEvent.id)
        ).all()
        for row in rows:
            db.expunge(row)
        return list(rows)


# ---------------------------------------------------------------------------
# M-1：discover 失败审计必须独立提交，审计面可见且含失败原因
# ---------------------------------------------------------------------------
def test_discover_failure_audit_is_committed(client, admin_headers, app, mcp_server):
    """M-1 效果断言：失败 → 审计行在库（不是写后回滚）+ API 可读 + 含失败原因。"""
    client.app.state.mcp_fetcher = None  # 走默认 fetcher（真 HTTP）
    server_id = _create_mcp_server(
        client, admin_headers, f"{mcp_server.base}/mcp/mcp", "aud006r2-bad"
    )

    failed = client.post(f"/api/v1/mcp-servers/{server_id}/discover", headers=admin_headers)
    assert failed.status_code == 502, failed.text
    assert failed.json()["error"]["code"] == "MCP_DISCOVERY_FAILED"

    # ① 直查库：行必须在（旧实现这里为空 —— 审计随 502 事务一起回滚）
    rows = [row for row in _audit_rows(app, "mcp.server.discover", "failure")
            if row.target_id == server_id]
    assert rows, "discover 失败审计未落库（M-1：失败审计被业务回滚吞掉）"
    row = rows[-1]
    # SEC-005 口径：actor / ip / request_id / 前后态哈希一个都不能少
    assert row.actor_id and row.ip_address and row.request_id
    assert row.before_sha256 and row.after_sha256
    detail = json.loads(row.detail_json)
    assert detail["discovered"] is False
    assert detail["transport"] == "http"
    assert detail["exception"] == "McpError"
    assert "404" in detail["reason"], detail
    assert "完整 JSON-RPC 端点" in detail["reason"], "失败原因应带 endpoint 语义提示"

    # ② 审计面（GET /audit-events）：管理员自助排障能看到这次失败
    listing = client.get(
        "/api/v1/audit-events?action=mcp.server.discover&outcome=failure",
        headers=admin_headers,
    )
    assert listing.status_code == 200, listing.text
    items = listing.json()["items"]
    matched = [item for item in items if item["target_id"] == server_id]
    assert matched, items
    assert "404" in matched[0]["detail"]["reason"]

    # ③ 失败不污染既有缓存（既有口径不回归）
    listed = client.get(f"/api/v1/mcp-servers/{server_id}", headers=admin_headers)
    assert listed.json()["data"]["tool_cache_version"] == 0


def test_discover_failure_audit_survives_multiple_attempts(client, admin_headers, app, mcp_server):
    """反复探测必须逐次留痕（审计不是「只留第一条」）—— 攻击者探测面可数。"""
    client.app.state.mcp_fetcher = None
    server_id = _create_mcp_server(
        client, admin_headers, f"{mcp_server.base}/mcp/mcp", "aud006r2-bad-repeat"
    )
    for _ in range(3):
        assert client.post(
            f"/api/v1/mcp-servers/{server_id}/discover", headers=admin_headers
        ).status_code == 502
    rows = [row for row in _audit_rows(app, "mcp.server.discover", "failure")
            if row.target_id == server_id]
    assert len(rows) == 3, f"3 次失败留下 {len(rows)} 条审计"


def test_success_discover_still_audits_once(client, admin_headers, app, mcp_server):
    """成功路径不受影响：仍是一条 success 审计（独立提交不会重复写）。"""
    client.app.state.mcp_fetcher = None
    server_id = _create_mcp_server(client, admin_headers, mcp_server.endpoint, "aud006r2-ok")
    assert client.post(
        f"/api/v1/mcp-servers/{server_id}/discover", headers=admin_headers
    ).status_code == 200
    assert len([row for row in _audit_rows(app, "mcp.server.discover", "success")
                if row.target_id == server_id]) == 1
    assert [row for row in _audit_rows(app, "mcp.server.discover", "failure")
            if row.target_id == server_id] == []


# ---------------------------------------------------------------------------
# m-2（security_issues=1）：凭据不得进 502 / 审计 / 日志
# ---------------------------------------------------------------------------
def test_url_redaction_primitives():
    """脱敏口径单点验证：userinfo + query 都抹，path/host 保留。"""
    assert redact_url(f"http://svc:{LEAK_SECRET}@127.0.0.1:8091/mcp") == (
        "http://127.0.0.1:8091/mcp"
    )
    assert redact_url(f"http://h:8091/mcp?access_token={LEAK_TOKEN}") == "http://h:8091/mcp?…"
    assert redact_url(f"http://svc:{LEAK_SECRET}@h:8091/mcp?access_token={LEAK_TOKEN}") == (
        "http://h:8091/mcp?…"
    )
    assert redact_url("https://mcp.example.com/v1/mcp") == "https://mcp.example.com/v1/mcp"
    assert redact_url("not a url") == "not a url"
    assert redact_url("") == ""
    # 异常文本里夹着的 URL 也要抹（502 的 reason 就是这种形态）
    text = f"MCP HTTP 404（http://svc:{LEAK_SECRET}@h:8091/mcp?access_token={LEAK_TOKEN}）"
    cleaned = redact_urls(text)
    assert LEAK_SECRET not in cleaned and LEAK_TOKEN not in cleaned
    assert "http://h:8091/mcp?…" in cleaned
    assert url_has_userinfo(f"http://svc:{LEAK_SECRET}@h/mcp") is True
    assert url_has_userinfo("http://h/mcp") is False


def test_discover_failure_never_leaks_credentials(client, admin_headers, app):
    """502 报文与审计 detail 都不得出现 URL 内嵌口令 / 查询串（旧实现只抹 query）。"""
    server_id = _create_mcp_server(client, admin_headers, "http://127.0.0.1:1/mcp", "aud006r2-leak")

    class _LeakyFetcher:
        async def __call__(self, endpoint: str, timeout_seconds: float) -> list[dict[str, Any]]:
            raise McpError(
                f"MCP HTTP 404（http://svc:{LEAK_SECRET}@127.0.0.1:1/mcp"
                f"?access_token={LEAK_TOKEN}）"
            )

    client.app.state.mcp_fetcher = _LeakyFetcher()
    failed = client.post(f"/api/v1/mcp-servers/{server_id}/discover", headers=admin_headers)
    assert failed.status_code == 502, failed.text
    payload = json.dumps(failed.json(), ensure_ascii=False)
    assert LEAK_SECRET not in payload, payload
    assert LEAK_TOKEN not in payload, payload
    assert "?…" in failed.json()["error"]["details"]["reason"]

    rows = [row for row in _audit_rows(app, "mcp.server.discover", "failure")
            if row.target_id == server_id]
    assert rows, "失败审计仍未落库"
    assert LEAK_SECRET not in rows[-1].detail_json
    assert LEAK_TOKEN not in rows[-1].detail_json


# ---------------------------------------------------------------------------
# M-2：endpoint 语义矩阵（部署契约写死在这里）
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("endpoint", "expected"),
    [
        # 推荐形态：endpoint 即端点，不得再拼 /mcp
        ("http://mock-mcp:8091/mcp", "http://mock-mcp:8091/mcp"),
        ("http://mock-mcp:8091/mcp/", "http://mock-mcp:8091/mcp"),
        ("https://mcp.example.com/v1/mcp", "https://mcp.example.com/v1/mcp"),
        # 前缀形态（旧语义会把 /mcp 追加成 /api/mcp）：新语义**按原样**请求
        ("http://host:9100/api", "http://host:9100/api"),
        ("http://host:9100/api?x=1", "http://host:9100/api?x=1"),
        # 只给 host（历史简写）：补默认 /mcp
        ("http://mock-mcp:8091", "http://mock-mcp:8091/mcp"),
        ("http://mock-mcp:8091/", "http://mock-mcp:8091/mcp"),
        ("  http://mock-mcp:8091/  ", "http://mock-mcp:8091/mcp"),
        # m-5：无路径但带查询串 —— 先剥离 query 再补默认路径（旧实现拼出非法 URL）
        ("http://h:1?token=abc", "http://h:1/mcp?token=abc"),
    ],
)
def test_endpoint_contract_matrix(endpoint: str, expected: str):
    assert mcp_endpoint_url(endpoint) == expected


@pytest.mark.parametrize(
    "endpoint", ["ftp://h:1/mcp", "file:///etc/passwd", "ws://h/mcp", "mock-mcp:8091/mcp"]
)
def test_endpoint_contract_rejects_non_http_scheme(endpoint: str):
    """m-5：错误文案说的是「必须是 http(s) URL」，那就必须真的拒绝其它 scheme。"""
    with pytest.raises(McpError):
        mcp_endpoint_url(endpoint)


async def test_prefix_endpoint_fails_loudly_not_silently(mcp_server):
    """前缀式旧配置：原样请求 → 404，且错误里带「完整端点」提示（不是静默空工具面）。"""
    prefix = f"{mcp_server.base}/api"
    assert mcp_endpoint_url(prefix) == prefix, "前缀不得被静默改写"
    client = McpHttpClient(prefix, timeout_seconds=5)
    try:
        with pytest.raises(McpError) as excinfo:
            await client.list_tools()
    finally:
        await client.aclose()
    message = str(excinfo.value)
    assert "404" in message and "/api" in message, message
    assert "完整 JSON-RPC 端点" in message, message


# ---------------------------------------------------------------------------
# M-2：5 处调用点逐个「效果断言」（真 HTTP 打通 + 归一一致）
# ---------------------------------------------------------------------------
async def test_call_site_1_console_default_fetcher(mcp_server):
    """① ``console/api/routes/resources.py::_default_mcp_fetcher``（Console 发现工具）。"""
    from console.api.routes.resources import _default_mcp_fetcher

    for endpoint in (mcp_server.endpoint, mcp_server.base):
        tools = await _default_mcp_fetcher(endpoint, 5.0)
        assert {tool["name"] for tool in tools} == EXPECTED_TOOLS, endpoint


async def test_call_site_2_runtime_build_mcp_executor(mcp_server):
    """② ``runtime/tool_runtime.py::build_mcp_executor``（/v1/execute 与通道共用）。"""
    client, _executor, specs, _write = await build_mcp_executor(
        mcp_url=mcp_server.endpoint, timeout_seconds=5
    )
    assert client is not None
    try:
        assert client.rpc_url == mcp_server.endpoint
        assert {spec.name for spec in specs} == EXPECTED_TOOLS
    finally:
        await client.aclose()

    client2, _e2, specs2, _w2 = await build_mcp_executor(
        mcp_url=mcp_server.base, timeout_seconds=5
    )
    assert client2 is not None
    try:
        assert client2.rpc_url == f"{mcp_server.base}/mcp"
        assert {spec.name for spec in specs2} == EXPECTED_TOOLS
    finally:
        await client2.aclose()


async def test_call_site_3_channel_tools(mcp_server, monkeypatch):
    """③ ``runtime/channel_tools.py::build_channel_tool_payloads``（企微通道工具目录）。"""
    monkeypatch.setenv("FA_MOCK_MCP_URL", mcp_server.endpoint)
    payloads = await build_channel_tool_payloads({}, timeout_seconds=5)
    names = {item["name"] for item in payloads}
    assert "search_docs" in names, payloads
    assert names & EXPECTED_TOOLS, payloads


async def test_call_site_3b_channel_tools_prefix_degrades_with_log(mcp_server, monkeypatch, caplog):
    """前缀式配置在通道侧仍是「无工具降级」，但日志必须可定位且不含凭据。"""
    monkeypatch.setenv("FA_MOCK_MCP_URL", f"{mcp_server.base}/api?access_token={LEAK_TOKEN}")
    with caplog.at_level(logging.WARNING, logger="flashagent.runtime.channel_tools"):
        payloads = await build_channel_tool_payloads({}, timeout_seconds=5)
    assert payloads == [], "降级时不得伪造工具"
    text = caplog.text
    assert "404" in text, text
    assert "完整 JSON-RPC 端点" in text, text
    assert LEAK_TOKEN not in text, "查询串（可能带 token）不得进日志"


async def test_call_site_4_case_runner(mcp_server):
    """④ ``runtime/case_runner.py::_build_handlers``（预置用例执行）。"""
    specs = [
        ToolSpec(
            name="search_docs",
            description="search",
            parameters={"type": "object", "properties": {}},
            read_only=True,
        )
    ]
    handlers, closeables = _build_handlers(specs, timeout=5.0, mcp_url=mcp_server.endpoint)
    try:
        assert "search_docs" in handlers
        clients = [item for item in closeables if isinstance(item, McpHttpClient)]
        assert clients and clients[0].rpc_url == mcp_server.endpoint
        result = await handlers["search_docs"]({"query": "退款政策"})
        assert result is not None
    finally:
        for item in closeables:
            await item.aclose()


async def test_call_site_5_runtime_test_executor(mcp_server, tmp_path):
    """⑤ ``runtime/test_executor.py::_mcp_check``（测试中心 L3）。"""
    executor = RuntimeTestExecutor(
        RuntimeStateStore(tmp_path / "rt"), mcp_url=mcp_server.endpoint
    )
    report = await executor._mcp_check({}, 5.0)
    assert report["status"] == "succeeded", report
    assert report["passed"] is True
    assert "search_docs" in report["tools"]

    # host-only 形态（兼容分支）同样可用
    executor2 = RuntimeTestExecutor(RuntimeStateStore(tmp_path / "rt2"), mcp_url=mcp_server.base)
    report2 = await executor2._mcp_check({}, 5.0)
    assert report2["status"] == "succeeded", report2


# ---------------------------------------------------------------------------
# M-2：部署契约文档已同步（否则「语义变更」仍是口头约定）
# ---------------------------------------------------------------------------
def test_deployment_docs_state_endpoint_contract():
    runtime_doc = (ROOT / "docs" / "deployment" / "05_runtime.md").read_text(encoding="utf-8")
    console_doc = (ROOT / "docs" / "deployment" / "07_config_secrets.md").read_text(
        encoding="utf-8"
    )
    # 语义 + 升级注意 + 前缀形态的预期，三样都要写清楚
    for doc, name in ((runtime_doc, "05_runtime.md"), (console_doc, "07_config_secrets.md")):
        assert "完整 JSON-RPC 端点" in doc, f"{name} 未写明 endpoint 是完整端点"
        assert "前缀" in doc, f"{name} 未说明前缀式旧配置的行为"
        assert "/mcp" in doc, f"{name} 未给出 /mcp 形态示例"
    assert "升级注意" in runtime_doc
    assert "不再" in runtime_doc
