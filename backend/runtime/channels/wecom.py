"""企业微信 Channel 适配器（WC-001~006，开发期使用 Mock 长连接）。

协议语义按需求实现，真实 SDK 验证留到测试阶段：

- 长连接：``WeComLongConnection`` 带心跳、指数退避重连、断线补发/去重；
- 消息去重/幂等：``msg_id`` 持久化去重（TTL），重复消息不重复响应/不重复业务写入；
- 白名单：allowed_users / allowed_groups；群聊 ``@`` 触发（require_mention）；
- Session 隔离：``runtime|wecom|user_id|conversation_id``，私聊 ``dm:<user>``、
  群聊 ``group:<chat_id>`` 互不串话；
- 即时确认：ack_message 单独发送，且不表示任务成功；
- 分段回复：按 ``max_segment_chars`` 切分，段间保留顺序与 trace 关联；
- 写任务审批：写类任务先挂起，审批通过后只执行一次（幂等）。
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Protocol

from runtime.config_store import RuntimeStateStore
from runtime.context_budget import SessionKey, is_reset_command

WRITE_HINTS = ("创建", "新建", "提交", "修改", "删除", "写入", "create", "update", "delete",
               "submit", "insert", "patch", "write")

#: 断线重连退避的硬上限（需求 WC-002：≤30s）。契约层已拒绝 >30 的配置，
#: 这里再夹一次，保证历史库中已存的大值也不会让退避突破 30 秒。
RECONNECT_MAX_CAP_SECONDS: float = 30.0


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _atomic_write(path: Path, payload: dict[str, Any]) -> None:
    import tempfile

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


@dataclass(slots=True)
class WeComConfig:
    bot_id: str
    runtime_id: str
    name: str = ""
    allowed_users: list[str] = field(default_factory=list)
    allowed_groups: list[str] = field(default_factory=list)
    require_mention: bool = True
    ack_message: str = ""
    max_segment_chars: int = 1200
    write_approval_required: bool = True
    dedupe_ttl_seconds: int = 300
    reconnect_max_seconds: float = 30.0
    heartbeat_seconds: float = 15.0
    long_connection_url: str = ""
    #: 出站发送地址（http(s)）；空表示走长连接回帧
    outbound_url: str = ""
    #: BotSecret 所在环境变量名（SecretRef 注入点）；空表示不注入凭据（仅 Mock 允许）
    secret_env: str = ""
    #: SecretRef 名称（仅用于日志/可观测，绝不含明文）
    secret_ref_name: str = ""

    @classmethod
    def from_settings(
        cls, settings: dict[str, Any], *, runtime_id: str, name: str = ""
    ) -> "WeComConfig":
        return cls(
            bot_id=str(settings.get("bot_id") or ""),
            runtime_id=runtime_id,
            name=name,
            allowed_users=list(settings.get("allowed_users") or []),
            allowed_groups=list(settings.get("allowed_groups") or []),
            require_mention=bool(settings.get("require_mention", True)),
            ack_message=str(settings.get("ack_message") or ""),
            max_segment_chars=int(settings.get("max_segment_chars", 1200)),
            write_approval_required=bool(settings.get("write_approval_required", True)),
            dedupe_ttl_seconds=int(settings.get("dedupe_ttl_seconds", 300)),
            reconnect_max_seconds=float(settings.get("reconnect_max_seconds", 30)),
            heartbeat_seconds=float(settings.get("heartbeat_seconds", 15)),
            long_connection_url=str(settings.get("long_connection_url") or ""),
            outbound_url=str(settings.get("outbound_url") or ""),
            secret_env=str(settings.get("secret_env") or ""),
            secret_ref_name=str(settings.get("secret_ref_name") or ""),
        )


@dataclass(slots=True)
class InboundMessage:
    msg_id: str
    user_id: str
    chat_type: str  # single | group
    chat_id: str = ""
    text: str = ""
    mentions_bot: bool = False
    timestamp: str = ""

    @property
    def conversation_id(self) -> str:
        return f"group:{self.chat_id}" if self.chat_type == "group" else f"dm:{self.user_id}"

    def session_key(self, runtime_id: str) -> str:
        return SessionKey(
            runtime_id=runtime_id, channel="wecom", user_id=self.user_id,
            conversation_id=self.conversation_id,
        ).as_string()


class DedupeStore:
    """按 msg_id 的去重（TTL）；持久化保证断线重连/进程重启后仍有效。"""

    def __init__(self, path: str | Path | None, *, ttl_seconds: int = 300) -> None:
        self.path = Path(path) if path else None
        self.ttl_seconds = ttl_seconds
        self._seen: dict[str, float] = {}
        if self.path is not None:
            try:
                value = json.loads(self.path.read_text(encoding="utf-8"))
                self._seen = {str(k): float(v) for k, v in (value.get("seen") or {}).items()}
            except (OSError, ValueError, AttributeError):
                self._seen = {}

    def _prune(self, now: float) -> None:
        cutoff = now - self.ttl_seconds
        self._seen = {k: v for k, v in self._seen.items() if v >= cutoff}

    def seen(self, msg_id: str) -> bool:
        now = time.time()
        self._prune(now)
        return msg_id in self._seen

    def mark(self, msg_id: str) -> None:
        now = time.time()
        self._seen[msg_id] = now
        if self.path is not None:
            _atomic_write(self.path, {"seen": self._seen})


class ApprovalStore:
    """写任务审批（WC-006）：挂起 → 批准/拒绝 → 最多执行一次。"""

    def __init__(self, path: str | Path | None) -> None:
        self.path = Path(path) if path else None
        self._items: dict[str, dict[str, Any]] = {}
        if self.path is not None:
            try:
                self._items = json.loads(self.path.read_text(encoding="utf-8")).get("items", {})
            except (OSError, ValueError, AttributeError):
                self._items = {}

    def _persist(self) -> None:
        if self.path is not None:
            _atomic_write(self.path, {"items": self._items})

    def create(self, *, message: InboundMessage, session_key: str, text: str) -> dict[str, Any]:
        approval_id = str(uuid.uuid4())
        item = {
            "id": approval_id,
            "status": "pending",
            "msg_id": message.msg_id,
            "user_id": message.user_id,
            "chat_type": message.chat_type,
            "chat_id": message.chat_id,
            "session_key": session_key,
            "text": text,
            "created_at": utc_now(),
            "decided_at": None,
            "decided_by": None,
            "executed": False,
            "result": None,
        }
        self._items[approval_id] = item
        self._persist()
        return item

    def get(self, approval_id: str) -> dict[str, Any] | None:
        return self._items.get(approval_id)

    def pending(self) -> list[dict[str, Any]]:
        """待审批列表（``status == "pending"``），供控制面/API 查询。"""
        return [dict(item) for item in self._items.values() if item.get("status") == "pending"]

    def decide(self, approval_id: str, *, approved: bool, decided_by: str) -> dict[str, Any]:
        item = self._items.get(approval_id)
        if item is None:
            raise KeyError(approval_id)
        if item["status"] == "pending":
            item["status"] = "approved" if approved else "rejected"
            item["decided_at"] = utc_now()
            item["decided_by"] = decided_by
            self._persist()
        return item

    def mark_executed(self, approval_id: str, result: dict[str, Any]) -> None:
        item = self._items[approval_id]
        item["executed"] = True
        item["result"] = result
        self._persist()


def chunk_message(text: str, *, max_chars: int) -> list[str]:
    """按字符上限分段，尽量在换行处切分；保证顺序且不丢内容。"""
    limit = max(50, int(max_chars))
    if len(text) <= limit:
        return [text] if text else []
    segments: list[str] = []
    remaining = text
    while len(remaining) > limit:
        window = remaining[:limit]
        cut = window.rfind("\n")
        if cut < limit // 2:
            cut = limit
        segments.append(remaining[:cut])
        remaining = remaining[cut:]
    if remaining:
        segments.append(remaining)
    return segments


def is_write_task(text: str) -> bool:
    lowered = (text or "").lower()
    return any(hint in lowered for hint in WRITE_HINTS)


RunnerCallback = Callable[[str, str], Awaitable[str] | str]


@dataclass(slots=True)
class HandleResult:
    status: str
    trace_id: str
    session_key: str
    segments: list[str] = field(default_factory=list)
    approval_id: str | None = None
    reply: str = ""
    reason: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "trace_id": self.trace_id,
            "session_key": self.session_key,
            "segments": self.segments,
            "approval_id": self.approval_id,
            "reply": self.reply,
            "reason": self.reason,
        }


class WeComChannel:
    def __init__(
        self,
        config: WeComConfig,
        *,
        store: RuntimeStateStore | None = None,
        runner: RunnerCallback | None = None,
        dedupe: DedupeStore | None = None,
        approvals: ApprovalStore | None = None,
        state_dir: str | Path | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.runner = runner
        base = Path(state_dir) if state_dir else None
        self.dedupe = dedupe or DedupeStore(
            base / "wecom_dedupe.json" if base else None,
            ttl_seconds=config.dedupe_ttl_seconds,
        )
        self.approvals = approvals or ApprovalStore(
            base / "wecom_approvals.json" if base else None
        )
        self.log: list[dict[str, Any]] = []

    # --- 校验 ---
    def _allowed(self, message: InboundMessage) -> tuple[bool, str]:
        if self.config.allowed_users and message.user_id not in self.config.allowed_users:
            return False, "USER_NOT_ALLOWED"
        if message.chat_type == "group":
            if self.config.allowed_groups and message.chat_id not in self.config.allowed_groups:
                return False, "GROUP_NOT_ALLOWED"
            if self.config.require_mention and not message.mentions_bot:
                return False, "MENTION_REQUIRED"
        return True, ""

    # --- 入口 ---
    async def handle(self, message: InboundMessage) -> HandleResult:
        trace_id = f"wecom-{uuid.uuid4().hex[:12]}"
        session_key = message.session_key(self.config.runtime_id)
        self.log.append({
            "msg_id": message.msg_id, "chat_type": message.chat_type,
            "user_id": message.user_id, "trace_id": trace_id, "at": utc_now(),
        })
        if self.dedupe.seen(message.msg_id):
            return HandleResult(status="duplicate", trace_id=trace_id,
                                session_key=session_key, reason="DUPLICATE_MSG_ID")
        self.dedupe.mark(message.msg_id)

        allowed, reason = self._allowed(message)
        if not allowed:
            return HandleResult(status="ignored", trace_id=trace_id,
                                session_key=session_key, reason=reason)

        text = (message.text or "").strip()
        if is_reset_command(text):
            if self.store is not None:
                self.store.reset_session(session_key)
            reply = "会话已重置（/new）。"
            return HandleResult(
                status="reset", trace_id=trace_id, session_key=session_key,
                segments=chunk_message(reply, max_chars=self.config.max_segment_chars),
                reply=reply,
            )

        # 即时确认（WC-004）：确认不代表任务已成功
        ack = self.config.ack_message
        if self.config.write_approval_required and is_write_task(text):
            approval = self.approvals.create(
                message=message, session_key=session_key, text=text
            )
            reply = f"该任务涉及写操作，需人工审批（approval_id={approval['id']}）。"
            segments = ([ack] if ack else []) + chunk_message(
                reply, max_chars=self.config.max_segment_chars
            )
            return HandleResult(
                status="approval_required", trace_id=trace_id, session_key=session_key,
                segments=segments, approval_id=approval["id"], reply=reply,
            )

        if self.runner is None:
            reply = "Runner 未接入，无法处理该消息。"
            return HandleResult(status="no_runner", trace_id=trace_id,
                                session_key=session_key, reply=reply)

        result = self.runner(session_key, text)
        if asyncio.iscoroutine(result):
            result = await result
        reply = str(result or "")
        segments = ([ack] if ack else []) + chunk_message(
            reply, max_chars=self.config.max_segment_chars
        )
        return HandleResult(status="replied", trace_id=trace_id, session_key=session_key,
                            segments=segments, reply=reply)

    async def approve(
        self,
        approval_id: str,
        *,
        approved: bool,
        decided_by: str,
        runner: RunnerCallback | None = None,
    ) -> dict[str, Any]:
        try:
            item = self.approvals.get(approval_id)
            if item is None:
                raise KeyError(approval_id)
            item = self.approvals.decide(approval_id, approved=approved, decided_by=decided_by)
        except KeyError:
            return {"status": "not_found", "approval_id": approval_id}
        if not approved:
            return {"status": "rejected", "approval_id": approval_id, "item": item}
        if item.get("executed"):
            # 幂等：重复审批不重复写业务系统
            return {"status": "already_executed", "approval_id": approval_id,
                    "item": item, "replayed": True}
        callback = runner or self.runner
        if callback is None:
            return {"status": "no_runner", "approval_id": approval_id, "item": item}
        result = callback(item["session_key"], item["text"])
        if asyncio.iscoroutine(result):
            result = await result
        reply = str(result or "")
        segments = chunk_message(reply, max_chars=self.config.max_segment_chars)
        outcome = {"status": "executed", "reply": reply, "segments": segments}
        self.approvals.mark_executed(approval_id, outcome)
        return {"status": "executed", "approval_id": approval_id, "item": item,
                "segments": segments, "reply": reply}


# ---------------------------------------------------------------------------
# Mock 长连接（WC-001/002）
# ---------------------------------------------------------------------------
class LongConnectionTransport(Protocol):
    async def connect(self) -> None: ...

    async def recv(self) -> dict[str, Any]: ...

    async def send(self, payload: dict[str, Any]) -> None: ...

    async def close(self) -> None: ...


class WeComLongConnection:
    """长连接循环：心跳、指数退避重连、重复消息去重、ACK 回执。

    真实企微 SDK 的握手/加密在测试阶段接入；本类只依赖 ``LongConnectionTransport``，
    Mock 与真实实现可替换。
    """

    def __init__(
        self,
        channel: WeComChannel,
        transport_factory: Callable[[], LongConnectionTransport],
        *,
        max_backoff_seconds: float | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        heartbeat_seconds: float | None = None,
    ) -> None:
        self.channel = channel
        self.transport_factory = transport_factory
        self.max_backoff_seconds = min(
            RECONNECT_MAX_CAP_SECONDS,
            float(max_backoff_seconds or channel.config.reconnect_max_seconds),
        )
        self.heartbeat_seconds = (
            heartbeat_seconds
            if heartbeat_seconds is not None
            else max(1.0, float(channel.config.heartbeat_seconds or 15.0))
        )
        self._sleep = sleep or asyncio.sleep
        self.connected = False
        self.reconnects = 0
        self.processed = 0
        self.heartbeats = 0
        self.last_error: str | None = None
        #: 当前存活传输（出站发送复用同一条长连接；断开时置空）
        self.transport: LongConnectionTransport | None = None

    async def run_once(self, *, max_frames: int | None = None) -> int:
        transport = self.transport_factory()
        try:
            await transport.connect()
        except Exception as exc:  # 连接失败交由上层退避
            self.last_error = f"{type(exc).__name__}: {exc}"
            return 0
        self.connected = True
        self.transport = transport
        frames = 0
        try:
            while max_frames is None or frames < max_frames:
                try:
                    # 心跳（WC-002）：心跳间隔内没有收到任何帧就主动发 ping，
                    # 发送失败即视为链路已死 → 断开进入重连退避。
                    frame = await asyncio.wait_for(
                        transport.recv(), timeout=self.heartbeat_seconds
                    )
                except asyncio.TimeoutError:
                    await transport.send({"type": "ping", "at": utc_now()})
                    self.heartbeats += 1
                    continue
                if frame.get("type") == "ping":
                    await transport.send({"type": "pong", "at": utc_now()})
                    continue
                if frame.get("type") == "closing":
                    self.last_error = "server_closing"
                    break
                if frame.get("type") != "message":
                    continue
                message = InboundMessage(
                    msg_id=str(frame.get("msg_id") or ""),
                    user_id=str(frame.get("user_id") or ""),
                    chat_type=str(frame.get("chat_type") or "single"),
                    chat_id=str(frame.get("chat_id") or ""),
                    text=str(frame.get("text") or ""),
                    mentions_bot=bool(frame.get("mentions_bot", False)),
                    timestamp=str(frame.get("timestamp") or ""),
                )
                result = await self.channel.handle(message)
                await transport.send({
                    "type": "ack", "msg_id": message.msg_id,
                    "status": result.status, "trace_id": result.trace_id,
                    "segments": result.segments, "approval_id": result.approval_id,
                })
                self.processed += 1
                frames += 1
        finally:
            self.connected = False
            self.transport = None
            await transport.close()
        return frames

    async def run_forever(self) -> None:
        backoff = 1.0
        while True:
            processed = await self.run_once()
            if processed:
                backoff = 1.0
            self.reconnects += 1
            await self._sleep(min(self.max_backoff_seconds, backoff))
            backoff = min(self.max_backoff_seconds, backoff * 2)
