"""管理控制协议 WSS 统一消息信封（需求 §7.5）。

本模块是 Console / Runtime / Node 三方共用的**唯一**信封定义：

- 字段：protocol_version / message_id / type / node_id / runtime_id /
  correlation_id / sequence / sent_at / expires_at(TTL) / payload；
- ``Envelope.parse`` 做结构、版本、时间与 TTL 校验，非法消息带错误码返回；
- ``SequenceWindow`` 实现每连接单调序列窗口（重放/乱序保护）；
- ``MessageIdCache`` 实现 ``message_id`` 去重（重复消息返回既有结果）；
- ACK / NACK 是命令类消息的确认，payload 携带被确认消息的 message_id 与结果。
"""

from __future__ import annotations

import json
import uuid
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

PROTOCOL_VERSION = "1.0"
SUPPORTED_PROTOCOL_VERSIONS = (PROTOCOL_VERSION,)
DEFAULT_TTL_SECONDS = 60
DEFAULT_COMMAND_TTL_SECONDS = 60

# 心跳与离线判定默认值（可配置，需求 §7.5）
HEARTBEAT_INTERVAL_SECONDS = 15
OFFLINE_THRESHOLD_SECONDS = 45

#: 允许乱序到达的序列窗口大小；低于下界视为重放
SEQUENCE_WINDOW = 32
#: 本地去重缓存上限（按设备连接）
MESSAGE_ID_CACHE_SIZE = 512


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def utc_now_rfc3339() -> str:
    return utc_now().isoformat().replace("+00:00", "Z")


