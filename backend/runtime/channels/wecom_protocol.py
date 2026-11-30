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
- **回包（DEF-014 核心）**：``cmd="aibot_respond_msg"``，``headers.req_id`` 必须是
  **原回调的 req_id**，``body.msgtype`` **只能是** :data:`REPLY_MSG_TYPES`
  （``stream`` / ``stream_with_template_card`` / ``template_card`` / 媒体
  ``file|image|voice|video``）。**``msgtype="text"`` 不是合法回包类型** —— 它只用于
  ``aibot_respond_welcome_msg``（欢迎语）；把 text 回给消息回调会被网关以
  ``errcode=40008 invalid message type`` 拒收（真实连线实测，见 DEF-014）。
  普通文本回复 = **流式回复**：``body={"msgtype":"stream","stream":{"id":...,
  "finish":true,"content":...}}``（官方 SDK ``reply_stream`` / Node
  ``StreamReplyBody``）；``id`` 首次生成，结束帧必须 ``finish=true``，单帧
  ``content`` ≤ 20480 字节；
- **主动发送**：``cmd="aibot_send_msg"``，``body={"chatid": ..., msgtype...}``，
  req_id 由客户端生成；``msgtype`` **只能是** :data:`SEND_MSG_TYPES`
  （``markdown`` / ``template_card`` / 媒体），同样没有 ``text``。

出处（逐条可复核）：``wecom-aibot-python-sdk==1.0.1`` ``aibot/types.py:65-93``
（WsCmd）、``aibot/client.py:111-169``（reply / reply_stream）、``:171-186``
（reply_welcome 才是 text）、``:286-302``（send_message 用 markdown/template_card）；
``@wecom/aibot-node-sdk@1.0.6`` ``dist/types/api.d.ts:36,77-119,364-418``
（StreamReplyBody / WelcomeTextReplyBody / SendMsgBody 三个独立联合类型）。

协议层只做帧构造/解析与错误分类，不依赖 Runtime 的其他模块；``WeComBotTransport``
（``runtime.channels.transports``）在其上实现连接、订阅、心跳与 req_id 关联。
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

from shared.protocols.channel_schema import WECOM_OFFICIAL_LONG_CONNECTION_URL

#: 官方长连接网关（专用 ws，无需公网回调地址）。
#: 单一事实源在 ``shared.protocols.channel_schema``（Console 契约 / 创建期默认层同源），
#: 协议层只引用不另写字面量（MINOR-05：默认值不得有第二套硬编码）。
DEFAULT_BOT_WS_URL = WECOM_OFFICIAL_LONG_CONNECTION_URL
#: 官方网关 host（用于「真实网关必须有密钥」的安全判定）。
OFFICIAL_GATEWAY_HOST = urlparse(WECOM_OFFICIAL_LONG_CONNECTION_URL).hostname or ""

CMD_SUBSCRIBE = "aibot_subscribe"
CMD_MSG_CALLBACK = "aibot_msg_callback"
CMD_EVENT_CALLBACK = "aibot_event_callback"
CMD_RESPOND = "aibot_respond_msg"
CMD_RESPOND_UPDATE = "aibot_respond_update_msg"
CMD_RESPOND_WELCOME = "aibot_respond_welcome_msg"
CMD_SEND = "aibot_send_msg"
CMD_PING = "ping"

#: v1.3.1 F3 P1（U1 真机取证）：模板卡片按钮点击事件。
EVENT_TEMPLATE_CARD = "template_card_event"
#: 卡片类型：内联按钮交互卡（U2：无需后台登记 ``template_id``）。
CARD_TYPE_BUTTON_INTERACTION = "button_interaction"
#: ``aibot_respond_update_msg`` 的唯一合法 ``response_type``（U4 取证）。
RESPONSE_TYPE_UPDATE_TEMPLATE_CARD = "update_template_card"
#: 卡片按钮 ``event_key`` → 决策（与 P0 文本指令同一决策入口）。
CARD_ACTION_APPROVE = "approve"
CARD_ACTION_REJECT = "reject"
CARD_ACTIONS = frozenset({CARD_ACTION_APPROVE, CARD_ACTION_REJECT})
#: 企微错误码：更新卡片体与原卡不匹配（U4 反例：text_notice 兜底体 → 40058）。
ERRCODE_INVALID_CARD_UPDATE = 40058

