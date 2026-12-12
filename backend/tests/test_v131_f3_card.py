"""v1.3.1 F3 P1：企微原生审批卡片（U1–U4 真机取证后的实现 + 证伪）。

取证依据 ``docs/f3_u1_probe_report.md`` §7 五约束：

1. 事件 5 秒内回帧（回帧 = 更新卡片）；
2. 平台不去重 → ``msgid`` / 审批状态机双重幂等；
3. 更新体必须是同类型完整 ``button_interaction`` 卡（text_notice → 40058）；
4. 不 ACK 不重投 → 事件**先落台账再决策**；
5. 离线点击会丢 → 卡片带时效 + 断线可观测 + 重连按状态刷新；
6. userid 加密 → fail-closed。

用例分层：协议/卡片构造 → 出站/决策/幂等/5s 回帧/先持久化/离线刷新/flag 回退/
加密 userid → Mock 网关真协议端到端（``/__mock/push_event`` 镜像 U1 回调）。
"""

from __future__ import annotations

import asyncio
import json
from contextlib import suppress
from typing import Any

import pytest

import runtime.channels.wecom as wecom_module
from runtime.channels.manager import ChannelManager, ChannelRuntime
from runtime.channels.wecom import (
    CardEventStore,
    InboundMessage,
    WeComChannel,
    WeComConfig,
    WeComLongConnection,
    approval_card_task_id,
    build_approval_card,
    card_eligible,
    looks_like_encrypted_userid,
)
from runtime.channels.wecom_protocol import (
    CARD_ACTION_APPROVE,
    CARD_ACTION_REJECT,
    Callback,
    ProtocolError,
    RespondError,
    update_msg_body_error,
)
from runtime.channels.transports import WeComBotTransport
from tests.test_wecom_runtime_wiring import MockWeComServer

PENDING_CALL = {
    "call_id": "call-local-exec-1",
    "name": "local_exec",
    "risk_level": "privileged",
    "arguments": {"command": "echo SECRET_TOKEN_42 > /tmp/f3-card"},
}


# ---------------------------------------------------------------------------
# 测试替身
# ---------------------------------------------------------------------------
class FakeToolRuntime:
    """Runtime 审批 runner：无授权 → 挂起；带授权 → 真实「执行」一次。"""

    def __init__(self, *, authorized_delay: float = 0.0) -> None:
        self.calls: list[tuple[str, bool]] = []
        self.executed: list[dict[str, Any]] = []
        self.authorized_delay = authorized_delay

    async def __call__(self, session_key: str, text: str, context: Any) -> dict[str, Any]:
        authorized = bool(getattr(context, "approved_tool_calls", None))
        self.calls.append((text, authorized))
        if not authorized:
            return {
                "succeeded": True,
                "final_content": "",
                "approval_required": True,
                "pending_tool_calls": [dict(PENDING_CALL)],
                "approval_reason": "risk_level",
            }
        if self.authorized_delay:
            await asyncio.sleep(self.authorized_delay)
        self.executed.append(dict(PENDING_CALL))
        return {
            "succeeded": True,
            "final_content": "命令已执行：hi",
            "tool_results": [
                {"call_id": PENDING_CALL["call_id"], "name": PENDING_CALL["name"],
                 "is_error": False}
            ],
        }


class FakeTransport:
    """真实协议传输的假实现（回包 req_id / 更新帧 / 主动发送都记账）。"""

    def __init__(self, callbacks: list[Callback] | None = None) -> None:
        self.callbacks = list(callbacks or [])
        self.responses: list[tuple[str, dict[str, Any]]] = []
        self.updates: list[tuple[str, dict[str, Any]]] = []
        self.messages: list[tuple[str, dict[str, Any]]] = []
        self.connected = False
        self.kicked = False

    async def connect(self) -> None:
        self.connected = True

    async def recv(self) -> Callback:
        if not self.callbacks:
            raise ConnectionError("connection_closed")
        return self.callbacks.pop(0)

    async def heartbeat(self) -> None:
        return None

    async def respond(self, req_id: str, body: dict[str, Any]) -> dict[str, Any]:
        self.responses.append((req_id, body))
        return {"errcode": 0}

    async def respond_update(self, req_id: str, body: dict[str, Any]) -> dict[str, Any]:
        error = update_msg_body_error(body)
        if error is not None:
            raise ProtocolError(f"invalid: {error}", code="CARD_UPDATE_BODY_INVALID")
        self.updates.append((req_id, body))
        return {"errcode": 0}

    async def send_message(self, chatid: str, body: dict[str, Any]) -> dict[str, Any]:
        self.messages.append((chatid, body))
        return {"errcode": 0}

    async def close(self) -> None:
        self.connected = False


