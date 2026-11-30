"""企微智能机器人**长连接协议级 Mock**（开发/测试用；禁止连接真实企微）。

复审 MAJOR-01 之后，本 Mock **刻意实现真实协议**，而不是自定义协议自洽：

- ``/ws``：先等客户端发 ``aibot_subscribe``（``body={"bot_id","secret"}``），校验通过后用
  **同一个 req_id** 回 ``errcode=0``；bot_id/secret 不对回 ``errcode=40001``；
- ``cmd="ping"`` → 同 req_id 回 ack（可配置 ``silent_ping`` 验证心跳超时判死）；
- ``aibot_msg_callback``：由 ``POST /__mock/push`` 注入，消息体在 ``body``
  （``msgid/aibotid/chattype/from.userid/chatid/create_time/msgtype/text.content``），
  req_id 由 Mock 生成并登记；
- ``aibot_respond_msg``：**req_id 必须是已推送回调的原 req_id**，否则回 ``errcode=40003``
  并记入 ``rejected``；``body`` 必须落在官方允许的**回包类型**内（DEF-014）：
  ``stream`` / ``stream_with_template_card`` / ``template_card`` / 媒体
  ``file|image|voice|video``。**``msgtype=text`` 等非法类型回 ``errcode=40008
  invalid message type``**（真实网关实测码）—— 旧 Mock 放过 text 才让「回包被拒 + 断连」
  的真实缺陷漏网，这里按官方协议证伪；``stream`` 还必须带 ``id/finish/content``；
- ``aibot_send_msg``：主动发送（``body.chatid`` + 消息体），``msgtype`` 只能是
  ``markdown`` / ``template_card`` / 媒体（同样没有 ``text``），非法 → 40008；
- 同 bot_id 第二次订阅：向旧连接推 ``aibot_event_callback`` 的 ``disconnected_event``
  后关闭它（真实企微的互踢行为，用来验证「不重连」）；
- 辅助端点：``/__mock/push`` / ``/__mock/drop`` / ``/__mock/config`` / ``/__mock/outbound`` /
  ``/__mock/state``。

启动：``uvicorn mocks.mock_wecom:app --host 0.0.0.0 --port 8092``
"""

from __future__ import annotations

import asyncio
import time
import uuid
from typing import Any

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import Response

from runtime.channels.wecom_protocol import (
    ERRCODE_INVALID_CARD_UPDATE,
    ERRCODE_INVALID_MESSAGE_TYPE,
    reply_body_error,
    send_body_error,
    update_msg_body_error,
)

app = FastAPI(title="Mock WeCom AI Bot Gateway (aibot long connection)", version="0.2.0")


class Connection:
    __slots__ = ("ws", "bot_id", "subscribed", "lock")

    def __init__(self, ws: WebSocket) -> None:
        self.ws = ws
        self.bot_id = ""
        self.subscribed = False
        self.lock = asyncio.Lock()

    async def send(self, payload: dict[str, Any]) -> None:
        async with self.lock:
            await self.ws.send_json(payload)


def _state() -> Any:
    return app.state


def reset_state() -> None:
    """测试夹具用：清空连接与计数（不影响 Mock 进程本身）。"""
    state = _state()
    state.connections = []
    # 空 bot_id = 开放模式（接受任意 bot_id，测试无需真实凭据）；设置后必须精确匹配。
    state.bot_id = ""
    state.secret = ""  # 空 = 接受任意 secret（测试不用真实凭据）
    state.silent_ping = False
    state.subscribes = 0
    state.heartbeats = 0
    state.replies = []
    state.pending = {}
    #: v1.3.1 F3 P1：卡片事件注入的 req_id 台账 + ``aibot_respond_update_msg`` 记账。
    state.pending_events = {}
    state.card_updates = []
    #: MINOR-3：已用过的卡片 ``task_id``（同 bot 不可重复；刷新/补发必须派生新 id）。
    #: 键 = task_id，值 = 首次投递的 bot_id / req_id / chatid（用于证伪与排查）。
    state.card_task_ids = {}
    state.outbound = []
    state.dropped = 0
    state.kicks = 0
    state.rejected = []
    state.frames = []
    state.errors = []
    #: 登机的加密媒体（name → {ciphertext,size}），供 /__mock/media/{name} 下发。
    state.media = {}


