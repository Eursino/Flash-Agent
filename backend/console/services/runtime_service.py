"""运行时注册与一次性凭证（RT-002 / B-03 基础）。

- Enrollment Token 只以 SHA-256 存储，明文只在创建响应中出现一次；
- 消费后立即写 consumed_at（不可重放）；
- 设备凭证同样只存哈希，支持后续轮换。
"""

from __future__ import annotations

import hashlib
import json
import logging
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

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
from console.services import revocation_guard
from shared.protocols.provisioning import normalize_capabilities
from shared.protocols.roles import SCOPE_RUNTIME, SCOPE_RUNTIME_GROUP

if TYPE_CHECKING:  # pragma: no cover - 仅类型检查（运行期用函数内局部 import 避免环）
    from console.services import config_service as _config_service

logger = logging.getLogger("flashagent.console.runtime")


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


# ---------------------------------------------------------------------------
# M2：设备凭证认证 / 心跳 / 轮换支持
# ---------------------------------------------------------------------------


def authenticate_device(db: Session, raw_credential: str, *, device_type: str) -> str:
    """校验设备凭证并返回 device_id；失败抛 ApiError（WS 握手阶段使用）。

    凭证只以 SHA-256 存储；每次成功认证记录 ``last_used_at``。
    """
    if device_type not in {"node", "runtime"}:
        raise ApiError(400, "INVALID_DEVICE_TYPE", "device_type 必须是 node 或 runtime")
    record = db.scalar(
        select(DeviceCredential).where(
            DeviceCredential.credential_hash == token_digest(raw_credential),
            DeviceCredential.device_type == device_type,
        )
    )
    if record is None:
        raise ApiError(401, "CREDENTIAL_INVALID", "设备凭证无效")
    if record.status != "active":
        raise ApiError(401, "CREDENTIAL_REVOKED", "设备凭证不可用")
    if parse_ts(record.expires_at) <= utc_now():
        raise ApiError(401, "CREDENTIAL_EXPIRED", "设备凭证已过期")
    record.last_used_at = _rfc3339(utc_now())
    db.add(record)

    if device_type == "runtime":
        device = db.get(Runtime, record.device_id)
        if device is None or device.status == "revoked":
            raise ApiError(401, "DEVICE_REVOKED", "Runtime 已注销")
    else:
        device = db.get(Node, record.device_id)
        if device is None or device.status == "revoked":
            raise ApiError(401, "DEVICE_REVOKED", "Node 已注销")
    db.flush()
    return record.device_id


@dataclass(frozen=True, slots=True)
class HeartbeatResult:
    device_id: str
    applied_version_id: str | None
    last_good_version_id: str | None
    desired_version_id: str | None
    reconcile_status: str