class BlockingTransport(FakeTransport):
    """回调耗尽后继续阻塞（模拟长连接存活，供 5s 回帧 + 后台补发用例）。"""

    async def recv(self) -> Callback:
        if self.callbacks:
            return self.callbacks.pop(0)
        await asyncio.sleep(3600)
        raise ConnectionError("unreachable")


def _config(**over: Any) -> WeComConfig:
    base: dict[str, Any] = {
        "bot_id": "bot-1", "runtime_id": "rt-wecom", "name": "wecom-main",
        "allowed_users": ["ZhuJun"], "require_mention": False, "ack_message": "",
        "max_segment_chars": 1200, "write_approval_required": True,
        "approvers": ["ZhuJun=alice"], "approval_ttl_seconds": 900,
        "dedupe_ttl_seconds": 300, "reconnect_max_seconds": 1.0,
        "heartbeat_seconds": 15.0, "long_connection_url": "ws://127.0.0.1:9/ws",
    }
    base.update(over)
    return WeComConfig(**base)


def _message_callback(msg_id: str = "m-1", *, user_id: str = "ZhuJun",
                     req_id: str = "cb-msg-1", text: str = "请创建工单 T-1") -> Callback:
    body = {
        "msgid": msg_id, "chattype": "single", "from": {"userid": user_id},
        "chatid": user_id, "create_time": 1796000000, "msgtype": "text",
        "text": {"content": text},
    }
    return Callback(cmd="aibot_msg_callback", req_id=req_id, body=body)


def _card_callback(task_id: str, *, event_key: str = "approve",
                   user_id: str = "ZhuJun", msg_id: str = "evt-1",
                   req_id: str = "cb-evt-1") -> Callback:
    body = {
        "msgid": msg_id, "chattype": "single", "from": {"userid": user_id},
        "create_time": 1796000001, "msgtype": "event",
        "event": {
            "eventtype": "template_card_event",
            "template_card_event": {
                "card_type": "button_interaction",
                "event_key": event_key, "task_id": task_id,
            },
        },
    }
    return Callback(cmd="aibot_event_callback", req_id=req_id, body=body)


async def _run(channel: WeComChannel, transport: FakeTransport,
               max_frames: int | None = None) -> int:
    connection = WeComLongConnection(
        channel, lambda: transport,
        sleep=lambda _s: asyncio.sleep(0),
    )
    return await connection.run_once(max_frames=max_frames)


def _pending_approval(channel: WeComChannel, *, text: str = "请创建工单 T-1") -> dict[str, Any]:
    message = InboundMessage(
        msg_id="m-seed", user_id="ZhuJun", chat_type="single", chat_id="ZhuJun",
        text=text, msg_type="text",
    )
    return channel.approvals.create(
        message=message, session_key=message.session_key(channel.config.runtime_id),
        text=text, pending_tool_calls=[dict(PENDING_CALL)],
        approval_reason="risk_level",
    )


# ---------------------------------------------------------------------------
# ① 卡片构造：task_id / 按钮 / 时效 / 无敏感值
# ---------------------------------------------------------------------------
def test_card_builder_has_required_shape_and_no_sensitive_values(tmp_path):
    channel = WeComChannel(_config(), state_dir=tmp_path)
    item = _pending_approval(channel)
    card = channel.render_approval_card(item, task_id=item["id"])

    assert card["card_type"] == "button_interaction"
    assert card["task_id"] == item["id"]
    assert [button["key"] for button in card["button_list"]] == [
        CARD_ACTION_APPROVE, CARD_ACTION_REJECT
    ]
    assert [button["style"] for button in card["button_list"]] == [1, 2]
    rows = {row["keyname"]: row["value"] for row in card["horizontal_content_list"]}
    assert rows["单号"] == item["id"][:8]
    assert "sha256:" in rows["参数摘要"]
    assert "分钟内有效" in rows["时效"]
    dumped = json.dumps(card, ensure_ascii=False)
    # D13 红线：工具参数原值绝不进卡片（命令/令牌会被写进企微消息历史）。
    assert "SECRET_TOKEN_42" not in dumped
    assert "/tmp/f3-card" not in dumped
    assert "local_exec" in dumped  # 工具名可公开


