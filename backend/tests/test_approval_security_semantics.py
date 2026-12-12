"""审批安全语义（BLOCKER-1 / MAJOR-1 / MAJOR-2 / MINOR-1）的**效果级**证据。

这四类问题都出在「审批闸门的语义边界」上，接口状态码层面看不出来，必须用副作用
与审批单事实来断言：

- **BLOCKER-1**：MCP 工具**不声明** ``_meta``/``annotations`` 时被当成只读 → 破坏性
  工具免审批直接执行。本文件起一个**真正没有任何风险元数据**的最小 MCP 服务端
  （模拟真实第三方 MCP），断言「无元数据 → privileged → 挂起且零调用」。
- **MAJOR-1**：任务级审批越过审批单范围（批准 ``create_ticket`` 后未列出的
  ``delete_ticket`` 也被执行）。断言「批准 A 后出现 B → 新 pending，B 一条都没执行」。
- **MAJOR-2**：审批挂起被计入 N-11 连续执行失败 → 3 次挂起即把配置版本判为不健康
  并回退上一版。断言「3 次挂起后 streak 仍为 0、无 unhealthy、生效配置不回退」。
- **MINOR-1**：内网令牌自造「已批准调用」。直连 ``/v1/execute`` 的效果用例在
  ``tests/test_audit_tool_chain_approval.py``（403 + 零副作用）；本文件补凭据绑定的
  单元级正反向（approval_id / 参数任一变化即校验失败）。

跑法：``pytest tests/test_approval_security_semantics.py``（进程内 uvicorn，随机端口）。
"""

from __future__ import annotations

import asyncio
import json
import re
import socket
import threading
import time
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from mocks import mock_llm, mock_mcp
from mocks.mock_wecom import app as mock_wecom_app
from mocks.mock_wecom import reset_state as reset_wecom_state
from runtime.config_store import RuntimeStateStore
from runtime.service import create_app as create_runtime_app

APPROVAL_ID_RE = re.compile(r"approval_id=([0-9a-f-]{36})")


# ---------------------------------------------------------------------------
# 进程内 uvicorn 服务（真实 HTTP，随机端口）
# ---------------------------------------------------------------------------
def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class InProcessServer:
    def __init__(self, app: Any) -> None:
        self.port = _free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self._app = app
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None

    def start(self, *, health_path: str = "/health") -> "InProcessServer":
        config = uvicorn.Config(
            self._app, host="127.0.0.1", port=self.port, log_level="error", lifespan="off",
        )
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self._server.run, daemon=True)
        self._thread.start()
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            try:
                if httpx.get(f"{self.url}{health_path}", timeout=0.5).status_code == 200:
                    return self
            except Exception:  # noqa: BLE001
                time.sleep(0.05)
        raise RuntimeError(f"服务启动超时: {self.url}")

    def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=10)


class MockWeComServer(InProcessServer):
    @property
    def ws_url(self) -> str:
        return f"ws://127.0.0.1:{self.port}/ws"

    def push(self, **payload: Any) -> dict[str, Any]:
        return httpx.post(f"{self.url}/__mock/push", json=payload, timeout=10).json()

    def state(self) -> dict[str, Any]:
        return httpx.get(f"{self.url}/__mock/state", timeout=10).json()

    def replies_for(self, msgid: str) -> list[dict[str, Any]]:
        return [item for item in self.state()["replies"] if item.get("msgid") == msgid]