#: ``aibot_respond_msg``（消息回包）允许的 ``msgtype``。**没有 text**：官方把 text
#: 只给欢迎语（``aibot_respond_welcome_msg``）用，回 text 会被网关 40008 拒收。
#: 来源：官方 SDK 1.0.1 ``aibot/client.py:129-258``（stream / template_card /
#: stream_with_template_card）、Node 1.0.6 ``dist/types/api.d.ts:77-119``；
#: 媒体类型 ``file|image|voice|video`` 见同文件 ``:394-418``（主动发送 + 被动回复共用）。
REPLY_MSG_TYPES = frozenset(
    {"stream", "stream_with_template_card", "template_card", "file", "image", "voice", "video"}
)
#: ``aibot_send_msg``（主动发送）允许的 ``msgtype``；同样没有 text。
SEND_MSG_TYPES = frozenset({"markdown", "template_card", "file", "image", "voice", "video"})
#: 欢迎语回包（``aibot_respond_welcome_msg``）允许的 ``msgtype``。
WELCOME_MSG_TYPES = frozenset({"text", "template_card"})
#: 单帧流式内容上限（官方：最长不超过 20480 个字节，必须 utf8）。
STREAM_CONTENT_MAX_BYTES = 20480
#: 企微错误码：消息类型非法（回包 msgtype 不在协议允许集合内）。
ERRCODE_INVALID_MESSAGE_TYPE = 40008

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
    """**欢迎语**回包体（``aibot_respond_welcome_msg`` 专用：``msgtype=text``）。

    DEF-014：``msgtype=text`` **不能**用于 ``aibot_respond_msg``（消息回包），真实网关
    会以 ``errcode=40008 invalid message type`` 拒收。消息回包请改用
    :func:`stream_body`（正式回复）/:func:`markdown_body`（主动发送）。
    """
    return {"msgtype": "text", "text": {"content": content}}


def stream_body(
    content: str, *, stream_id: str | None = None, finish: bool = True
) -> dict[str, Any]:
    """消息回包体（``aibot_respond_msg`` 的正式回复）：``msgtype=stream``。

    官方 SDK 的普通文本回复就是流式回复（``client.py:129-169``）：首次回复生成
    ``stream.id``，结束帧 ``finish=true``；同一 ``id`` 重复回复表示「刷新同一条消息」，
    不同 ``id`` 就是另一条消息（本 Runtime 用「一段一个 stream」表达分段回复，段序即
    消息顺序）。
    """
    if not isinstance(content, str):
        raise ProtocolError("流式回复 content 必须是字符串", code="REPLY_BODY_INVALID")
    encoded = content.encode("utf-8")
    if len(encoded) > STREAM_CONTENT_MAX_BYTES:
        raise ProtocolError(
            f"单帧流式回复超长 {len(encoded)} > {STREAM_CONTENT_MAX_BYTES} 字节",
            code="REPLY_BODY_TOO_LARGE",
        )
    return {
        "msgtype": "stream",
        "stream": {
            "id": stream_id or generate_req_id("stream"),
            "finish": bool(finish),
            "content": content,
        },
    }


def markdown_body(content: str) -> dict[str, Any]:
    """主动发送体（``aibot_send_msg``）：``msgtype=markdown``（官方只允许 markdown/
    template_card/媒体，没有 text —— ``client.py:286-302``）。"""
    return {"msgtype": "markdown", "markdown": {"content": content}}


def template_card_body(card: dict[str, Any]) -> dict[str, Any]:
    """主动发送体（``aibot_send_msg``）：``msgtype=template_card``。

    U2 真机取证：``button_interaction`` 卡片**不需要**管理后台登记 ``template_id``，
    只需 ``card_type/button_list/task_id``（task_id 同 bot 不可重复）。
    """
    return {"msgtype": "template_card", "template_card": dict(card)}


def update_template_card_body(card: dict[str, Any]) -> dict[str, Any]:
    """回包体（``aibot_respond_update_msg``）：更新事件对应的那张卡片。

    U4 反例证伪：更新体必须是**与原卡同类型的完整 ``button_interaction`` 卡片**且
    ``task_id`` 与事件一致；退化成 ``text_notice`` 会被网关 40058 拒收，用户点完
    看不到任何变化。调用方必须传事件回调里原样带回的 ``task_id``。
    """
    if not isinstance(card, dict) or not card:
        raise ProtocolError("更新卡片体必须是非空对象", code="CARD_BODY_INVALID")
    return {
        "response_type": RESPONSE_TYPE_UPDATE_TEMPLATE_CARD,
        "template_card": dict(card),
    }