def test_card_eligibility_flag_and_risk_gate(tmp_path):
    privileged = {"pending_tool_calls": [dict(PENDING_CALL)], "risk_level": "privileged"}
    business = {"pending_tool_calls": [dict(PENDING_CALL)], "risk_level": "business_write"}
    assert card_eligible(privileged, _config()) is True
    assert card_eligible(business, _config()) is False
    assert card_eligible(business, _config(approval_card_business_write=True)) is True
    assert card_eligible(privileged, _config(approval_card_enabled=False)) is False
    assert card_eligible({"pending_tool_calls": [], "risk_level": ""}, _config()) is False


def test_multi_recipient_task_ids_are_unique(tmp_path):
    assert approval_card_task_id("abc", 0) == "abc"
    assert approval_card_task_id("abc", 1) == "abc-2"
    assert approval_card_task_id("abc", 2) == "abc-3"


def test_update_body_must_be_same_card_type():
    good = {"card_type": "button_interaction",
            "main_title": {"title": "t"},
            "button_list": [{"text": "同意", "style": 1, "key": "approve"}],
            "task_id": "a1"}
    assert update_msg_body_error({"response_type": "update_template_card",
                                  "template_card": good}) is None
    assert update_msg_body_error({"response_type": "update_template_card",
                                  "template_card": {"card_type": "text_notice",
                                                    "main_title": {"title": "t"},
                                                    "task_id": "a1"}}) == "invalid_card_type"


# ---------------------------------------------------------------------------
# ② 出站：审批挂起 → 向审批人发按钮卡片（文本回执仍在，P0 兜底）
# ---------------------------------------------------------------------------
async def test_pending_approval_sends_card_to_approver(tmp_path):
    runtime = FakeToolRuntime()
    channel = WeComChannel(_config(), approval_runner=runtime, state_dir=tmp_path)
    transport = FakeTransport([_message_callback()])

    assert await _run(channel, transport, max_frames=1) == 1

    assert transport.messages, "审批挂起必须发出卡片"
    chatid, body = transport.messages[0]
    assert chatid == "ZhuJun"
    assert body["msgtype"] == "template_card"
    card = body["template_card"]
    assert card["card_type"] == "button_interaction"
    approval_id = channel.approvals.snapshot()[0]["id"]
    assert card["task_id"] == approval_id
    # 文本回执（P0）依旧存在：卡片不是审批的唯一入口。
    assert any("approval_id" in str(seg.get("stream", {}).get("content", ""))
               for _rid, seg in transport.responses)
    item = channel.approvals.get(approval_id)
    assert item["card_state"] == "pending"
    assert item["card_tasks"][approval_id]["userid"] == "ZhuJun"
    assert channel.cards_sent == 1


async def test_card_flag_off_falls_back_to_text(tmp_path):
    runtime = FakeToolRuntime()
    channel = WeComChannel(
        _config(approval_card_enabled=False), approval_runner=runtime, state_dir=tmp_path
    )
    transport = FakeTransport([_message_callback()])
    assert await _run(channel, transport, max_frames=1) == 1

    assert transport.messages == [], "flag 关闭时不得发卡片"
    assert transport.responses, "P0 文本回执必须照常发出"
    item = channel.approvals.snapshot()[0]
    assert item["card_tasks"] == {}
    assert channel.card_events.count() == 0


