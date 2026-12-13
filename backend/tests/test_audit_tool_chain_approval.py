"""AUD-001/002/003 + 需求 §2.4 工具分级：通道工具链与风险级审批的**效果级**证据。

这些用例不依赖任何「接口 200 / 状态字段」层面的判断，全部以**副作用/计数**为断言口径：

- 真实进程内 uvicorn：``mocks.mock_llm``（OpenAI 兼容）、``mocks.mock_mcp``（JSON-RPC）、
  ``mocks.mock_wecom``（企微 aibot 长连接协议）；
- 真实 Runtime ``create_app``（真实 ``_channel_runner`` → 真实 ``/v1/execute`` 内部路径）；
- 入站用 ``POST /__mock/push``（与真实企微同一套 aibot 帧）；
- 工具调用计数与工单账本直接读 ``mock_mcp.app.state``（MCP 服务端真实收到的请求）。

覆盖的缺口：

| 缺口 | 用例 |
|---|---|
| AUD-002 通道消息 0 工具 | ``test_channel_message_calls_read_only_mcp_tool`` |
| AUD-003 关键词绕过 | ``test_write_tool_without_write_keywords_still_requires_approval`` /
  ``test_write_keyword_with_only_read_tool_does_not_require_approval`` |
| AUD-001 批准后无工具调用 | ``test_approve_executes_write_tool_and_delivers_result`` |
| 拒绝不执行 | ``test_reject_does_not_call_mcp_tool`` |
| 预算截断 | ``test_tool_round_budget_truncates_before_any_mcp_call`` /
  ``test_always_tool_loop_is_bounded_by_round_budget`` |
| 无工具场景兜底 | ``test_no_tool_catalog_falls_back_to_keyword_approval`` |
| 风险级消费（P0） | ``test_mcp_risk_levels_are_consumed_by_runtime`` |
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

from mocks import mock_llm, mock_mcp
from mocks.mock_wecom import app as mock_wecom_app
from mocks.mock_wecom import reset_state as reset_wecom_state
from runtime.config_store import RuntimeStateStore
from runtime.service import create_app as create_runtime_app

TOOL_ANSWER = "根据工具结果：共找到 2 条记录。"
APPROVAL_ID_RE = re.compile(r"approval_id=([0-9a-f-]{36})")


# ---------------------------------------------------------------------------
# 真实 HTTP / WS 服务（进程内 uvicorn，随机端口）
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

    def outbound_records(self) -> list[dict[str, Any]]:
        return self.state()["outbound"]


@pytest.fixture(scope="module")
def services():
    llm = InProcessServer(mock_llm.app).start()
    mcp = InProcessServer(mock_mcp.app).start()
    wecom = MockWeComServer(mock_wecom_app).start()
    try:
        yield {"llm": llm, "mcp": mcp, "wecom": wecom}
    finally:
        wecom.stop()
        mcp.stop()
        llm.stop()


@pytest.fixture()
def reset_state(services, monkeypatch: pytest.MonkeyPatch):
    from runtime.local_tools import clear_local_tools

    mock_llm.app.state.requests = []
    mock_llm.app.state.scenario_override = None
    mock_llm.app.state.tool_override = None
    mock_mcp.app.state.calls = []
    mock_mcp.app.state.tickets = {}
    clear_local_tools()
    reset_wecom_state()
    # MCP 端点只来自运行环境（SSRF 防护）；写工具环境开关保持**部署默认 0** ——
    # 通道自带审批状态机，因此不需要靠 FA_ALLOW_WRITE_TOOLS 绕过审批。
    monkeypatch.setenv("FA_MCP_URL", services["mcp"].url)
    monkeypatch.delenv("FA_MOCK_MCP_URL", raising=False)
    monkeypatch.setenv("FA_ALLOW_WRITE_TOOLS", "0")
    monkeypatch.setenv("FA_LAST_GOOD_PROBE", "0")
    return services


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


def mcp_calls() -> list[dict[str, Any]]:
    return list(mock_mcp.app.state.calls)


def mcp_call_names() -> list[str]:
    return [str(call.get("name")) for call in mcp_calls()]


def llm_requests() -> list[dict[str, Any]]:
    return list(mock_llm.app.state.requests)


def set_llm_tool(name: str) -> None:
    """让 mock-llm 先请求工具（``tool`` 场景），并指定请求哪一个。"""
    mock_llm.app.state.scenario_override = "tool"
    mock_llm.app.state.tool_override = None if name == "auto" else name


# ---------------------------------------------------------------------------
# Runtime 装配（真实 create_app + 生效配置 + 企微长连接）
# ---------------------------------------------------------------------------
def runtime_config(
    *,
    wecom_ws: str,
    llm_url: str,
    max_tool_rounds: int = 1,
    max_model_calls: int = 2,
    write_approval_required: bool = True,
    allowed_tools: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "runner": {
            "engine": "flash",
            "mode": "fast_tool",
            "max_model_calls": max_model_calls,
            "max_tool_rounds": max_tool_rounds,
            "max_recovery_calls": 0,
            "max_visible_tools": 16,
        },
        "provider": {"base_url": f"{llm_url}/v1", "model": "mock-small"},
        "tools": {"allowed": allowed_tools if allowed_tools is not None else [
            "search_docs", "get_runtime_status", "create_ticket", "delete_ticket",
        ], "denied": []},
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
                    "write_approval_required": write_approval_required,
                    "heartbeat_seconds": 1.0,
                    "reconnect_max_seconds": 1.0,
                    "long_connection_url": wecom_ws,
                    "secret_env": "",
                },
            }
        ],
    }


#: 由 ``reset_state`` 夹具填充（配置体里的 provider 地址需要运行期端口）
SERVICES_URLS: dict[str, str] = {}


@pytest.fixture()
def runtime_env(reset_state, tmp_path):
    SERVICES_URLS.update(
        {"llm": reset_state["llm"].url, "mcp": reset_state["mcp"].url,
         "wecom": reset_state["wecom"].ws_url}
    )
    store = RuntimeStateStore(tmp_path / "rt")

    def build(**kwargs: Any):
        store.apply_config(
            version_id="v-aud", version_no=1, sha256="aud", change_class="component_restart",
            body=runtime_config(
                wecom_ws=reset_state["wecom"].ws_url, llm_url=reset_state["llm"].url, **kwargs
            ),
        )
        return create_runtime_app(store=store, state_dir=str(tmp_path / "rt"))

    return {"store": store, "build": build, "server": reset_state["wecom"]}


async def run_runtime(app, body):  # noqa: ANN001
    """在测试事件循环里跑 Runtime lifespan（通道长连接随之建立），再执行 ``body``。"""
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


# ---------------------------------------------------------------------------
# 1. AUD-002：通道消息真的用上了 MCP 只读工具（0 工具缺口）
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_channel_message_calls_read_only_mcp_tool(runtime_env):
    set_llm_tool("search_docs")
    app = runtime_env["build"]()
    server = runtime_env["server"]

    async def body(manager):  # noqa: ANN001
        replies = await send_inbound(server, "帮我查一下合同模板", msg_id="aud2-1")
        text = joined(replies)
        assert TOOL_ANSWER in text, f"回复里必须是工具结果驱动的答案：{text!r}"
        # 效果级断言：MCP 服务端真的收到了一次 search_docs 调用
        assert mcp_call_names() == ["search_docs"], mcp_calls()
        # 模型 Schema 里必须有工具（旧实现 tools 恒为 0）
        first_request = llm_requests()[0]["body"]
        assert {tool["function"]["name"] for tool in first_request["tools"]} >= {"search_docs"}
        # 只读直通：不产生审批项
        assert manager.approvals("wecom-main")["items"] == []

    await run_runtime(app, body)


# ---------------------------------------------------------------------------
# 2. AUD-001/003：业务写工具 → 挂起 → 批准 → 真实调用 + 结果回执
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_write_tool_without_write_keywords_still_requires_approval(runtime_env):
    """措辞绕过用例：文本不含「创建/修改/删除」，但模型请求了 business_write 工具。"""
    set_llm_tool("create_ticket")
    app = runtime_env["build"]()
    server = runtime_env["server"]
    text = "帮我同步一下数据"

    async def body(manager):  # noqa: ANN001
        replies = await send_inbound(server, text, msg_id="aud3-1")
        reply = joined(replies)
        match = APPROVAL_ID_RE.search(reply)
        assert match, f"必须产生审批挂起回执：{reply!r}"
        approval_id = match.group(1)
        assert "create_ticket" in reply and "business_write" in reply
        # 审批前：MCP 一次都不许被调用（副作用必须挡在审批之后）
        assert mcp_calls() == [], f"审批前不得执行工具：{mcp_calls()}"

        items = manager.approvals("wecom-main")["items"]
        assert [item["id"] for item in items] == [approval_id]
        item = items[0]
        assert item["status"] == "pending"
        assert item["approval_reason"] == "risk_level"
        assert item["risk_level"] == "business_write"
        assert item["tool_calls"] == ["create_ticket"]
        assert item["pending_tool_calls"][0]["arguments"]["title"]

    await run_runtime(app, body)


@pytest.mark.asyncio
async def test_approve_executes_write_tool_and_delivers_result(runtime_env):
    """AUD-001 闭环：批准 → mock-mcp 调用计数 +1 → 工单账本 +1 → 结果回执投递。"""
    set_llm_tool("create_ticket")
    app = runtime_env["build"]()
    server = runtime_env["server"]

    async def body(manager):  # noqa: ANN001
        replies = await send_inbound(server, "帮我把合同模板 B 同步到知识库", msg_id="aud1-1")
        approval_id = APPROVAL_ID_RE.search(joined(replies)).group(1)
        assert mcp_calls() == []
        before_outbound = len(server.outbound_records())

        result = await manager.approve(
            "wecom-main", approval_id=approval_id, approved=True, decided_by="admin",
        )
        assert result["ok"] is True, result
        assert result["result"]["status"] == "executed", result["result"]

        # 效果级：MCP 真的被调用了（旧实现这里 calls +0、tickets 空）
        assert mcp_call_names() == ["create_ticket"], mcp_calls()
        tickets = list(mock_mcp.app.state.tickets.values())
        assert len(tickets) == 1, f"业务写必须真的落库：{tickets}"
        assert tickets[0]["title"]
        # 模型确实收到了工具结果并据此作答（tool 消息回填）
        assert any(
            message.get("role") == "tool" for message in llm_requests()[-1]["body"]["messages"]
        )
        assert TOOL_ANSWER in str(result["result"]["reply"])

        # 结果回执投递（同一通道、主动发送）
        delivery = result["result"]["delivery"]
        assert delivery["ok"] is True, delivery
        outbound = server.outbound_records()[before_outbound:]
        assert outbound and TOOL_ANSWER in outbound[-1]["body"]["markdown"]["content"]

        # 审批项如实反映最终状态与结果
        item = manager.approvals("wecom-main")["items"][0]
        assert item["status"] == "executed" and item["executed"] is True
        assert item["result"]["reply"] == result["result"]["reply"]
        assert item["decided_by"] == "admin"

        # 幂等：重复批准不重复写
        again = await manager.approve(
            "wecom-main", approval_id=approval_id, approved=True, decided_by="admin",
        )
        assert again["result"]["status"] == "already_executed"
        assert mcp_call_names() == ["create_ticket"]

    await run_runtime(app, body)


@pytest.mark.asyncio
async def test_reject_does_not_call_mcp_tool(runtime_env):
    set_llm_tool("delete_ticket")
    app = runtime_env["build"]()
    server = runtime_env["server"]

    async def body(manager):  # noqa: ANN001
        replies = await send_inbound(server, "把测试工单处理掉", msg_id="aud-deny-1")
        approval_id = APPROVAL_ID_RE.search(joined(replies)).group(1)
        assert mcp_calls() == []

        result = await manager.approve(
            "wecom-main", approval_id=approval_id, approved=False, decided_by="qa_tester",
        )
        assert result["result"]["status"] == "rejected"
        assert mcp_calls() == [], "拒绝路径不得执行写工具"
        delivery = result["result"]["delivery"]
        assert delivery["ok"] is True, delivery
        outbound = server.outbound_records()
        assert "审批已拒绝" in outbound[-1]["body"]["markdown"]["content"]
        assert manager.approvals("wecom-main")["items"][0]["status"] == "rejected"

    await run_runtime(app, body)


# ---------------------------------------------------------------------------
# 2b. AUD-001/003 控制面契约：审批项必须暴露「批准后到底会执行什么」
#     （风险级 + 待执行工具；本断言原被 AUD-004/005 提交夹带，现随本卡用例一起校验）
# ---------------------------------------------------------------------------
def test_approval_payload_exposes_risk_level_and_pending_tools():
    """``approval_payload`` 暴露 risk_level / approval_reason / pending_tool_calls / tool_calls。"""
    from runtime.channels.wecom import approval_payload

    pending = approval_payload({
        "id": "a-1", "status": "pending", "user_id": "zhangsan", "chat_type": "single",
        "chat_id": "", "msg_id": "m-1", "text": "帮我创建一张工单",
        "session_key": "rt|wecom|zhangsan|dm:zhangsan", "created_at": "2026-11-21T00:00:00Z",
        "decided_at": None, "decided_by": None, "executed": False,
        "approval_reason": "risk_level", "risk_level": "business_write",
        "pending_tool_calls": [
            {"call_id": "c-1", "name": "create_ticket", "arguments": {"title": "x"},
             "risk_level": "business_write"},
        ],
    })
    assert pending["approval_reason"] == "risk_level"
    assert pending["risk_level"] == "business_write"
    assert [tool["name"] for tool in pending["pending_tool_calls"]] == ["create_ticket"]
    assert pending["tool_calls"] == ["create_ticket"]
    assert set(pending) == {
        "id", "status", "executed", "user_id", "chat_type", "chat_id", "msg_id",
        "text", "session_key", "created_at", "decided_at", "decided_by", "result",
        "approval_reason", "risk_level", "pending_tool_calls", "executed_tool_calls",
        "tool_calls",
        # v1.1.1 FIX-F3P0：企微文本审批的审计面（指令有效期 / 决策来源 / 企微操作者）
        # v1.1.1 FIX-F3P0-fix（R1 MINOR-3）：decided_by 的可核验性标记
        "expires_at", "decided_via", "decided_actor", "decided_by_verified",
        # v1.3.1 F3 P1：原生卡片的投递/刷新状态（Console 可见）
        "card_state", "card_sent_at", "card_updated_at", "card_recipients",
        # v1.3.1 AUDIT-FIX P3-2：真实执行时间（未执行/被拒绝为 null）
        "executed_at",
    }
    # 无待审批工具的旧审批项：新字段为空/空列表，不破坏既有语义
    legacy = approval_payload({"id": "a-2", "status": "pending", "executed": False})
    assert legacy["approval_reason"] == ""
    assert legacy["risk_level"] == ""
    assert legacy["tool_calls"] == [] and legacy["pending_tool_calls"] == []


# ---------------------------------------------------------------------------
# 3. AUD-003 反向：关键词命中但只调用只读工具 → 不应产生审批
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_write_keyword_with_only_read_tool_does_not_require_approval(runtime_env):
    """「帮我创建一张工单」触发的是只读工具 → 直通执行（旧实现会误判挂起）。"""
    set_llm_tool("search_docs")
    app = runtime_env["build"]()
    server = runtime_env["server"]

    async def body(manager):  # noqa: ANN001
        replies = await send_inbound(server, "帮我创建一张工单前先查一下模板", msg_id="aud3-2")
        text = joined(replies)
        assert "approval_id=" not in text, f"只读工具不应触发审批：{text!r}"
        assert TOOL_ANSWER in text
        assert mcp_call_names() == ["search_docs"]
        assert manager.approvals("wecom-main")["items"] == []

    await run_runtime(app, body)


# ---------------------------------------------------------------------------
# 4. 预算截断（工具轮次预算用完就不再执行任何工具）
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_tool_round_budget_truncates_before_any_mcp_call(runtime_env):
    # Zero budget removes the schema; a rogue provider must still be rejected.
    mock_llm.app.state.scenario_override = "rogue_tool"
    app = runtime_env["build"](max_tool_rounds=0, max_model_calls=2)
    server = runtime_env["server"]

    async def body(manager):  # noqa: ANN001
        result = await manager.handle_inbound(
            "wecom-main", _inbound("帮我查一下合同模板", msg_id="budget-1")
        )
        assert mcp_calls() == [], "工具轮次预算为 0 时不得执行任何工具"
        assert result["status"] == "failed"
        assert "工具调用轮次上限" in result["reply"], result["reply"]
        assert manager.approvals("wecom-main")["items"] == []

    await run_runtime(app, body)


@pytest.mark.asyncio
async def test_always_tool_loop_is_bounded_by_round_budget(runtime_env):
    """模型每轮都请求工具：执行次数被 max_tool_rounds 截断（不会无限循环）。"""
    mock_llm.app.state.scenario_override = "always_tool"
    set_llm_tool("search_docs")
    mock_llm.app.state.scenario_override = "always_tool"
    app = runtime_env["build"](max_tool_rounds=1, max_model_calls=2)
    server = runtime_env["server"]

    async def body(manager):  # noqa: ANN001
        result = await manager.handle_inbound(
            "wecom-main", _inbound("查一下合同模板", msg_id="budget-2")
        )
        # 截断口径：工具批次被 max_tool_rounds 截断（只执行 1 次），模型调用被
        # max_model_calls 截断（≤2 次）—— 措辞/模型行为都无法把循环撑破。
        assert mcp_call_names() == ["search_docs"], mcp_calls()
        assert len(llm_requests()) <= 2, [r["scenario"] for r in llm_requests()]
        assert result["status"] in {"replied", "failed"}, result
        assert manager.approvals("wecom-main")["items"] == []

    await run_runtime(app, body)


# ---------------------------------------------------------------------------
# 5. 无工具场景兜底：关键词启发式（文档化的降级分支）
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_no_tool_catalog_falls_back_to_keyword_approval(runtime_env, monkeypatch):
    monkeypatch.delenv("FA_MCP_URL", raising=False)
    monkeypatch.delenv("FA_MOCK_MCP_URL", raising=False)
    app = runtime_env["build"]()
    server = runtime_env["server"]

    async def body(manager):  # noqa: ANN001
        replies = await send_inbound(server, "请删除测试记录 B", msg_id="fallback-1")
        reply = joined(replies)
        approval_id = APPROVAL_ID_RE.search(reply).group(1)
        item = manager.approvals("wecom-main")["items"][0]
        assert item["id"] == approval_id
        assert item["approval_reason"] == "keyword_fallback"
        assert item["pending_tool_calls"] == []
        assert "无工具场景兜底" in reply
        assert llm_requests() == [], "兜底审批在调用模型之前就应挂起"
        assert mcp_calls() == []

    await run_runtime(app, body)


# ---------------------------------------------------------------------------
# 6. P0 工具分级：risk_level 被真实消费（MCP 声明 → ToolSpec → 审批判定）
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_mcp_risk_levels_are_consumed_by_runtime(services):
    from runtime.mcp_client import McpHttpClient
    from runtime.approvals import ToolApprovalPolicy, risk_requires_approval

    client = McpHttpClient(services["mcp"].url, timeout_seconds=10)
    try:
        specs = {spec.name: spec for spec in await client.list_tools()}
    finally:
        await client.aclose()
    assert specs["search_docs"].effective_risk_level == "read_only"
    assert specs["get_runtime_status"].effective_risk_level == "read_only"
    assert specs["create_ticket"].effective_risk_level == "business_write"
    assert specs["delete_ticket"].effective_risk_level == "business_write"

    gated = ToolApprovalPolicy()
    assert gated.required_risk(specs["search_docs"]) is None
    assert gated.required_risk(specs["create_ticket"]) == "business_write"
    authorized = ToolApprovalPolicy(write_authorized=True)
    assert authorized.required_risk(specs["create_ticket"]) is None
    # privileged 同属审批级，只读直通
    assert risk_requires_approval("privileged") is True
    assert risk_requires_approval("read_only") is False
    # 未声明风险级的写工具 fail-closed（缺失字段不等于免审批）
    from runtime.types import ToolSpec

    assert ToolSpec(name="x", read_only=False).effective_risk_level == "business_write"
    assert ToolSpec(name="y", read_only=True, risk_level="privileged").effective_risk_level == "privileged"


@pytest.mark.asyncio
async def test_write_authorized_run_matches_channel_approval_switch(services, monkeypatch, tmp_path):
    """写工具的双层防线：未批准 → 挂起且 MCP 0 调用；已授权 → 真实调用 + 落库。

    走**真实** ``POST /v1/execute``（产品 API，带内网令牌），MCP 侧写审批头
    （``X-MCP-Write-Approval``）只在 ``write_authorized=True`` 时下发。

    MINOR-1：``approved_tool_calls`` 必须绑定审批单凭据（``approval_id`` +
    ``approval_credential``）；无凭据/伪造凭据一律 403 且零副作用。
    """
    from runtime.approvals import issue_approval_credential
    monkeypatch.setenv("FA_MCP_URL", services["mcp"].url)
    monkeypatch.delenv("FA_MOCK_MCP_URL", raising=False)
    monkeypatch.setenv("FA_ALLOW_WRITE_TOOLS", "0")
    monkeypatch.setenv("FA_RUNTIME_INTERNAL_TOKEN", "aud-token")
    mock_mcp.app.state.calls = []
    mock_mcp.app.state.tickets = {}
    mock_llm.app.state.requests = []
    mock_llm.app.state.scenario_override = None
    set_llm_tool("create_ticket")

    store = RuntimeStateStore(tmp_path / "rt-direct")
    store.apply_config(
        version_id="v-direct", version_no=1, sha256="d", change_class="component_restart",
        body={
            "schema_version": "1.0",
            "runner": {"mode": "fast_tool", "max_model_calls": 2, "max_tool_rounds": 1},
            "provider": {"base_url": f"{services['llm'].url}/v1", "model": "mock-small"},
            "tools": {"allowed": ["create_ticket"], "denied": []},
        },
    )
    app = create_runtime_app(store=store, state_dir=str(tmp_path / "rt-direct"),
                             enable_channels=False)
    tools = [{"name": "create_ticket", "description": "创建工单", "read_only": False,
              "risk_level": "business_write",
              "parameters": {"type": "object", "properties": {"title": {"type": "string"}}}}]
    headers = {"X-Runtime-Token": "aud-token"}
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://runtime") as api:
            # 1) 未授权执行：挂起，且 MCP 一次都没被调用
            suspended = await api.post(
                "/v1/execute",
                json={"messages": [{"role": "user", "content": "同步数据"}],
                      "tools": tools, "write_enabled": True},
                headers=headers,
            )
            assert suspended.status_code == 200, suspended.text
            raw = suspended.json()
            assert raw["approval_required"] is True, raw
            assert [item["name"] for item in raw["pending_tool_calls"]] == ["create_ticket"]
            assert mcp_calls() == [], f"未批准前不得调用写工具：{mcp_calls()}"

            # 2) 已授权执行（= 人已批准）：真实调用 + 工单落库
            approved_calls = raw["pending_tool_calls"]
            approval_id = "direct-approval-1"
            # MINOR-1：先证明「自造已批准调用」被拒（内网令牌不够），且零副作用。
            forged = await api.post(
                "/v1/execute",
                json={"messages": [{"role": "user", "content": "同步数据"}],
                      "tools": tools, "write_enabled": True, "write_authorized": True,
                      "approved_tool_calls": approved_calls},
                headers=headers,
            )
            assert forged.status_code == 403, forged.text
            assert "APPROVAL_CREDENTIAL_INVALID" in forged.text
            assert mcp_calls() == [], f"伪造凭据不得产生任何真实写：{mcp_calls()}"
            tampered = await api.post(
                "/v1/execute",
                json={"messages": [{"role": "user", "content": "同步数据"}],
                      "tools": tools, "write_enabled": True, "write_authorized": True,
                      "approval_id": approval_id,
                      "approval_credential": issue_approval_credential(
                          approval_id,
                          [{**approved_calls[0], "arguments": {"title": "被篡改的参数"}}],
                      ),
                      "approved_tool_calls": approved_calls},
                headers=headers,
            )
            assert tampered.status_code == 403, tampered.text
            assert mcp_calls() == []

            done = await api.post(
                "/v1/execute",
                json={"messages": [{"role": "user", "content": "同步数据"}],
                      "tools": tools, "write_enabled": True, "write_authorized": True,
                      "approval_id": approval_id,
                      "approval_credential": issue_approval_credential(approval_id, approved_calls),
                      "approved_tool_calls": approved_calls},
                headers=headers,
            )
            assert done.status_code == 200, done.text
            payload = done.json()
            assert payload["succeeded"] is True, payload
            assert mcp_call_names() == ["create_ticket"], mcp_calls()
            assert len(mock_mcp.app.state.tickets) == 1


# ---------------------------------------------------------------------------
# 8. 多工具任务（WC-006，lead 真实链路发现）：批准一次 → 后续调用全部执行完成
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_multi_tool_task_approval_executes_all_calls(runtime_env):
    """多工具任务（WC-006）+ MAJOR-1：逐批审批，最终两批都真实执行且从不 failed。

    场景：complex 模式，模型先请求 ``create_ticket``（第一批），拿到工具结果后再请求
    第二批（不同参数）。MAJOR-1 的授权范围是**审批单列出的调用**，因此：

    1. 批准第一批 → 第一批真实执行；第二批（审批单未列出）→ 如实挂起续审
       （``pending_more``，既不是 failed 也不得免审执行）；
    2. 同一审批单再批准 → 第二批执行完，任务正常作答；
    3. 两批都落库（效果级），且没有任何调用在未批准时执行。
    """
    mock_llm.app.state.scenario_override = "tool_multi"
    mock_llm.app.state.tool_override = "create_ticket"
    app = runtime_env["build"](
        max_tool_rounds=4, max_model_calls=6,
        # 通道执行模式取生效配置：多工具任务需要 complex
    )
    # 覆盖为 complex 模式（build 里的 runner 段是 fast_tool）
    runtime_env["store"].apply_config(
        version_id="v-aud-multi", version_no=2, sha256="aud2", change_class="component_restart",
        body={
            **runtime_config(
                wecom_ws=runtime_env["server"].ws_url,
                llm_url=SERVICES_URLS["llm"],
                max_tool_rounds=4,
                max_model_calls=6,
            ),
            "runner": {
                "engine": "flash", "mode": "complex", "max_model_calls": 6,
                "max_tool_rounds": 4, "max_recovery_calls": 0, "max_visible_tools": 16,
            },
        },
    )
    server = runtime_env["server"]

    async def body(manager):  # noqa: ANN001
        replies = await send_inbound(server, "把两批数据都同步过去", msg_id="multi-1")
        approval_id = APPROVAL_ID_RE.search(joined(replies)).group(1)
        assert mcp_calls() == [], "审批前不得执行任何工具"

        first = await manager.approve(
            "wecom-main", approval_id=approval_id, approved=True, decided_by="admin",
        )
        assert first["ok"] is True, first
        status = first["result"]["status"]
        # 第一批执行完就够；第二批必须挂起续审 —— 绝不能是 failed，也不能一次跑完。
        assert status == "pending_more", first["result"]
        assert mcp_call_names() == ["create_ticket"], "只有审批单列出的那一批执行"
        assert len(mock_mcp.app.state.tickets) == 1, mock_mcp.app.state.tickets

        second = await manager.approve(
            "wecom-main", approval_id=approval_id, approved=True, decided_by="admin",
        )
        assert second["result"]["status"] == "executed", second["result"]

        # 两批业务写都真实执行（效果级：MCP 调用计数与工单账本）
        diagnostics = {
            "calls": mcp_call_names(),
            "tickets": list(mock_mcp.app.state.tickets.values()),
        }
        assert mcp_call_names() == ["create_ticket", "create_ticket"], diagnostics
        assert len(mock_mcp.app.state.tickets) == 2, diagnostics
        item = manager.approvals("wecom-main")["items"][0]
        assert item["executed"] is True and item["status"] == "executed"
        # 审批单可核验：两次真实执行都记在案
        assert [tool["name"] for tool in item["executed_tool_calls"]] == [
            "create_ticket", "create_ticket",
        ], item

    await run_runtime(app, body)


def _inbound(text: str, *, msg_id: str):
    from runtime.channels.wecom import InboundMessage

    return InboundMessage(msg_id=msg_id, user_id="zhangsan", chat_type="single",
                          chat_id="zhangsan", text=text)


# ---------------------------------------------------------------------------
# 7. 扩展点：内置本地工具（下一批 local_exec）走**同一套**风险级审批闸门
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_builtin_privileged_tool_uses_same_approval_gate(runtime_env, tmp_path):
    """内置工具（非 MCP）→ 挂起审批 → 批准后真实执行本地副作用。

    这是给后续 ``local_exec``（risk_level=privileged）留的接口回归：内置工具只需
    ``register_local_tool(..., read_only=False, risk_level="privileged")``，就自动
    进入 Schema、自动被审批闸门拦截、批准后由 ``LocalToolExecutor`` 真实执行。
    """
    from runtime.local_tools import clear_local_tools, register_local_tool

    marker = tmp_path / "local_exec_marker.txt"

    def handler(arguments: dict[str, Any]) -> str:
        marker.write_text(str(arguments.get("cmd") or "echo"), encoding="utf-8")
        return "local_exec done"

    register_local_tool(
        "local_exec",
        handler,
        description="执行本地命令（高危）",
        parameters={"type": "object", "properties": {"cmd": {"type": "string"}}},
        read_only=False,
        risk_level="privileged",
    )
    set_llm_tool("local_exec")
    app = runtime_env["build"](allowed_tools=["local_exec"])
    server = runtime_env["server"]
    try:
        async def body(manager):  # noqa: ANN001
            replies = await send_inbound(server, "帮我把结论落到本地文件", msg_id="local-1")
            reply = joined(replies)
            approval_id = APPROVAL_ID_RE.search(reply).group(1)
            assert "local_exec" in reply and "privileged" in reply
            assert not marker.exists(), "审批前不得产生本地副作用"
            item = manager.approvals("wecom-main")["items"][0]
            assert item["risk_level"] == "privileged"
            assert item["tool_calls"] == ["local_exec"]

            result = await manager.approve(
                "wecom-main", approval_id=approval_id, approved=True, decided_by="admin",
            )
            assert result["result"]["status"] == "executed", result["result"]
            assert marker.exists(), "批准后必须真实执行内置工具"
            # 工具结果被回填给模型（tool 消息里出现内置工具的输出），而不是凭空作答
            tool_messages = [
                message for message in llm_requests()[-1]["body"]["messages"]
                if message.get("role") == "tool"
            ]
            assert tool_messages and "local_exec done" in tool_messages[-1]["content"]
            # MCP 侧没有被调用（内置工具不经过 MCP）
            assert mcp_calls() == []

        await run_runtime(app, body)
    finally:
        clear_local_tools()