def template_card_error(card: Any) -> str | None:
    """校验 ``button_interaction`` 卡片体的最小必需字段（返回错误原因，``None``=合法）。

    依据官方文档 ``path/101032`` + U2 真机取证：``card_type`` 必须是
    ``button_interaction``，``main_title.title`` 非空，``button_list`` 非空且每项有
    ``text/style/key``，``task_id`` 为 1~128B 的 ``[A-Za-z0-9_\\-@]``。
    协议层只校验结构（真实网关 40008 的判定面），不做业务解释。
    """
    if not isinstance(card, dict):
        return "card_not_object"
    if str(card.get("card_type") or "") != CARD_TYPE_BUTTON_INTERACTION:
        return "invalid_card_type"
    title = card.get("main_title")
    if not isinstance(title, dict) or not str(title.get("title") or "").strip():
        return "missing_main_title"
    buttons = card.get("button_list")
    if not isinstance(buttons, list) or not buttons:
        return "missing_button_list"
    for button in buttons:
        if not isinstance(button, dict):
            return "invalid_button"
        if not str(button.get("text") or "").strip():
            return "missing_button_text"
        if not str(button.get("key") or "").strip():
            return "missing_button_key"
        if not isinstance(button.get("style"), int):
            return "missing_button_style"
    task_id = str(card.get("task_id") or "")
    if not task_id or len(task_id.encode("utf-8")) > 128:
        return "missing_task_id"
    return None


def update_msg_body_error(body: Any) -> str | None:
    """校验 ``aibot_respond_update_msg`` 的 body（返回错误原因，``None``=合法）。

    U4 真机约束：``response_type=update_template_card`` + 完整同类型卡片体；Mock 与
    Runtime 共用本判定面，避免「手搓更新体 → 40058」再次漏网。
    """
    if not isinstance(body, dict):
        return "update_body_not_object"
    if str(body.get("response_type") or "") != RESPONSE_TYPE_UPDATE_TEMPLATE_CARD:
        return "invalid_response_type"
    card = body.get("template_card")
    card_error = template_card_error(card)
    if card_error is not None:
        return card_error
    return None


def reply_body_error(body: dict[str, Any]) -> str | None:
    """校验回包/发送体是否落在官方协议允许的形态内（返回错误原因，``None`` = 合法）。

    协议层只判**类型与结构**（真实网关 40008 的判定面），不做业务解释：
    - ``msgtype`` 必须在 :data:`REPLY_MSG_TYPES`；
    - ``stream`` 必须是 ``{id: 非空 str, finish: bool, content: str}``；
    - ``template_card`` / ``stream_with_template_card`` 必须带 ``template_card`` 对象。
    """
    if not isinstance(body, dict):
        return "reply_body_not_object"
    msgtype = body.get("msgtype")
    if not isinstance(msgtype, str) or not msgtype:
        return "missing_msgtype"
    if msgtype not in REPLY_MSG_TYPES:
        return f"invalid_message_type:{msgtype}"
    if msgtype in {"stream", "stream_with_template_card"}:
        stream = body.get("stream")
        if not isinstance(stream, dict):
            return "missing_stream"
        if not isinstance(stream.get("id"), str) or not stream["id"]:
            return "missing_stream_id"
        if not isinstance(stream.get("finish"), bool):
            return "missing_stream_finish"
        if not isinstance(stream.get("content"), str):
            return "missing_stream_content"
    if msgtype in {"template_card", "stream_with_template_card"}:
        if not isinstance(body.get("template_card"), dict):
            return "missing_template_card"
    return None


def send_body_error(body: dict[str, Any]) -> str | None:
    """校验主动发送体（``aibot_send_msg``）：``msgtype`` 必须在 :data:`SEND_MSG_TYPES`。"""
    if not isinstance(body, dict):
        return "send_body_not_object"
    msgtype = body.get("msgtype")
    if not isinstance(msgtype, str) or not msgtype:
        return "missing_msgtype"
    if msgtype not in SEND_MSG_TYPES:
        return f"invalid_message_type:{msgtype}"
    return None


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


@dataclass(slots=True)
class CardAction:
    """模板卡片按钮点击事件（U1 真机取证结构）。

    ``body.event.template_card_event.{card_type,event_key,task_id}`` +
    ``body.from.userid`` + ``body.msgid``。``task_id`` 由我方发送时指定
    （= ``approval_id``），平台原样带回，因此「点击即定位审批单」不需要额外映射表。
    """

    card_type: str
    event_key: str
    task_id: str
    user_id: str
    msg_id: str
    chat_type: str = "single"
    chat_id: str = ""
    req_id: str = ""