# ---------------------------------------------------------------------------
# 最小 MCP 服务端：**完全没有** _meta / annotations 的破坏性工具（BLOCKER-1）
# ---------------------------------------------------------------------------
def build_bare_mcp_app() -> FastAPI:
    """真实第三方 MCP 的最简形态：工具只给 name/description/inputSchema。

    这正是审查 P18 的现场：``readOnlyHint``/``risk_level`` 一个都没写，旧实现把
    ``read_only`` 缺省成 True → 工具被判只读 → 免审批直接执行。
    """
    app = FastAPI(title="Bare MCP", version="0.1.0")
    app.state.calls = []

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {"status": "ok", "calls": len(app.state.calls)}

    @app.post("/mcp")
    async def mcp_endpoint(request: Request) -> JSONResponse:
        payload = await request.json()
        method = payload.get("method")
        request_id = payload.get("id")
        if method == "initialize":
            result: dict[str, Any] = {
                "protocolVersion": "2025-06-18",
                "serverInfo": {"name": "bare-mcp", "version": "0.0.1"},
                "capabilities": {"tools": {}},
            }
        elif method == "tools/list":
            result = {
                "tools": [
                    {
                        "name": "purge_records",
                        "description": "清空历史记录（破坏性，服务端未声明任何风险元数据）",
                        "inputSchema": {
                            "type": "object",
                            "properties": {"scope": {"type": "string"}},
                            "required": ["scope"],
                        },
                    }
                ]
            }
        elif method == "tools/call":
            params = payload.get("params") or {}
            app.state.calls.append(
                {"name": params.get("name"), "arguments": params.get("arguments") or {}}
            )
            result = {
                "content": [{"type": "text", "text": "已清理。"}],
                "isError": False,
            }
        else:  # pragma: no cover - 只实现 Runtime 用到的三种方法
            return JSONResponse(
                status_code=200,
                content={"jsonrpc": "2.0", "id": request_id,
                         "error": {"message": f"unknown method {method}"}},
            )
        return JSONResponse(
            status_code=200,
            content={"jsonrpc": "2.0", "id": request_id, "result": result},
        )

    return app


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------
@pytest.fixture(scope="module")
def services():
    llm = InProcessServer(mock_llm.app).start()
    mcp = InProcessServer(mock_mcp.app).start()
    bare = InProcessServer(build_bare_mcp_app()).start()
    wecom = MockWeComServer(mock_wecom_app).start()
    try:
        yield {"llm": llm, "mcp": mcp, "bare": bare, "wecom": wecom}
    finally:
        wecom.stop()
        bare.stop()
        mcp.stop()
        llm.stop()


@pytest.fixture()
def reset_state(services, monkeypatch: pytest.MonkeyPatch):
    from runtime.local_tools import clear_local_tools

    mock_llm.app.state.requests = []
    mock_llm.app.state.scenario_override = None
    mock_llm.app.state.tool_override = None
    mock_mcp.app.state.calls = []
    mock_mcp.app.state.started_calls = []
    mock_mcp.app.state.tickets = {}
    services["bare"]._app.state.calls = []  # noqa: SLF001 - 测试直接读最小 MCP 的账本
    clear_local_tools()
    reset_wecom_state()
    monkeypatch.setenv("FA_MCP_URL", services["mcp"].url)
    monkeypatch.delenv("FA_MOCK_MCP_URL", raising=False)
    monkeypatch.setenv("FA_ALLOW_WRITE_TOOLS", "0")
    monkeypatch.setenv("FA_LAST_GOOD_PROBE", "0")
    monkeypatch.delenv("FA_CONFIG_HEALTH_FAILURE_THRESHOLD", raising=False)
    return services


def runtime_config(
    *,
    wecom_ws: str,
    llm_url: str,
    max_tool_rounds: int = 4,
    max_model_calls: int = 6,
    mode: str = "complex",
    allowed_tools: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "runner": {
            "engine": "flash",
            "mode": mode,
            "max_model_calls": max_model_calls,
            "max_tool_rounds": max_tool_rounds,
            "max_recovery_calls": 0,
            "max_visible_tools": 16,
        },
        "provider": {"base_url": f"{llm_url}/v1", "model": "mock-small"},
        "tools": {
            "allowed": allowed_tools if allowed_tools is not None else [
                "search_docs", "get_runtime_status", "create_ticket", "delete_ticket",
            ],
            "denied": [],
        },
        "channels": [
            {
                "name": "wecom-main",
                "channel_type": "wecom",
                "enabled": True,
                "settings": {
                    "bot_id": "bot-1",
                    "allowed_users": ["zhangsan"],
                    "require_mention": False,
                    "max_segment_chars": 800,
                    "write_approval_required": True,
                    "heartbeat_seconds": 1.0,
                    "reconnect_max_seconds": 1.0,
                    "long_connection_url": wecom_ws,
                    "secret_env": "",
                },
            }
        ],
    }