reset_state()


def _req_id(raw: dict[str, Any]) -> str:
    headers = raw.get("headers")
    if isinstance(headers, dict) and headers.get("req_id"):
        return str(headers["req_id"])
    return str(raw.get("req_id") or "")


@app.get("/health")
def health() -> dict:
    return {
        "status": "ok",
        "service": "mock-wecom-aibot",
        "protocol": "aibot_ws",
        "clients": len(_state().connections),
    }


@app.get("/__mock/state")
def state_snapshot() -> dict:
    state = _state()
    return {
        "protocol": "aibot_ws",
        "clients": len([c for c in state.connections if c.subscribed]),
        "connections": len(state.connections),
        "subscribes": state.subscribes,
        "heartbeats": state.heartbeats,
        "replies": list(state.replies),
        "pending": dict(state.pending),
        "pending_events": dict(state.pending_events),
        "card_updates": list(state.card_updates),
        "card_task_ids": dict(state.card_task_ids),
        "outbound": list(state.outbound),
        "dropped": state.dropped,
        "kicks": state.kicks,
        "rejected": list(state.rejected),
        "frames": list(state.frames),
        "errors": list(state.errors),
        "bot_id": state.bot_id,
        "silent_ping": state.silent_ping,
    }


@app.post("/__mock/config")
async def configure(payload: dict[str, Any]) -> dict:
    state = _state()
    if "bot_id" in payload:
        state.bot_id = str(payload.get("bot_id") or "mock-bot")
    if "secret" in payload:
        state.secret = str(payload.get("secret") or "")
    if "silent_ping" in payload:
        state.silent_ping = bool(payload["silent_ping"])
    return {"ok": True, "bot_id": state.bot_id, "silent_ping": state.silent_ping}


@app.post("/__mock/outbound")
async def outbound(payload: dict[str, Any]) -> dict:
    """只出站网关形态（Runtime 配置 ``outbound_url`` 时 POST 到这里）。"""
    state = _state()
    body = {**payload, "gateway": "http", "received_at": int(time.time())}
    state.outbound.append(body)
    return {
        "errcode": 0,
        "errmsg": "ok",
        "msg_id": payload.get("msg_id") or f"mock-out-{len(state.outbound)}",
    }


def _build_message_body(
    *,
    text: str,
    user_id: str,
    chat_type: str,
    chat_id: str,
    msg_id: str,
    mention: bool | None,
    msgtype: str,
    content: dict[str, Any] | None,
) -> dict[str, Any]:
    timestamp = int(time.time())
    body: dict[str, Any] = {
        "msgid": msg_id,
        "aibotid": _state().bot_id or "mock-bot",
        "chattype": chat_type,
        "from": {"userid": user_id},
        "chatid": chat_id or (user_id if chat_type == "single" else ""),
        "create_time": timestamp,
        "msgtype": msgtype,
    }
    if msgtype == "text":
        body["text"] = {"content": text}
    else:
        body[msgtype] = content if isinstance(content, dict) else {}
    if mention is not None:
        body["mention"] = bool(mention)
    return body


async def _deliver(frame: dict[str, Any]) -> int:
    state = _state()
    sent = 0
    for conn in list(state.connections):
        if not conn.subscribed:
            continue
        try:
            await conn.send(frame)
            sent += 1
        except Exception:  # noqa: BLE001
            if conn in state.connections:
                state.connections.remove(conn)
    return sent


@app.post("/__mock/media")
async def media_register(payload: dict[str, Any]) -> dict:
    """登记一个**企微加密媒体文件**（t_fd917460）。

    真实企微回调给的是 ``url`` + ``aeskey``，文件本身是 AES-256-CBC 密文。Mock 按
    同一形态返回密文：测试用 ``plaintext_b64`` + ``aeskey`` 登记后拿到 ``url``，
    再把它塞进 ``image``/``file`` 段的回调体，即可端到端验证「下载 → 解密 → 落盘」。
    """
    import base64 as _b64

    from cryptography.hazmat.primitives import padding as _padding
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    state = _state()
    name = str(payload.get("name") or f"media-{uuid.uuid4().hex[:8]}.bin")
    aeskey = str(payload.get("aeskey") or "")
    plaintext = _b64.b64decode(str(payload.get("plaintext_b64") or ""))
    if not aeskey:
        return {"ok": False, "error": "aeskey required"}
    key = _b64.b64decode(aeskey + "=" * (-len(aeskey) % 4))
    padder = _padding.PKCS7(128).padder()
    padded = padder.update(plaintext) + padder.finalize()
    encryptor = Cipher(algorithms.AES(key), modes.CBC(key[:16])).encryptor()
    ciphertext = encryptor.update(padded) + encryptor.finalize()
    state.media[name] = {"ciphertext": ciphertext, "size": len(ciphertext)}
    return {
        "ok": True,
        "name": name,
        "path": f"/__mock/media/{name}",
        "ciphertext_size": len(ciphertext),
        "plaintext_size": len(plaintext),
    }