# ---------------------------------------------------------------------------
# ③ 入站：卡片点击 → 同一决策入口（执行一次、来源 wecom_card、5s 内回帧）
# ---------------------------------------------------------------------------
async def test_card_approve_executes_once_via_p0_engine(tmp_path):
    runtime = FakeToolRuntime()
    channel = WeComChannel(_config(), approval_runner=runtime, state_dir=tmp_path)
    item = _pending_approval(channel)
    await _run(channel, FakeTransport([_message_callback()]), max_frames=1)

    transport = FakeTransport([_card_callback(item["id"], event_key="approve")])
    assert await _run(channel, transport, max_frames=1) == 1

    # 5 秒回帧：update_template_card + 原事件 req_id + 同类型完整卡片
    assert transport.updates
    req_id, body = transport.updates[0]
    assert req_id == "cb-evt-1"
    assert body["response_type"] == "update_template_card"
    card = body["template_card"]
    assert card["card_type"] == "button_interaction"
    assert card["task_id"] == item["id"]
    assert "已同意" in card["main_title"]["title"]

    approval = channel.approvals.get(item["id"])
    assert approval["status"] == "approved"
    assert approval["executed"] is True
    assert approval["decided_via"] == "wecom_card"
    assert approval["decided_actor"] == "ZhuJun"
    assert approval["decided_by"] == "alice"
    assert len(runtime.executed) == 1

    event = channel.card_events.get("evt-1")
    assert event["status"] == "processed"
    card_log = [entry for entry in channel.log if entry.get("event") == "approval_card_event"]
    assert card_log and card_log[-1]["ack_within_5s"] is True


async def test_card_reject_does_not_execute(tmp_path):
    runtime = FakeToolRuntime()
    channel = WeComChannel(_config(), approval_runner=runtime, state_dir=tmp_path)
    item = _pending_approval(channel)

    transport = FakeTransport([_card_callback(item["id"], event_key="reject")])
    assert await _run(channel, transport, max_frames=1) == 1
    approval = channel.approvals.get(item["id"])
    assert approval["status"] == "rejected"
    assert runtime.executed == []
    assert "已拒绝" in transport.updates[0][1]["template_card"]["main_title"]["title"]


async def test_duplicate_event_same_msgid_does_not_decide_twice(tmp_path):
    runtime = FakeToolRuntime()
    channel = WeComChannel(_config(), approval_runner=runtime, state_dir=tmp_path)
    item = _pending_approval(channel)

    duplicate = _card_callback(item["id"], event_key="reject", msg_id="evt-dup",
                               req_id="cb-evt-a")
    duplicate_again = _card_callback(item["id"], event_key="reject", msg_id="evt-dup",
                                     req_id="cb-evt-b")
    transport = FakeTransport([duplicate, duplicate_again])
    assert await _run(channel, transport, max_frames=2) == 2

    assert len(transport.updates) == 2
    assert "已拒绝" in transport.updates[0][1]["template_card"]["main_title"]["title"]
    # 重复帧只回状态卡，不重复决策
    second = transport.updates[1][1]["template_card"]
    assert "已处理" in second["sub_title_text"] or "未重复决策" in second["sub_title_text"]
    event = channel.card_events.get("evt-dup")
    assert event["duplicates"] == 1
    approval = channel.approvals.get(item["id"])
    assert approval["status"] == "rejected"
    assert approval["decided_via"] == "wecom_card"


async def test_repeated_click_different_msgid_is_already_decided(tmp_path):
    runtime = FakeToolRuntime()
    channel = WeComChannel(_config(), approval_runner=runtime, state_dir=tmp_path)
    item = _pending_approval(channel)

    first = _card_callback(item["id"], event_key="approve", msg_id="evt-1", req_id="r1")
    second = _card_callback(item["id"], event_key="approve", msg_id="evt-2", req_id="r2")
    transport = FakeTransport([first, second])
    assert await _run(channel, transport, max_frames=2) == 2

    assert len(runtime.executed) == 1, "重复点击不得重复执行"
    assert len(transport.updates) == 2
    final_card = transport.updates[1][1]["template_card"]
    assert "已处理" in final_card["main_title"]["title"]
    assert channel.approvals.snapshot()[0]["executed"] is True