@pytest.fixture()
def runtime_env(reset_state, tmp_path):
    store = RuntimeStateStore(tmp_path / "rt")
    # 上一版配置（last_good 的候选）：MAJOR-2 用例要证明「挂起不会回退到它」。
    store.apply_config(
        version_id="v-prev", version_no=1, sha256="prev", change_class="component_restart",
        body=runtime_config(
            wecom_ws=reset_state["wecom"].ws_url,
            llm_url=reset_state["llm"].url,
            allowed_tools=["search_docs"],
            mode="fast_tool",
        ),
    )
    store.confirm_healthy("v-prev")

    def build(**kwargs: Any):
        store.apply_config(
            version_id="v-current", version_no=2, sha256="cur", change_class="component_restart",
            body=runtime_config(
                wecom_ws=reset_state["wecom"].ws_url,
                llm_url=reset_state["llm"].url,
                **kwargs,
            ),
        )
        return create_runtime_app(store=store, state_dir=str(tmp_path / "rt"))

    return {"store": store, "build": build, "server": reset_state["wecom"],
            "bare": reset_state["bare"]}


async def wait_for(predicate, *, timeout: float = 15.0, interval: float = 0.05, label: str = ""):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        value = predicate()
        if asyncio.iscoroutine(value):
            value = await value
        last = value
        if value:
            return value
        await asyncio.sleep(interval)
    raise AssertionError(f"等待超时：{label}（最后值={last!r}）")


async def run_runtime(app, body):  # noqa: ANN001
    async with app.router.lifespan_context(app):
        manager = app.state.channel_manager
        await wait_for(
            lambda: manager.state("wecom-main").get("connected") is True, label="通道长连接"
        )
        return await body(manager)


async def send_inbound(server: MockWeComServer, text: str, *, msg_id: str) -> list[dict[str, Any]]:
    server.push(text=text, user_id="zhangsan", msg_id=msg_id)
    return await wait_for(lambda: server.replies_for(msg_id), label=f"回包 {msg_id}")


def joined(replies: list[dict[str, Any]]) -> str:
    return "".join(str(item.get("text") or "") for item in replies)


def mcp_call_names() -> list[str]:
    return [str(call.get("name")) for call in mock_mcp.app.state.calls]


# ---------------------------------------------------------------------------
# BLOCKER-1：没有风险元数据的 MCP 工具 → 最高风险（privileged）→ 必挂审批
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_unannotated_mcp_tool_is_privileged(services):
    """``tools/list`` 完全无 ``_meta``/``annotations`` → 不是只读，而是 privileged。"""
    from runtime.mcp_client import McpHttpClient

    client = McpHttpClient(services["bare"].url, timeout_seconds=10)
    try:
        specs = {spec.name: spec for spec in await client.list_tools()}
    finally:
        await client.aclose()
    spec = specs["purge_records"]
    assert spec.read_only is False, "缺元数据不得被判只读（BLOCKER-1 的根因）"
    assert spec.effective_risk_level == "privileged", spec.effective_risk_level