@app.get("/__mock/media/{name}")
async def media_download(name: str) -> Response:
    state = _state()
    entry = state.media.get(name)
    if entry is None:
        return Response(content=b"not found", status_code=404)
    return Response(content=entry["ciphertext"], media_type="application/octet-stream")


@app.post("/__mock/push")
async def push(payload: dict[str, Any]) -> dict:
    """注入一条 ``aibot_msg_callback``；``duplicate=N`` 用**不同 req_id、同一 msgid** 重投。"""
    state = _state()
    msg_id = str(payload.get("msg_id") or f"mock-{uuid.uuid4().hex[:12]}")
    msgtype = str(payload.get("msgtype") or "text")
    body = _build_message_body(
        text=str(payload.get("text") or "ping"),
        user_id=str(payload.get("user_id") or "zhangsan"),
        chat_type=str(payload.get("chat_type") or "single"),
        chat_id=str(payload.get("chat_id") or ""),
        msg_id=msg_id,
        mention=payload.get("mention") if isinstance(payload.get("mention"), bool) else None,
        msgtype=msgtype,
        content=payload.get("content") if isinstance(payload.get("content"), dict) else None,
    )
    duplicates = 1 + max(0, int(payload.get("duplicate") or 0))
    req_ids: list[str] = []
    for _ in range(duplicates):
        req_id = f"aibot_callback_{uuid.uuid4().hex[:16]}"
        state.pending[req_id] = {"msgid": msg_id, "chattype": body["chattype"],
                                 "chatid": body["chatid"], "userid": body["from"]["userid"]}
        req_ids.append(req_id)
        await _deliver({
            "cmd": "aibot_msg_callback",
            "headers": {"req_id": req_id},
            "body": body,
        })
    return {"pushed": duplicates, "msgid": msg_id, "req_ids": req_ids,
            "req_id": req_ids[0] if req_ids else ""}


@app.post("/__mock/push_event")
async def push_event(payload: dict[str, Any]) -> dict:
    """注入一条 ``aibot_event_callback`` 的 ``template_card_event``（v1.3.1 F3 P1）。

    镜像 U1 真机取证的真实帧结构（字段嵌套在 ``body.event.template_card_event``）：
    ``push_event(task_id=..., event_key="approve", user_id="ZhuJun")`` 即可模拟人类
    点击卡片按钮。``duplicate=N`` 用**不同 req_id、同一 msgid** 重投，用于幂等证伪。
    ``msgid`` 平台每次点击都不同（U4）：重复点击请不传 msgid 或显式给不同值。
    """
    state = _state()
    task_id = str(payload.get("task_id") or "")
    event_key = str(payload.get("event_key") or "approve")
    user_id = str(payload.get("user_id") or "zhangsan")
    msgid = str(payload.get("msg_id") or f"mockcard-{uuid.uuid4().hex[:12]}")
    chat_type = str(payload.get("chat_type") or "single")
    body: dict[str, Any] = {
        "msgid": msgid,
        "aibotid": state.bot_id or "mock-bot",
        "chattype": chat_type,
        "from": {"userid": user_id},
        "msgtype": "event",
        "create_time": int(time.time()),
        "event": {
            "eventtype": "template_card_event",
            "template_card_event": {
                "card_type": "button_interaction",
                "event_key": event_key,
                "task_id": task_id,
            },
        },
    }
    if chat_type == "group":
        body["chatid"] = str(payload.get("chat_id") or "mock-group")
    duplicates = 1 + max(0, int(payload.get("duplicate") or 0))
    req_ids: list[str] = []
    for _ in range(duplicates):
        req_id = f"aibot_event_{uuid.uuid4().hex[:16]}"
        state.pending_events[req_id] = {
            "msgid": msgid, "task_id": task_id, "event_key": event_key,
            "userid": user_id,
        }
        req_ids.append(req_id)
        await _deliver({
            "cmd": "aibot_event_callback",
            "headers": {"req_id": req_id},
            "body": body,
        })
    return {"pushed": duplicates, "msgid": msgid, "task_id": task_id,
            "req_id": req_ids[0] if req_ids else "", "req_ids": req_ids}


