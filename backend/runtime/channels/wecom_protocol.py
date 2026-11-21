"""企微智能机器人**长连接真实协议**（复审 MAJOR-01）。

本模块是协议事实的唯一落点，依据企业微信官方组织 ``WecomTeam`` 的 Python SDK
``wecom-aibot-python-sdk`` **1.0.1**（`aibot/ws.py` / `aibot/client.py` /
`aibot/types.py`；Node 官方实现 ``@wecom/aibot-node-sdk`` 1.0.6 同构）与官方
「智能机器人 · 长连接」文档整理（MINOR-10：此前误引 ``wecom-aibot-sdk-python`` 0.1.7，
那是第三方移植包，不是官方仓库）：

- **端点**：专用 WebSocket 网关 ``wss://openws.work.weixin.qq.com``（不是
  ``https://qyapi.weixin.qq.com/cgi-bin/websocket``）；
- **帧结构**：``{"cmd": str, "headers": {"req_id": str}, "body": {...}}``；
- **订阅鉴权**：连上后客户端发 ``aibot_subscribe``，``body={"bot_id", "secret"}``，
  服务端用**同一个 req_id** 回 ``errcode``/``errmsg``；``errcode != 0`` 即鉴权失败；
- **心跳**：``cmd="ping"``、``headers.req_id="ping_<ms>"``；服务端同 req_id 回
  ``errcode=0``；连续 2 次未收到 ack 判定链路已死（官方 SDK ``_max_missed_pong = 2``）；
- **消息回调**：服务端推 ``aibot_msg_callback``，**消息体在 ``body`` 里**：
  ``msgid / aibotid / chattype(single|group) / from.userid / chatid / create_time /
  msgtype(text|image|voice|file|mixed) / text.content / voice.content / ...``；
  事件回调用 ``aibot_event_callback``，``body.event.eventtype``（如
  ``disconnected_event`` = 同 bot 新连接把自己踢下线）；
- **回包**：``cmd="aibot_respond_msg"``，``headers.req_id`` 必须是**原回调的 req_id**，
  ``body`` 为回复消息体（``{"msgtype":"text","text":{"content": ...}}``），服务端回 ack；
- **主动发送**：``cmd="aibot_send_msg"``，``body={"chatid": ..., msgtype...}``，
  req_id 由客户端生成。

协议层只做帧构造/解析与错误分类，不依赖 Runtime 的其他模块；``WeComBotTransport``
（``runtime.channels.transports``）在其上实现连接、订阅、心跳与 req_id 关联。
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from typing import Any

#: 官方长连接网关（专用 ws，无需公网回调地址）。
DEFAULT_BOT_WS_URL = "wss://openws.work.weixin.qq.com"
#: 官方网关 host（用于「真实网关必须有密钥」的安全判定）。
OFFICIAL_GATEWAY_HOST = "openws.work.weixin.qq.com"

CMD_SUBSCRIBE = "aibot_subscribe"
CMD_MSG_CALLBACK = "aibot_msg_callback"
CMD_EVENT_CALLBACK = "aibot_event_callback"
CMD_RESPOND = "aibot_respond_msg"
CMD_SEND = "aibot_send_msg"
CMD_PING = "ping"

SUBSCRIBE_REQ_PREFIX = "aibot_subscribe"
PING_REQ_PREFIX = "ping"
SEND_REQ_PREFIX = "aibot_send_msg"

#: 连续未收到 pong 的上限（官方 SDK：2 次即重连）。
MAX_MISSED_PONGS = 2
#: 订阅 ack 等待上限（秒）。
SUBSCRIBE_TIMEOUT_SECONDS = 10.0
#: 回包/发送 ack 等待上限（秒，官方 SDK 5s）。
RESPOND_ACK_TIMEOUT_SECONDS = 5.0

#: 企微错误码：订阅鉴权失败（secret 不在有效范围）。
AUTH_ERROR_CODES = frozenset({40001, 40014, 42001})


class ProtocolError(RuntimeError):
    """协议层错误基类；``code`` 直接映射到通道 ``last_error`` 的可读前缀。"""

    code = "PROTOCOL_ERROR"

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        if code:
            self.code = code


class AuthenticationError(ProtocolError):
    """``aibot_subscribe`` 被拒（bot_id/secret 无效或权限不足）。"""

    code = "AUTHENTICATION_FAILED"


class HeartbeatTimeout(ProtocolError):
    """连续多次未收到心跳 ack：链路视为已死，需重连。"""

    code = "HEARTBEAT_TIMEOUT"


class RespondError(ProtocolError):
    """回包/主动发送的 ack 返回错误或超时。"""

    code = "RESPOND_FAILED"


class CallbackError(ProtocolError):
    """回调帧结构非法（缺少 req_id 或 body）。"""

    code = "CALLBACK_INVALID"


def _now_ms() -> int:
    return int(time.time() * 1000)


def generate_req_id(prefix: str) -> str:
    """生成带前缀的 req_id（对齐官方 SDK ``prefix_<uuid16>``）。

    官方订阅帧用 ``aibot_subscribe_<ms>``；这里追加随机后缀，保证同一毫秒内多次
    重连也不会互相覆盖 ack 关联。
    """
    return f"{prefix}_{_now_ms()}_{uuid.uuid4().hex[:8]}"


def subscribe_frame(bot_id: str, secret: str, *, req_id: str | None = None) -> dict[str, Any]:
    return {
        "cmd": CMD_SUBSCRIBE,
        "headers": {"req_id": req_id or generate_req_id(SUBSCRIBE_REQ_PREFIX)},
        "body": {"bot_id": bot_id, "secret": secret},
    }


def heartbeat_frame(*, req_id: str | None = None) -> dict[str, Any]:
    return {
        "cmd": CMD_PING,
        "headers": {"req_id": req_id or generate_req_id(PING_REQ_PREFIX)},
    }


def respond_frame(req_id: str, body: dict[str, Any]) -> dict[str, Any]:
    if not req_id:
        raise CallbackError("回包必须携带原回调的 req_id")
    return {"cmd": CMD_RESPOND, "headers": {"req_id": req_id}, "body": body}


def send_msg_frame(
    chatid: str, body: dict[str, Any], *, req_id: str | None = None
) -> dict[str, Any]:
    return {
        "cmd": CMD_SEND,
        "headers": {"req_id": req_id or generate_req_id(SEND_REQ_PREFIX)},
        "body": {"chatid": chatid, **body},
    }


def text_body(content: str) -> dict[str, Any]:
    """文本回包体（真实协议要求 ``msgtype`` + 同名对象）。"""
    return {"msgtype": "text", "text": {"content": content}}


def frame_req_id(raw: dict[str, Any]) -> str:
    headers = raw.get("headers")
    if isinstance(headers, dict):
        value = headers.get("req_id")
        if value:
            return str(value)
    value = raw.get("req_id")
    return str(value) if value else ""


def frame_errcode(raw: dict[str, Any]) -> int | None:
    value = raw.get("errcode")
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


@dataclass(slots=True)
class Callback:
    """已解析的服务端回调（消息或事件）。"""

    cmd: str
    req_id: str
    body: dict[str, Any]
    raw: dict[str, Any] = field(default_factory=dict, repr=False)

    @property
    def is_event(self) -> bool:
        return self.cmd == CMD_EVENT_CALLBACK or self.body.get("msgtype") == "event"

    @property
    def event_type(self) -> str:
        event = self.body.get("event")
        if not isinstance(event, dict):
            return ""
        return str(event.get("eventtype") or event.get("event_type") or "")

    @property
    def msgtype(self) -> str:
        return str(self.body.get("msgtype") or "")


def parse_callback(raw: dict[str, Any]) -> Callback | None:
    """把服务端帧解析成回调；ack/心跳等非回调帧返回 ``None``。

    仅 ``aibot_msg_callback`` / ``aibot_event_callback`` 视为回调，其它 cmd（包括
    subscribe/ping/respond 的 ack）由传输层按 req_id 关联，不进入消息链路。
    """
    cmd = str(raw.get("cmd") or "")
    if cmd not in {CMD_MSG_CALLBACK, CMD_EVENT_CALLBACK}:
        return None
    req_id = frame_req_id(raw)
    body = raw.get("body")
    if not req_id:
        raise CallbackError("回调帧缺少 req_id，无法回包关联")
    if not isinstance(body, dict):
        raise CallbackError("回调帧缺少 body")
    return Callback(cmd=cmd, req_id=req_id, body=body, raw=raw)


def extract_text(body: dict[str, Any]) -> str:
    """把真实回调的消息体映射成供 Runner 使用的文本。

    只做「用户实际发送的内容」抽取，不做业务解释：
    - ``text.content`` / ``voice.content``（企微语音已转写）；
    - ``image`` → ``[图片]``；``file`` → ``[文件: name]``；
    - ``mixed.msg_item`` 逐项拼接（文本 + 图片占位）。
    """
    msgtype = str(body.get("msgtype") or "")
    if msgtype == "text":
        info = body.get("text")
        return str((info or {}).get("content") or "") if isinstance(info, dict) else ""
    if msgtype == "voice":
        info = body.get("voice")
        return str((info or {}).get("content") or "") if isinstance(info, dict) else ""
    if msgtype == "image":
        return "[图片]"
    if msgtype == "file":
        info = body.get("file")
        name = str((info or {}).get("name") or "") if isinstance(info, dict) else ""
        return f"[文件: {name}]" if name else "[文件]"
    if msgtype == "mixed":
        info = body.get("mixed")
        items = (info or {}).get("msg_item") if isinstance(info, dict) else None
        parts: list[str] = []
        for item in items or []:
            if not isinstance(item, dict):
                continue
            item_type = str(item.get("msgtype") or "")
            if item_type == "text":
                text_info = item.get("text")
                content = str((text_info or {}).get("content") or "") if isinstance(
                    text_info, dict
                ) else ""
                if content:
                    parts.append(content)
            elif item_type == "image":
                parts.append("[图片]")
        return "\n".join(parts)
    if msgtype == "event":
        return ""
    return f"[{msgtype}]" if msgtype else ""


def mentions_bot(body: dict[str, Any]) -> bool:
    """群聊是否 @ 了机器人。

    真实协议里群消息只在被 @ 时才回调（服务端已过滤），因此默认视为已 @；
    仅当回调体显式带 ``mention=false``（协议级 Mock / 私有网关调试用）才判否。
    这样 ``require_mention`` 在真实环境不会把所有群消息误杀。
    """
    explicit = body.get("mention")
    if isinstance(explicit, bool):
        return explicit
    chat_type = str(body.get("chattype") or "single")
    return chat_type == "group"
