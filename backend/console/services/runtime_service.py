"""运行时注册与一次性凭证（RT-002 / B-03 基础）。

- Enrollment Token 只以 SHA-256 存储，明文只在创建响应中出现一次；
- 消费后立即写 consumed_at（不可重放）；
- 设备凭证同样只存哈希，支持后续轮换。
"""

from __future__ import annotations

import hashlib
import json
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from console.api.errors import ApiError
from console.db.models import (
    DeviceCredential,
    EnrollmentToken,
    Node,
    Runtime,
    RuntimeGroupMember,
)
from shared.protocols.roles import SCOPE_RUNTIME, SCOPE_RUNTIME_GROUP


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _rfc3339(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def parse_ts(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class IssuedEnrollment:
    token_id: str
    raw_token: str
    expires_at: str


@dataclass(frozen=True, slots=True)
class IssuedCredential:
    credential_id: str
    raw_credential: str
    expires_at: str


def issue_enrollment_token(
    db: Session,
    *,
    device_type: str,
    target_id: str,
    ttl_seconds: int = 3600,
    created_by: str | None = None,
) -> IssuedEnrollment:
    if device_type not in {"node", "runtime"}:
        raise ApiError(400, "INVALID_DEVICE_TYPE", "device_type 必须是 node 或 runtime")
    raw = secrets.token_urlsafe(32)
    now = utc_now()
    expires = now + timedelta(seconds=max(60, ttl_seconds))
    record = EnrollmentToken(
        id=str(uuid.uuid4()),
        device_type=device_type,
        target_id=target_id,
        token_hash=token_digest(raw),
        expires_at=_rfc3339(expires),
        created_at=_rfc3339(now),
        created_by=created_by,
    )
    db.add(record)
    db.flush()
    return IssuedEnrollment(token_id=record.id, raw_token=raw, expires_at=record.expires_at)


def consume_enrollment_token(db: Session, raw_token: str, *, device_type: str) -> EnrollmentToken:
    """校验并一次性消费注册令牌。"""
    record = db.scalar(
        select(EnrollmentToken).where(EnrollmentToken.token_hash == token_digest(raw_token))
    )
    if record is None:
        raise ApiError(401, "ENROLLMENT_INVALID", "注册令牌无效")
    if record.device_type != device_type:
        raise ApiError(401, "ENROLLMENT_INVALID", "注册令牌类型不匹配")
    if record.revoked_at is not None:
        raise ApiError(401, "ENROLLMENT_REVOKED", "注册令牌已撤销")
    if record.consumed_at is not None:
        raise ApiError(409, "ENROLLMENT_CONSUMED", "注册令牌已被使用")
    if parse_ts(record.expires_at) <= utc_now():
        raise ApiError(401, "ENROLLMENT_EXPIRED", "注册令牌已过期")
    record.consumed_at = _rfc3339(utc_now())
    db.add(record)
    db.flush()
    return record


def issue_device_credential(
    db: Session, *, device_type: str, device_id: str, ttl_days: int = 90
) -> IssuedCredential:
    raw = secrets.token_urlsafe(48)
    now = utc_now()
    expires = now + timedelta(days=ttl_days)
    record = DeviceCredential(
        id=str(uuid.uuid4()),
        device_type=device_type,
        device_id=device_id,
        credential_hash=token_digest(raw),
        status="active",
        issued_at=_rfc3339(now),
        expires_at=_rfc3339(expires),
    )
    db.add(record)
    db.flush()
    return IssuedCredential(record.id, raw, record.expires_at)


def rotate_device_credential(
    db: Session, *, raw_credential: str, device_type: str, ttl_days: int = 90
) -> IssuedCredential:
    record = db.scalar(
        select(DeviceCredential).where(
            DeviceCredential.credential_hash == token_digest(raw_credential)
        )
    )
    if record is None or record.device_type != device_type:
        raise ApiError(401, "CREDENTIAL_INVALID", "设备凭证无效")
    if record.status != "active":
        raise ApiError(401, "CREDENTIAL_INVALID", "设备凭证不可用")
    if parse_ts(record.expires_at) <= utc_now():
        raise ApiError(401, "CREDENTIAL_EXPIRED", "设备凭证已过期")
    record.status = "rotating"
    record.revoked_at = _rfc3339(utc_now())
    db.add(record)
    db.flush()
    return issue_device_credential(db, device_type=device_type, device_id=record.device_id,
                                   ttl_days=ttl_days)


def register_runtime(
    db: Session,
    *,
    enrollment: EnrollmentToken,
    runtime_name: str,
    node_id: str | None,
    runtime_version: str,
    protocol_version: str,
    capabilities: list[str],
    request_id: str = "",
    ip_address: str = "",
) -> tuple[Runtime, IssuedCredential]:
    """把 Runtime 绑定到注册令牌的目标 ID。

    `POST /runtimes` 是「预登记」，设备首次注册应**更新**这条记录而不是另建一条
    （否则 UNIQUE(node_id,name) 或名称唯一性会冲突，且 ID 与令牌 target_id 不一致）。
    """
    if node_id:
        node = db.get(Node, node_id)
        if node is None:
            raise ApiError(400, "NODE_NOT_FOUND", "指定的 Node 不存在")
    now = _rfc3339(utc_now())
    runtime = db.get(Runtime, enrollment.target_id)
    if runtime is None:
        runtime = Runtime(
            id=enrollment.target_id,
            node_id=node_id,
            name=runtime_name,
            status="pending",
            runtime_version="",
            protocol_version="",
            capabilities_json="[]",
            created_at=now,
            updated_at=now,
        )
        db.add(runtime)
        db.flush()
    elif runtime.status == "revoked":
        raise ApiError(409, "RUNTIME_REVOKED", "Runtime 已注销，不能重新注册")

    conflict = db.scalar(
        select(Runtime).where(Runtime.name == runtime_name, Runtime.id != runtime.id)
    )
    if conflict is not None:
        raise ApiError(409, "RUNTIME_NAME_TAKEN", "Runtime 名称已存在")

    runtime.name = runtime_name
    runtime.node_id = node_id or runtime.node_id
    runtime.runtime_version = runtime_version[:64]
    runtime.protocol_version = protocol_version[:32]
    runtime.capabilities_json = json.dumps(capabilities, ensure_ascii=False)
    runtime.updated_at = now
    db.add(runtime)
    db.flush()
    credential = issue_device_credential(db, device_type="runtime", device_id=runtime.id)
    return runtime, credential


def runtime_scope_chain(db: Session, runtime_id: str) -> list[tuple[str, str]]:
    chain: list[tuple[str, str]] = [(SCOPE_RUNTIME, runtime_id), ("global", "")]
    for group_id in db.scalars(
        select(RuntimeGroupMember.group_id).where(RuntimeGroupMember.runtime_id == runtime_id)
    ).all():
        chain.append((SCOPE_RUNTIME_GROUP, group_id))
    return chain