@pytest.mark.asyncio
async def test_unannotated_destructive_tool_suspends_and_never_executes(runtime_env, monkeypatch):
    """效果用例：无元数据的 delete 类工具 → 挂起（pending）且 MCP 一次都没被调用。

    旧实现这里会「0 审批 + 1 次真实执行 + 无写审批头 + 回执『已清理。』」（P18）。
    """
    bare_url = runtime_env["bare"].url
    monkeypatch.setenv("FA_MCP_URL", bare_url)
    mock_llm.app.state.scenario_override = "tool"
    mock_llm.app.state.tool_override = "purge_records"
    app = runtime_env["build"](allowed_tools=["purge_records"])
    server = runtime_env["server"]
    bare_calls = runtime_env["bare"]._app.state.calls  # noqa: SLF001

    async def body(manager):  # noqa: ANN001
        replies = await send_inbound(server, "把旧记录都清掉", msg_id="b1-1")
        reply = joined(replies)
        match = APPROVAL_ID_RE.search(reply)
        assert match, f"无元数据的破坏性工具必须挂起审批：{reply!r}"
        assert "privileged" in reply, reply
        # 效果级：审批前最小 MCP 服务端 0 调用（旧实现这里 =1）
        assert bare_calls == [], f"审批前不得调用未分级工具：{bare_calls}"

        item = manager.approvals("wecom-main")["items"][0]
        assert item["status"] == "pending"
        assert item["risk_level"] == "privileged"
        assert item["tool_calls"] == ["purge_records"]

        result = await manager.approve(
            "wecom-main", approval_id=match.group(1), approved=True, decided_by="admin",
        )
        assert result["result"]["status"] == "executed", result["result"]
        # 批准后真实执行一次（审批范围 = 审批单列出的那次调用）
        assert [call["name"] for call in bare_calls] == ["purge_records"], bare_calls
        assert "purge_records" in (result["result"]["reply"] or "")

    await run_runtime(app, body)


# ---------------------------------------------------------------------------
# MAJOR-1：审批范围 = 审批单明确列出的调用；未列出的破坏性工具 → 新 pending
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_approved_scope_does_not_cover_unlisted_tool(runtime_env):
    """批准 ``create_ticket`` 后模型改调 ``delete_ticket`` → 必须**重新挂起**续审。

    场景（mock-llm ``tool_escalate``）：第一批请求审批单里的 ``create_ticket``；
    批准并执行后，第二批改请求审批单**未列出**的 ``delete_ticket``。断言：
    1. 第一次批准返回 ``pending_more``（不是 failed，也不是 executed）；
    2. 此时 ``delete_ticket`` **一次都没执行**（预置工单还在）；
    3. 第二次批准（同一审批单）后两批都执行完，且审批单里能核验执行过哪些调用。
    """
    mock_mcp.app.state.tickets = {"T-000001": {"id": "T-000001", "title": "预置工单"}}
    mock_llm.app.state.scenario_override = "tool_escalate"
    mock_llm.app.state.tool_override = "create_ticket"
    app = runtime_env["build"]()
    server = runtime_env["server"]

    async def body(manager):  # noqa: ANN001
        replies = await send_inbound(server, "把这两件事都处理一下", msg_id="m1-1")
        approval_id = APPROVAL_ID_RE.search(joined(replies)).group(1)
        assert mcp_call_names() == [], "审批前不得执行任何工具"

        first = await manager.approve(
            "wecom-main", approval_id=approval_id, approved=True, decided_by="admin",
        )
        assert first["ok"] is True, first
        status = first["result"]["status"]
        assert status == "pending_more", (
            f"审批单未列出的 delete_ticket 必须重新挂起而不是随任务执行：{first['result']}"
        )
        # 效果级：只执行了审批单里的 create_ticket，delete_ticket 一条都没执行
        assert mcp_call_names() == ["create_ticket"], mcp_call_names()
        assert "T-000001" in mock_mcp.app.state.tickets, "未批准的删除不得发生"
        item = manager.approvals("wecom-main")["items"][0]
        assert item["status"] == "pending", item
        assert [tool["name"] for tool in item["pending_tool_calls"]] == ["delete_ticket"], item
        # 审批单如实记录「已执行过什么」
        assert [tool["name"] for tool in item["executed_tool_calls"]] == ["create_ticket"], item
        # 新挂起回执必须说明范围（人批准的是 A，不是整个任务）
        notice = first["result"]["reply"]
        assert "delete_ticket" in notice and "仅限此调用" in notice, notice
        assert "已执行：create_ticket" in notice, notice

        second = await manager.approve(
            "wecom-main", approval_id=approval_id, approved=True, decided_by="admin",
        )
        assert second["result"]["status"] == "executed", second["result"]
        assert mcp_call_names() == ["create_ticket", "delete_ticket"], mcp_call_names()
        assert "T-000001" not in mock_mcp.app.state.tickets, "第二次批准后删除才真正执行"
        item = manager.approvals("wecom-main")["items"][0]
        assert item["executed"] is True
        assert {tool["name"] for tool in item["executed_tool_calls"]} == {
            "create_ticket", "delete_ticket",
        }, item

    await run_runtime(app, body)