# ---------------------------------------------------------------------------
# ④ 约束1：决策慢于 5s → 先回「处理中」帧，最终状态用新消息补发
# ---------------------------------------------------------------------------
async def test_slow_decision_acks_processing_within_budget(tmp_path, monkeypatch):
    monkeypatch.setattr(wecom_module, "CARD_ACK_BUDGET_SECONDS", 0.05)
    runtime = FakeToolRuntime(authorized_delay=0.2)
    channel = WeComChannel(_config(), approval_runner=runtime, state_dir=tmp_path)
    item = _pending_approval(channel)

    transport = BlockingTransport([_card_callback(item["id"], event_key="approve")])
    connection = WeComLongConnection(
        channel, lambda: transport, sleep=lambda _s: asyncio.sleep(0)
    )
    task = asyncio.create_task(connection.run_once())
    try:
        for _ in range(200):
            if transport.updates:
                break
            await asyncio.sleep(0.01)
        assert transport.updates, "必须回帧（5 秒窗口）"
        ack_card = transport.updates[0][1]["template_card"]
        assert "处理中" in ack_card["main_title"]["title"]
        # 最终状态由 aibot_send_msg 补发（更新帧已用掉，不能二次回同一 req_id）
        for _ in range(300):
            if any(
                "已同意" in str(body.get("template_card", {}).get("main_title", {}).get("title", ""))
                for _chatid, body in transport.messages
            ):
                break
            await asyncio.sleep(0.01)
        followups = [
            body for _chatid, body in transport.messages
            if "已同意" in str(body.get("template_card", {}).get("main_title", {}).get("title", ""))
        ]
        assert followups, "超预算后必须用新消息补发最终状态卡"
        assert connection.card_followups == 1
        assert channel.approvals.get(item["id"])["executed"] is True
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


# ---------------------------------------------------------------------------
# ⑤ 约束3：先持久化后决策（决策失败事件不丢，状态停留 pending）
# ---------------------------------------------------------------------------
async def test_event_is_persisted_before_decision_and_failure_keeps_it(tmp_path, monkeypatch):
    channel = WeComChannel(_config(), approval_runner=FakeToolRuntime(), state_dir=tmp_path)
    item = _pending_approval(channel)

    async def boom(*_args, **_kwargs):
        raise RuntimeError("decision exploded")

    monkeypatch.setattr(channel, "_handle_approval_command", boom)
    transport = FakeTransport([_card_callback(item["id"], event_key="approve",
                                              msg_id="evt-fail", req_id="cb-fail")])
    assert await _run(channel, transport, max_frames=1) == 1

    event = channel.card_events.get("evt-fail")
    assert event is not None, "事件必须在决策前落盘"
    assert event["status"] == "pending"
    assert event["attempts"] == 1
    assert event["error"] == "RuntimeError"
    # 事件落盘不丢 = 台账文件真实存在且可读
    persisted = json.loads((tmp_path / "wecom_card_events.json").read_text(encoding="utf-8"))
    assert "evt-fail" in persisted["events"]
    # 审批没有被错误地推进
    assert channel.approvals.get(item["id"])["status"] == "pending"


# ---------------------------------------------------------------------------
# ⑥ 约束4：离线告警 + 重连刷新卡片（已过期）
# ---------------------------------------------------------------------------
def test_channel_status_exposes_card_attention_when_offline(tmp_path):
    channel = WeComChannel(_config(), approval_runner=FakeToolRuntime(), state_dir=tmp_path)
    record = ChannelRuntime(config=channel.config, fingerprint="fp", channel=channel)
    manager = ChannelManager(runtime_id="rt-wecom", state_dir=tmp_path)
    described = manager._describe(record)
    assert described["card_attention"] == "offline"
    assert described["approval_card"]["enabled"] is True
    assert described["approval_card"]["attention"] == "offline"

    record.config = _config(approval_card_enabled=False)
    record.channel.config = record.config
    assert manager._describe(record)["card_attention"] == "disabled"


async def test_reconnect_refreshes_expired_card(tmp_path):
    channel = WeComChannel(_config(approval_ttl_seconds=60), state_dir=tmp_path)
    item = _pending_approval(channel)
    # 直接把有效期改到过去（等价于挂起超时）
    channel.approvals._items[item["id"]]["expires_at"] = "2020-01-01T00:00:00Z"
    channel.approvals.note_card(
        item["id"], tasks={item["id"]: {"userid": "ZhuJun", "chat_id": "ZhuJun",
                                        "sent_at": "2020-01-01T00:00:00Z",
                                        "state": "pending"}},
    )
    transport = FakeTransport([])
    assert await _run(channel, transport) == 0
    assert transport.messages, "重连后必须刷新已过期卡片"
    _chatid, body = transport.messages[-1]
    card = body["template_card"]
    # MINOR-3：刷新是 aibot_send_msg 新消息，task_id 必须派生新值（同 bot 不可重复），
    # 且登记进 card_tasks 后事件仍能反查回同一审批单。
    assert card["task_id"] != item["id"]
    assert card["task_id"].startswith(item["id"])
    item_now = channel.approvals.get(item["id"])
    assert item_now is not None
    assert card["task_id"] in item_now["card_tasks"]
    refreshed = channel.approvals.get_by_task_id(card["task_id"])
    assert refreshed is not None and refreshed["id"] == item["id"]
    assert "已过期" in card["main_title"]["title"]
    assert channel.approvals.get(item["id"])["card_state"] == "expired"
    assert channel.card_refreshes == 1


