"""Runtime 管理客户端（RT-001~006）。

- 启动时用一次性 Enrollment Token 注册，凭证持久化到状态目录（0600），重启复用；
- 主动连接 Console WSS，HELLO/WELCOME 协商心跳参数与期望配置；
- 心跳默认 15s；配置双阶段应用（CONFIG_FETCH → PREPARED → 应用 → APPLIED/FAILED）；
- 遥测按批上报（METRICS_BATCH）；断线指数退避重连，重连期间 HTTP 服务继续用
  last_good 配置提供服务（AT-011）；
- 重复命令按 message_id 去重，重复下发只返回既有结果，不重复执行（§7.5/AT-009）。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

import httpx

from runtime.config_store import RuntimeStateStore, utc_now
from runtime.secret_client import ConsoleSecretResolver
from runtime.test_executor import RUNTIME_VERSION, RuntimeTestExecutor
from shared.protocols.config_merge import CHANGE_CLASSES, body_sha256
from shared.protocols.config_schema import HTTP_TOOL_CAPABILITY, config_errors
from shared.protocols.envelope import (
    PROTOCOL_VERSION,
    Envelope,
    EnvelopeError,
    EnvelopeType,
    ErrorCode,
    SequenceWindow,
    build_ack,
    make_envelope,
    rfc3339,
)
from shared.protocols.tool_audit import MAX_EVENTS_PER_BATCH, TOOL_AUDIT_CAPABILITY
from shared.protocols.tests import RUNTIME_EQUIVALENT_CAPABILITY

logger = logging.getLogger("flashagent.runtime.control")

try:  # websockets >= 13 的新 asyncio 实现
    from websockets.asyncio.client import connect as ws_connect
except ImportError:  # pragma: no cover - 兼容旧版本
    from websockets.legacy.client import connect as ws_connect  # type: ignore[no-redef]

CREDENTIAL_HEADER = "X-Device-Credential"


class ControlClientError(RuntimeError):
    pass


class ConfigApplyError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(slots=True)
class RuntimeClientConfig:
    console_url: str = "http://127.0.0.1:8000"
    console_ws_url: str = ""
    enrollment_token: str = ""
    runtime_name: str = "runtime-dev-1"
    node_id: str | None = None
    state_dir: str = "./var/runtime"
    heartbeat_interval_seconds: float = 15.0
    telemetry_interval_seconds: float = 5.0
    #: 工具审计批次上报间隔（v1.2 F2 W1-4；与遥测同量级，独立可调）。
    tool_audit_interval_seconds: float = 5.0
    reconnect_base_seconds: float = 0.5
    reconnect_max_seconds: float = 30.0
    mcp_url: str = ""
    #: M-06：应用成功后的健康观察窗口（秒）；窗口内无异常才把该版本推进为 last_good。
    health_observation_seconds: float = 30.0
    capabilities: list[str] = field(
        default_factory=lambda: [
            "flash",
            "mcp",
            "config_two_phase",
            "telemetry",
            "fast_runner",
            # DEF-008：Runtime 已内置企微长连接（wecom_ws）与 Channel 运行时管理器。
            # 能力 = 实现能力，与「当前是否配置了通道」无关；Console readiness 据此
            # 不再报 CAPABILITY_WECOM_MISSING。
            "wecom_ws",
            "channels",
            # v1.2 F2（W1-3）：本 build 认识 ``tools.http_request`` 段（Schema 与工具
            # 同源发布）。Console 只对声明该能力的 Runtime 下发这一段。
            HTTP_TOOL_CAPABILITY,
            # v1.2 F2（W1-4）：本 build 会发 ``TOOL_AUDIT`` 信封（Console 落
            # ``fa_audit_events``）。旧 Console 以 ``UNSUPPORTED_TYPE`` NACK，
            # Runtime 降级为「只落本地 JSONL」，见 ``_tool_audit_loop``。
            TOOL_AUDIT_CAPABILITY,
            RUNTIME_EQUIVALENT_CAPABILITY,
        ]
    )

    @classmethod
    def from_env(cls) -> "RuntimeClientConfig":
        return cls(
            console_url=os.environ.get("FA_CONSOLE_URL", "http://127.0.0.1:8000"),
            console_ws_url=os.environ.get("FA_CONSOLE_WS_URL", ""),
            enrollment_token=os.environ.get("FA_ENROLLMENT_TOKEN", ""),
            runtime_name=os.environ.get("FA_RUNTIME_NAME")
            or os.environ.get("FA_RUNTIME_ID")
            or "runtime-dev-1",
            node_id=os.environ.get("FA_NODE_ID") or None,
            state_dir=os.environ.get("FA_RUNTIME_STATE_DIR", "./var/runtime"),
            heartbeat_interval_seconds=float(
                os.environ.get("FA_HEARTBEAT_INTERVAL_SECONDS", "15")
            ),
            telemetry_interval_seconds=float(
                os.environ.get("FA_TELEMETRY_INTERVAL_SECONDS", "5")
            ),
            tool_audit_interval_seconds=float(
                os.environ.get("FA_TOOL_AUDIT_INTERVAL_SECONDS", "5")
            ),
            reconnect_base_seconds=float(os.environ.get("FA_RECONNECT_BASE_SECONDS", "0.5")),
            reconnect_max_seconds=float(os.environ.get("FA_RECONNECT_MAX_SECONDS", "30")),
            mcp_url=os.environ.get("FA_MOCK_MCP_URL", ""),
            health_observation_seconds=float(
                os.environ.get("FA_CONFIG_HEALTH_WINDOW_SECONDS", "30") or 0
            ),
        )

    def ws_url(self) -> str:
        if self.console_ws_url:
            base = self.console_ws_url.rstrip("/")
        else:
            base = self.console_url.rstrip("/")
            base = base.replace("https://", "wss://").replace("http://", "ws://")
        return f"{base}/api/v1/control/connect/runtime"


class RuntimeControlClient:
    def __init__(
        self,
        config: RuntimeClientConfig | None = None,
        *,
        store: RuntimeStateStore | None = None,
        executor: RuntimeTestExecutor | None = None,
        secret_resolver: ConsoleSecretResolver | None = None,
    ) -> None:
        self.config = config or RuntimeClientConfig.from_env()
        self.store = store or RuntimeStateStore(self.config.state_dir)
        # DEF-PV001-01：``api_key_ref`` → 密钥管理取值（Console 设备身份鉴权）。
        # 凭据/runtime_id 在 enrollment 之后才有，故用惰性 callable 读取。
        self.secret_resolver = secret_resolver or ConsoleSecretResolver(
            console_url=lambda: self.config.console_url,
            runtime_id=lambda: self.runtime_id or "",
            credential=lambda: self.credential or "",
        )
        self.executor = executor or RuntimeTestExecutor(
            self.store,
            mcp_url=self.config.mcp_url,
            secret_lookup=self.secret_resolver.resolve,
        )
        self.runtime_id: str | None = None
        self.credential: str | None = None
        self.connected = False
        self.last_welcome: dict[str, Any] | None = None
        self.reconnect_attempts = 0
        self.received_commands = 0
        self.applied_count = 0
        self._stop = asyncio.Event()
        self._ws: Any = None
        self._send_lock = asyncio.Lock()
        self._seq = 0
        self._pending: dict[str, asyncio.Future] = {}
        self._cache: dict[str, dict[str, Any]] = {}
        self._handler_tasks: set[asyncio.Task] = set()
        self._apply_lock = asyncio.Lock()
        self._window = SequenceWindow()
        self._heartbeat_task: asyncio.Task | None = None
        self._telemetry_task: asyncio.Task | None = None
        self._tool_audit_task: asyncio.Task | None = None
        self._rx_task: asyncio.Task | None = None
        self._heartbeat_interval = float(self.config.heartbeat_interval_seconds)
        #: DEF-008：通道运行时管理器（由 service 注入）。配置应用成功后按生效配置
        #: 收敛通道连接；为 ``None`` 时（单测/精简部署）通道能力不启用。
        self.channel_manager: Any = None
        #: DEF-008：控制面 ``CHANNEL_COMMAND`` 处理器 ``(action, payload) -> dict``。
        self.channel_command_handler: Callable[[str, dict[str, Any]], Any] | None = None

    # --- 生命周期 ---
    async def run_forever(self) -> None:
        backoff = self.config.reconnect_base_seconds
        while not self._stop.is_set():
            try:
                await self._ensure_enrolled()
                await self._connect_once()
                backoff = self.config.reconnect_base_seconds
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("runtime control 连接失败: %s", exc)
                self.connected = False
                self.reconnect_attempts += 1
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=backoff)
                except asyncio.TimeoutError:
                    pass
                backoff = min(backoff * 2, self.config.reconnect_max_seconds)

    async def stop(self) -> None:
        self._stop.set()
        for task in (self._heartbeat_task, self._telemetry_task, self._rx_task):
            if task is not None:
                task.cancel()
        for task in list(self._handler_tasks):
            task.cancel()
        ws = self._ws
        if ws is not None:
            try:
                await ws.close()
            except Exception:  # pragma: no cover
                pass

    # --- 注册 ---
    async def _ensure_enrolled(self) -> None:
        if self.credential and self.runtime_id:
            return
        stored = self.store.load_credential()
        if stored and stored.get("credential") and stored.get("runtime_id"):
            self.credential = str(stored["credential"])
            self.runtime_id = str(stored["runtime_id"])
            return
        if not self.config.enrollment_token:
            raise ControlClientError("缺少设备凭证且未提供 FA_ENROLLMENT_TOKEN")
        async with httpx.AsyncClient(timeout=15.0) as client:
            response = await client.post(
                f"{self.config.console_url.rstrip('/')}/api/v1/enroll/runtime",
                json={
                    "enrollment_token": self.config.enrollment_token,
                    "runtime_name": self.config.runtime_name,
                    "node_id": self.config.node_id,
                    "runtime_version": RUNTIME_VERSION,
                    "protocol_version": PROTOCOL_VERSION,
                    "capabilities": self.config.capabilities,
                },
            )
        if response.status_code >= 400:
            raise ControlClientError(
                f"注册失败 HTTP {response.status_code}: {response.text[:200]}"
            )
        data = response.json()["data"]
        self.runtime_id = str(data["runtime"]["id"])
        self.credential = str(data["device_credential"]["device_credential"])
        self.store.save_credential(
            {
                "runtime_id": self.runtime_id,
                "credential": self.credential,
                "issued_at": utc_now(),
                "expires_at": data["device_credential"].get("expires_at"),
            }
        )
        logger.info("runtime enrolled id=%s", self.runtime_id)

    # --- 连接 ---
    async def _connect_once(self) -> None:
        url = self.config.ws_url()
        logger.info("runtime 连接控制面 %s", url)
        async with ws_connect(
            url,
            additional_headers={CREDENTIAL_HEADER: self.credential or ""},
            open_timeout=10,
            ping_interval=20,
            ping_timeout=20,
            max_size=8 * 1024 * 1024,
        ) as ws:
            self._ws = ws
            self._seq = 0
            self._window = SequenceWindow()
            welcome_future: asyncio.Future = asyncio.get_running_loop().create_future()
            self._welcome_future = welcome_future
            self._rx_task = asyncio.create_task(self._receive_loop(ws))
            try:
                await self._send_hello(ws)
                welcome = await asyncio.wait_for(welcome_future, timeout=10)
                self.last_welcome = welcome.payload
                interval = float(
                    welcome.payload.get("heartbeat_interval_seconds")
                    or self.config.heartbeat_interval_seconds
                )
                self._heartbeat_interval = max(0.2, interval)
                self.connected = True
                self.reconnect_attempts = 0
                logger.info(
                    "runtime online id=%s heartbeat=%.1fs",
                    self.runtime_id, self._heartbeat_interval,
                )
                desired = welcome.payload.get("desired")
                # N-11：欢迎包里的 desired 可能正是磁盘上待复核的 pending 版本，
                # 因此先走 desired（幂等时只回报 APPLIED），再复核观察窗口。
                self._spawn(self._bootstrap_after_welcome(ws, desired))
                self._heartbeat_task = asyncio.create_task(self._heartbeat_loop(ws))
                self._telemetry_task = asyncio.create_task(self._telemetry_loop(ws))
                # W1-4：工具审计批次（能力未声明时循环直接返回）。
                self._tool_audit_task = asyncio.create_task(self._tool_audit_loop(ws))
                await self._rx_task
            finally:
                self.connected = False
                for task in (self._heartbeat_task, self._telemetry_task, self._tool_audit_task):
                    if task is not None:
                        task.cancel()
                self._heartbeat_task = self._telemetry_task = self._tool_audit_task = None
                self._fail_pending(ControlClientError("控制连接已关闭"))
                self._ws = None

    async def _receive_loop(self, ws: Any) -> None:
        while True:
            raw = await ws.recv()
            try:
                envelope = Envelope.parse(raw)
            except EnvelopeError as exc:
                logger.warning("收到非法消息: %s", exc)
                continue
            await self._handle_inbound(ws, envelope)

    async def _handle_inbound(self, ws: Any, envelope: Envelope) -> None:
        if envelope.type in (EnvelopeType.ACK, EnvelopeType.NACK):
            acked = envelope.payload.get("acked_message_id")
            future = self._pending.pop(acked, None) if acked else None
            if future is not None and not future.done():
                future.set_result(envelope)
            return
        if envelope.type == EnvelopeType.WELCOME:
            if not self._welcome_future.done():
                self._welcome_future.set_result(envelope)
            return

        # 幂等：重复消息直接重发既有响应，不重复执行
        cached = self._cache.get(envelope.message_id)
        if cached is not None:
            await self._send(ws, Envelope.parse(cached))
            return
        accepted, code = self._window.check(envelope.sequence)
        if not accepted:
            await self._send(
                ws,
                build_ack(
                    acked_message_id=envelope.message_id,
                    ok=False,
                    error_code=code or ErrorCode.SEQUENCE_REPLAY,
                    message="序列超出窗口或重复",
                    runtime_id=self.runtime_id,
                    correlation_id=envelope.correlation_id,
                ),
            )
            return

        self.received_commands += 1
        # DEF-008：通道命令需要「真实结果」而不是「已受理」——同步执行后 ACK，
        # Console 的 channel send/test/connect 才能拿到投递结果。
        if envelope.type == EnvelopeType.CHANNEL_COMMAND:
            await self._handle_channel_command(ws, envelope)
            return
        # 命令先快速 ACK（Console 等待确认），再异步执行
        ack = build_ack(
            acked_message_id=envelope.message_id,
            ok=True,
            result={"accepted": True, "type": envelope.type.value},
            runtime_id=self.runtime_id,
            correlation_id=envelope.correlation_id,
        )
        self._remember(envelope.message_id, ack)
        await self._send(ws, ack)

        if envelope.type == EnvelopeType.CONFIG_DESIRED:
            desired = envelope.payload.get("desired") or envelope.payload
            self._spawn(
                self._apply_desired(ws, desired, correlation_id=envelope.correlation_id)
            )
        elif envelope.type == EnvelopeType.TEST_REQUEST:
            self._spawn(self._run_test(ws, envelope))
        else:
            nack = build_ack(
                acked_message_id=envelope.message_id,
                ok=False,
                error_code=ErrorCode.UNSUPPORTED_TYPE,
                message=f"Runtime 不接受 {envelope.type.value}",
                runtime_id=self.runtime_id,
                correlation_id=envelope.correlation_id,
            )
            await self._send(ws, nack)

    # --- 通道命令（DEF-008） ---
    async def _handle_channel_command(self, ws: Any, envelope: Envelope) -> None:
        """同步执行通道命令并回 ACK（携带真实结果）。

        ``payload``：``{"action": connect|send|test|state|approvals|approve, ...}``。
        处理失败不抛错，转成 NACK + ``error_code``，Console 侧据此返回 502/409。
        """
        payload = dict(envelope.payload or {})
        action = str(payload.get("action") or "")
        timeout = float(payload.get("timeout_seconds") or 15)
        handler = self.channel_command_handler
        if handler is None:
            ack = build_ack(
                acked_message_id=envelope.message_id,
                ok=False,
                error_code=ErrorCode.UNSUPPORTED_TYPE,
                message="Runtime 未启用通道运行时",
                runtime_id=self.runtime_id,
                correlation_id=envelope.correlation_id,
            )
            await self._send(ws, ack)
            return
        try:
            result = handler(action, payload)
            if asyncio.iscoroutine(result):
                result = await asyncio.wait_for(result, timeout=timeout)
        except asyncio.TimeoutError:
            ack = build_ack(
                acked_message_id=envelope.message_id,
                ok=False,
                error_code=ErrorCode.COMMAND_REJECTED,
                message=f"通道命令 {action} 超时",
                runtime_id=self.runtime_id,
                correlation_id=envelope.correlation_id,
            )
            await self._send(ws, ack)
            return
        except Exception as exc:  # noqa: BLE001 - 设备侧异常统一转 NACK
            logger.warning("channel command failed action=%s error=%s", action,
                           type(exc).__name__)
            ack = build_ack(
                acked_message_id=envelope.message_id,
                ok=False,
                error_code=ErrorCode.COMMAND_REJECTED,
                message=f"通道命令执行失败: {type(exc).__name__}",
                runtime_id=self.runtime_id,
                correlation_id=envelope.correlation_id,
            )
            await self._send(ws, ack)
            return
        result = result if isinstance(result, dict) else {"ok": bool(result), "result": result}
        ok = bool(result.get("ok", True))
        ack = build_ack(
            acked_message_id=envelope.message_id,
            ok=ok,
            result=result,
            error_code=ErrorCode.OK if ok else str(result.get("error_code") or "COMMAND_REJECTED"),
            message=str(result.get("message") or ""),
            runtime_id=self.runtime_id,
            correlation_id=envelope.correlation_id,
        )
        self._remember(envelope.message_id, ack)
        await self._send(ws, ack)

    # --- HELLO / 心跳 / 遥测 ---
    async def _send_hello(self, ws: Any) -> None:
        summary = self.store.config_summary()
        components = self._components()
        payload = {
            "device_id": self.runtime_id,
            "runtime_id": self.runtime_id,
            "node_id": self.config.node_id,
            "device_type": "runtime",
            "version": RUNTIME_VERSION,
            "protocol_version": PROTOCOL_VERSION,
            "capabilities": self.config.capabilities,
            "applied_version_id": summary.get("applied_version_id"),
            "last_good_version_id": summary.get("last_good_version_id"),
            "effective_config_sha256": summary.get("effective_config_sha256"),
            "components": components,
            "session_count": self.store.session_count(),
            "heartbeat_interval_seconds": self.config.heartbeat_interval_seconds,
        }
        await self._send(ws, make_envelope(EnvelopeType.HELLO, payload=payload, runtime_id=self.runtime_id))

    async def _heartbeat_loop(self, ws: Any) -> None:
        while True:
            await asyncio.sleep(self._heartbeat_interval)
            try:
                await self._request(
                    ws,
                    EnvelopeType.HEARTBEAT,
                    {
                        "status": self._runtime_status(),
                        "version": RUNTIME_VERSION,
                        "applied_version_id": self.store.applied_version_id(),
                        "last_good_version_id": self.store.last_good_version_id(),
                        "effective_config_sha256": self.store.effective_sha256(),
                        "components": self._components(),
                        "session_count": self.store.session_count(),
                        "queue_depth": len(self._pending),
                    },
                    timeout=max(5.0, self._heartbeat_interval),
                )
            except (asyncio.CancelledError, Exception) as exc:  # noqa: BLE001
                if isinstance(exc, asyncio.CancelledError):
                    raise
                logger.debug("heartbeat failed: %s", exc)

    async def _telemetry_loop(self, ws: Any) -> None:
        while True:
            await asyncio.sleep(max(0.2, self.config.telemetry_interval_seconds))
            # C-03：先 peek 后 ack —— 只有控制面确认（ACK）后才出队；
            # 发送失败/NACK 时样本留在缓冲，下一轮重发，不再"取出即丢弃"。
            samples = self.store.peek_metrics(limit=100)
            if not samples:
                continue
            payload_samples = [
                {key: value for key, value in sample.items() if not key.startswith("_")}
                for sample in samples
            ]
            try:
                await self._request(
                    ws,
                    EnvelopeType.METRICS_BATCH,
                    {"samples": payload_samples, "sent_at": rfc3339(datetime.now(timezone.utc))},
                    timeout=10,
                )
            except (asyncio.CancelledError, Exception) as exc:  # noqa: BLE001
                if isinstance(exc, asyncio.CancelledError):
                    raise
                logger.debug("telemetry failed: %s", exc)
                continue
            self.store.ack_metrics(samples)

    async def _tool_audit_loop(self, ws: Any) -> None:
        """``TOOL_AUDIT`` 批次上报（v1.2 F2 W1-4 / 设计 §9.2）。

        - 先 peek 后 ACK：发送失败/断连时事件留在队列，下一轮重发（同 C-03）；
        - 只有 Console 明确 ``UNSUPPORTED_TYPE`` 时**停止上报**并出队（否则会永远重试
          同一条必失败的批次）；本地 JSONL 已落盘，审计不丢（旧 Console 降级路径）；
        - 能力未声明（配置被裁剪）时直接返回，不建立任何发送循环。
        """
        if TOOL_AUDIT_CAPABILITY not in (self.config.capabilities or []):
            return
        interval = max(0.5, float(self.config.tool_audit_interval_seconds))
        while True:
            await asyncio.sleep(interval)
            events = self.store.peek_tool_audits(limit=MAX_EVENTS_PER_BATCH)
            if not events:
                continue
            payload_events = [
                {key: value for key, value in event.items() if not key.startswith("_")}
                for event in events
            ]
            try:
                ack = await self._request(
                    ws,
                    EnvelopeType.TOOL_AUDIT,
                    {
                        "events": payload_events,
                        "sent_at": rfc3339(datetime.now(timezone.utc)),
                    },
                    timeout=10,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 断连/TTL：样本保留重发
                logger.debug("tool audit batch failed: %s", exc)
                continue
            if ack.payload.get("ok"):
                self.store.ack_tool_audits(events)
                continue
            code = str(ack.payload.get("error_code") or "")
            if code == ErrorCode.UNSUPPORTED_TYPE.value:
                # 设计 §9.2：旧 Console 不认识该信封 → WARN + 降级（本地 JSONL 保留），
                # 不影响工具执行，也不能无限重试。
                logger.warning(
                    "Console 不支持 TOOL_AUDIT（%s 条已保留在本地 JSONL），停止中心化上报",
                    len(events),
                )
                self.store.ack_tool_audits(events)
                return
            logger.debug("tool audit batch rejected code=%s（保留重发）", code)

    # --- 配置双阶段 ---
    async def _apply_desired(
        self, ws: Any, desired: dict[str, Any], *, correlation_id: str | None
    ) -> None:
        version_id = str(desired.get("version_id") or "")
        declared_sha = str(desired.get("sha256") or "")
        if not version_id:
            return
        async with self._apply_lock:
            applied = self.store.applied or {}
            if applied.get("version_id") == version_id and applied.get("sha256") == declared_sha:
                # 幂等：同一版本重复下发直接回报既有 APPLIED，不重复应用
                await self._send_config_applied(ws, applied, idempotent=True)
                return
            try:
                ack = await self._request(
                    ws,
                    EnvelopeType.CONFIG_FETCH,
                    {"version_id": version_id},
                    correlation_id=version_id,
                    timeout=15,
                )
                result = ack.payload.get("result") or {}
                if not ack.payload.get("ok") or not result.get("body"):
                    raise ConfigApplyError(
                        str(ack.payload.get("error_code") or "CONFIG_FETCH_FAILED"),
                        str(ack.payload.get("message") or "配置拉取失败"),
                    )
                body = result["body"]
                expected_sha = str(result.get("sha256") or "")
                computed = body_sha256(body)
                if expected_sha and computed != expected_sha:
                    raise ConfigApplyError("CONFIG_HASH_MISMATCH", "配置哈希校验失败")
                # RT-001 / MAJOR-1：热应用必须与**启动期同一校验口径**（关键字段清单 +
                # 契约 Schema，单一实现见 shared.protocols.config_schema.config_errors）。
                # 只看 Schema 会漏掉「provider 缺失」这类关键字段 → 应用后又静默回落
                # env/内置默认；这里直接拒收并回 CONFIG_FAILED，last_good 不变。
                errors = config_errors(body)
                if errors:
                    raise ConfigApplyError("CONFIG_SCHEMA_INVALID", "; ".join(errors[:5]))
                change_class = str(result.get("change_class") or "component_restart")
                if change_class not in CHANGE_CLASSES:
                    raise ConfigApplyError(
                        "CHANGE_CLASS_INVALID", f"未知变更等级 {change_class}"
                    )
                # MAJOR-M2：Console 在 CONFIG_FETCH 中注入 SecretRef 明文（只落 0600
                # 状态文件，不进配置体/日志/遥测）；没有注入时覆盖为空（fail-closed）。
                if "secrets" in result:
                    self.store.save_secret_values(result.get("secrets") or {})
                await self._send(
                    ws,
                    make_envelope(
                        EnvelopeType.CONFIG_PREPARED,
                        payload={
                            "version_id": version_id,
                            "sha256": computed,
                            "change_class": change_class,
                        },
                        runtime_id=self.runtime_id,
                        correlation_id=version_id,
                    ),
                )
                # 双阶段：PREPARED 之后才落盘；失败时 last_good 不变
                self.store.good_observation_seconds = max(
                    0.0, float(self.config.health_observation_seconds)
                )
                entry = self.store.apply_config(
                    version_id=version_id,
                    version_no=int(result.get("version_no") or 0),
                    sha256=computed,
                    body=body,
                    change_class=change_class,
                    previous_version_id=(applied or {}).get("version_id"),
                )
                self.applied_count += 1
                await self._send_config_applied(ws, entry)
                logger.info("config applied version=%s class=%s", version_id, change_class)
                # DEF-008：配置应用成功即收敛通道（新增/变更重建、删除停止）。
                if self.channel_manager is not None:
                    try:
                        await self.channel_manager.apply_config(body)
                    except Exception:  # noqa: BLE001 - 通道失败不推翻配置应用结果
                        logger.warning(
                            "channel reconcile failed version=%s", version_id, exc_info=True
                        )
                # M-06：last_good 只在健康观察窗口通过后推进，绝不在应用瞬间跟随 applied。
                self._spawn(self._confirm_health_after_window(version_id))
            except (ConfigApplyError, asyncio.TimeoutError, Exception) as exc:  # noqa: BLE001
                if isinstance(exc, asyncio.CancelledError):
                    raise
                code = getattr(exc, "code", "CONFIG_APPLY_FAILED")
                message = getattr(exc, "message", str(exc))
                self.store.record_failure(version_id=version_id, error_code=code, message=message)
                logger.warning("config apply failed version=%s code=%s", version_id, code)
                await self._send(
                    ws,
                    make_envelope(
                        EnvelopeType.CONFIG_FAILED,
                        payload={
                            "version_id": version_id,
                            "error_code": code,
                            "message": message,
                            "last_good_version_id": self.store.last_good_version_id(),
                        },
                        runtime_id=self.runtime_id,
                        correlation_id=version_id,
                    ),
                )

    async def _bootstrap_after_welcome(
        self, ws: Any, desired: dict[str, Any] | None
    ) -> None:
        """连上控制面后的启动序列：先收敛 desired，再复核磁盘上的观察窗口（N-11）。"""
        if desired:
            await self._apply_desired(ws, desired, correlation_id="welcome")
        await self._resume_pending_health()

    async def _resume_pending_health(self) -> None:
        """N-11：重连/重启后复核 ``pending_good_*``。

        旧实现里窗口过期只靠内存里的定时任务，Runtime 在窗口内重启就再也不会推进
        ``last_good``；这里在每次连上控制面后重算：已到期就立即确认，未到期则按剩余
        窗口继续等待。
        """
        pending = self.store.pending_good_version_id
        if not pending or self.store.applied_version_id() != pending:
            return
        if self.store.unhealthy_version_id == pending:
            logger.warning(
                "pending version %s marked unhealthy, last_good kept", pending
            )
            return
        if self.store.pending_good_ready():
            promoted = self.store.confirm_healthy(pending)
            if promoted is not None:
                logger.info(
                    "last_good promoted version=%s after restart/reconnect", pending
                )
            return
        self._spawn(self._confirm_health_after_window(pending))

    async def _confirm_health_after_window(self, version_id: str) -> None:
        """M-06 / N-11：健康观察窗口结束后把该版本推进为 last_good。

        只有「应用成功 + 窗口到期 + 窗口内没有被替换/判定异常」的版本才会成为 last_good；
        坏版本（应用后运行异常，由 :meth:`RuntimeStateStore.note_execution_result` /
        :meth:`RuntimeStateStore.mark_unhealthy` 标记）不会推进，回滚目标仍是上一个
        真正验证良好的版本。窗口是否到期统一由 ``pending_good_ready()`` 判定。
        """
        window = max(0.0, float(self.config.health_observation_seconds))
        loop = asyncio.get_running_loop()
        give_up_at = loop.time() + window + 5.0
        poll = min(1.0, max(0.05, window / 10)) if window else 0.0
        try:
            while True:
                if self.store.applied_version_id() != version_id:
                    return
                if self.store.unhealthy_version_id == version_id:
                    logger.warning(
                        "config version %s marked unhealthy, last_good kept", version_id
                    )
                    return
                if self.store.pending_good_version_id != version_id:
                    return
                if self.store.pending_good_ready():
                    break
                if loop.time() >= give_up_at:
                    logger.warning(
                        "health window for version %s not reached, last_good kept",
                        version_id,
                    )
                    return
                await asyncio.sleep(poll or 0.05)
            promoted = self.store.confirm_healthy(version_id)
            if promoted is not None:
                logger.info(
                    "last_good promoted version=%s after %.1fs observation", version_id, window
                )
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - 观察窗口失败不影响已应用配置
            logger.warning("last_good promotion failed version=%s", version_id, exc_info=True)

    async def _send_config_applied(
        self, ws: Any, entry: dict[str, Any], *, idempotent: bool = False
    ) -> None:
        await self._send(
            ws,
            make_envelope(
                EnvelopeType.CONFIG_APPLIED,
                payload={
                    "version_id": entry.get("version_id"),
                    "version_no": entry.get("version_no"),
                    "sha256": entry.get("sha256"),
                    "change_class": entry.get("change_class"),
                    "applied_at": entry.get("applied_at") or utc_now(),
                    "last_good_version_id": self.store.last_good_version_id(),
                    "idempotent_replay": idempotent,
                },
                runtime_id=self.runtime_id,
                correlation_id=entry.get("version_id"),
            ),
        )

    # --- 测试 ---
    async def _run_test(self, ws: Any, envelope: Envelope) -> None:
        payload = envelope.payload
        test_run_id = str(payload.get("test_run_id") or envelope.correlation_id or "")
        try:
            await self._send(
                ws,
                make_envelope(
                    EnvelopeType.TEST_PROGRESS,
                    payload={"test_run_id": test_run_id, "stage": "running"},
                    runtime_id=self.runtime_id,
                    correlation_id=test_run_id,
                ),
            )
            result = await self.executor.run(payload)
            await self._send(
                ws,
                make_envelope(
                    EnvelopeType.TEST_RESULT,
                    payload={"test_run_id": test_run_id, **result},
                    runtime_id=self.runtime_id,
                    correlation_id=test_run_id,
                ),
            )
        except Exception as exc:  # pragma: no cover - 兜底
            logger.exception("test run failed id=%s", test_run_id)
            await self._send(
                ws,
                make_envelope(
                    EnvelopeType.TEST_RESULT,
                    payload={
                        "test_run_id": test_run_id,
                        "status": "failed",
                        "passed": False,
                        "errors": [f"{type(exc).__name__}: {exc}"],
                        "model_calls": 0,
                        "tool_rounds": 0,
                    },
                    runtime_id=self.runtime_id,
                    correlation_id=test_run_id,
                ),
            )

    # --- 发送辅助 ---
    async def _send(self, ws: Any, envelope: Envelope) -> None:
        async with self._send_lock:
            self._seq += 1
            envelope = envelope.model_copy(
                update={"sequence": self._seq, "sent_at": rfc3339(datetime.now(timezone.utc))}
            )
            await ws.send(envelope.wire())

    async def _request(
        self,
        ws: Any,
        type_: EnvelopeType,
        payload: dict[str, Any],
        *,
        correlation_id: str | None = None,
        timeout: float = 10.0,
    ) -> Envelope:
        envelope = make_envelope(
            type_,
            payload=payload,
            runtime_id=self.runtime_id,
            correlation_id=correlation_id,
            ttl_seconds=int(timeout) + 5,
        )
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[envelope.message_id] = future
        try:
            await self._send(ws, envelope)
            return await asyncio.wait_for(future, timeout=timeout)
        finally:
            self._pending.pop(envelope.message_id, None)

    def _fail_pending(self, exc: Exception) -> None:
        for future in list(self._pending.values()):
            if not future.done():
                future.set_exception(exc)
        self._pending.clear()

    def _remember(self, message_id: str, envelope: Envelope) -> None:
        self._cache[message_id] = envelope.wire()
        if len(self._cache) > 512:
            for key in list(self._cache)[:128]:
                self._cache.pop(key, None)

    def _spawn(self, coro: Awaitable[Any]) -> None:
        task = asyncio.create_task(coro)  # type: ignore[arg-type]
        self._handler_tasks.add(task)
        task.add_done_callback(self._handler_tasks.discard)

    # --- 状态 ---
    def _runtime_status(self) -> str:
        if not self.store.effective_config():
            return "degraded"
        if not self.connected:
            return "offline"
        return "online"

    def _components(self) -> dict[str, str]:
        config = self.store.effective_config() or {}
        # N-11：当前 applied 版本被判定运行异常时，runner 组件上报 ``unhealthy``，
        # Console 据此把 Runtime 置 degraded，并拒绝把该版本推进为 last_good。
        unhealthy = (
            self.store.unhealthy_version_id is not None
            and self.store.unhealthy_version_id == self.store.applied_version_id()
        )
        return {
            "provider": "ok" if (config.get("provider") or {}).get("base_url") else "unconfigured",
            "mcp": "ok" if self.config.mcp_url else "unconfigured",
            "runner": "unhealthy" if unhealthy else "ok",
            "channels": self._channels_component(),
        }

    def _channels_component(self) -> str:
        """DEF-008：通道组件健康（未配置→unconfigured，全部连上→ok）。"""
        manager = self.channel_manager
        if manager is None:
            return "unconfigured"
        states = manager.snapshot() if hasattr(manager, "snapshot") else []
        if not states:
            return "unconfigured"
        broken = [
            item for item in states
            if item.get("status") in {"credential_missing", "error"}
        ]
        if broken:
            return "error"
        connected = [
            item for item in states
            if item.get("long_connection") and item.get("connected")
        ]
        if connected:
            return "ok"
        return "degraded"

    def snapshot(self) -> dict[str, Any]:
        return {
            "runtime_id": self.runtime_id,
            "connected": self.connected,
            "reconnect_attempts": self.reconnect_attempts,
            "received_commands": self.received_commands,
            "applied_count": self.applied_count,
            "heartbeat_interval_seconds": self._heartbeat_interval,
            "config": self.store.config_summary(),
            "welcome": self.last_welcome,
        }