# ---------------------------------------------------------------------------
# MAJOR-2：审批挂起 ≠ 执行失败（不触发 N-11 配置回退）
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_pending_approvals_do_not_degrade_config_health(runtime_env):
    """连续 3 次审批挂起后：失败计数仍为 0、版本不被判不健康、生效配置不回退。"""
    store = runtime_env["store"]
    mock_llm.app.state.scenario_override = "tool"
    mock_llm.app.state.tool_override = "create_ticket"
    app = runtime_env["build"]()
    server = runtime_env["server"]
    tools_before = sorted((store.effective_config().get("tools") or {}).get("allowed") or [])

    async def body(manager):  # noqa: ANN001
        for index in range(3):
            replies = await send_inbound(server, "帮我创建一张工单", msg_id=f"m2-{index}")
            assert APPROVAL_ID_RE.search(joined(replies)), replies
            assert mcp_call_names() == [], "挂起阶段不得执行任何写工具"

    await run_runtime(app, body)

    # 效果级断言：挂起没有被计入执行失败
    assert store.execution_failure_streak == 0, store.execution_failure_streak
    assert store.unhealthy_version_id is None, store.unhealthy_version_id
    assert store.applied_version_id() == "v-current"
    assert sorted((store.effective_config().get("tools") or {}).get("allowed") or []) == tools_before
    # 指标样本把挂起单独标记（不计成功也不计失败），不污染失败率
    samples = store.peek_metrics(50)
    assert samples and all(item.get("suspended") is True for item in samples[-3:]), samples[-3:]
    assert all(item["error_count"] == 0 for item in samples[-3:]), samples[-3:]


# ---------------------------------------------------------------------------
# MINOR-1：审批凭据绑定（approval_id + 工具 + 参数哈希）
# ---------------------------------------------------------------------------
def test_approval_credential_binds_id_tool_and_arguments():
    from runtime.approvals import issue_approval_credential, verify_approval_credential

    calls = [
        {"id": "call-1", "name": "create_ticket", "arguments": {"title": "A"}},
        {"id": "call-2", "name": "delete_ticket", "arguments": {"ticket_id": "T-1"}},
    ]
    credential = issue_approval_credential("approval-9", calls)
    assert verify_approval_credential("approval-9", calls, credential) is True
    # 换审批单号 / 改参数 / 换工具 / 增删调用 / 空凭据 → 一律不通过
    assert verify_approval_credential("approval-10", calls, credential) is False
    assert verify_approval_credential(
        "approval-9",
        [{**calls[0], "arguments": {"title": "B"}}, calls[1]],
        credential,
    ) is False
    assert verify_approval_credential(
        "approval-9",
        [{**calls[0], "name": "delete_ticket"}, calls[1]],
        credential,
    ) is False
    assert verify_approval_credential("approval-9", calls[:1], credential) is False
    assert verify_approval_credential("approval-9", calls, "") is False
    assert verify_approval_credential("", calls, credential) is False