@app.post("/__mock/drop")
async def drop() -> dict:
    """强制断开所有连接（验证断线重连/补发去重）。"""
    state = _state()
    state.dropped += 1
    for conn in list(state.connections):
        try:
            await conn.ws.close(code=1012)
        except Exception:  # noqa: BLE001
            pass
    state.connections.clear()
    return {"dropped": True}


@app.post("/__mock/kick")
async def kick(payload: dict[str, Any] | None = None) -> dict:
    """向指定 bot 的连接推 ``disconnected_event`` 并关闭（真实互踢语义）。"""
    state = _state()
    bot_id = str((payload or {}).get("bot_id") or "")
    kicked = 0
    for conn in list(state.connections):
        if bot_id and conn.bot_id != bot_id:
            continue
        req_id = f"aibot_event_{uuid.uuid4().hex[:16]}"
        try:
            await conn.send({
                "cmd": "aibot_event_callback",
                "headers": {"req_id": req_id},
                "body": {"msgtype": "event", "event": {"eventtype": "disconnected_event"}},
            })
            await conn.ws.close(code=1000)
        except Exception:  # noqa: BLE001
            pass
        if conn in state.connections:
            state.connections.remove(conn)
        kicked += 1
    state.kicks += kicked
    return {"kicked": kicked}


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket) -> None:
    state = _state()
    await websocket.accept()
    conn = Connection(websocket)
    state.connections.append(conn)
    try:
        while True:
            data = await websocket.receive_json()
            if not isinstance(data, dict):
                state.rejected.append({"reason": "non_object_frame"})
                continue
            cmd = str(data.get("cmd") or "")
            headers = data.get("headers")
            header_req_id = (
                str(headers.get("req_id") or "") if isinstance(headers, dict) else ""
            )
            req_id = header_req_id or _req_id(data)
            state.frames.append({
                "cmd": cmd, "req_id": req_id, "header_req_id": bool(header_req_id),
            })
            body: dict[str, Any] = (
                data.get("body") if isinstance(data.get("body"), dict) else {}
            )

            # 真实网关的帧标识在 ``headers.req_id``：只把 req_id 放在顶层、或完全缺省
            # 的实现在这里被证伪（不再容忍字段位置错误）。
            if not header_req_id:
                state.rejected.append({"cmd": cmd, "req_id": req_id,
                                       "reason": "missing_headers_req_id"})
                await conn.send({
                    "cmd": cmd or "unknown",
                    "headers": {"req_id": req_id},
                    "errcode": 40003,
                    "errmsg": "headers.req_id required",
                })
                continue

            if cmd == "aibot_subscribe":
                # 真实订阅帧必须同时携带 bot_id 与 secret（值可为空=开发期开放模式，
                # 但**键**必须在；漏字段的实现会被拒）。
                if "bot_id" not in body or "secret" not in body:
                    state.errors.append("subscribe_missing_credentials")
                    await conn.send({
                        "cmd": "aibot_subscribe",
                        "headers": {"req_id": req_id},
                        "errcode": 40001,
                        "errmsg": "bot_id and secret required",
                    })
                    continue
                expected_secret = state.secret
                # 空 bot_id / 空 secret = 开发期开放模式（不校验值）；设置了值则必须完全匹配
                # （用于验证订阅确实携带了 bot_id/secret）。
                bot_ok = not state.bot_id or body.get("bot_id") == state.bot_id
                secret_ok = (
                    not expected_secret
                    or body.get("secret") == expected_secret
                )
                if not bot_ok or not secret_ok:
                    state.errors.append("subscribe_rejected")
                    await conn.send({
                        "cmd": "aibot_subscribe",
                        "headers": {"req_id": req_id},
                        "errcode": 40001,
                        "errmsg": "invalid bot_id or secret",
                    })
                    continue
                # 同 bot 新连接上线 → 旧连接收 disconnected_event 后被关闭（真实互踢）。
                conn.bot_id = str(body.get("bot_id") or "")
                for other in list(state.connections):
                    if other is conn or not other.subscribed or other.bot_id != conn.bot_id:
                        continue
                    state.kicks += 1
                    try:
                        await other.send({
                            "cmd": "aibot_event_callback",
                            "headers": {"req_id": f"aibot_event_{uuid.uuid4().hex[:16]}"},
                            "body": {"msgtype": "event",
                                     "event": {"eventtype": "disconnected_event"}},
                        })
                        await other.ws.close(code=1000)
                    except Exception:  # noqa: BLE001
                        pass
                    if other in state.connections:
                        state.connections.remove(other)
                conn.bot_id = str(body.get("bot_id") or "")
                conn.subscribed = True
                state.subscribes += 1
                await conn.send({
                    "cmd": "aibot_subscribe",
                    "headers": {"req_id": req_id},
                    "errcode": 0,
                    "errmsg": "ok",
                })
                continue

            if not conn.subscribed:
                state.rejected.append({"cmd": cmd, "req_id": req_id,
                                       "reason": "not_subscribed"})
                continue

            if cmd == "ping":
                state.heartbeats += 1
                if not state.silent_ping:
                    await conn.send({
                        "cmd": "ping",
                        "headers": {"req_id": req_id},
                        "errcode": 0,
                        "errmsg": "ok",
                    })
                continue

            if cmd == "aibot_respond_update_msg":
                # v1.3.1 F3 P1：镜像 U4 真机的卡片更新语义。
                pending_event = state.pending_events.get(req_id)
                if pending_event is None:
                    state.rejected.append({"cmd": cmd, "req_id": req_id,
                                           "reason": "unknown_event_req_id"})
                    await conn.send({
                        "cmd": "aibot_respond_update_msg",
                        "headers": {"req_id": req_id},
                        "errcode": 40003,
                        "errmsg": "unknown req_id (must echo card event req_id)",
                    })
                    continue
                body_error = update_msg_body_error(body)
                card = body.get("template_card") if isinstance(body, dict) else None
                task_id = str((card or {}).get("task_id") or "")
                if body_error is None and task_id != pending_event.get("task_id"):
                    # U4 反例：更新体 task_id 与事件不一致 → 40058。
                    body_error = "task_id_mismatch"
                if body_error is not None:
                    state.rejected.append({"cmd": cmd, "req_id": req_id,
                                           "reason": body_error})
                    await conn.send({
                        "cmd": "aibot_respond_update_msg",
                        "headers": {"req_id": req_id},
                        "errcode": ERRCODE_INVALID_CARD_UPDATE,
                        "errmsg": f"invalid template card update ({body_error})",
                    })
                    continue
                title = (card.get("main_title") or {}) if isinstance(card, dict) else {}
                state.card_updates.append({
                    "req_id": req_id,
                    "task_id": task_id,
                    "msgid": pending_event.get("msgid"),
                    "userid": pending_event.get("userid"),
                    "card_type": card.get("card_type") if isinstance(card, dict) else None,
                    "title": title.get("title"),
                    "sub_title_text": card.get("sub_title_text") if isinstance(card, dict) else None,
                    "card": card,
                    "bot_id": conn.bot_id,
                    "received_at": int(time.time()),
                })
                await conn.send({
                    "cmd": "aibot_respond_update_msg",
                    "headers": {"req_id": req_id},
                    "errcode": 0,
                    "errmsg": "ok",
                })
                continue

            if cmd == "aibot_respond_msg":
                pending = state.pending.get(req_id)
                if pending is None:
                    # req_id 关联错误：真实网关不会接受，Mock 必须证伪。
                    state.rejected.append({"cmd": cmd, "req_id": req_id,
                                           "reason": "unknown_req_id"})
                    await conn.send({
                        "cmd": "aibot_respond_msg",
                        "headers": {"req_id": req_id},
                        "errcode": 40003,
                        "errmsg": "unknown req_id (must echo callback req_id)",
                    })
                    continue
                text = ""
                # DEF-014：回包类型必须是官方允许的回包 msgtype（stream/template_card/
                # 媒体…），text 等非法类型 → 40008 invalid message type（真实网关同码）。
                body_error = reply_body_error(body)
                if body_error is not None:
                    state.rejected.append({"cmd": cmd, "req_id": req_id,
                                           "reason": body_error})
                    await conn.send({
                        "cmd": "aibot_respond_msg",
                        "headers": {"req_id": req_id},
                        "errcode": ERRCODE_INVALID_MESSAGE_TYPE,
                        "errmsg": f"invalid message type ({body_error})",
                    })
                    continue
                stream = body.get("stream")
                if isinstance(stream, dict):
                    text = str(stream.get("content") or "")
                elif isinstance(body.get("markdown"), dict):
                    text = str(body["markdown"].get("content") or "")
                state.replies.append({
                    "req_id": req_id,
                    "msgid": pending.get("msgid"),
                    "msgtype": body.get("msgtype"),
                    "text": text,
                    "body": body,
                    "bot_id": conn.bot_id,
                })
                await conn.send({
                    "cmd": "aibot_respond_msg",
                    "headers": {"req_id": req_id},
                    "errcode": 0,
                    "errmsg": "ok",
                })
                continue

            if cmd == "aibot_send_msg":
                if not body.get("chatid"):
                    state.rejected.append({"cmd": cmd, "reason": "missing_chatid"})
                    await conn.send({
                        "cmd": "aibot_send_msg",
                        "headers": {"req_id": req_id},
                        "errcode": 40000,
                        "errmsg": "chatid required",
                    })
                    continue
                # DEF-014：主动发送同样只能 markdown/template_card/媒体（没有 text）。
                send_error = send_body_error(body)
                if send_error is not None:
                    state.rejected.append({"cmd": cmd, "req_id": req_id,
                                           "reason": send_error})
                    await conn.send({
                        "cmd": "aibot_send_msg",
                        "headers": {"req_id": req_id},
                        "errcode": ERRCODE_INVALID_MESSAGE_TYPE,
                        "errmsg": f"invalid message type ({send_error})",
                    })
                    continue
                # MINOR-3：``task_id`` 同 bot **不可重复**（官方 path/101032；真机
                # U1–U4 未覆盖「同 task_id 二次 send_msg」这一组，旧 Mock 也不校验）。
                # 这里按真机语义证伪：新卡片消息复用已投递过的 task_id → 40058。
                card = body.get("template_card")
                task_id = str((card or {}).get("task_id") or "") if isinstance(card, dict) else ""
                if task_id:
                    previous = state.card_task_ids.get(task_id)
                    if previous is not None and previous.get("bot_id") == conn.bot_id:
                        state.rejected.append({
                            "cmd": cmd, "req_id": req_id,
                            "reason": "duplicate_task_id", "task_id": task_id,
                        })
                        await conn.send({
                            "cmd": "aibot_send_msg",
                            "headers": {"req_id": req_id},
                            "errcode": ERRCODE_INVALID_CARD_UPDATE,
                            "errmsg": f"duplicate task_id ({task_id})",
                        })
                        continue
                    state.card_task_ids[task_id] = {
                        "bot_id": conn.bot_id, "req_id": req_id,
                        "chatid": body.get("chatid"), "received_at": int(time.time()),
                    }
                state.outbound.append({
                    "gateway": "ws",
                    "req_id": req_id,
                    "bot_id": conn.bot_id,
                    "chatid": body.get("chatid"),
                    "body": body,
                    "received_at": int(time.time()),
                })
                await conn.send({
                    "cmd": "aibot_send_msg",
                    "headers": {"req_id": req_id},
                    "errcode": 0,
                    "errmsg": "ok",
                })
                continue

            state.rejected.append({"cmd": cmd, "req_id": req_id, "reason": "unknown_cmd"})
    except WebSocketDisconnect:
        pass
    except Exception as exc:  # noqa: BLE001 - Mock 不因单连接异常退出
        state.errors.append(f"{type(exc).__name__}: {str(exc)[:120]}")
    finally:
        if conn in state.connections:
            state.connections.remove(conn)
