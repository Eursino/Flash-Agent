"""设备控制通道（WSS）：Runtime / Node 主动连接 Console（需求 §7.5）。"""

from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, WebSocket, WebSocketDisconnect, WebSocketException

from console.api.errors import ApiError
from console.control import ControlHub
from console.db.base import begin_immediate
from console.services import runtime_service

logger = logging.getLogger("flashagent.console.control.ws")

router = APIRouter(tags=["control"])

CREDENTIAL_HEADER = "x-device-credential"


def _extract_credential(websocket: WebSocket) -> str:
    raw = websocket.headers.get(CREDENTIAL_HEADER, "")
    if not raw:
        authorization = websocket.headers.get("authorization", "")
        if authorization.lower().startswith("bearer "):
            raw = authorization[7:].strip()
    return raw


def _authenticate(app, device_type: str, credential: str) -> str:  # noqa: ANN001
    db = app.state.session_factory()
    try:
        # C-01/C-02：认证会更新凭证 last_used_at（写事务）→ 先取写闸 + BEGIN IMMEDIATE。
        begin_immediate(db)
        device_id = runtime_service.authenticate_device(db, credential, device_type=device_type)
        db.commit()
        return device_id
    except ApiError:
        db.rollback()
        raise
    finally:
        db.close()


def _mark_offline(app, device_type: str, device_id: str) -> None:  # noqa: ANN001
    db = app.state.session_factory()
    try:
        # C-01/C-02：离线标记是写事务，同样先取写闸。
        begin_immediate(db)
        runtime_service.mark_device_offline(db, device_type=device_type, device_id=device_id)
        db.commit()
    except Exception:  # pragma: no cover
        db.rollback()
        logger.exception("mark offline failed %s/%s", device_type, device_id)
    finally:
        db.close()


@router.websocket("/control/connect/{device_type}")
async def control_connect(websocket: WebSocket, device_type: str) -> None:
    if device_type not in {"node", "runtime"}:
        await websocket.close(code=1008)
        return
    credential = _extract_credential(websocket)
    if not credential:
        raise WebSocketException(code=1008, reason="缺少设备凭证")
    try:
        # C-02：握手鉴权是同步写事务（写闸排队），放到线程里执行，
        # 避免写锁排队期间阻塞事件循环（会连带拖慢所有 HTTP/WS 请求）。
        device_id = await asyncio.to_thread(_authenticate, websocket.app, device_type, credential)
    except ApiError as exc:
        logger.warning("control auth rejected device_type=%s code=%s", device_type, exc.code)
        raise WebSocketException(code=1008, reason=exc.message) from exc

    await websocket.accept()
    hub: ControlHub = websocket.app.state.hub
    connection = await hub.register(device_type, device_id, websocket)
    try:
        while True:
            raw = await websocket.receive_text()
            await hub.handle_raw(connection, raw)
    except WebSocketDisconnect:
        pass
    except Exception:  # pragma: no cover - 连接异常不应拖垮进程
        logger.exception("control loop error %s/%s", device_type, device_id)
    finally:
        await hub.unregister(connection)
        await asyncio.to_thread(_mark_offline, websocket.app, device_type, device_id)