async def test_refresh_skips_unchanged_cards(tmp_path):
    channel = WeComChannel(_config(), state_dir=tmp_path)
    item = _pending_approval(channel)
    channel.approvals.note_card(
        item["id"], tasks={item["id"]: {"userid": "ZhuJun", "chat_id": "ZhuJun",
                                        "sent_at": "x", "state": "pending"}},
    )
    transport = FakeTransport([])
    assert await _run(channel, transport) == 0
    assert transport.messages == [], "状态未变时不得重发历史卡片"


# ---------------------------------------------------------------------------
# ⑦ 约束5：加密 userid fail-closed + 明确错误
# ---------------------------------------------------------------------------
def test_encrypted_userid_shape_detection():
    assert looks_like_encrypted_userid("ZhuJun") is False
    assert looks_like_encrypted_userid("A" * 120) is True
    assert looks_like_encrypted_userid("A" * 100 + "!/") is False


async def test_encrypted_userid_denied_fail_closed(tmp_path):
    runtime = FakeToolRuntime()
    channel = WeComChannel(_config(), approval_runner=runtime, state_dir=tmp_path)
    item = _pending_approval(channel)
    encrypted = "QWxhZGRpbjpvcGVuIHNlc2FtZQ" * 4  # >64 的 base64 形态
    assert looks_like_encrypted_userid(encrypted)

    transport = FakeTransport([_card_callback(item["id"], event_key="approve",
                                              user_id=encrypted, msg_id="evt-enc",
                                              req_id="cb-enc")])
    assert await _run(channel, transport, max_frames=1) == 1

    assert runtime.executed == []
    approval = channel.approvals.get(item["id"])
    assert approval["status"] == "pending"
    assert approval["decided_via"] is None
    assert "未执行" in transport.updates[0][1]["template_card"]["main_title"]["title"]
    event = channel.card_events.get("evt-enc")
    assert event["status"] == "denied"
    assert event["outcome"] == "WECOM_USERID_ENCRYPTED"


async def test_non_approver_short_userid_denied(tmp_path):
    runtime = FakeToolRuntime()
    channel = WeComChannel(_config(), approval_runner=runtime, state_dir=tmp_path)
    item = _pending_approval(channel)
    transport = FakeTransport([_card_callback(item["id"], event_key="approve",
                                              user_id="mallory", msg_id="evt-np",
                                              req_id="cb-np")])
    assert await _run(channel, transport, max_frames=1) == 1
    assert runtime.executed == []
    assert channel.approvals.get(item["id"])["status"] == "pending"
    assert "未执行" in transport.updates[0][1]["template_card"]["main_title"]["title"]


# ---------------------------------------------------------------------------
# ⑧ 台账：msgid 唯一 + 持久化可重载
# ---------------------------------------------------------------------------
def test_card_event_store_unique_msgid_and_reload(tmp_path):
    path = tmp_path / "events.json"
    store = CardEventStore(path)
    entry, created = store.record({"msgid": "e1", "task_id": "a1"})
    assert created is True and entry["status"] == "pending"
    entry2, created2 = store.record({"msgid": "e1", "task_id": "a1"})
    assert created2 is False and entry2["duplicates"] == 1
    store.mark("e1", status="processed", outcome="approved")
    reloaded = CardEventStore(path)
    assert reloaded.get("e1")["status"] == "processed"
    assert reloaded.count() == 1


