"""Mock 企业微信长连接服务（开发/测试用；禁止连接真实企微）。

启动：
    uvicorn mocks.mock_wecom:app --host 0.0.0.0 --port 8092

能力：
- ``/ws``：模拟智能机器人长连接（握手 hello → 推送 message 帧 → 客户端 ack）；
- ``POST /__mock/push``：向连接中注入一条消息（可指定 ``duplicate`` 重复投递）；
- ``POST /__mock/drop``：强制断开所有连接（验证断线重连/补发去重）；
- ``POST /__mock/outbound``：模拟出站发送网关（接收 Runtime 的 HTTP 出站，记录在案）；
- ``GET /__mock/state``：连接数、已推送/已确认消息、收到的回复分段、出站记录与心跳。

协议字段与 ``runtime.channels.wecom`` 对齐；真实 SDK 验证留到部署后测试阶段。
"""

from __future__ import annotations

import asyncio
import time
import uuid
from typing import Any

from fastapi import FastAPI, WebSocket, WebSocketDisconnect

app = FastAPI(title="Mock WeCom Long Connection", version="0.1.0")
app.state.clients: list[WebSocket] = []
app.state.acked: dict[str, dict[str, Any]] = {}
app.state.queue: list[dict[str, Any]] = []
app.state.dropped = 0
#: 出站记录（HTTP 出站与长连接 outbound 帧共用一份，便于断言）
app.state.outbound: list[dict[str, Any]] = []
app.state.heartbeats = 0


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "service": "mock-wecom", "clients": len(app.state.clients)}


@app.get("/__mock/state")
def state() -> dict:
    return {
        "clients": len(app.state.clients),
        "queued": len(app.state.queue),
        "acked": app.state.acked,
        "outbound": app.state.outbound,
        "heartbeats": app.state.heartbeats,
        "dropped": app.state.dropped,
    }


@app.post("/__mock/outbound")
async def outbound(payload: dict[str, Any]) -> dict:
    """模拟企微出站发送网关：记录消息并返回 msg_id（不做真实鉴权，仅开发/测试用）。"""
    record = {**payload, "received_at": int(time.time()), "gateway": "http"}
    app.state.outbound.append(record)
    return {"errcode": 0, "errmsg": "ok", "msg_id": payload.get("msg_id") or f"mock-out-{len(app.state.outbound)}"}


def _message_payload(
    *,
    text: str,
    user_id: str = "zhangsan",
    chat_type: str = "single",
    chat_id: str = "",
    mentions_bot: bool = False,
    msg_id: str | None = None,
) -> dict[str, Any]:
    return {
        "type": "message",
        "msg_id": msg_id or f"mock-{uuid.uuid4().hex[:12]}",
        "user_id": user_id,
        "chat_type": chat_type,
        "chat_id": chat_id,
        "text": text,
        "mentions_bot": mentions_bot,
        "timestamp": str(int(time.time())),
    }


@app.post("/__mock/push")
async def push(payload: dict[str, Any]) -> dict:
    frame = _message_payload(
        text=str(payload.get("text") or "ping"),
        user_id=str(payload.get("user_id") or "zhangsan"),
        chat_type=str(payload.get("chat_type") or "single"),
        chat_id=str(payload.get("chat_id") or ""),
        mentions_bot=bool(payload.get("mentions_bot", False)),
        msg_id=payload.get("msg_id"),
    )
    duplicates = 1 + max(0, int(payload.get("duplicate", 0)))
    for _ in range(duplicates):
        app.state.queue.append(frame)
    await _flush()
    return {"pushed": duplicates, "msg_id": frame["msg_id"]}


@app.post("/__mock/drop")
async def drop() -> dict:
    app.state.dropped += 1
    for client in list(app.state.clients):
        try:
            await client.close(code=1012)
        except Exception:
            pass
    app.state.clients.clear()
    return {"dropped": True}


async def _flush() -> None:
    while app.state.queue and app.state.clients:
        frame = app.state.queue.pop(0)
        for client in list(app.state.clients):
            try:
                await client.send_json(frame)
            except Exception:
                app.state.clients.remove(client)


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket) -> None:
    await websocket.accept()
    app.state.clients.append(websocket)
    await websocket.send_json({
        "type": "hello", "bot_id": "mock-bot", "server_time": int(time.time()),
    })
    await _flush()
    try:
        while True:
            try:
                data = await asyncio.wait_for(websocket.receive_json(), timeout=15)
            except asyncio.TimeoutError:
                await websocket.send_json({"type": "ping"})
                continue
            if data.get("type") == "ack":
                app.state.acked[data.get("msg_id", "")] = data
            elif data.get("type") == "outbound":
                # 长连接形态的出站（outbound_url 未配置时 Runtime 走回帧）
                app.state.outbound.append({**data, "gateway": "ws"})
            elif data.get("type") == "ping":
                app.state.heartbeats += 1
                await websocket.send_json({"type": "pong"})
    except WebSocketDisconnect:
        pass
    finally:
        if websocket in app.state.clients:
            app.state.clients.remove(websocket)
