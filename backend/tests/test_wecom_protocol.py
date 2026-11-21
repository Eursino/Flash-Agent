"""企微智能机器人长连接协议帧单测（复审 MAJOR-01）。

协议事实以企业微信官方仓库 ``WecomTeam/wecom-aibot-python-sdk`` **1.0.1** 为准
（MINOR-10：此前误引第三方移植包 ``wecom-aibot-sdk-python`` 0.1.7）：
``cmd`` + ``headers.req_id`` + ``body``；订阅 ``aibot_subscribe``、心跳 ``ping``、
回调 ``aibot_msg_callback``（消息体在 body）、回包 ``aibot_respond_msg``（原 req_id）。
"""

from __future__ import annotations

import pytest

from runtime.channels.transports import is_official_gateway
from runtime.channels.wecom_protocol import (
    CMD_EVENT_CALLBACK,
    CMD_MSG_CALLBACK,
    CMD_PING,
    CMD_RESPOND,
    CMD_SEND,
    CMD_SUBSCRIBE,
    DEFAULT_BOT_WS_URL,
    Callback,
    CallbackError,
    extract_text,
    frame_req_id,
    generate_req_id,
    heartbeat_frame,
    mentions_bot,
    parse_callback,
    respond_frame,
    send_msg_frame,
    subscribe_frame,
    text_body,
)


def test_subscribe_frame_matches_official_shape():
    frame = subscribe_frame("bot-1", "secret-value", req_id="aibot_subscribe_1")
    assert frame == {
        "cmd": CMD_SUBSCRIBE,
        "headers": {"req_id": "aibot_subscribe_1"},
        "body": {"bot_id": "bot-1", "secret": "secret-value"},
    }


def test_heartbeat_frame_matches_official_shape():
    frame = heartbeat_frame(req_id="ping_1")
    assert frame == {"cmd": CMD_PING, "headers": {"req_id": "ping_1"}}
    assert frame_req_id(frame) == "ping_1"


def test_respond_and_send_frames_match_official_shape():
    reply = respond_frame("aibot_callback_9", text_body("你好"))
    assert reply == {
        "cmd": CMD_RESPOND,
        "headers": {"req_id": "aibot_callback_9"},
        "body": {"msgtype": "text", "text": {"content": "你好"}},
    }
    sent = send_msg_frame("zhangsan", text_body("播报"), req_id="aibot_send_msg_1")
    assert sent == {
        "cmd": CMD_SEND,
        "headers": {"req_id": "aibot_send_msg_1"},
        "body": {"chatid": "zhangsan", "msgtype": "text", "text": {"content": "播报"}},
    }


def test_respond_requires_original_req_id():
    with pytest.raises(CallbackError):
        respond_frame("", text_body("x"))


def test_req_id_is_prefixed_and_unique():
    first = generate_req_id("ping")
    second = generate_req_id("ping")
    assert first.startswith("ping_") and second.startswith("ping_")
    assert first != second


def test_parse_callback_ignores_acks_and_requires_body():
    assert parse_callback({"cmd": CMD_SUBSCRIBE,
                           "headers": {"req_id": "aibot_subscribe_1"},
                           "errcode": 0}) is None
    assert parse_callback({"cmd": CMD_PING, "headers": {"req_id": "ping_1"},
                           "errcode": 0}) is None
    with pytest.raises(CallbackError):
        parse_callback({"cmd": CMD_MSG_CALLBACK, "headers": {}, "body": {}})
    with pytest.raises(CallbackError):
        parse_callback({"cmd": CMD_MSG_CALLBACK,
                        "headers": {"req_id": "r1"}, "body": "not-a-dict"})


def test_parse_callback_reads_default_body_and_event_type():
    callback = parse_callback({
        "cmd": CMD_EVENT_CALLBACK,
        "headers": {"req_id": "aibot_event_1"},
        "body": {"msgtype": "event", "event": {"eventtype": "disconnected_event"}},
    })
    assert isinstance(callback, Callback)
    assert callback.is_event is True
    assert callback.event_type == "disconnected_event"


def test_extract_text_for_real_message_types():
    assert extract_text({"msgtype": "text", "text": {"content": "你好"}}) == "你好"
    assert extract_text({"msgtype": "voice", "voice": {"content": "语音转写"}}) == "语音转写"
    assert extract_text({"msgtype": "image", "image": {"url": "https://x", "aeskey": "k"}}) == "[图片]"
    assert extract_text({"msgtype": "file", "file": {"url": "u", "aeskey": "k",
                                                    "name": "报表.pdf"}}) == "[文件: 报表.pdf]"
    mixed = {
        "msgtype": "mixed",
        "mixed": {"msg_item": [
            {"msgtype": "text", "text": {"content": "看这个"}},
            {"msgtype": "image", "image": {"url": "u", "aeskey": "k"}},
        ]},
    }
    assert extract_text(mixed) == "看这个\n[图片]"


def test_group_message_defaults_to_mentioned_but_explicit_flag_wins():
    assert mentions_bot({"chattype": "group"}) is True
    assert mentions_bot({"chattype": "single"}) is False
    assert mentions_bot({"chattype": "group", "mention": False}) is False


def test_official_gateway_detection():
    assert DEFAULT_BOT_WS_URL == "wss://openws.work.weixin.qq.com"
    assert is_official_gateway("wss://openws.work.weixin.qq.com") is True
    assert is_official_gateway("ws://127.0.0.1:8092/ws") is False
    assert is_official_gateway("https://qyapi.weixin.qq.com/cgi-bin/websocket") is False
