"""企微长连接传输层（真实协议，复审 MAJOR-01）。

:class:`WeComBotTransport` 实现企业微信**智能机器人长连接真实协议**：连接专用 ws 网关 →
``aibot_subscribe``（bot_id+secret）→ 心跳 ``ping`` → 收 ``aibot_msg_callback``（消息体在
``body``）→ 用**原回调 req_id** 回 ``aibot_respond_msg``。协议细节集中在
:mod:`runtime.channels.wecom_protocol`，本模块只负责连接/关联/错误分类：

- req_id 关联：订阅 ack、心跳 ack、回包 ack 都由后台接收泵按 req_id 唤醒等待者；
  回调进入队列交给上层消息链路，不会被 ack 干扰；
- 心跳：连续 ``MAX_MISSED_PONGS`` 次没收到 pong 即判定链路已死（抛 ``HeartbeatTimeout``，
  上层断线重连）；服务端 ack 一到立即清零；
- 被踢：``aibot_event_callback`` 的 ``disconnected_event``（同 bot 新连接上线）置
  ``kicked=True``，上层**不再重连**，避免两个实例互踢的重连风暴；
- 安全：secret 只出现在订阅帧的 ``body``（协议要求），绝不写日志/快照。

:class:`HttpOutbound` 保留为「只出站」网关形态（``outbound_url``），与长连接回帧二选一。
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any
from urllib.parse import urlparse

from runtime.channels.wecom_protocol import (
    CMD_EVENT_CALLBACK,
    CMD_RESPOND_UPDATE,
    DEFAULT_BOT_WS_URL,
    MAX_MISSED_PONGS,
    OFFICIAL_GATEWAY_HOST,
    PING_REQ_PREFIX,
    RESPOND_ACK_TIMEOUT_SECONDS,
    SUBSCRIBE_REQ_PREFIX,
    SUBSCRIBE_TIMEOUT_SECONDS,
    AuthenticationError,
    Callback,
    CallbackError,
    HeartbeatTimeout,
    ProtocolError,
    RespondError,
    frame_errcode,
    frame_req_id,
    generate_req_id,
    heartbeat_frame,
    parse_callback,
    respond_frame,
    send_msg_frame,
    subscribe_frame,
    update_msg_body_error,
)

logger = logging.getLogger("flashagent.runtime.channels.transport")

try:  # websockets >= 13
    from websockets.asyncio.client import connect as ws_connect
    from websockets.exceptions import ConnectionClosed
except ImportError:  # pragma: no cover - 兼容旧版本
    from websockets.legacy.client import connect as ws_connect  # type: ignore[no-redef]
    from websockets.exceptions import ConnectionClosed  # type: ignore[no-redef]


def is_official_gateway(url: str) -> bool:
    """URL 是否指向企微官方长连接网关（用于「真实网关必须有密钥」的 fail-closed）。"""
    try:
        host = urlparse(url).hostname or ""
    except ValueError:
        return False
    return host == OFFICIAL_GATEWAY_HOST


class _LinkDown:
    """接收泵内部信号：链路已断开（``recv()`` 收到即抛 ``ConnectionError``）。"""

    __slots__ = ("reason",)

    def __init__(self, reason: str) -> None:
        self.reason = reason


class _Kicked:
    """接收泵内部信号：被同 bot 的新连接踢下线。"""

    __slots__ = ()


class WeComBotTransport:
    """企微智能机器人长连接传输（订阅式，实现 ``LongConnectionTransport``）。"""

    def __init__(
        self,
        url: str = DEFAULT_BOT_WS_URL,
        *,
        bot_id: str,
        secret: str,
        open_timeout: float = 10.0,
        heartbeat_seconds: float = 15.0,
        respond_timeout: float = RESPOND_ACK_TIMEOUT_SECONDS,
        heartbeat_timeout: float | None = None,
        subscribe_timeout: float = SUBSCRIBE_TIMEOUT_SECONDS,
        max_size: int = 8 * 1024 * 1024,
    ) -> None:
        self.url = url or DEFAULT_BOT_WS_URL
        self.bot_id = bot_id
        self._secret = secret
        self.open_timeout = open_timeout
        self.heartbeat_seconds = heartbeat_seconds
        self.respond_timeout = respond_timeout
        # 心跳 ack 等待不应超过一个心跳周期，否则丢 ack 的发现会被拖慢。
        self.heartbeat_timeout = heartbeat_timeout or min(respond_timeout, heartbeat_seconds)
        self.subscribe_timeout = subscribe_timeout
        self.max_size = max_size

        self._ws: Any = None
        self._pump_task: asyncio.Task[None] | None = None
        self._callbacks: asyncio.Queue[Callback | _LinkDown | _Kicked] = asyncio.Queue()
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._send_lock = asyncio.Lock()
        self._closed = False

        self.connected = False
        self.subscribed = False
        self.kicked = False
        self.last_error: str | None = None
        self.subscription_acks = 0
        self.pongs = 0
        self._missed_pongs = 0

    # ------------------------------------------------------------------ 连接
    async def connect(self) -> None:
        """建立 ws 连接并完成 ``aibot_subscribe`` 鉴权（失败抛 ``AuthenticationError``）。"""
        self._closed = False
        self.kicked = False
        try:
            self._ws = await ws_connect(
                self.url,
                open_timeout=self.open_timeout,
                # 心跳由本层按协议显式发送（cmd=ping），关闭库内置 ping
                ping_interval=None,
                max_size=self.max_size,
            )
        except Exception as exc:  # noqa: BLE001 - 连接失败交由上层退避
            self.last_error = f"{type(exc).__name__}: {str(exc)[:120]}"
            raise
        self._pump_task = asyncio.create_task(self._pump(), name="wecom-bot-recv")
        req_id = generate_req_id(SUBSCRIBE_REQ_PREFIX)
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[req_id] = future
        try:
            await self._send_raw(subscribe_frame(self.bot_id, self._secret, req_id=req_id))
            try:
                ack = await asyncio.wait_for(future, timeout=self.subscribe_timeout)
            except asyncio.TimeoutError as exc:
                raise AuthenticationError("aibot_subscribe 等待 ack 超时") from exc
        except Exception:
            await self.close()
            raise
        finally:
            self._pending.pop(req_id, None)
        code = frame_errcode(ack)
        if code is not None and code != 0:
            self.last_error = f"AUTH_ERROR:{code}"
            raise AuthenticationError(
                f"aibot_subscribe 被拒 errcode={code} errmsg={ack.get('errmsg') or ''}",
                code="AUTHENTICATION_FAILED",
            )
        self.subscribed = True
        self.connected = True
        self.last_error = None
        self.subscription_acks += 1
        logger.info(
            "wecom bot subscribed bot_id=%s gateway=%s",
            self.bot_id or "-",
            urlparse(self.url).hostname or self.url,
        )

    # ------------------------------------------------------------------ 接收
    async def _pump(self) -> None:
        """后台接收泵：按 req_id 分发 ack，回调入队；断开时投递 ``_LinkDown``。"""
        reason = "connection_closed"
        try:
            while not self._closed and self._ws is not None:
                raw_text = await self._ws.recv()
                try:
                    raw = json.loads(raw_text)
                except (TypeError, ValueError):
                    continue
                if not isinstance(raw, dict):
                    continue
                req_id = frame_req_id(raw)
                if req_id.startswith(PING_REQ_PREFIX):
                    self.pongs += 1
                    if frame_errcode(raw) == 0:
                        self._missed_pongs = 0
                    future = self._pending.pop(req_id, None)
                    if future is not None and not future.done():
                        future.set_result(raw)
                    continue
                if req_id and req_id in self._pending:
                    future = self._pending.pop(req_id)
                    if not future.done():
                        future.set_result(raw)
                    continue
                if req_id.startswith(SUBSCRIBE_REQ_PREFIX):
                    # 迟到的订阅 ack（已由 connect 的 future 处理或已超时）：忽略
                    continue
                try:
                    callback = parse_callback(raw)
                except CallbackError as exc:
                    self.last_error = f"{exc.code}:{exc}"
                    logger.warning("wecom bot callback invalid: %s", exc)
                    continue
                if callback is None:
                    continue
                if callback.cmd == CMD_EVENT_CALLBACK and callback.event_type == "disconnected_event":
                    self.kicked = True
                    self.last_error = "disconnected_by_new_connection"
                    logger.warning(
                        "wecom bot kicked by new connection bot_id=%s", self.bot_id or "-"
                    )
                    await self._callbacks.put(_Kicked())
                    return
                await self._callbacks.put(callback)
        except asyncio.CancelledError:
            raise
        except ConnectionClosed as exc:
            reason = f"connection_closed:{exc.code}"
        except Exception as exc:  # noqa: BLE001 - 接收异常统一转为断链
            reason = f"{type(exc).__name__}: {str(exc)[:120]}"
            self.last_error = reason
        finally:
            self.connected = False
            if self.last_error is None and not self.kicked:
                self.last_error = reason
            self._fail_pending(RuntimeError(reason))
            await self._callbacks.put(_LinkDown(reason))

    async def recv(self) -> Callback:
        """取下一条回调；链路断开抛 ``ConnectionError``（上层据此退避重连）。"""
        item = await self._callbacks.get()
        if isinstance(item, _Kicked):
            raise ConnectionError("disconnected_by_new_connection")
        if isinstance(item, _LinkDown):
            raise ConnectionError(item.reason)
        return item

    # ------------------------------------------------------------------ 心跳
    async def heartbeat(self) -> None:
        """发送 ``cmd=ping`` 并等待 ack；连续丢失达到上限抛 ``HeartbeatTimeout``。"""
        if self._missed_pongs >= MAX_MISSED_PONGS:
            raise HeartbeatTimeout(
                f"连续 {self._missed_pongs} 次未收到心跳 ack，链路判定为已死"
            )
        req_id = generate_req_id(PING_REQ_PREFIX)
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[req_id] = future
        try:
            await self._send_raw(heartbeat_frame(req_id=req_id))
            self._missed_pongs += 1
            await asyncio.wait_for(asyncio.shield(future), timeout=self.heartbeat_timeout)
        except asyncio.TimeoutError:
            # 不计入异常：丢失计数已经 +1，下次心跳前会检查上限
            logger.debug("wecom bot heartbeat ack timeout req_id=%s", req_id)
        except Exception as exc:  # noqa: BLE001 - 发送失败等价于链路已死
            raise HeartbeatTimeout(f"心跳发送失败: {type(exc).__name__}") from exc
        finally:
            self._pending.pop(req_id, None)

    # ------------------------------------------------------------------ 回包
    async def respond(self, req_id: str, body: dict[str, Any]) -> dict[str, Any]:
        """用**原回调 req_id** 回 ``aibot_respond_msg`` 并等待服务端 ack。"""
        return await self._send_and_wait(respond_frame(req_id, body))

    async def respond_update(self, req_id: str, body: dict[str, Any]) -> dict[str, Any]:
        """回 ``aibot_respond_update_msg``（模板卡片点击事件 5 秒内的回帧/更新卡片）。

        U4 约束：``response_type=update_template_card`` + 与原卡同类型的完整
        ``button_interaction`` 卡片体；本地先按同一判定面校验，避免把注定 40058 的
        更新体发出去（更新失败只影响展示，不影响审批结果，但会占用 5 秒窗口）。
        """
        if not req_id:
            raise RespondError("更新卡片必须携带原事件 req_id", code="CARD_UPDATE_REQ_ID_REQUIRED")
        body_error = update_msg_body_error(body)
        if body_error is not None:
            raise ProtocolError(
                f"更新卡片体非法: {body_error}", code="CARD_UPDATE_BODY_INVALID"
            )
        return await self._send_and_wait(
            {"cmd": CMD_RESPOND_UPDATE, "headers": {"req_id": req_id}, "body": body}
        )

    async def send_message(self, chatid: str, body: dict[str, Any]) -> dict[str, Any]:
        """主动发送（``aibot_send_msg``，不需要回调 req_id）。"""
        return await self._send_and_wait(send_msg_frame(chatid, body))

    async def _send_and_wait(self, frame: dict[str, Any]) -> dict[str, Any]:
        if not self.connected or self._ws is None:
            raise ProtocolError("长连接未建立", code="NOT_CONNECTED")
        req_id = frame_req_id(frame)
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[req_id] = future
        try:
            await self._send_raw(frame)
            try:
                ack = await asyncio.wait_for(asyncio.shield(future), timeout=self.respond_timeout)
            except asyncio.TimeoutError as exc:
                raise RespondError(f"等待回包 ack 超时 req_id={req_id}") from exc
        finally:
            self._pending.pop(req_id, None)
        code = frame_errcode(ack)
        if code is not None and code != 0:
            raise RespondError(
                f"回包 ack 失败 errcode={code} errmsg={ack.get('errmsg') or ''}",
                code="RESPOND_REJECTED",
            )
        return ack

    # ------------------------------------------------------------------ 关闭
    async def _send_raw(self, payload: dict[str, Any]) -> None:
        if self._ws is None:
            raise ProtocolError("transport 未连接", code="NOT_CONNECTED")
        async with self._send_lock:
            await self._ws.send(json.dumps(payload, ensure_ascii=False))

    def _fail_pending(self, exc: BaseException) -> None:
        for req_id, future in list(self._pending.items()):
            self._pending.pop(req_id, None)
            if not future.done():
                future.set_exception(exc)

    async def close(self) -> None:
        self._closed = True
        self.connected = False
        self.subscribed = False
        task, self._pump_task = self._pump_task, None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        ws, self._ws = self._ws, None
        if ws is not None:
            try:
                await ws.close()
            except Exception:  # noqa: BLE001 - 关闭失败不影响重连
                pass
        self._fail_pending(RuntimeError("transport closed"))


class HttpOutbound:
    """出站发送（POST JSON）。失败信息只保留状态码与错误类型，不回显响应体。

    仅用于「只出站」或网关形态（``outbound_url``）；长连接形态的回复必须走
    :meth:`WeComBotTransport.respond`（带原回调 req_id）。
    """

    def __init__(
        self,
        url: str,
        *,
        secret: str | None = None,
        timeout_seconds: float = 10.0,
        transport: Any = None,
    ) -> None:
        self.url = url
        self.secret = secret
        self.timeout_seconds = timeout_seconds
        self._transport = transport

    def _headers(self) -> dict[str, str]:
        # 兼容自建出站网关的 Bearer 鉴权；官方长连接不用这个头（订阅帧里带 secret）。
        return {"Authorization": f"Bearer {self.secret}"} if self.secret else {}

    async def send(self, payload: dict[str, Any]) -> dict[str, Any]:
        import httpx

        headers = {"Content-Type": "application/json", **self._headers()}
        try:
            async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
                response = await client.post(self.url, json=payload, headers=headers)
        except Exception as exc:  # noqa: BLE001 - 网络异常统一降级为失败结果
            logger.warning("wecom outbound failed error=%s", type(exc).__name__)
            return {
                "status": "failed",
                "error_code": "OUTBOUND_REQUEST_FAILED",
                "error": f"{type(exc).__name__}: {str(exc)[:120]}",
            }
        if response.status_code >= 400:
            logger.warning("wecom outbound rejected status=%s", response.status_code)
            return {
                "status": "failed",
                "error_code": "OUTBOUND_REJECTED",
                "http_status": response.status_code,
            }
        return {"status": "sent", "http_status": response.status_code}


def wecom_bot_transport_factory(
    url: str,
    *,
    bot_id: str,
    secret: str | None,
    open_timeout: float = 10.0,
    heartbeat_seconds: float = 15.0,
    respond_timeout: float = RESPOND_ACK_TIMEOUT_SECONDS,
):
    """构造 transport 工厂（``ChannelManager`` 的注入点）。"""

    def factory() -> WeComBotTransport:
        return WeComBotTransport(
            url,
            bot_id=bot_id,
            secret=secret or "",
            open_timeout=open_timeout,
            heartbeat_seconds=heartbeat_seconds,
            respond_timeout=respond_timeout,
        )

    return factory
