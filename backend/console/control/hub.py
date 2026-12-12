"""设备连接 Hub：WSS 会话、命令 ACK 等待、重放保护与幂等分发。

设计要点
--------
- 每个设备（node/runtime）同一时刻一个控制连接，重连即替换旧连接；
- 入站消息先按 ``message_id`` 查持久化去重缓存，命中则原样重发既有响应，
  **不重复执行**（§7.5 幂等）；随后才做序列窗口校验；
- 出站命令带 TTL，``send_command`` 等待对端 ACK/NACK；超时抛 ``CommandTimeout``；
- 连接断开时，所有等待中的命令立即失败，调度层据此进入 unknown/reconcile。
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from console.control import handlers
from console.db.base import begin_immediate
from console.db.models import ControlMessage
from shared.protocols.envelope import (
    ErrorCode,
    Envelope,
    EnvelopeError,
    EnvelopeType,
    MessageIdCache,
    SequenceWindow,
    build_ack,
    make_envelope,
    rfc3339,
    utc_now,
    utc_now_rfc3339,
)

logger = logging.getLogger("flashagent.console.control")

DEVICE_TYPES = ("node", "runtime")

#: P1-1（v1.2 W4-R2）：注销是终态 —— 控制面主动关闭已注销设备的控制连接时使用的
#: WebSocket close code（4001 属应用自定义段；1000/1001 已被正常关闭复用）。
CLOSE_CODE_REVOKED = 4001

#: 这些 NACK 错误码代表「设备身份已失效」（注销 / 凭证撤销）。控制面在把 NACK 发给
#: 设备后主动断开连接 —— 即便注销时漏掉了主动断连（例如并发重连窗口），第一条心跳也会
#: 让被注销设备的控制通道立刻失效，而不是让它在半死状态继续收发。
REVOKED_ERROR_CODES = frozenset({"RUNTIME_REVOKED", "NODE_REVOKED", "DEVICE_REVOKED"})


class DeviceOffline(RuntimeError):
    """目标设备当前没有控制连接。"""


class CommandTimeout(TimeoutError):
    """命令在 TTL 内没有收到 ACK/NACK。"""


@dataclass
class DeviceConnection:
    device_type: str
    device_id: str
    websocket: Any
    send_seq: int = 0
    connected_at: str = field(default_factory=utc_now_rfc3339, init=False)
    hello: dict[str, Any] | None = None
    last_inbound_at: float = field(default_factory=time.monotonic)
    window: SequenceWindow = field(default_factory=SequenceWindow)
    cache: MessageIdCache = field(default_factory=MessageIdCache)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    @property
    def key(self) -> tuple[str, str]:
        return (self.device_type, self.device_id)


class ControlHub:
    def __init__(self, session_factory: Any, settings: Any) -> None:
        self.session_factory = session_factory
        self.settings = settings
        self._connections: dict[tuple[str, str], DeviceConnection] = {}
        self._pending: dict[str, tuple[tuple[str, str], asyncio.Future]] = {}
        self._lock = asyncio.Lock()
        #: 控制连接所在的 event loop（register 时捕获）。同步 HTTP 路由跑在线程池里，
        #: 需要 ``run_coroutine_threadsafe`` 把「主动断连」投递回这个 loop。
        self._loop: asyncio.AbstractEventLoop | None = None

    # --- 连接管理 ---
    async def register(self, device_type: str, device_id: str, websocket: Any) -> DeviceConnection:
        if device_type not in DEVICE_TYPES:
            raise ValueError(f"非法设备类型: {device_type}")
        self._loop = asyncio.get_running_loop()
        connection = DeviceConnection(
            device_type=device_type, device_id=device_id, websocket=websocket
        )
        async with self._lock:
            old = self._connections.get(connection.key)
            self._connections[connection.key] = connection
        if old is not None:
            await self._fail_pending(old.key, DeviceOffline("设备已建立新连接，旧连接被替换"))
            try:
                await old.websocket.close(code=4000)
            except Exception:  # pragma: no cover - 旧连接已断开
                pass
        logger.info("control connected device=%s/%s", device_type, device_id)
        return connection

    async def unregister(self, connection: DeviceConnection) -> None:
        async with self._lock:
            if self._connections.get(connection.key) is connection:
                self._connections.pop(connection.key, None)
        await self._fail_pending(connection.key, DeviceOffline("设备控制连接已断开"))
        logger.info("control disconnected device=%s/%s", connection.device_type, connection.device_id)

    async def disconnect(
        self,
        device_type: str,
        device_id: str,
        *,
        code: int = CLOSE_CODE_REVOKED,
        reason: str = "",
    ) -> bool:
        """主动关闭某设备当前的控制连接（注销 / 凭证失效时使用）。

        先把连接从索引里摘掉（``is_online`` 立刻为 False、不再接收命令），再让挂起的
        命令以 ``DeviceOffline`` 失败，最后关闭底层 WS。连接自身的 ``unregister`` /
        ``_mark_offline`` 收尾仍会执行（``mark_device_offline`` 对 ``revoked`` 幂等跳过）。
        """
        key = (device_type, device_id)
        async with self._lock:
            connection = self._connections.get(key)
            if connection is None:
                return False
            self._connections.pop(key, None)
        logger.info(
            "control disconnect requested device=%s/%s code=%s reason=%s",
            device_type, device_id, code, reason or "-",
        )
        await self._fail_pending(key, DeviceOffline(reason or "控制面主动断开设备连接"))
        try:
            await connection.websocket.close(code=code)
        except Exception:  # pragma: no cover - 对端已断开 / 假 WS 不接受关闭
            logger.debug("close control websocket failed device=%s/%s", device_type, device_id)
        return True

    def request_disconnect(
        self,
        device_type: str,
        device_id: str,
        *,
        code: int = CLOSE_CODE_REVOKED,
        reason: str = "",
    ) -> bool:
        """线程安全版 ``disconnect``：给同步 HTTP 路由（线程池）用。

        不等待结果（注销响应不能被断连失败拖住）；协程被投递回控制连接所在的 loop。
        连接不存在 / loop 未就绪时返回 False，调用方无需区分。
        """
        if (device_type, device_id) not in self._connections:
            return False
        loop = self._loop
        if loop is None or loop.is_closed() or not loop.is_running():
            return False
        try:
            future = asyncio.run_coroutine_threadsafe(
                self.disconnect(device_type, device_id, code=code, reason=reason), loop
            )
        except RuntimeError:  # pragma: no cover - loop 正在关闭
            logger.warning("schedule control disconnect failed device=%s/%s", device_type, device_id)
            return False
        future.add_done_callback(_log_disconnect_result)
        return True

    def connection(self, device_type: str, device_id: str) -> DeviceConnection | None:
        return self._connections.get((device_type, device_id))

    def is_online(self, device_type: str, device_id: str) -> bool:
        return (device_type, device_id) in self._connections

    def online_devices(self) -> list[tuple[str, str]]:
        return list(self._connections.keys())

    async def close_all(self) -> None:
        for connection in list(self._connections.values()):
            await self._fail_pending(connection.key, DeviceOffline("Console 关闭"))
            try:
                await connection.websocket.close(code=1001)
            except Exception:  # pragma: no cover
                pass
        self._connections.clear()

    async def _fail_pending(self, key: tuple[str, str], exc: Exception) -> None:
        for message_id, (owner, future) in list(self._pending.items()):
            if owner == key and not future.done():
                future.set_exception(exc)
                self._pending.pop(message_id, None)

    # --- 出站 ---
    async def _send(self, connection: DeviceConnection, envelope: Envelope) -> Envelope:
        async with connection.lock:
            assigned = envelope.model_copy(update={"sent_at": rfc3339(utc_now())})
            next_seq = connection.send_seq + 1
            connection.send_seq = next_seq
            assigned = assigned.model_copy(update={"sequence": next_seq})
            await connection.websocket.send_text(assigned.wire())
        return assigned

    async def send_command(
        self,
        device_type: str,
        device_id: str,
        type_: EnvelopeType | str,
        payload: dict[str, Any],
        *,
        correlation_id: str | None = None,
        ttl_seconds: int | None = None,
    ) -> Envelope:
        """下发命令并等待 ACK/NACK；超时抛 ``CommandTimeout``。"""
        connection = self.connection(device_type, device_id)
        if connection is None:
            raise DeviceOffline(f"{device_type}/{device_id} 不在线")
        ttl = int(ttl_seconds or self.settings.control_command_ttl_seconds)
        envelope = make_envelope(
            type_,
            payload=payload,
            node_id=device_id if device_type == "node" else None,
            runtime_id=device_id if device_type == "runtime" else None,
            correlation_id=correlation_id,
            ttl_seconds=ttl,
        )
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[envelope.message_id] = (connection.key, future)
        try:
            await self._send(connection, envelope)
            return await asyncio.wait_for(future, timeout=ttl + 5)
        except asyncio.TimeoutError as exc:
            raise CommandTimeout(
                f"命令 {envelope.type.value} 在 {ttl}s 内未收到确认"
            ) from exc
        finally:
            self._pending.pop(envelope.message_id, None)

    # --- 入站 ---
    async def handle_raw(self, connection: DeviceConnection, raw: str | bytes) -> None:
        connection.last_inbound_at = time.monotonic()
        try:
            envelope = Envelope.parse(raw)
        except EnvelopeError as exc:
            logger.warning(
                "invalid envelope device=%s/%s code=%s msg=%s",
                connection.device_type, connection.device_id, exc.code, exc.message,
            )
            await self._send_nack(connection, "", exc.code, exc.message)
            return

        # ACK/NACK 只用于唤醒等待中的命令
        if envelope.type in (EnvelopeType.ACK, EnvelopeType.NACK):
            self._resolve_pending(connection, envelope)
            return

        # 1) 幂等：先查 message_id 缓存（内存 + 持久化），重复消息不重复执行
        cached = connection.cache.get(envelope.message_id)
        if cached is None:
            cached = await asyncio.to_thread(self._load_cached_response, connection, envelope)
        if cached is not None:
            logger.info(
                "duplicate message device=%s/%s type=%s id=%s -> cached",
                connection.device_type, connection.device_id,
                envelope.type.value, envelope.message_id,
            )
            await self._send(connection, Envelope.parse(cached))
            return

        # 2) 序列窗口
        accepted, code = connection.window.check(envelope.sequence)
        if not accepted:
            await self._send_nack(
                connection, envelope.message_id, code or ErrorCode.SEQUENCE_REPLAY,
                f"序列 {envelope.sequence} 超出窗口/重复（最高 {connection.window.highest}）",
                correlation_id=envelope.correlation_id,
            )
            return

        # 3) 设备身份必须与连接身份一致
        claimed = envelope.runtime_id if connection.device_type == "runtime" else envelope.node_id
        if claimed and claimed != connection.device_id:
            await self._send_nack(
                connection, envelope.message_id, ErrorCode.UNAUTHORIZED,
                "消息声明的设备身份与连接凭证不一致",
                correlation_id=envelope.correlation_id,
            )
            return

        # 4) 分发
        try:
            response = await asyncio.to_thread(self._dispatch, connection, envelope)
        except Exception:  # pragma: no cover - 兜底，绝不暴露堆栈给设备
            logger.exception(
                "control dispatch failed device=%s/%s type=%s",
                connection.device_type, connection.device_id, envelope.type.value,
            )
            response = build_ack(
                acked_message_id=envelope.message_id,
                ok=False,
                error_code=ErrorCode.INTERNAL_ERROR,
                message="控制面处理失败",
                node_id=envelope.node_id,
                runtime_id=envelope.runtime_id,
                correlation_id=envelope.correlation_id,
            )
        connection.cache.remember(envelope.message_id, response.wire())
        await asyncio.to_thread(self._store_response, connection, envelope, response)
        await self._send(connection, response)
        # P1-1（纵深防御）：设备已被注销 → NACK 告诉它身份失效，并立刻断开这条连接。
        # 注销时的主动断连是主路径；这里是兜底（并发重连 / 断连投递失败时第一条心跳即断）。
        if (
            response.type is EnvelopeType.NACK
            and str(response.payload.get("error_code") or "") in REVOKED_ERROR_CODES
        ):
            await self.disconnect(
                connection.device_type, connection.device_id, reason="设备已注销/凭证失效"
            )

    def _resolve_pending(self, connection: DeviceConnection, envelope: Envelope) -> None:
        acked = envelope.payload.get("acked_message_id")
        entry = self._pending.get(acked) if acked else None
        if entry is None:
            logger.debug("ACK for unknown command %s", acked)
            return
        owner, future = entry
        if owner != connection.key:
            return
        if not future.done():
            future.set_result(envelope)

    async def _send_nack(
        self,
        connection: DeviceConnection,
        message_id: str,
        code: ErrorCode | str,
        message: str,
        *,
        correlation_id: str | None = None,
    ) -> None:
        nack = build_ack(
            acked_message_id=message_id,
            ok=False,
            error_code=code,
            message=message,
            node_id=connection.device_id if connection.device_type == "node" else None,
            runtime_id=connection.device_id if connection.device_type == "runtime" else None,
            correlation_id=correlation_id,
        )
        await self._send(connection, nack)

    # --- DB 辅助（在线程池中执行） ---
    def _prepare_last_good(self, connection: DeviceConnection, envelope: Envelope) -> Any:
        """在**写事务/写闸之外**完成 last_good 的 Provider 探测（MINOR-04）。

        只读会话 + 无 ``begin_immediate``：心跳/HELLO 的写事务里绝不再做网络 I/O，
        否则探测期间持写闸会把所有写入一起阻塞。异常一律降级为 ``None``（退回
        ``promote_last_good`` 原有语义，不改变推进结果）。
        """
        from console.services import config_service

        if connection.device_type != "runtime":
            return None
        if envelope.type not in {EnvelopeType.HELLO, EnvelopeType.HEARTBEAT}:
            return None
        reported = envelope.payload.get("last_good_version_id")
        if not reported:
            return None
        db = self.session_factory()
        try:
            return config_service.prepare_last_good_probe(
                db, connection.device_id, str(reported)[:64], reported_by_device=True,
            )
        except Exception:  # pragma: no cover - 预检失败不阻断心跳/HELLO
            logger.warning(
                "last_good 预检失败 device=%s（退回处理器内探测）", connection.device_id,
            )
            return None
        finally:
            db.close()

    def _dispatch(self, connection: DeviceConnection, envelope: Envelope) -> Envelope:
        probe = self._prepare_last_good(connection, envelope)
        db = self.session_factory()
        try:
            # C-01/C-02：入站消息（HELLO / 心跳 / 遥测 / 任务进度）都是**写事务**。
            # 必须先过写闸 + ``BEGIN IMMEDIATE``：deferred 事务在 flush 时才升级为写锁，
            # 与 Console API 的写请求并发时会直接 ``database is locked``（E2E 实测
            # HEARTBEAT 处理器抛异常）。先取锁则按 busy_timeout/重试预算排队。
            begin_immediate(db)
            response = handlers.handle_inbound(
                db,
                device_type=connection.device_type,
                device_id=connection.device_id,
                envelope=envelope,
                settings=self.settings,
                last_good_probe=probe,
            )
            db.commit()
            return response
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def _load_cached_response(
        self, connection: DeviceConnection, envelope: Envelope
    ) -> str | None:
        from sqlalchemy import select

        db = self.session_factory()
        try:
            row = db.scalar(
                select(ControlMessage).where(
                    ControlMessage.device_type == connection.device_type,
                    ControlMessage.device_id == connection.device_id,
                    ControlMessage.direction == "inbound",
                    ControlMessage.message_id == envelope.message_id,
                )
            )
            return row.response_json if row else None
        finally:
            db.close()

    def _store_response(
        self, connection: DeviceConnection, envelope: Envelope, response: Envelope
    ) -> None:
        db = self.session_factory()
        try:
            # C-01：同 _dispatch —— 写事务必须先取写闸，否则并发下丢幂等记录。
            begin_immediate(db)
            db.add(
                ControlMessage(
                    id=str(uuid.uuid4()),
                    device_type=connection.device_type,
                    device_id=connection.device_id,
                    direction="inbound",
                    message_id=envelope.message_id,
                    message_type=envelope.type.value,
                    correlation_id=envelope.correlation_id,
                    received_at=rfc3339(utc_now()),
                    response_json=response.wire(),
                )
            )
            db.commit()
        except Exception:  # 唯一约束冲突等：幂等语义已由内存缓存保证
            db.rollback()
            logger.warning("store control message failed id=%s", envelope.message_id)
        finally:
            db.close()


def _log_disconnect_result(future: Any) -> None:
    """``request_disconnect`` 的后台断连结果：失败只记日志，不影响注销响应。"""
    try:
        future.result()
    except Exception:  # pragma: no cover - 断连失败不阻断注销
        logger.warning("control disconnect failed", exc_info=True)


async def wait_for_idle(
    tasks: set[asyncio.Task], timeout: float = 10.0
) -> None:
    """等待一组后台任务结束（测试/关停用）。"""
    if not tasks:
        return
    await asyncio.wait(list(tasks), timeout=timeout)


def encode_payload(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, default=str)


async def run_with_timeout(coro: Awaitable[Any], timeout: float) -> Any:
    return await asyncio.wait_for(coro, timeout=timeout)