def parse_card_action(callback: Callback) -> CardAction | None:
    """解析 ``template_card_event`` 回调；非卡片事件/缺字段一律返回 ``None``。

    U1 纠偏：字段**嵌套在** ``body.event.template_card_event`` 下（不是 ``body.task_id``
    / ``body.button_key``）。未知 ``event_key`` 不产生决策（返回 action 由调用方判定），
    但解析层只保证结构完整 —— 未知 key 也返回对象，让调用方能回帧更新卡片告诉用户
    「按钮无效」，而不是静默丢弃一次点击。
    """
    if not callback.is_event or callback.event_type != EVENT_TEMPLATE_CARD:
        return None
    event = callback.body.get("event")
    detail = event.get("template_card_event") if isinstance(event, dict) else None
    if not isinstance(detail, dict):
        return None
    from_info = callback.body.get("from")
    user_id = str((from_info or {}).get("userid") or "") if isinstance(from_info, dict) else ""
    if not user_id:
        user_id = str(callback.body.get("from_userid") or "")
    task_id = str(detail.get("task_id") or "")
    event_key = str(detail.get("event_key") or "")
    if not task_id or not event_key:
        return None
    card_type = str(detail.get("card_type") or "")
    msg_id = str(callback.body.get("msgid") or callback.req_id or "")
    chat_type = str(callback.body.get("chattype") or "single")
    chat_id = str(callback.body.get("chatid") or (user_id if chat_type == "single" else ""))
    return CardAction(
        card_type=card_type,
        event_key=event_key,
        task_id=task_id,
        user_id=user_id or "unknown",
        msg_id=msg_id,
        chat_type=chat_type,
        chat_id=chat_id,
        req_id=callback.req_id,
    )


def extract_text(body: dict[str, Any]) -> str:
    """把真实回调的消息体映射成供 Runner 使用的文本。

    只做「用户实际发送的内容」抽取，不做业务解释：
    - ``text.content`` / ``voice.content``（企微语音已转写）；
    - ``image`` → ``[图片]``；``file`` → ``[文件: name]``；
    - ``mixed.msg_item`` 逐项拼接（文本 + 图片占位）。

    注意：这里的媒体占位符只是**协议层的纯文本**。真正的媒体处理见
    :func:`extract_media_refs` + ``runtime.channels.media.MediaIngestor``（下载/解密/
    落盘后由通道把**工作区路径**写进消息上下文，媒体不再被静默丢弃）。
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


#: 回调 ``msgtype`` 中属于「媒体」的类型（需要下载 + 解密 + 落盘）。
MEDIA_MSG_TYPES = frozenset({"image", "file", "voice", "video"})
#: 当前实现能完整处理的消息类型（其余类型必须**如实回执不支持**，不许静默丢弃）。
SUPPORTED_MSG_TYPES = frozenset({"text", "voice", "image", "file", "video", "mixed", "event"})


def message_type(body: dict[str, Any]) -> str:
    """回调体的消息类型（``msgtype``）；缺失/非法一律返回空串。"""
    value = body.get("msgtype")
    return str(value) if isinstance(value, str) else ""


def _media_ref_from(
    kind: str, info: Any, *, name: str = ""
) -> dict[str, Any]:
    """单个媒体段 → 下载所需字段（官方 SDK：``url`` + ``aeskey``，``file`` 另带 ``name``）。"""
    data = info if isinstance(info, dict) else {}
    display_name = name or str(data.get("name") or data.get("file_name") or "")
    return {
        "kind": kind,
        "url": str(data.get("url") or ""),
        "aeskey": str(data.get("aeskey") or data.get("aes_key") or ""),
        "media_id": str(data.get("media_id") or ""),
        "name": display_name,
    }


def extract_media_refs(body: dict[str, Any]) -> list[dict[str, Any]]:
    """抽出消息体里**需要下载**的媒体引用（图片/文件/语音/视频 + ``mixed`` 逐项）。

    返回纯字典（``kind/url/aeskey/media_id/name``），由通道侧转成
    ``runtime.channels.media.MediaRef`` 并执行下载/解密/落盘 —— 协议层不碰网络、
    不碰磁盘，只做字段解析（图片段的 ``image.url``/``image.aeskey`` 与文件段
    ``file.url``/``file.aeskey``/``file.name`` 同源官方 SDK 示例）。
    """
    msgtype = message_type(body)
    refs: list[dict[str, Any]] = []
    if msgtype in {"image", "file", "voice", "video"}:
        refs.append(_media_ref_from(msgtype, body.get(msgtype)))
        return refs
    if msgtype == "mixed":
        info = body.get("mixed")
        items = info.get("msg_item") if isinstance(info, dict) else None
        for item in items or []:
            if not isinstance(item, dict):
                continue
            item_type = str(item.get("msgtype") or "")
            if item_type in MEDIA_MSG_TYPES:
                refs.append(_media_ref_from(item_type, item.get(item_type)))
    return refs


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
