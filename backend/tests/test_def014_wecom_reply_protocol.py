"""DEF-014（P1，真实连线实测）：企微回包被拒 errcode=40008 + 回包失败断连。

真实证据（测试服务器 runtime 日志）::

    channel qa-test-wecom disconnected error=RESPOND_REJECTED: 回包 ack 失败
    errcode=40008 errmsg=invalid message type

根因（官方协议，逐条可复核）：

- 消息回调 ``aibot_msg_callback`` 的**正式回复**类型是 ``stream``
  （``wecom-aibot-python-sdk==1.0.1`` ``aibot/client.py:129-169`` reply_stream；
  ``@wecom/aibot-node-sdk@1.0.6`` ``dist/types/api.d.ts:77-91`` StreamReplyBody）；
  ``msgtype="text"`` **只属于欢迎语** ``aibot_respond_welcome_msg``
  （``client.py:171-186`` / ``api.d.ts:93-99`` WelcomeTextReplyBody）。
  旧实现把 text 回给消息回调 → 网关 40008 invalid message type。
- 旧 Mock 接受 text（mock 镜像失真），所以缺陷漏网；
- 旧 ``WeComLongConnection._respond`` 把「回包被拒」当链路失败 → ``break`` → 断开
  长连接（``run_once`` 返回 → manager 走退避重连，日志表现为 disconnected）。

本文件守住三条：①官方 stream 回包被接受；②非法回包类型被 Mock 以 40008 拒绝
（变异验证：把 ``_respond`` 换回 text 必须失败）；③回包被拒不切断长连接。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest

from runtime.channels import wecom as wecom_module
from runtime.channels.transports import WeComBotTransport
from runtime.channels.wecom import WeComChannel, WeComLongConnection
from runtime.channels.wecom_protocol import (
    Callback,
    RespondError,
    stream_body,
    text_body,
)
from tests.test_wecom_runtime_wiring import (
    MockWeComServer,
    channel_config,
    make_manager,
    wait_for,
)


@pytest.fixture()
def wecom_server():
    with MockWeComServer() as server:
        yield server


def _channel_config_for_loop():
    """最小可取用的通道配置（只服务本文件的连接循环用例）。"""
    from runtime.channels.wecom import WeComConfig

    return WeComConfig(
        bot_id="bot-1", runtime_id="rt-wecom", name="wecom-main",
        allowed_users=["zhangsan"], require_mention=False, ack_message="",
        max_segment_chars=120, write_approval_required=False,
        dedupe_ttl_seconds=300, reconnect_max_seconds=1.0, heartbeat_seconds=5.0,
        long_connection_url="ws://127.0.0.1:9/ws", secret_env="",
    )


async def _connect(server: MockWeComServer) -> WeComBotTransport:
    transport = WeComBotTransport(
        server.ws_url, bot_id="bot-1", secret="dev-secret", heartbeat_seconds=1.0,
    )
    await transport.connect()
    return transport


# ---------------------------------------------------------------------------
# ① 官方 stream 回包被 Mock（=真实网关协议面）接受
# ---------------------------------------------------------------------------
async def test_official_stream_reply_is_accepted(wecom_server):
    transport = await _connect(wecom_server)
    try:
        pushed = wecom_server.push(text="你好", user_id="zhangsan", msg_id="d14-ok-1")
        callback = await asyncio.wait_for(transport.recv(), timeout=5)
        assert callback.req_id == pushed["req_id"]
        ack = await transport.respond(callback.req_id, stream_body("收到"))
        assert ack.get("errcode") == 0
    finally:
        await transport.close()

    state = wecom_server.state()
    assert state["rejected"] == []
    reply = state["replies"][-1]
    assert reply["msgtype"] == "stream"
    assert reply["text"] == "收到"
    assert reply["body"]["stream"]["finish"] is True
    assert reply["body"]["stream"]["id"]


# ---------------------------------------------------------------------------
# ② 非法回包类型（text）被 Mock 以 40008 拒绝 —— 变异验证的判定面
# ---------------------------------------------------------------------------
async def test_mock_rejects_text_reply_with_40008(wecom_server):
    """旧实现发的 ``msgtype=text`` 必须被拒（真实网关同码 40008）。"""
    transport = await _connect(wecom_server)
    try:
        pushed = wecom_server.push(text="类型校验", user_id="zhangsan", msg_id="d14-mut-1")
        callback = await asyncio.wait_for(transport.recv(), timeout=5)
        assert callback.req_id == pushed["req_id"]
        with pytest.raises(RespondError) as excinfo:
            await transport.respond(callback.req_id, text_body("你好"))
        assert getattr(excinfo.value, "code", "") == "RESPOND_REJECTED"
        assert "40008" in str(excinfo.value), str(excinfo.value)
    finally:
        await transport.close()

    state = wecom_server.state()
    assert state["replies"] == []
    assert state["rejected"][-1]["reason"] == "invalid_message_type:text"


async def test_mock_rejects_stream_reply_missing_finish(wecom_server):
    """stream 结构不完整（缺 finish）同样 40008：Mock 校验的是官方结构，不只是类型。"""
    transport = await _connect(wecom_server)
    try:
        pushed = wecom_server.push(text="结构", user_id="zhangsan", msg_id="d14-mut-2")
        callback = await asyncio.wait_for(transport.recv(), timeout=5)
        with pytest.raises(RespondError):
            await transport.respond(
                callback.req_id,
                {"msgtype": "stream", "stream": {"id": "s-1", "content": "缺 finish"}},
            )
    finally:
        await transport.close()
    assert wecom_server.state()["rejected"][-1]["reason"] == "missing_stream_finish"


# ---------------------------------------------------------------------------
# ③ 回包被拒不断开长连接（含 manager 级：状态仍 connected / 不重连 / 后续消息照常处理）
# ---------------------------------------------------------------------------
class _RejectOnceTransport:
    """第一次回包被网关拒收、之后正常的传输假实现（只用来隔离 ack 层失败）。"""

    def __init__(self, callbacks: list[Callback]) -> None:
        self.callbacks = list(callbacks)
        self.responses: list[tuple[str, dict[str, Any]]] = []
        self.connected = False
        self.kicked = False
        self.failures = 1

    async def connect(self) -> None:
        self.connected = True

    async def recv(self) -> Callback:
        if not self.callbacks:
            raise ConnectionError("connection_closed")
        return self.callbacks.pop(0)

    async def heartbeat(self) -> None:
        return None

    async def respond(self, req_id: str, body: dict[str, Any]) -> dict[str, Any]:
        if self.failures:
            self.failures -= 1
            raise RespondError("回包 ack 失败 errcode=40008 errmsg=invalid message type",
                               code="RESPOND_REJECTED")
        self.responses.append((req_id, body))
        return {"errcode": 0}

    async def send_message(self, chatid: str, body: dict[str, Any]) -> dict[str, Any]:
        return {"errcode": 0}

    async def close(self) -> None:
        self.connected = False


def _callback(req_id: str, msg_id: str) -> Callback:
    return Callback(
        cmd="aibot_msg_callback",
        req_id=req_id,
        body={
            "msgid": msg_id, "chattype": "single", "from": {"userid": "zhangsan"},
            "chatid": "zhangsan", "create_time": int(time.time()),
            "msgtype": "text", "text": {"content": "hi"},
        },
    )


async def test_respond_rejection_keeps_long_connection_alive(tmp_path):
    """一条回包被拒 → 记录 + 计数，**不退出收发循环**（第二条消息照常处理）。"""
    handled: list[str] = []

    async def runner(session_key: str, text: str) -> str:
        handled.append(text)
        return "答复"

    channel = WeComChannel(
        _channel_config_for_loop(), runner=runner, state_dir=tmp_path,
    )
    transport = _RejectOnceTransport([
        _callback("aibot_callback_1", "d14-keep-1"),
        _callback("aibot_callback_2", "d14-keep-2"),
    ])
    connection = WeComLongConnection(
        channel, lambda: transport, sleep=_noop_sleep, heartbeat_seconds=5,
    )
    # max_frames=2：若第一次回包被拒就 break，这里只能拿到 1
    assert await connection.run_once(max_frames=2) == 2
    assert handled == ["hi", "hi"], "回包被拒后必须继续处理后续回调（不断连）"
    assert connection.respond_failures == 1
    assert "RESPOND_REJECTED" in (connection.last_respond_error or "")
    assert "40008" in (connection.last_respond_error or "")
    # 第二次回包正常发出 → 只有 1 帧成功
    assert len(transport.responses) == 1


async def test_manager_stays_connected_after_rejected_reply(tmp_path, wecom_server, monkeypatch):
    """manager 级：回包被网关 40008 拒收后状态仍 connected、不重连、后续消息照常处理。"""
    calls: list[str] = []

    async def runner(session_key: str, text: str) -> str:
        calls.append(text)
        return f"答复:{text}"

    # 变异：把正式回复换回真实网关不接受的 text（等价于 DEF-014 的旧实现）
    monkeypatch.setattr(wecom_module, "stream_body", text_body)

    manager = make_manager(tmp_path, runner=runner)
    try:
        await manager.apply_config(channel_config(long_connection_url=wecom_server.ws_url))
        await wait_for(lambda: manager.state("wecom-main")["connected"], label="连接")
        wecom_server.push(text="第一条", user_id="zhangsan", msg_id="d14-mgr-1")
        await wait_for(lambda: manager.state("wecom-main")["respond_failures"] >= 1,
                       label="回包失败计数")
        state = manager.state("wecom-main")
        assert state["connected"] is True, state
        assert state["status"] == "connected", state
        assert state["reconnects"] == 0, state
        assert "RESPOND_REJECTED" in (state["last_respond_error"] or "")

        # 长连接仍在：第二条消息照样被处理并按原 req_id 回包（仍被拒，但通道不断）
        wecom_server.push(text="第二条", user_id="zhangsan", msg_id="d14-mgr-2")
        await wait_for(lambda: len(calls) >= 2, label="第二条消息被处理")
        assert manager.state("wecom-main")["connected"] is True
        assert manager.state("wecom-main")["reconnects"] == 0
    finally:
        await manager.aclose()

    state = wecom_server.state()
    assert [item["reason"] for item in state["rejected"]] == [
        "invalid_message_type:text", "invalid_message_type:text",
    ]
    assert state["replies"] == []


async def test_manager_keeps_replying_with_official_stream(tmp_path, wecom_server):
    """修复态（不变异）：两条消息都拿到官方 stream 回包，通道零重连。"""
    calls: list[str] = []

    async def runner(session_key: str, text: str) -> str:
        calls.append(text)
        return "答复"

    manager = make_manager(tmp_path, runner=runner)
    try:
        await manager.apply_config(channel_config(long_connection_url=wecom_server.ws_url))
        await wait_for(lambda: manager.state("wecom-main")["connected"], label="连接")
        wecom_server.push(text="第一条", user_id="zhangsan", msg_id="d14-ok-mgr-1")
        wecom_server.push(text="第二条", user_id="zhangsan", msg_id="d14-ok-mgr-2")
        await wait_for(lambda: len(wecom_server.state()["replies"]) >= 2, label="两条回包")
        state = manager.state("wecom-main")
        assert state["respond_failures"] == 0
        assert state["reconnects"] == 0
        assert state["connected"] is True
    finally:
        await manager.aclose()
    replies = wecom_server.state()["replies"]
    assert {item["msgtype"] for item in replies} == {"stream"}
    assert wecom_server.state()["rejected"] == []


async def _noop_sleep(_seconds: float) -> None:
    return None