def parse_rfc3339(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def rfc3339(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


class EnvelopeType(str, Enum):
    HELLO = "HELLO"
    WELCOME = "WELCOME"
    HEARTBEAT = "HEARTBEAT"
    CONFIG_DESIRED = "CONFIG_DESIRED"
    CONFIG_FETCH = "CONFIG_FETCH"
    CONFIG_PREPARED = "CONFIG_PREPARED"
    CONFIG_APPLIED = "CONFIG_APPLIED"
    CONFIG_FAILED = "CONFIG_FAILED"
    NODE_OPERATION = "NODE_OPERATION"
    OPERATION_PROGRESS = "OPERATION_PROGRESS"
    TEST_REQUEST = "TEST_REQUEST"
    TEST_PROGRESS = "TEST_PROGRESS"
    TEST_RESULT = "TEST_RESULT"
    #: Console → Runtime：通道运维命令（connect/send/test/state/approvals/approve）。
    #: 与其它命令不同，Runtime 会**同步执行**后 ACK 携带真实结果（DEF-008）。
    CHANNEL_COMMAND = "CHANNEL_COMMAND"
    METRICS_BATCH = "METRICS_BATCH"
    #: Runtime → Console：工具调用审计（v1.2 F2 / D6）。能力协商 ``tool_audit``；
    #: 旧 Console 以 ``UNSUPPORTED_TYPE`` NACK，Runtime 降级为本地 JSONL。
    TOOL_AUDIT = "TOOL_AUDIT"
    ACK = "ACK"
    NACK = "NACK"


class ErrorCode(str, Enum):
    """NACK / 结构化错误码（设备与 Console 共用）。"""

    OK = "OK"
    BAD_ENVELOPE = "BAD_ENVELOPE"
    UNSUPPORTED_PROTOCOL = "UNSUPPORTED_PROTOCOL"
    UNSUPPORTED_TYPE = "UNSUPPORTED_TYPE"
    EXPIRED = "EXPIRED"
    SEQUENCE_REPLAY = "SEQUENCE_REPLAY"
    REPLAY_DETECTED = "REPLAY_DETECTED"
    UNAUTHORIZED = "UNAUTHORIZED"
    INVALID_PAYLOAD = "INVALID_PAYLOAD"
    UNKNOWN_CORRELATION = "UNKNOWN_CORRELATION"
    COMMAND_REJECTED = "COMMAND_REJECTED"
    NOT_APPLICABLE = "NOT_APPLICABLE"
    RECONCILE_REQUIRED = "RECONCILE_REQUIRED"
    INTERNAL_ERROR = "INTERNAL_ERROR"


class EnvelopeError(ValueError):
    """信封不合法（结构 / 版本 / TTL）。``code`` 直接写进 NACK。"""

    def __init__(self, code: ErrorCode | str, message: str) -> None:
        super().__init__(message)
        self.code = code.value if isinstance(code, ErrorCode) else code
        self.message = message


class Envelope(BaseModel):
    """Console ↔ 设备之间的统一信封。"""

    model_config = ConfigDict(extra="forbid")

    protocol_version: str = Field(default=PROTOCOL_VERSION, max_length=16)
    message_id: str = Field(default_factory=lambda: str(uuid.uuid4()), max_length=64)
    type: EnvelopeType
    node_id: str | None = Field(default=None, max_length=64)
    runtime_id: str | None = Field(default=None, max_length=64)
    correlation_id: str | None = Field(default=None, max_length=128)
    sequence: int = Field(ge=0, default=0)
    sent_at: str = Field(default_factory=utc_now_rfc3339)
    expires_at: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)

    @field_validator("protocol_version")
    @classmethod
    def _check_version(cls, value: str) -> str:
        if value not in SUPPORTED_PROTOCOL_VERSIONS:
            raise ValueError(f"unsupported protocol_version: {value}")
        return value

    @field_validator("sent_at", "expires_at")
    @classmethod
    def _check_timestamp(cls, value: str | None) -> str | None:
        if value is None:
            return value
        parse_rfc3339(value)  # 非法格式直接抛错
        return value

    def expires_in(self, seconds: int = DEFAULT_TTL_SECONDS) -> "Envelope":
        return self.model_copy(
            update={"expires_at": rfc3339(utc_now() + timedelta(seconds=seconds))}
        )

    def is_expired(self, now: datetime | None = None) -> bool:
        if self.expires_at is None:
            return False
        return parse_rfc3339(self.expires_at) <= (now or utc_now())

    def wire(self) -> str:
        return self.model_dump_json()

    @classmethod
    def parse(
        cls, raw: str | bytes | dict[str, Any], *, require_ttl: bool = False
    ) -> "Envelope":
        """解析并校验信封；任何不合法都抛 :class:`EnvelopeError`。"""
        if isinstance(raw, (str, bytes)):
            try:
                data = json.loads(raw)
            except (ValueError, UnicodeDecodeError) as exc:
                raise EnvelopeError(ErrorCode.BAD_ENVELOPE, f"非 JSON 消息: {exc}") from exc
        else:
            data = raw
        if not isinstance(data, dict):
            raise EnvelopeError(ErrorCode.BAD_ENVELOPE, "信封必须是 JSON 对象")
        version = data.get("protocol_version", PROTOCOL_VERSION)
        if version not in SUPPORTED_PROTOCOL_VERSIONS:
            raise EnvelopeError(
                ErrorCode.UNSUPPORTED_PROTOCOL, f"不支持的协议版本: {version}"
            )
        try:
            envelope = cls.model_validate(data)
        except ValidationError as exc:
            first = exc.errors()[0] if exc.errors() else {}
            raise EnvelopeError(
                ErrorCode.BAD_ENVELOPE,
                f"信封字段校验失败: {first.get('loc')} {first.get('msg')}",
            ) from exc
        if envelope.is_expired():
            raise EnvelopeError(ErrorCode.EXPIRED, "消息已超过 TTL")
        if require_ttl and envelope.expires_at is None:
            raise EnvelopeError(ErrorCode.BAD_ENVELOPE, "命令类消息必须携带 expires_at")
        return envelope


def make_envelope(
    type_: EnvelopeType | str,
    *,
    payload: dict[str, Any] | None = None,
    node_id: str | None = None,
    runtime_id: str | None = None,
    correlation_id: str | None = None,
    sequence: int = 0,
    ttl_seconds: int | None = DEFAULT_TTL_SECONDS,
) -> Envelope:
    envelope = Envelope(
        type=EnvelopeType(type_),
        node_id=node_id,
        runtime_id=runtime_id,
        correlation_id=correlation_id,
        sequence=sequence,
        payload=payload or {},
    )
    if ttl_seconds is not None:
        envelope = envelope.expires_in(ttl_seconds)
    return envelope


def build_ack(
    *,
    acked_message_id: str,
    ok: bool,
    result: dict[str, Any] | None = None,
    error_code: ErrorCode | str = ErrorCode.OK,
    message: str = "",
    node_id: str | None = None,
    runtime_id: str | None = None,
    correlation_id: str | None = None,
    sequence: int = 0,
) -> Envelope:
    """构造 ACK / NACK；``payload.acked_message_id`` 指向被确认的命令。"""
    code = error_code.value if isinstance(error_code, ErrorCode) else error_code
    payload: dict[str, Any] = {
        "acked_message_id": acked_message_id,
        "ok": ok,
        "status": "OK" if ok else code,
        "error_code": None if ok else code,
        "message": message,
    }
    if result is not None:
        payload["result"] = result
    return make_envelope(
        EnvelopeType.ACK if ok else EnvelopeType.NACK,
        payload=payload,
        node_id=node_id,
        runtime_id=runtime_id,
        correlation_id=correlation_id,
        sequence=sequence,
        ttl_seconds=None,
    )


class SequenceWindow:
    """每连接单调序列窗口（重放保护）。

    - 序列必须落在 ``[highest-window+1, ...]``，历史窗口外的旧消息一律拒绝；
    - 同一序列重复出现也拒绝；
    - 每个 ``(device_type, device_id)`` 连接独立维护，重连后重置。
    """

    def __init__(self, window: int = SEQUENCE_WINDOW) -> None:
        self.window = window
        self._highest = -1
        self._seen: set[int] = set()

    @property
    def highest(self) -> int:
        return self._highest

    def check(self, sequence: int) -> tuple[bool, ErrorCode | None]:
        if sequence <= self._highest - self.window:
            return False, ErrorCode.SEQUENCE_REPLAY
        if sequence in self._seen:
            return False, ErrorCode.SEQUENCE_REPLAY
        if sequence > self._highest:
            self._highest = sequence
            self._seen = {value for value in self._seen if value > self._highest - self.window}
        self._seen.add(sequence)
        return True, None


class MessageIdCache:
    """有界的 message_id → 结果缓存，用于「重复消息返回既有结果」。"""

    def __init__(self, capacity: int = MESSAGE_ID_CACHE_SIZE) -> None:
        self.capacity = capacity
        self._items: OrderedDict[str, Any] = OrderedDict()

    def get(self, message_id: str) -> Any | None:
        return self._items.get(message_id)

    def remember(self, message_id: str, value: Any) -> None:
        self._items[message_id] = value
        self._items.move_to_end(message_id)
        while len(self._items) > self.capacity:
            self._items.popitem(last=False)

    def __contains__(self, message_id: str) -> bool:
        return message_id in self._items

    def __len__(self) -> int:
        return len(self._items)