def record_heartbeat(
    db: Session, *, device_type: str, device_id: str, payload: dict,
    last_good_probe: _config_service.LastGoodProbe | None = None,
) -> HeartbeatResult:
    """更新在线状态、版本与组件健康；返回对账所需字段。"""
    now = _rfc3339(utc_now())
    status = str(payload.get("status") or "online")
    if status not in {"online", "degraded", "offline"}:
        status = "online"
    components = payload.get("components") or {}
    components_unhealthy = isinstance(components, dict) and any(
        str(value) in {"error", "unhealthy", "failed"} for value in components.values()
    )
    if components_unhealthy:
        status = "degraded"

    if device_type == "runtime":
        from console.services import config_service

        # BE7：status 的落库语句本身就是**条件 UPDATE**
        # （``SET status=?, updated_at=? WHERE id=? AND status<>'revoked'``）——
        # rowcount=0 → 403 ``RUNTIME_REVOKED``，单语句原子，锁（``FOR NO KEY UPDATE``）
        # 随 UPDATE 取得并持有到 commit。P1-1 的 read-then-write 窗口因此关闭：
        # 注销要么先提交（本心跳 403、零写入），要么阻塞到本次心跳提交后覆盖终态
        # ——心跳永远不可能把 ``revoked`` 写回 online/degraded。
        # 不再 ``SELECT ... FOR UPDATE`` 预锁：那把锁与子表外键的 ``FOR KEY SHARE``
        # 冲突，正是 BE3–BE6 死锁环的根因（见 ``revocation_guard`` 模块 docstring）。
        runtime = revocation_guard.guard_runtime_status(
            db, device_id, status=status, now=now
        )
        runtime.last_seen_at = now
        runtime.updated_at = now
        if isinstance(components, dict):
            # MINOR-2（AUD-005 审查 R1）：组件健康落库。``config_service.mark_applied``
            # 用它复算 degraded 的成因 —— 组件仍异常时应用配置不得把状态抹成 online。
            runtime.health_components_json = json.dumps(
                {str(key): str(value) for key, value in components.items()},
                ensure_ascii=False, sort_keys=True,
            )
        if payload.get("version"):
            runtime.runtime_version = str(payload["version"])[:64]
        if payload.get("applied_version_id"):
            runtime.applied_version_id = str(payload["applied_version_id"])[:64]
        if payload.get("effective_config_sha256"):
            runtime.effective_config_sha256 = str(payload["effective_config_sha256"])[:128]
        db.add(runtime)
        # M-06：last_good 由设备在健康观察通过后自己推进（心跳上报），Console 只做校验落库，
        # 不再无条件跟随 applied —— 否则回滚会回到刚应用坏的版本。
        reported_last_good = payload.get("last_good_version_id")
        if reported_last_good:
            reported_last_good = str(reported_last_good)[:64]
            reported_applied = runtime.applied_version_id
            if components_unhealthy and reported_last_good == reported_applied:
                # N-11：组件级异常时拒绝把同一版本推进为 last_good（只置 degraded），
                # 防止「应用成功但运行异常」的版本被设备端误报为良好基线。
                logger.warning(
                    "runtime %s 组件异常，拒绝推进 last_good=%s",
                    device_id, reported_last_good,
                )
            else:
                config_service.promote_last_good(
                    db, device_id, reported_last_good, reported_by_device=True,
                    probe=last_good_probe,
                )

        assignment = config_service.ensure_assignment(db, device_id)
        if assignment.reconcile_status != "failed":
            if runtime.desired_version_id and runtime.applied_version_id == runtime.desired_version_id:
                assignment.reconcile_status = "in_sync"
            elif runtime.desired_version_id:
                assignment.reconcile_status = "pending"
            else:
                assignment.reconcile_status = "in_sync"
        assignment.updated_at = now
        db.add(assignment)
        db.flush()
        return HeartbeatResult(
            device_id=device_id,
            applied_version_id=runtime.applied_version_id,
            last_good_version_id=runtime.last_good_version_id,
            desired_version_id=runtime.desired_version_id,
            reconcile_status=assignment.reconcile_status,
        )

    # BE7：Node 心跳同口径 —— 条件 UPDATE 写 status（``NODE_REVOKED`` 闸 + 单语句原子）。
    node = revocation_guard.guard_node_status(db, device_id, status=status, now=now)
    node.last_seen_at = now
    node.updated_at = now
    if payload.get("version"):
        node.version = str(payload["version"])[:64]
    # v1.2 OBS N1：心跳持续刷新 Docker 后端 TLS 摘要（缺失/非法上报不覆盖既有值）
    from console.services import node_telemetry_service

    node_telemetry_service.store_docker_tls(node, payload.get("docker_tls"))
    if "capabilities" in payload:
        # v1.2 F1 W2-7：能力随心跳持续上报（注册/HELLO/心跳三处同源）。
        # 只在字段**存在**时覆盖：旧 Node 心跳不带该字段，不能把已有能力清空。
        node.capabilities_json = json.dumps(
            normalize_capabilities(payload.get("capabilities")), ensure_ascii=False
        )
    db.add(node)
    db.flush()
    return HeartbeatResult(
        device_id=device_id,
        applied_version_id=None,
        last_good_version_id=None,
        desired_version_id=None,
        reconcile_status="in_sync",
    )


def mark_device_offline(db: Session, *, device_type: str, device_id: str) -> None:
    """控制连接断开：状态置 offline；正在应用的分配标记 unknown（待重连对账）。"""
    now = _rfc3339(utc_now())
    if device_type == "runtime":
        # BE3：条件 UPDATE（rowcount 判定）替代 read-then-write —— 注销 commit 与本
        # 收尾交错时，注销先行则 rowcount=0（忽略本次 offline 写，终态保持 revoked）；
        # 本事务先行则由随后提交的注销覆盖，终态仍是 revoked。行已物理删除时同样
        # rowcount=0，保持既有「静默跳过」语义。
        revocation_guard.update_device_status_if_not_revoked(
            db, device_type="runtime", device_id=device_id, status="offline", now=now
        )
        from console.services import config_service

        assignment = config_service.ensure_assignment(db, device_id)
        if assignment.reconcile_status == "applying":
            assignment.reconcile_status = "unknown"
            assignment.updated_at = now
            db.add(assignment)
    else:
        revocation_guard.update_device_status_if_not_revoked(
            db, device_type="node", device_id=device_id, status="offline", now=now
        )
    db.flush()