# ---------------------------------------------------------------------------
# ⑨ 约束1/3 的协议面：Mock 网关镜像真实更新语义（40058 反例）
# ---------------------------------------------------------------------------
async def test_mock_gateway_accepts_update_and_rejects_mismatch():
    with MockWeComServer() as server:
        transport = WeComBotTransport(server.ws_url, bot_id="bot-1", secret="dev")
        await transport.connect()
        try:
            pushed = server.push_event(task_id="task-1", event_key="approve",
                                       user_id="ZhuJun", msg_id="evt-mock")
            callback = await asyncio.wait_for(transport.recv(), timeout=5)
            assert callback.req_id == pushed["req_id"]
            good = build_approval_card(
                {"id": "task-1", "text": "t", "risk_level": "privileged",
                 "pending_tool_calls": [dict(PENDING_CALL)]},
                task_id="task-1", ttl_seconds=900, state="approved",
            )
            ack = await transport.respond_update(
                callback.req_id,
                {"response_type": "update_template_card", "template_card": good},
            )
            assert ack.get("errcode") == 0
            assert server.card_updates_for("task-1")[0]["title"].startswith("FlashAgent")

            # 反例（U4）：task_id 不一致 → 40058，且不被记账为成功更新
            pushed2 = server.push_event(task_id="task-1", event_key="approve",
                                        user_id="ZhuJun", msg_id="evt-mock-2")
            callback2 = await asyncio.wait_for(transport.recv(), timeout=5)
            wrong = dict(good)
            wrong["task_id"] = "other-task"
            with pytest.raises(RespondError) as excinfo:
                await transport.respond_update(
                    callback2.req_id,
                    {"response_type": "update_template_card", "template_card": wrong},
                )
            assert getattr(excinfo.value, "code", "") == "RESPOND_REJECTED"
            assert "40058" in str(excinfo.value)
            assert server.state()["rejected"][-1]["reason"] == "task_id_mismatch"
            assert pushed2["task_id"] == "task-1"
        finally:
            await transport.close()


async def test_end_to_end_card_click_through_mock_gateway(tmp_path):
    with MockWeComServer() as server:
        runtime = FakeToolRuntime()
        channel = WeComChannel(
            _config(long_connection_url=server.ws_url),
            approval_runner=runtime, state_dir=tmp_path,
        )
        item = _pending_approval(channel)

        transport = WeComBotTransport(server.ws_url, bot_id="bot-1", secret="dev")
        await transport.connect()
        connection = WeComLongConnection(channel, lambda: transport)
        connection.transport = transport
        try:
            sent = await connection._send_approval_cards(transport, item["id"])
            assert sent == 1
            outbound = server.state()["outbound"]
            assert outbound and outbound[-1]["body"]["msgtype"] == "template_card"
            assert outbound[-1]["body"]["template_card"]["task_id"] == item["id"]

            pushed = server.push_event(task_id=item["id"], event_key="approve",
                                       user_id="ZhuJun", msg_id="evt-e2e")
            callback = await asyncio.wait_for(transport.recv(), timeout=5)
            assert callback.req_id == pushed["req_id"]
            await connection._handle_card_event(transport, callback)
        finally:
            await transport.close()

        updates = server.card_updates_for(item["id"])
        assert updates, "Mock 网关必须收到 update_template_card 回帧"
        assert "已同意" in updates[-1]["title"]
        approval = channel.approvals.get(item["id"])
        assert approval["executed"] is True
        assert approval["decided_via"] == "wecom_card"
        assert connection.card_responses == 1
        assert runtime.executed == [dict(PENDING_CALL)]


# ---------------------------------------------------------------------------
# ⑩ 协议解析：真实帧字段落位（U1 纠偏）
# ---------------------------------------------------------------------------
def test_parse_card_action_matches_real_frame_shape():
    from runtime.channels.wecom_protocol import parse_card_action

    action = parse_card_action(_card_callback("approval-1", event_key="reject",
                                              user_id="ZhuJun", msg_id="m-9",
                                              req_id="r-9"))
    assert action is not None
    assert (action.task_id, action.event_key, action.user_id) == (
        "approval-1", "reject", "ZhuJun"
    )
    assert action.msg_id == "m-9"
    assert action.req_id == "r-9"
    assert action.card_type == "button_interaction"


def test_manager_settings_roundtrip_keeps_card_flags():
    cfg = _config()
    channel = WeComChannel(cfg)
    record = ChannelRuntime(config=cfg, fingerprint="f", channel=channel)
    manager = ChannelManager(runtime_id="rt-wecom")
    settings = manager._settings_of(record)
    assert settings["approval_card_enabled"] is True
    assert settings["approval_card_business_write"] is False
    assert settings["approvers"] == ["ZhuJun=alice"]
    assert settings["approval_ttl_seconds"] == 900
