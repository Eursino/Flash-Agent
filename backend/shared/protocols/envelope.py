"""管理控制协议 WSS 统一消息信封（需求 §7.5）。"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

PROTOCOL_VERSION = "1.0"
DEFAULT_TTL_SECONDS = 60

# 心跳与离线判定默认值（可配置）
HEARTBEAT_INTERVAL_SECONDS = 15
OFFLINE_THRESHOLD_SECONDS = 45


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def utc_now_rfc3339() -> str:
    return utc_now().isoformat().replace("+00:00", "Z")


def parse_rfc3339(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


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
    METRICS_BATCH = "METRICS_BATCH"
    ACK = "ACK"
    NACK = "NACK"


class Envelope(BaseModel):
    """设备与控制面之间的统一信封。

    ``message_id`` 用于重放保护；``sequence`` 单调递增用于窗口校验；
    ``expires_at`` 为命令 TTL；``correlation_id`` 关联 operation/测试 Job。
    """

    model_config = ConfigDict(extra="forbid")

    protocol_version: str = Field(default=PROTOCOL_VERSION, max_length=16)
    message_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    type: EnvelopeType
    node_id: str | None = Field(default=None, max_length=64)
    runtime_id: str | None = Field(default=None, max_length=64)
    correlation_id: str | None = Field(default=None, max_length=64)
    sequence: int = Field(ge=0, default=0)
    sent_at: str = Field(default_factory=utc_now_rfc3339)
    expires_at: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)

    @field_validator("protocol_version")
    @classmethod
    def _check_version(cls, value: str) -> str:
        if value != PROTOCOL_VERSION:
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
        return self.model_copy(update={"expires_at": _rfc3339(utc_now() + timedelta(seconds=seconds))})

    def is_expired(self, now: datetime | None = None) -> bool:
        if self.expires_at is None:
            return False
        return parse_rfc3339(self.expires_at) <= (now or utc_now())


def _rfc3339(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
