"""A-08 / WC-001~006：Mock 企微长连接、去重幂等、白名单/@、分段、写任务审批、重连。"""

from __future__ import annotations

import pytest

from runtime.channels.wecom import (
    InboundMessage,
    WeComChannel,
    WeComConfig,
    WeComLongConnection,
    chunk_message,
    is_write_task,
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
    def __init__(self, frames: list[dict]):
        self.frames = list(frames)
        self.sent: list[dict] = []
        self.connected = False

    async def connect(self) -> None:
        self.connected = True

    async def recv(self) -> dict:
        if not self.frames:
            return {"type": "closing"}
        return self.frames.pop(0)

    async def send(self, payload: dict) -> None:
        self.sent.append(payload)

    async def close(self) -> None:
        self.connected = False


@pytest.mark.asyncio
async def test_long_connection_reconnect_does_not_duplicate(tmp_path):
    calls = []

    async def runner(session_key: str, text: str) -> str:
        calls.append(text)
        return "答复"

    channel = WeComChannel(_config(), runner=runner, state_dir=tmp_path)
    frame = {
        "type": "message", "msg_id": "reconnect-1", "user_id": "zhangsan",
        "chat_type": "single", "text": "断线前消息", "mentions_bot": False,
    }
    first_transport = FakeTransport([frame, {"type": "closing"}])
    connection = WeComLongConnection(channel, lambda: first_transport, sleep=_noop_sleep)
    assert await connection.run_once(max_frames=1) == 1
    assert len(calls) == 1
    assert first_transport.sent[-1]["type"] == "ack"

    # 断线重连后服务端补发同一条消息 → 去重，不重复响应
    second_transport = FakeTransport([frame, {"type": "closing"}])
    connection2 = WeComLongConnection(channel, lambda: second_transport, sleep=_noop_sleep)
    assert await connection2.run_once(max_frames=1) == 1
    assert second_transport.sent[-1]["status"] == "duplicate"
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_heartbeat_roundtrip(tmp_path):
    channel = WeComChannel(_config(), runner=lambda s, t: "x", state_dir=tmp_path)
    transport = FakeTransport([{"type": "ping"}, {"type": "closing"}])
    connection = WeComLongConnection(channel, lambda: transport, sleep=_noop_sleep)
    await connection.run_once(max_frames=1)
    assert any(frame["type"] == "pong" for frame in transport.sent)


async def _noop_sleep(_seconds: float) -> None:
    return None


def test_chunking_and_write_detection():
    segments = chunk_message("a" * 250, max_chars=100)
    assert len(segments) == 3
    assert "".join(segments) == "a" * 250
    assert is_write_task("请创建工单") is True
    assert is_write_task("查询天气") is False
