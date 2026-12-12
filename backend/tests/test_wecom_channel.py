"""A-08 / WC-001~006：企微真实协议长连接、去重幂等、白名单/@、分段、写任务审批、重连。"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from runtime.channels.wecom import (
    InboundMessage,
    WeComChannel,
    WeComConfig,
    WeComLongConnection,
    chunk_message,
    inbound_from_callback,
    is_write_task,
)
from runtime.channels.wecom_protocol import (
    CMD_MSG_CALLBACK,
    Callback,
    HeartbeatTimeout,
    RespondError,
)
from runtime.config_store import RuntimeStateStore


def _config(**overrides) -> WeComConfig:
    base = dict(
        bot_id="bot-1",
        runtime_id="rt-wecom",
        allowed_users=["zhangsan", "lisi"],
        allowed_groups=["group-1"],
        require_mention=True,
        ack_message="已收到，处理中…",
        max_segment_chars=120,
        write_approval_required=True,
        dedupe_ttl_seconds=300,
    )
    base.update(overrides)
    return WeComConfig(**base)


def _msg(text: str = "你好", *, msg_id: str = "m-1", chat_type: str = "single",
         user_id: str = "zhangsan", chat_id: str = "", mentions: bool = False) -> InboundMessage:
    return InboundMessage(
        msg_id=msg_id, user_id=user_id, chat_type=chat_type, chat_id=chat_id,
        text=text, mentions_bot=mentions,
    )


def _callback(*, req_id: str = "aibot_callback_1", msg_id: str = "m-1",
              text: str = "你好", user_id: str = "zhangsan",
              chat_type: str = "single", chat_id: str = "",
              mention: bool | None = None) -> Callback:
    body: dict[str, Any] = {
        "msgid": msg_id,
        "aibotid": "bot-1",
        "chattype": chat_type,
        "from": {"userid": user_id},
        "chatid": chat_id or (user_id if chat_type == "single" else ""),
        "create_time": 1795248000,
        "msgtype": "text",
        "text": {"content": text},
    }
    if mention is not None:
        body["mention"] = mention
    return Callback(cmd=CMD_MSG_CALLBACK, req_id=req_id, body=body)


@pytest.mark.asyncio
async def test_duplicate_message_is_deduplicated(tmp_path):
    calls = []

    async def runner(session_key: str, text: str) -> str:
        calls.append((session_key, text))
        return "答复"

    channel = WeComChannel(_config(), runner=runner, state_dir=tmp_path)
    first = await channel.handle(_msg(msg_id="dup-1"))
    second = await channel.handle(_msg(msg_id="dup-1"))
    assert first.status == "replied"
    assert second.status == "duplicate"
    assert len(calls) == 1
    # 去重持久化：新的 channel 实例（模拟重启）仍认为已处理
    reloaded = WeComChannel(_config(), runner=runner, state_dir=tmp_path)
    assert (await reloaded.handle(_msg(msg_id="dup-1"))).status == "duplicate"


@pytest.mark.asyncio
async def test_whitelist_and_mention_trigger(tmp_path):
    async def runner(session_key: str, text: str) -> str:
        return "ok"

    channel = WeComChannel(_config(), runner=runner, state_dir=tmp_path)
    denied_user = await channel.handle(_msg(msg_id="w1", user_id="stranger"))
    assert denied_user.status == "ignored"
    assert denied_user.reason == "USER_NOT_ALLOWED"

    no_mention = await channel.handle(_msg(
        msg_id="w2", chat_type="group", chat_id="group-1", mentions=False,
    ))
    assert no_mention.status == "ignored"
    assert no_mention.reason == "MENTION_REQUIRED"

    mentioned = await channel.handle(_msg(
        msg_id="w3", chat_type="group", chat_id="group-1", mentions=True,
    ))
    assert mentioned.status == "replied"

    wrong_group = await channel.handle(_msg(
        msg_id="w4", chat_type="group", chat_id="group-x", mentions=True,
    ))
    assert wrong_group.status == "ignored"
    assert wrong_group.reason == "GROUP_NOT_ALLOWED"


@pytest.mark.asyncio
async def test_empty_whitelist_allows_every_user(tmp_path):
    """v1.1.1 FIX-D9（人类裁决 2026-11-27，覆盖 AUD-004）：空白名单 = 允许所有人入站。

    基线 b81a007 的 fail-closed（拒绝 + 「通道未配置允许用户」回执）已被人类明确撤销：
    留空不再表示「配置缺失」，而是**不做用户限制**。
    """
    calls: list[str] = []

    async def runner(session_key: str, text: str) -> str:
        calls.append(text)
        return "答复"

    channel = WeComChannel(_config(allowed_users=[], require_mention=False, ack_message=""),
                           runner=runner, state_dir=tmp_path)
    result = await channel.handle(_msg(text="你好", msg_id="d9-1", user_id="anyone-default"))
    assert result.status == "replied"
    assert result.reply == "答复"
    assert result.segments == ["答复"]
    assert calls == ["你好"], "空白名单必须放行（基线 AUD-004 是拒绝且回执「未配置允许用户」）"


@pytest.mark.asyncio
async def test_whitespace_only_whitelist_is_treated_as_empty(tmp_path):
    """只有空白字符的条目等于没登记用户 → 同样按「允许所有人」处理。"""
    calls: list[str] = []

    async def runner(session_key: str, text: str) -> str:
        calls.append(text)
        return "答复"

    channel = WeComChannel(_config(allowed_users=["  ", ""], require_mention=False,
                                   ack_message=""),
                           runner=runner, state_dir=tmp_path)
    result = await channel.handle(_msg(msg_id="d9-2", user_id="anyone-default"))
    assert result.status == "replied"
    assert result.reply == "答复"
    assert calls == ["你好"]


@pytest.mark.asyncio
async def test_non_empty_whitelist_semantics_unchanged(tmp_path):
    """既有非空白名单语义不变：未登记用户静默忽略（0 回执 0 模型调用），登记用户照常处理。"""
    calls: list[str] = []

    async def runner(session_key: str, text: str) -> str:
        calls.append(text)
        return "答复"

    channel = WeComChannel(_config(), runner=runner, state_dir=tmp_path)
    denied = await channel.handle(_msg(msg_id="aud004-3", user_id="stranger"))
    assert denied.status == "ignored"
    assert denied.reason == "USER_NOT_ALLOWED"
    assert denied.segments == [] and denied.reply == ""
    assert calls == []

    allowed = await channel.handle(_msg(msg_id="aud004-4", user_id="zhangsan"))
    assert allowed.status == "replied"
    assert calls == ["你好"]


@pytest.mark.asyncio
async def test_dm_and_group_sessions_are_isolated(tmp_path):
    store = RuntimeStateStore(tmp_path / "state")
    seen: list[str] = []

    async def runner(session_key: str, text: str) -> str:
        seen.append(session_key)
        return "ok"

    channel = WeComChannel(_config(), store=store, runner=runner, state_dir=tmp_path)
    await channel.handle(_msg(msg_id="s1", text="私聊", user_id="zhangsan"))
    await channel.handle(_msg(msg_id="s2", text="群聊", chat_type="group",
                              chat_id="group-1", mentions=True, user_id="zhangsan"))
    assert seen[0] == "rt-wecom|wecom|zhangsan|dm:zhangsan"
    assert seen[1] == "rt-wecom|wecom|zhangsan|group:group-1"


@pytest.mark.asyncio
async def test_ack_and_segmented_reply_preserve_content(tmp_path):
    long_reply = "\n".join(f"第 {i} 行：这是一段较长的测试回复内容" for i in range(30))

    async def runner(session_key: str, text: str) -> str:
        return long_reply

    channel = WeComChannel(_config(), runner=runner, state_dir=tmp_path)
    result = await channel.handle(_msg(msg_id="seg-1"))
    assert result.segments[0] == "已收到，处理中…"
    body = result.segments[1:]
    assert len(body) > 1
    assert all(len(segment) <= 120 for segment in body)
    assert "".join(body) == long_reply


@pytest.mark.asyncio
async def test_write_task_requires_approval_and_executes_once(tmp_path):
    calls = []

    async def runner(session_key: str, text: str) -> str:
        calls.append(text)
        return "工单已创建：T-001"

    channel = WeComChannel(_config(), runner=runner, state_dir=tmp_path)
    result = await channel.handle(_msg(msg_id="write-1", text="帮我创建一张工单"))
    assert result.status == "approval_required"
    assert result.approval_id
    assert calls == []

    first = await channel.approve(result.approval_id, approved=True, decided_by="admin")
    assert first["status"] == "executed"
    assert len(calls) == 1
    again = await channel.approve(result.approval_id, approved=True, decided_by="admin")
    assert again["status"] == "already_executed"
    assert len(calls) == 1

    rejected = await channel.handle(_msg(msg_id="write-2", text="删除工单 T-1"))
    decision = await channel.approve(rejected.approval_id, approved=False, decided_by="admin")
    assert decision["status"] == "rejected"
    assert calls == ["帮我创建一张工单"]


@pytest.mark.asyncio
async def test_concurrent_approve_executes_only_once(tmp_path):
    """MINOR-03：两个并发 approve 只能有一个执行（claim 在 await 之前）。"""
    calls: list[str] = []
    started = asyncio.Event()
    release = asyncio.Event()

    async def runner(session_key: str, text: str) -> str:
        calls.append(text)
        started.set()
        await release.wait()
        return "已创建 T-9"

    channel = WeComChannel(_config(), runner=runner, state_dir=tmp_path)
    result = await channel.handle(_msg(msg_id="write-c", text="创建工单 T-9"))
    approval_id = result.approval_id
    assert approval_id

    first = asyncio.create_task(
        channel.approve(approval_id, approved=True, decided_by="a")
    )
    await asyncio.wait_for(started.wait(), timeout=2)
    second = await channel.approve(approval_id, approved=True, decided_by="b")
    assert second["status"] in {"in_progress", "already_executed"}, second
    release.set()
    done = await first
    assert done["status"] == "executed"
    assert calls == ["创建工单 T-9"], "业务写只能执行一次"


@pytest.mark.asyncio
async def test_new_command_resets_session(tmp_path):
    store = RuntimeStateStore(tmp_path / "state")

    async def runner(session_key: str, text: str) -> str:
        return "ok"

    channel = WeComChannel(_config(), store=store, runner=runner, state_dir=tmp_path)
    key = "rt-wecom|wecom|zhangsan|dm:zhangsan"
    store.append_session_turn(key, [{"role": "user", "content": "旧会话"}])
    result = await channel.handle(_msg(msg_id="new-1", text="/new"))
    assert result.status == "reset"
    assert store.session_messages(key) == []


class FakeTransport:
    """真实协议传输的假实现（回调 + 回包 req_id 均按真实语义断言）。"""

    def __init__(self, callbacks: list[Callback] | None = None, *,
                 fail_respond: bool = False) -> None:
        self.callbacks = list(callbacks or [])
        self.fail_respond = fail_respond
        self.responses: list[tuple[str, dict]] = []
        self.messages: list[tuple[str, dict]] = []
        self.connected = False
        self.kicked = False
        self.heartbeats = 0

    async def connect(self) -> None:
        self.connected = True

    async def recv(self) -> Callback:
        if not self.callbacks:
            raise ConnectionError("connection_closed")
        return self.callbacks.pop(0)

    async def heartbeat(self) -> None:
        self.heartbeats += 1

    async def respond(self, req_id: str, body: dict) -> dict:
        if self.fail_respond:
            raise RespondError("mock reject")
        self.responses.append((req_id, body))
        return {"errcode": 0}

    async def send_message(self, chatid: str, body: dict) -> dict:
        self.messages.append((chatid, body))
        return {"errcode": 0}

    async def close(self) -> None:
        self.connected = False


async def _noop_sleep(_seconds: float) -> None:
    return None


@pytest.mark.asyncio
async def test_long_connection_responds_with_original_req_id_and_dedupes(tmp_path):
    calls = []

    async def runner(session_key: str, text: str) -> str:
        calls.append(text)
        return "答复"

    channel = WeComChannel(_config(), runner=runner, state_dir=tmp_path)
    callback = _callback(req_id="aibot_callback_abc", msg_id="reconnect-1", text="断线前消息")
    first_transport = FakeTransport([callback])
    connection = WeComLongConnection(channel, lambda: first_transport, sleep=_noop_sleep)
    assert await connection.run_once(max_frames=1) == 1
    assert len(calls) == 1
    # 回包必须使用原回调 req_id（每段一帧），消息体是官方协议的 **stream** 结构
    # （DEF-014：msgtype=text 只是欢迎语，回给消息回调会被网关 40008 拒收）
    assert {item[0] for item in first_transport.responses} == {"aibot_callback_abc"}
    assert [item[1]["stream"]["content"] for item in first_transport.responses] == [
        "已收到，处理中…", "答复",
    ]
    assert all(item[1]["msgtype"] == "stream" for item in first_transport.responses)
    assert all(item[1]["stream"]["finish"] is True for item in first_transport.responses)
    # 同一条消息被重投（不同 req_id、同 msgid）→ 不重复执行、不回包
    duplicate = _callback(req_id="aibot_callback_def", msg_id="reconnect-1",
                          text="断线前消息")
    second_transport = FakeTransport([duplicate])
    connection2 = WeComLongConnection(channel, lambda: second_transport, sleep=_noop_sleep)
    assert await connection2.run_once(max_frames=1) == 1
    assert second_transport.responses == []
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_heartbeat_is_sent_when_idle_and_timeout_breaks_link(tmp_path):
    class IdleTransport(FakeTransport):
        async def recv(self) -> Callback:  # type: ignore[override]
            await asyncio.sleep(10)
            raise AssertionError("unreachable")

        async def heartbeat(self) -> None:
            self.heartbeats += 1
            if self.heartbeats >= 2:
                raise HeartbeatTimeout("dead")

    channel = WeComChannel(_config(), runner=lambda s, t: "x", state_dir=tmp_path)
    transport = IdleTransport()
    connection = WeComLongConnection(
        channel, lambda: transport, sleep=_noop_sleep, heartbeat_seconds=0.01
    )
    assert await connection.run_once() == 0
    assert transport.heartbeats >= 2
    assert "HEARTBEAT_TIMEOUT" in (connection.last_error or "")


def test_inbound_mapping_from_real_callback_body():
    message = inbound_from_callback(_callback(
        req_id="r1", msg_id="m-42", text="你好", user_id="zhangsan",
        chat_type="group", chat_id="chat-1",
    ))
    assert message.msg_id == "m-42"
    assert message.user_id == "zhangsan"
    assert message.chat_type == "group"
    assert message.chat_id == "chat-1"
    assert message.text == "你好"
    # 真实协议：群消息只在被 @ 时才回调，默认可视为已 @
    assert message.mentions_bot is True
    explicit = inbound_from_callback(_callback(req_id="r2", msg_id="m-43", mention=False))
    assert explicit.mentions_bot is False


def test_chunking_and_write_detection():
    segments = chunk_message("a" * 250, max_chars=100)
    assert len(segments) == 3
    assert "".join(segments) == "a" * 250
    assert is_write_task("请创建工单") is True
    assert is_write_task("查询天气") is False


# ---------------------------------------------------------------------------
# DEF-015：审批控制面契约（列表字段 / 最终执行状态 / 重复决策语义）
# ---------------------------------------------------------------------------
def test_approval_payload_exposes_control_plane_fields():
    """审批项对外结构必须含 WC-006 判定所需字段，且 ``executed`` 优先于存储状态。"""
    from runtime.channels.wecom import approval_payload

    pending = approval_payload({
        "id": "a-1", "status": "pending", "user_id": "zhangsan", "chat_type": "single",
        "chat_id": "", "msg_id": "m-1", "text": "帮我创建一张工单",
        "session_key": "rt|wecom|zhangsan|dm:zhangsan", "created_at": "2026-11-21T00:00:00Z",
        "decided_at": None, "decided_by": None, "executed": False, "claimed": False,
        "claimed_at": None, "result": None,
    })
    assert pending["status"] == "pending"
    assert pending["executed"] is False
    # DEF-015 控制面判定所需字段必须在（WC-006 列表/最终状态语义）；
    # 对外结构的**完整**字段集由 AUD-001/003 负责：
    # tests/test_audit_tool_chain_approval.py::test_approval_payload_exposes_risk_level_and_pending_tools
    assert {
        "id", "status", "executed", "user_id", "chat_type", "chat_id", "msg_id",
        "text", "session_key", "created_at", "decided_at", "decided_by", "result",
    } <= set(pending)
    # 存储里已执行项仍是 approved；对外必须是 executed（最终执行状态可判定）
    executed = approval_payload({
        "id": "a-2", "status": "approved", "executed": True,
        "decided_at": "2026-11-21T00:01:00Z", "decided_by": "admin",
        "result": {"status": "executed", "reply": "工单已创建"},
    })
    assert executed["status"] == "executed"
    assert executed["executed"] is True
    assert executed["decided_by"] == "admin"
    assert executed["result"]["reply"] == "工单已创建"


@pytest.mark.asyncio
async def test_write_approval_disabled_keeps_direct_execution(tmp_path):
    """需求 4：``write_approval_required=false`` 的既有行为不变（不挂起、不产生审批项）。"""
    calls: list[str] = []

    async def runner(session_key: str, text: str) -> str:
        calls.append(text)
        return "工单已创建：T-002"

    channel = WeComChannel(_config(write_approval_required=False), runner=runner,
                           state_dir=tmp_path)
    result = await channel.handle(_msg(msg_id="write-x1", text="帮我创建一张工单"))
    assert result.status == "replied"
    assert result.approval_id is None
    assert calls == ["帮我创建一张工单"]
    assert channel.approvals.snapshot() == []


@pytest.mark.asyncio
async def test_approval_decision_semantics_are_truthful(tmp_path):
    """pending→approve→只执行一次→重复 approve；已决策项的相反决策不得谎报成功。"""
    calls: list[str] = []

    async def runner(session_key: str, text: str) -> str:
        calls.append(text)
        return "工单已创建：T-001"

    channel = WeComChannel(_config(), runner=runner, state_dir=tmp_path)
    first = await channel.handle(_msg(msg_id="write-d1", text="帮我创建一张工单"))
    assert first.status == "approval_required"
    first_id = first.approval_id
    assert first_id

    listed = channel.approvals.snapshot()
    assert [item["id"] for item in listed] == [first_id]
    assert listed[0]["status"] == "pending"
    assert calls == []

    executed = await channel.approve(first_id, approved=True, decided_by="admin")
    assert executed["status"] == "executed"
    assert executed["item"]["status"] == "executed"
    assert executed["item"]["decided_by"] == "admin"
    assert calls == ["帮我创建一张工单"]

    replay = await channel.approve(first_id, approved=True, decided_by="admin")
    assert replay["status"] == "already_executed"
    # 已执行后再拒绝：如实 already_decided（旧实现会谎报 rejected）
    late_reject = await channel.approve(first_id, approved=False, decided_by="admin")
    assert late_reject["status"] == "already_decided"
    assert late_reject["item"]["status"] == "executed"
    assert calls == ["帮我创建一张工单"], "重复审批/事后拒绝都不得再执行业务写"

    second = await channel.handle(_msg(msg_id="write-d2", text="删除工单 T-8"))
    second_id = second.approval_id
    assert second_id
    rejected = await channel.approve(second_id, approved=False, decided_by="ops")
    assert rejected["status"] == "rejected"
    assert rejected["item"]["status"] == "rejected"
    assert rejected["item"]["decided_at"] and rejected["item"]["executed"] is False
    # 已拒绝后再批准：already_decided，且不执行
    assert (await channel.approve(second_id, approved=True, decided_by="ops"))["status"] \
        == "already_decided"
    assert calls == ["帮我创建一张工单"]
    # 不存在的审批 → not_found（控制面据此 404）
    assert (await channel.approve("no-such-id", approved=True, decided_by="ops"))["status"] \
        == "not_found"


# ---------------------------------------------------------------------------
# MAJOR-01（DEF-015 R1）：执行失败必须释放领取权，状态如实 failed，且可再次批准
# ---------------------------------------------------------------------------
def test_approval_state_reports_failed_without_lying():
    """派生状态：``failed`` 如实呈现，``executed`` 优先（成功不被旧失败标记污染）。"""
    from runtime.channels.wecom import approval_payload

    failed = approval_payload({"id": "a-f", "status": "approved", "executed": False,
                               "failed": True})
    assert failed["status"] == "failed"
    assert failed["executed"] is False
    executed = approval_payload({"id": "a-e", "status": "approved", "executed": True,
                                 "failed": True})
    assert executed["status"] == "executed", "已执行成功优先于残留失败标记"


@pytest.mark.asyncio
async def test_runner_exception_releases_claim_and_retry_executes_once(tmp_path):
    """runner 抛错 → claim 释放 + status=failed（不再骗成 approved/in_progress）→ 重试只执行一次。"""
    calls: list[str] = []
    should_fail = {"on": True}

    async def runner(session_key: str, text: str) -> str:
        calls.append(text)
        if should_fail["on"]:
            raise RuntimeError("runner boom")
        return "工单已创建：T-100"

    channel = WeComChannel(_config(), runner=runner, state_dir=tmp_path)
    created = await channel.handle(_msg(msg_id="write-f1", text="帮我创建一张工单"))
    approval_id = created.approval_id
    assert approval_id

    with pytest.raises(RuntimeError):
        await channel.approve(approval_id, approved=True, decided_by="admin")

    stored = channel.approvals.get(approval_id)
    assert stored is not None
    assert stored["claimed"] is False and stored["claimed_at"] is None, "失败必须释放执行权"
    assert stored["executed"] is False and stored["failed"] is True
    assert stored["failed_at"] and stored["failed_error"] == "runner_RuntimeError"
    # 列表/审批响应如实呈现 failed（旧实现报 approved，重试判 in_progress）
    from runtime.channels.wecom import approval_payload

    assert approval_payload(stored)["status"] == "failed"

    # 落盘一致：重新加载仍是 failed 且未占用 claim（无需手工改 json）
    from runtime.channels.wecom import ApprovalStore

    reloaded = ApprovalStore(tmp_path / "wecom_approvals.json").get(approval_id)
    assert reloaded is not None
    assert reloaded["claimed"] is False and reloaded["failed"] is True
    assert reloaded["executed"] is False

    # runner 恢复后再次批准：成功执行且业务写只有一次
    should_fail["on"] = False
    retried = await channel.approve(approval_id, approved=True, decided_by="ops")
    assert retried["status"] == "executed", retried
    assert retried["item"]["status"] == "executed" and retried["item"]["executed"] is True
    assert stored["failed"] is False, "执行成功后清除失败标记"
    # 第三个请求：幂等重放，不再执行
    replay = await channel.approve(approval_id, approved=True, decided_by="ops")
    assert replay["status"] == "already_executed"
    assert calls == ["帮我创建一张工单", "帮我创建一张工单"], "成功执行只有一次"


@pytest.mark.asyncio
async def test_no_runner_releases_claim_so_approval_is_retryable(tmp_path):
    """no_runner（可重试语义）必须释放 claim，接入 runner 后重试成功。"""
    channel = WeComChannel(_config(), runner=None, state_dir=tmp_path)
    created = await channel.handle(_msg(msg_id="write-n1", text="帮我创建一张工单"))
    approval_id = created.approval_id
    assert approval_id

    first = await channel.approve(approval_id, approved=True, decided_by="admin")
    assert first["status"] == "no_runner"
    assert first["item"]["status"] == "failed", "runner 不可用应如实 failed，而非 approved"
    stored = channel.approvals.get(approval_id)
    assert stored is not None
    assert stored["claimed"] is False and stored["claimed_at"] is None
    assert stored["failed"] is True and stored["failed_error"] == "runner_unavailable"

    calls: list[str] = []

    async def runner(session_key: str, text: str) -> str:
        calls.append(text)
        return "工单已创建：T-200"

    channel.runner = runner
    retried = await channel.approve(approval_id, approved=True, decided_by="admin")
    assert retried["status"] == "executed", retried
    assert calls == ["帮我创建一张工单"]
    assert stored["executed"] is True and stored["failed"] is False

