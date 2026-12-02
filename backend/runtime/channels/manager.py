"""Channel 运行时管理器（DEF-008：把企微长连接真正接进 Runtime）。

职责：

- **随生效配置起停**：``apply_config()`` 从生效配置的 ``channels`` 段读出企微通道，
  按「设置指纹」做增/改/删的差量收敛 —— 新增即建连，设置变更即重建连接
  （``component_restart`` 语义），删除即停连并清理任务；
- **调度长连接**：每个通道一个任务，内部是「连接 → 收发 → 断开 → 指数退避重连」循环，
  退避上限取通道设置的 ``reconnect_max_seconds``（默认 30s，上限仍受该值约束）；
- **心跳**：空闲超过 ``heartbeat_seconds``（默认 15s）主动 ping，发送失败即判定链路已死；
- **入站链路**：帧 → ``WeComChannel.handle`` → runner（FlashRunner）→ 分段回复 → 回执；
- **出站**：``outbound_url`` 存在则 HTTP POST，否则复用长连接回帧；
- **写审批**：``write_approval_required`` 时挂起，``approve()`` 通过后只执行一次；
- **凭据**：BotSecret 优先按 ``bot_secret_ref`` 解析（SecretRef 名 → Console 在
  ``CONFIG_FETCH`` 应答里注入、Runtime 落 0600 ``secrets.json`` 的明文；与 provider
  ``api_key_ref`` 同口径），没有 ref 时才回落 ``secret_env`` 指定的容器环境变量（旧配置
  兼容）；写了 ref 解析失败即 fail-closed（``credential_missing``），**绝不**改用别的
  密钥。进程内只保留内存引用，日志/快照只出现「引用名」，绝不打印明文。

所有状态都可通过 :meth:`ChannelManager.snapshot` 观测（``/ready``、``/v1/channels``、
控制面 ``CHANNEL_COMMAND`` 共用）。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

from runtime.channels.media import MediaIngestor, MediaLimits, resolve_media_root
from runtime.channels.transports import (
    HttpOutbound,
    is_official_gateway,
    wecom_bot_transport_factory,
)
from runtime.channels.wecom import (
    RECONNECT_MAX_CAP_SECONDS,
    ApprovalRunnerCallback,
    InboundMessage,
    RunnerCallback,
    WeComChannel,
    WeComConfig,
    WeComLongConnection,
    approval_payload,
    chunk_message,
)
from runtime.channels.wecom_protocol import (
    DEFAULT_BOT_WS_URL,
    markdown_body,
)
from runtime.config_store import RuntimeStateStore
from runtime.secret_ref import SecretRefError, resolve_api_key
from runtime.session_journal import record_approval_outcome

logger = logging.getLogger("flashagent.runtime.channels")

#: runner 回调类型与 :mod:`runtime.channels.wecom` 同源（``RunnerCallback`` 直接导入），
#: 避免「一处改契约、另一处忘改」的漂移 —— BUG-R3-001 正是回调只回字符串、
#: 丢掉了「这次执行失败」的信息。

#: 通道运行状态
STATUS_DISABLED = "disabled"
STATUS_IDLE = "idle"  # 未配置长连接（仅出站）
STATUS_CONNECTING = "connecting"
STATUS_CONNECTED = "connected"
STATUS_RECONNECTING = "reconnecting"
STATUS_CREDENTIAL_MISSING = "credential_missing"
STATUS_ERROR = "error"
#: 同 bot_id 有新连接上线，本连接被企微踢下线；不再重连（避免互踢风暴）。
STATUS_KICKED = "kicked"


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _settings_fingerprint(settings: dict[str, Any]) -> str:
    payload = json.dumps(settings, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _credential_fingerprint(secret: str | None, error: str | None) -> str:
    """凭据状态指纹（只用于「密钥变了就重建连接」判定）。

    v1.3.1 方案乙：bot secret 由 CONFIG_FETCH 动态注入，配置体（settings）本身不会变。
    如果只按 settings 做差量，轮换密钥后 Runtime 仍抱着旧连接/旧值 —— 「改密钥即时
    生效」就是空话。因此把**解析结果**（有值/缺失及值本身）并入指纹：

    - 只做一次 sha256 截断，不可逆；指纹本身不进日志/快照，明文永不外泄；
    - 缺失→命中、命中→轮换、轮换→缺失都会改变指纹 → 触发 ``_stop`` + ``_start``；
    - 同样的 settings + 同样的凭据保持同一指纹 → 幂等收敛不重建连接。
    """
    material = f"secret:{secret}" if secret else f"error:{error or 'none'}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]


@dataclass(slots=True)
class ChannelRuntime:
    """单通道运行态（进程内，不落盘；配置与去重/审批落盘在状态目录）。"""

    config: WeComConfig
    fingerprint: str
    channel: WeComChannel
    connection: WeComLongConnection | None = None
    task: asyncio.Task | None = None
    status: str = STATUS_IDLE
    credential: str | None = None
    last_error: str | None = None
    started_at: str = field(default_factory=utc_now)
    connected_since: str | None = None
    #: **已处理的入站消息数**（不是「本轮收发循环返回的帧数」）—— 口径见
    #: :func:`_sync_inbound_handled`。FIX-J3-P1：旧口径在健康长连接下恒为 0，
    #: 直接把「入站已处理并回包」显示成「入站处理数为 0」。
    inbound_handled: int = 0
    outbound_sent: int = 0
    reconnect_delays: list[float] = field(default_factory=list)
    stop_requested: bool = False

    @property
    def name(self) -> str:
        return self.config.name or self.config.bot_id or "wecom"


def _sync_inbound_handled(record: ChannelRuntime) -> None:
    """把连接器的「已处理消息数」同步到运行态（只增不减）。

    FIX-J3-P1 根因之一：``record.inbound_handled`` 过去统计的是
    ``WeComLongConnection.run_once()`` **本轮返回的帧数**，而 ``run_once`` 在长连接
    存活期间会一直阻塞在收发循环里（每帧处理完继续收），只有断线/被踢才返回 ——
    于是健康连接下该字段恒为 0。企微入站逐条处理并逐条回包时，Console 通道状态却
    显示 ``inbound_types={text:3}, inbound_handled=0``，v1.1 旅程据此误判「热加载
    后入站不处理」（P1）。

    真实计数在 ``WeComLongConnection.processed``（每条回调 = ``handle`` + 回包完成后
    +1）。这里取「连接累计值」与「已记录值」的较大者：既能在不断线时实时增长，
    重连后连接计数从 0 重新累计时也不会把历史值抹掉。
    """
    connection = record.connection
    processed = int(getattr(connection, "processed", 0) or 0) if connection is not None else 0
    if processed > record.inbound_handled:
        record.inbound_handled = processed


class ChannelManager:
    """通道生命周期与消息链路（可注入 transport/runner，便于测试）。"""

    def __init__(
        self,
        *,
        runtime_id: str,
        store: RuntimeStateStore | None = None,
        state_dir: str | Path | None = None,
        runner: RunnerCallback | None = None,
        approval_runner: ApprovalRunnerCallback | None = None,
        transport_factory_factory: Callable[[WeComConfig, str | None], Any] | None = None,
        outbound_factory: Callable[[WeComConfig, str | None], Any] | None = None,
        environ: dict[str, str] | None = None,
        audit_sink: Callable[[dict[str, Any]], Any] | None = None,
    ) -> None:
        self.runtime_id = runtime_id
        self.store = store
        self.state_dir = Path(state_dir) if state_dir else None
        self._runner = runner
        #: 带上下文的 runner（AUD-002/003：工具链 + 风险级审批）。
        self._approval_runner = approval_runner
        #: v1.3.1 AUDIT-FIX P2-1：通道决策审计出口（透传给每个 WeComChannel；
        #: Runtime 未装配时决策照常执行、只留本地日志）。
        self._audit_sink = audit_sink
        self._transport_factory_factory = (
            transport_factory_factory or self._default_transport_factory
        )
        self._outbound_factory = outbound_factory or self._default_outbound
        self._environ = environ if environ is not None else os.environ
        self.channels: dict[str, ChannelRuntime] = {}
        # 入站媒体落盘根：FA_RUNTIME_WORKSPACE（compose 挂 /workspace）优先，
        # 否则取状态目录同级的 workspace（测试/本地开发）。
        self.workspace_root = resolve_media_root(
            state_dir=(store.root if store is not None else self.state_dir)
        )
        self.media_limits = MediaLimits.from_env()
        self.applied_generation = 0
        self.last_applied_at: str | None = None
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------------ 装配
    def set_runner(
        self,
        runner: RunnerCallback | None,
        *,
        approval_runner: ApprovalRunnerCallback | None = None,
    ) -> None:
        """注入入站 → Runner 的执行回调（通常是 Runtime 的 ``/v1/execute`` 内部路径）。

        ``approval_runner`` 是**带工具链的审批 runner**（AUD-002/003）：装配后通道不再
        用文本关键词判断写任务，而是由工具 ``risk_level`` 决定是否挂起，并在批准后按
        原工具调用重放。未提供时通道退回两参旧契约（无工具场景）。
        """
        self._runner = runner
        self._approval_runner = approval_runner
        for record in self.channels.values():
            record.channel.runner = runner
            record.channel.approval_runner = approval_runner

    def _resolve_secret(self, config: WeComConfig) -> tuple[str | None, str | None]:
        """解析 BotSecret；返回 ``(secret, error)``，绝不回显明文。

        v1.3.1 方案乙（人类裁决）的解析顺序：

        1. ``bot_secret_ref`` **优先**：SecretRef 名 → Console 在 ``CONFIG_FETCH`` 应答
           里注入（与 ``provider.api_key_ref`` 同口径）、Runtime 落 0600 ``secrets.json``
           的明文。写了 ref 就**必须**解析成功（fail-closed）——**绝不**回落
           ``secret_env``/别的密钥，否则「切 ref 失败」会静默用旧容器 env，运维以为
           轮换已生效；
        2. ``secret_env``（旧配置兼容）：只有**没有 ref** 时才读容器环境变量。

        错误码只含引用名/变量名（``SECRET_REF_UNRESOLVED:<ref>`` /
        ``SECRET_ENV_MISSING:<env>``）；明文不进日志、遥测、回执与快照。
        """
        ref = (config.bot_secret_ref or "").strip()
        if ref:
            try:
                return resolve_api_key(ref, self.store.secret_values() if self.store else {}), None
            except SecretRefError as exc:
                return None, f"{exc.code}:{ref}"
        name = (config.secret_env or "").strip()
        if not name:
            return None, None
        value = self._environ.get(name) or ""
        if not value:
            return None, f"SECRET_ENV_MISSING:{name}"
        return value, None

    def _default_transport_factory(self, config: WeComConfig, secret: str | None):
        # MAJOR-01：真实企微智能机器人长连接协议（订阅式 ws 网关）。
        url = config.long_connection_url or DEFAULT_BOT_WS_URL
        return wecom_bot_transport_factory(
            url,
            bot_id=config.bot_id,
            secret=secret,
            heartbeat_seconds=config.heartbeat_seconds,
        )

    def _default_outbound(self, config: WeComConfig, secret: str | None) -> Any:
        if not config.outbound_url:
            return None
        return HttpOutbound(config.outbound_url, secret=secret)

    # ------------------------------------------------------------------ 配置收敛
    async def apply_config(self, config: dict[str, Any] | None) -> list[dict[str, Any]]:
        """按生效配置收敛通道：新增/变更重建、删除停止。"""
        async with self._lock:
            wanted: dict[str, dict[str, Any]] = {}
            for entry in (config or {}).get("channels") or []:
                if not isinstance(entry, dict):
                    continue
                if str(entry.get("channel_type") or "") != "wecom":
                    continue
                name = str(entry.get("name") or entry.get("id") or "")
                if not name:
                    continue
                if entry.get("enabled") is False:
                    continue
                settings = dict(entry.get("settings") or {})
                secret_ref_name = str(entry.get("secret_ref_name") or "")
                if secret_ref_name:
                    settings["secret_ref_name"] = secret_ref_name
                wanted[name] = settings

            # 1) 停掉消失/被禁用的通道
            for name in list(self.channels):
                if name not in wanted:
                    await self._stop(name, reason="removed_from_config")

            # 2) 新增或重建变更的通道（settings 或**解析后的凭据**变化都重建）
            for name, settings in wanted.items():
                cfg = WeComConfig.from_settings(settings, runtime_id=self.runtime_id, name=name)
                secret, error = self._resolve_secret(cfg)
                fingerprint = (
                    f"{_settings_fingerprint(settings)}:{_credential_fingerprint(secret, error)}"
                )
                existing = self.channels.get(name)
                if existing is not None and existing.fingerprint == fingerprint:
                    continue
                if existing is not None:
                    await self._stop(name, reason="settings_changed")
                await self._start(name, settings, fingerprint)

            self.applied_generation += 1
            self.last_applied_at = utc_now()
            snapshot = self.snapshot()
        logger.info(
            "channels reconciled generation=%s active=%s",
            self.applied_generation,
            [item["name"] for item in snapshot],
        )
        return snapshot

    async def _start(self, name: str, settings: dict[str, Any], fingerprint: str) -> None:
        cfg = WeComConfig.from_settings(settings, runtime_id=self.runtime_id, name=name)
        state_dir = self.state_dir / name if self.state_dir else None
        # 入站媒体（图片/文件/语音/视频）落盘到工作区：/workspace/media/<session>/<msg>.<ext>
        media = MediaIngestor(root=self.workspace_root, limits=self.media_limits)
        channel = WeComChannel(
            cfg, store=self.store, runner=self._runner,
            approval_runner=self._approval_runner, state_dir=state_dir,
            media=media,
            audit_sink=self._audit_sink,
        )
        record = ChannelRuntime(config=cfg, fingerprint=fingerprint, channel=channel)
        self.channels[name] = record

        secret, error = self._resolve_secret(cfg)
        if error:
            record.status = STATUS_CREDENTIAL_MISSING
            record.last_error = error
            logger.warning(
                "channel %s credential missing secret_env=%s secret_ref=%s",
                name, cfg.secret_env or "-",
                cfg.bot_secret_ref or cfg.secret_ref_name or "-",
            )
            return
        record.credential = secret

        if not cfg.long_connection_url:
            record.status = STATUS_IDLE
            logger.info("channel %s configured without long connection (outbound only)", name)
            return
        # 指向官方网关却没有密钥：绝不尝试「匿名订阅」，直接按凭据缺失处理（fail-closed）。
        if is_official_gateway(cfg.long_connection_url) and not secret:
            record.status = STATUS_CREDENTIAL_MISSING
            record.last_error = "SECRET_REQUIRED_FOR_REAL_GATEWAY"
            logger.warning(
                "channel %s targets official gateway without secret_env=%s secret_ref=%s",
                name, cfg.secret_env or "-", cfg.bot_secret_ref or cfg.secret_ref_name or "-",
            )
            return

        factory = self._transport_factory_factory(cfg, secret)
        record.connection = WeComLongConnection(
            channel,
            factory,
            max_backoff_seconds=cfg.reconnect_max_seconds,
            heartbeat_seconds=cfg.heartbeat_seconds,
        )
        record.status = STATUS_CONNECTING
        record.task = asyncio.create_task(self._run(record), name=f"wecom:{name}")
        logger.info(
            "channel %s long connection scheduled url=%s bot_id=%s heartbeat=%.0fs",
            name, cfg.long_connection_url, cfg.bot_id or "-", cfg.heartbeat_seconds,
        )

    async def _run(self, record: ChannelRuntime) -> None:
        """连接循环：连上 → 收完（断开/出错）→ 指数退避 → 重连。"""
        backoff = 1.0
        connection = record.connection
        if connection is None:
            return
        while not record.stop_requested:
            try:
                frames = await connection.run_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 单次失败不影响重连
                connection.last_error = f"{type(exc).__name__}: {str(exc)[:200]}"
                frames = 0
            if record.stop_requested:
                break
            _sync_inbound_handled(record)
            if connection.kicked:
                # 同 bot 的新连接把我们踢下线：立即停止，不进入重连（否则互踢成风暴）。
                record.status = STATUS_KICKED
                record.last_error = connection.last_error or "disconnected_by_new_connection"
                logger.warning(
                    "channel %s kicked by new connection bot_id=%s; not reconnecting",
                    record.name, record.config.bot_id or "-",
                )
                break
            record.last_error = connection.last_error
            if connection.connected:
                record.status = STATUS_CONNECTED
                record.connected_since = record.connected_since or utc_now()
            # 断开后进入退避；收到过帧说明链路是活的，退避重置
            if frames:
                backoff = 1.0
            ceiling = min(float(record.config.reconnect_max_seconds), RECONNECT_MAX_CAP_SECONDS)
            delay = min(ceiling, backoff)
            record.reconnect_delays.append(delay)
            record.reconnect_delays = record.reconnect_delays[-10:]
            record.status = STATUS_RECONNECTING
            if connection.last_error:
                logger.warning(
                    "channel %s disconnected error=%s retry_in=%.1fs",
                    record.name, connection.last_error, delay,
                )
            connection.reconnects += 1
            try:
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                raise
            backoff = min(ceiling, backoff * 2)
        if record.stop_requested:
            record.status = STATUS_IDLE

    async def _stop(self, name: str, *, reason: str) -> None:
        record = self.channels.pop(name, None)
        if record is None:
            return
        record.stop_requested = True
        task = record.task
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        logger.info("channel %s stopped reason=%s", name, reason)

    async def aclose(self) -> None:
        async with self._lock:
            for name in list(self.channels):
                await self._stop(name, reason="shutdown")

    # ------------------------------------------------------------------ 查询
    def snapshot(self) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for record in self.channels.values():
            items.append(self._describe(record))
        return items

    def _effective_status(self, record: ChannelRuntime) -> str:
        """连接存活时状态必须如实为 ``connected``（``_run`` 阻塞在收发循环里）。"""
        connection = record.connection
        if connection is not None and connection.connected:
            if record.status in {STATUS_CONNECTING, STATUS_RECONNECTING}:
                record.status = STATUS_CONNECTED
                record.connected_since = record.connected_since or utc_now()
            # MINOR-07：链路活着就不该继续展示上一轮的 last_error。
            record.last_error = None
        return record.status

    def _card_attention(self, record: ChannelRuntime) -> str:
        """卡片可达性告警：``ok`` / ``offline`` / ``kicked`` / ``disabled``。

        约束4（离线）：长连接断开时 Console 侧必须醒目提示 —— 卡片仍可点，但事件
        只推给活动长连接，离线期间的点击不会补投（真机取证 §5.5）。
        """
        if not record.config.approval_card_enabled:
            return "disabled"
        if record.status == STATUS_KICKED:
            return "kicked"
        if not record.config.long_connection_url:
            return "outbound_only"
        connection = record.connection
        if connection is None or not connection.connected:
            return "offline"
        return "ok"

    def _card_state(self, record: ChannelRuntime) -> dict[str, Any]:
        channel = record.channel
        return {
            "enabled": bool(record.config.approval_card_enabled),
            "business_write": bool(record.config.approval_card_business_write),
            "attention": self._card_attention(record),
            "pending_events": channel.card_events.pending_count(),
            "events": channel.card_events.count(),
            "sent": channel.cards_sent,
            "send_failures": channel.card_send_failures,
            "decisions": channel.card_decisions,
            "denied": channel.card_decision_denied,
            "refreshes": channel.card_refreshes,
            # v1.3.5 FIX-SKILL-WORKDIR-UX：最近一次「审批挂起但没发卡」的原因
            # （flag_off / risk_gated / no_pending_tool_calls / no_approver），
            # 「卡片不弹」一眼可判，不用翻 channel.log。
            "last_card_skip_reason": getattr(channel, "last_card_skip_reason", None),
            "last_card_skip_at": getattr(channel, "last_card_skip_at", None),
            "last_card_skip_approval_id": getattr(
                channel, "last_card_skip_approval_id", None
            ),
        }

    def _describe(self, record: ChannelRuntime) -> dict[str, Any]:
        connection = record.connection
        status = self._effective_status(record)
        # FIX-J3-P1：长连接存活期间 ``run_once`` 不返回，计数必须在快照时实时同步，
        # 否则「已处理 3 条」在 Console 上仍然显示 0。
        _sync_inbound_handled(record)
        return {
            "name": record.name,
            "channel_type": "wecom",
            "bot_id": record.config.bot_id,
            "status": status,
            "connected": bool(connection.connected) if connection else False,
            "protocol": "wecom_aibot_ws",
            "subscribed": bool(getattr(connection.transport, "subscribed", False))
                          if connection and connection.transport is not None else False,
            "long_connection": bool(record.config.long_connection_url),
            "outbound": ("http" if record.config.outbound_url else
                         ("ws" if record.config.long_connection_url else "none")),
            "heartbeat_seconds": record.config.heartbeat_seconds,
            "reconnect_max_seconds": record.config.reconnect_max_seconds,
            "reconnects": connection.reconnects if connection else 0,
            "heartbeats": connection.heartbeats if connection else 0,
            "inbound_handled": record.inbound_handled,
            "outbound_sent": record.outbound_sent,
            # v1.3.1 F3 P1：原生审批卡片可观测面。``attention`` = offline/kicked 时
            # Console 必须醒目提示「卡片不可达、离线点击会丢」（约束4）—— 用户对着
            # 一张点不动的卡等待，比明确告知更糟。
            "approval_card": self._card_state(record),
            "card_attention": self._card_attention(record),
            # 入站媒体可观测（WC-002 / t_fd917460）：按消息类型分类计数 + 落盘/失败数。
            "inbound_types": dict(record.channel.type_counts),
            "media_ingested": record.channel.media_ingested,
            "media_failed": record.channel.media_failed,
            "workspace": str(self.workspace_root),
            # DEF-014：回包被网关拒收的次数（拒收不再断开长连接，只计数 + 可观测）
            "respond_failures": connection.respond_failures if connection else 0,
            "last_respond_error": connection.last_respond_error if connection else None,
            "recent_reconnect_delays": list(record.reconnect_delays),
            "credential": "configured" if record.credential else
                          ("missing" if record.status == STATUS_CREDENTIAL_MISSING else "none"),
            "secret_ref_name": record.config.secret_ref_name,
            "bot_secret_ref": record.config.bot_secret_ref,
            "last_error": record.last_error,
            "started_at": record.started_at,
            "connected_since": record.connected_since,
        }

    def _record(self, name: str) -> ChannelRuntime | None:
        if name in self.channels:
            return self.channels[name]
        for record in self.channels.values():
            if record.config.bot_id and record.config.bot_id == name:
                return record
        return None

    def state(self, name: str) -> dict[str, Any]:
        record = self._record(name)
        if record is None:
            return {"name": name, "status": "not_found"}
        return self._describe(record)

    # ------------------------------------------------------------------ 控制面动作
    async def connect(self, name: str, *, timeout_seconds: float = 10.0) -> dict[str, Any]:
        """建立/确认长连接（配置缺失时明确报错，绝不假装已连接）。"""
        record = self._record(name)
        if record is None:
            return {"ok": False, "error_code": "CHANNEL_NOT_FOUND", "name": name}
        if not record.config.long_connection_url:
            return {
                "ok": False, "error_code": "CHANNEL_LONG_CONNECTION_UNCONFIGURED",
                "name": record.name,
            }
        if record.status == STATUS_CREDENTIAL_MISSING:
            return {
                "ok": False, "error_code": "CHANNEL_CREDENTIAL_MISSING",
                "name": record.name, "detail": record.last_error,
            }
        if record.task is None or record.task.done():
            await self._start(record.name, self._settings_of(record), record.fingerprint)
            record = self._record(name) or record
        deadline = asyncio.get_running_loop().time() + timeout_seconds
        while asyncio.get_running_loop().time() < deadline:
            connection = record.connection
            if connection is not None and connection.connected:
                return {"ok": True, "status": record.status, "channel": self._describe(record)}
            if record.status == STATUS_ERROR:
                break
            await asyncio.sleep(0.05)
        return {
            "ok": False,
            "error_code": "CHANNEL_CONNECT_TIMEOUT",
            "status": record.status,
            "channel": self._describe(record),
        }

    def _settings_of(self, record: ChannelRuntime) -> dict[str, Any]:
        cfg = record.config
        return {
            "bot_id": cfg.bot_id,
            "allowed_users": cfg.allowed_users,
            "allowed_groups": cfg.allowed_groups,
            "require_mention": cfg.require_mention,
            "ack_message": cfg.ack_message,
            "max_segment_chars": cfg.max_segment_chars,
            "write_approval_required": cfg.write_approval_required,
            "approvers": cfg.approvers,
            "approval_ttl_seconds": cfg.approval_ttl_seconds,
            "require_four_eyes": cfg.require_four_eyes,
            "approval_card_enabled": cfg.approval_card_enabled,
            "approval_card_business_write": cfg.approval_card_business_write,
            "dedupe_ttl_seconds": cfg.dedupe_ttl_seconds,
            "reconnect_max_seconds": cfg.reconnect_max_seconds,
            "heartbeat_seconds": cfg.heartbeat_seconds,
            "long_connection_url": cfg.long_connection_url,
            "outbound_url": cfg.outbound_url,
            "secret_env": cfg.secret_env,
            "bot_secret_ref": cfg.bot_secret_ref,
            "secret_ref_name": cfg.secret_ref_name,
        }

    async def send(
        self,
        name: str,
        *,
        text: str,
        chat_type: str = "single",
        chat_id: str = "",
        user_id: str = "",
        trace_id: str = "",
    ) -> dict[str, Any]:
        """出站发送：按 ``max_segment_chars`` 分段后投递（HTTP 或长连接回帧）。"""
        record = self._record(name)
        if record is None:
            return {"ok": False, "error_code": "CHANNEL_NOT_FOUND", "name": name}
        body = (text or "").strip()
        if not body:
            return {"ok": False, "error_code": "MESSAGE_TEXT_REQUIRED"}
        if chat_type not in {"single", "group"}:
            return {"ok": False, "error_code": "INVALID_CHAT_TYPE"}
        if chat_type == "group" and not chat_id:
            return {"ok": False, "error_code": "CHAT_ID_REQUIRED"}
        if chat_type == "single" and not user_id:
            return {"ok": False, "error_code": "USER_ID_REQUIRED"}
        segments = chunk_message(body, max_chars=record.config.max_segment_chars)
        outbound = self._outbound_factory(record.config, record.credential)
        target_chat = chat_id if chat_type == "group" else user_id
        sent: list[dict[str, Any]] = []
        for index, segment in enumerate(segments):
            if outbound is not None:
                payload = {
                    "type": "outbound",
                    "bot_id": record.config.bot_id,
                    "msg_id": f"out-{record.name}-{utc_now()}-{index}",
                    "chat_type": chat_type,
                    "chat_id": chat_id,
                    "user_id": user_id,
                    "text": segment,
                    "segment_index": index,
                    "segment_count": len(segments),
                    "trace_id": trace_id or None,
                    "at": utc_now(),
                }
                result = await outbound.send(payload)
            else:
                # 真实协议主动发送：aibot_send_msg + **markdown** 消息体（官方允许的
                # 主动发送类型是 markdown/template_card/媒体，没有 text；DEF-014）。
                result = await self._send_over_connection(
                    record, target_chat, markdown_body(segment)
                )
            sent.append({"segment_index": index, **result})
            if result.get("status") not in {"sent", "ok"}:
                break
        failed = next((item for item in sent if item.get("status") not in {"sent", "ok"}), None)
        if failed is None:
            record.outbound_sent += len(sent)
        return {
            "ok": failed is None,
            "name": record.name,
            "segments": len(segments),
            "sent": len([item for item in sent if item.get("status") in {"sent", "ok"}]),
            "mode": "http" if outbound is not None else "ws",
            "results": sent,
            "error_code": (failed or {}).get("error_code"),
        }

    async def _send_over_connection(
        self, record: ChannelRuntime, chatid: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        connection = record.connection
        transport = connection.transport if connection is not None else None
        if transport is None:
            return {"status": "not_connected", "error_code": "CHANNEL_NOT_CONNECTED"}
        try:
            await transport.send_message(chatid, body)
        except Exception as exc:  # noqa: BLE001
            return {
                "status": "failed",
                "error_code": "CHANNEL_SEND_FAILED",
                "error": type(exc).__name__,
            }
        return {"status": "sent"}

    async def test(
        self, name: str, *, text: str = "", timeout_seconds: float = 10.0,
        chat_type: str = "single", chat_id: str = "", user_id: str = "",
    ) -> dict[str, Any]:
        """连通性自测：确认长连接可用（配置了长连接时）并投递一条测试消息。"""
        record = self._record(name)
        if record is None:
            return {"ok": False, "error_code": "CHANNEL_NOT_FOUND", "name": name}
        connected: dict[str, Any] = {"ok": True, "skipped": True}
        if record.config.long_connection_url:
            connected = await self.connect(name, timeout_seconds=timeout_seconds)
            if not connected.get("ok"):
                return {"ok": False, "step": "connect", **connected}
        target_user = user_id or (record.config.allowed_users[0] if record.config.allowed_users else "")
        target_chat = chat_id or (record.config.allowed_groups[0] if record.config.allowed_groups else "")
        payload_text = text or f"FlashAgent 通道连通性测试（{record.name}）"
        if chat_type == "group" and not target_chat:
            return {"ok": False, "step": "send", "error_code": "CHAT_ID_REQUIRED"}
        if chat_type == "single" and not target_user:
            return {"ok": False, "step": "send", "error_code": "USER_ID_REQUIRED"}
        delivered = await self.send(
            name, text=payload_text, chat_type=chat_type,
            chat_id=target_chat, user_id=target_user, trace_id="channel-test",
        )
        return {"ok": bool(delivered.get("ok")), "step": "send", "connect": connected,
                "delivery": delivered, "channel": self._describe(record)}

    # ------------------------------------------------------------------ 审批（WC-006）
    def approvals(self, name: str) -> dict[str, Any]:
        """审批列表（DEF-015）：``items`` 为全部审批项，结构与 Console 契约同源。

        ``pending`` 保留为「仅待审批」的兼容视图（既有调用点/用例依赖）。
        """
        record = self._record(name)
        if record is None:
            return {"ok": False, "error_code": "CHANNEL_NOT_FOUND", "name": name}
        items = [
            approval_payload(item, ttl_seconds=record.channel.approvals.ttl_seconds)
            for item in record.channel.approvals.snapshot()
        ]
        return {
            "ok": True,
            "items": items,
            "pending": [item for item in items if item["status"] == "pending"],
            "count": len(items),
        }

    async def approve(
        self, name: str, *, approval_id: str, approved: bool, decided_by: str
    ) -> dict[str, Any]:
        record = self._record(name)
        if record is None:
            return {"ok": False, "error_code": "CHANNEL_NOT_FOUND"}
        before = record.channel.approvals.get(approval_id) or {}
        result = await record.channel.approve(
            approval_id, approved=approved, decided_by=decided_by
        )
        status = str(result.get("status") or "")
        if status in {"executed", "failed", "rejected", "pending_more"}:
            # BUG-R3-001：失败时也必须把**如实的故障提示**投递给用户。旧实现只投递
            # executed 的空回复，被 send() 拒为 MESSAGE_TEXT_REQUIRED —— 用户既没拿到
            # 结果也没拿到任何说明。失败时 reply 是 Runtime 的 user_message（如
            # 「模型服务暂时不可用，本次执行未完成。」）。
            # BUG-R4-002：拒绝与批准必须对称 —— 拒绝路径此前只回写状态、不投递，
            # 用户被拒后收不到任何说明；现在同样走 send()（同分段/同通道机制）。
            # ``already_decided``/``in_progress`` 是重放，不重复投递（幂等）。
            chat_type = str(before.get("chat_type") or "single")
            delivered = await self.send(
                name,
                text=result.get("reply") or "",
                chat_type=chat_type,
                chat_id=str(before.get("chat_id") or ""),
                user_id=str(before.get("user_id") or ""),
                trace_id=approval_id,
            )
            result["delivery"] = delivered
            # AUD-007：终态回执必须落进**同一会话历史**，会话侧才能核验「最终执行状态」。
            # 回执文本与主动发送的完全一致（执行结果 / 失败提示 / 拒绝说明），
            # 幂等跳过由 ``record_approval_outcome`` 负责（Runtime 已落盘时不重复）。
            journal = record_approval_outcome(
                self.store, before, status=status, reply=str(result.get("reply") or "")
            )
            result["session_journal"] = journal
        # v1.3.1 F3 P1：Console 决策后立即刷新同一审批单的企微卡片。
        # 卡片更新失败只影响展示，不影响审批结果（设计 §5 双通道一致性）。
        connection = record.connection
        if connection is not None and status in {
            "executed", "failed", "rejected", "pending_more",
        }:
            try:
                await connection.refresh_approval_card(approval_id)
            except Exception as exc:  # noqa: BLE001 - 展示同步不影响审批
                logger.warning(
                    "approval card sync after console decision failed approval=%s error=%s",
                    approval_id, type(exc).__name__,
                )
        ok = status in {"executed", "rejected", "already_executed", "already_decided", "in_progress",
                        "pending_more"}
        response: dict[str, Any] = {"ok": ok, "result": result}
        if not ok:
            # 失败必须带可判定的错误码，Console 才能映射 404/503/502，而不是笼统报错。
            response["error_code"] = {
                "not_found": "APPROVAL_NOT_FOUND",
                "no_runner": "APPROVAL_RUNNER_UNAVAILABLE",
                # BUG-R3-001：审批已通过但这次执行失败（Provider 故障等），可重试。
                "failed": "APPROVAL_EXECUTION_FAILED",
            }.get(status, "APPROVAL_DECISION_FAILED")
            if status == "failed":
                notice = str(result.get("reply") or "").strip()
                response["message"] = (
                    f"审批已通过，但本次执行失败：{notice}（可再次批准重试）" if notice
                    else "审批已通过，但本次执行失败（可再次批准重试）"
                )
        return response

    # ------------------------------------------------------------------ 入站（测试/离线注入用）
    async def handle_inbound(self, name: str, message: InboundMessage) -> dict[str, Any]:
        record = self._record(name)
        if record is None:
            return {"ok": False, "error_code": "CHANNEL_NOT_FOUND"}
        result = await record.channel.handle(message)
        if result.segments:
            await self.send(
                record.name,
                text="".join(result.segments),
                chat_type=message.chat_type,
                chat_id=message.chat_id,
                user_id=message.user_id,
                trace_id=result.trace_id,
            )
        return {"ok": True, **result.as_dict()}
