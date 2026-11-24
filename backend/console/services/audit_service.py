"""追加式审计（SEC-005 / SEC-009）。

只记录摘要哈希，不写入 Token、明文密钥或完整业务内容。
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.orm import Session

from console.db.models import AuditEvent


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def content_hash(value: Any) -> str | None:
    if value is None:
        return None
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


#: SEC-005 前后态口径（见 ``docs/security/audit_before_after.md``）：
#: 目标此前不存在（创建/首次注册/首次签发）时的 before 快照。
#: 用显式语义快照而不是 ``None``，保证**每一条写操作审计都有 before/after 哈希**，
#: 审计抽查不会因为「创建类操作」看到一屏 null。
NO_PRIOR_VALUE: dict[str, Any] = {"exists": False}
#: 目标此后不存在（删除/注销）时的 after 快照。
NO_POST_VALUE: dict[str, Any] = {"exists": False}


def record_audit(
    db: Session,
    *,
    action: str,
    target_type: str,
    target_id: str,
    outcome: str,
    actor_id: str | None = None,
    actor_type: str = "user",
    request_id: str | None = None,
    ip_address: str | None = None,
    before: Any = None,
    after: Any = None,
    detail: dict[str, Any] | None = None,
) -> AuditEvent:
    if outcome not in {"allowed", "denied", "success", "failure"}:
        raise ValueError(f"invalid audit outcome: {outcome}")
    event = AuditEvent(
        id=str(uuid.uuid4()),
        actor_id=actor_id,
        actor_type=actor_type,
        action=action,
        target_type=target_type,
        target_id=target_id,
        request_id=request_id,
        ip_address=ip_address,
        before_sha256=content_hash(before),
        after_sha256=content_hash(after),
        detail_json=json.dumps(detail or {}, ensure_ascii=False, default=str),
        outcome=outcome,
        created_at=utc_now(),
    )
    db.add(event)
    db.flush()
    return event


# ---------------------------------------------------------------------------
# 导出（SEC-009）：脱敏 + 哈希链
# ---------------------------------------------------------------------------
_MASK = "***REDACTED***"
_SENSITIVE_KEYS = frozenset(
    {
        "token", "access_token", "refresh_token", "enrollment_token", "secret",
        "secret_value", "password", "api_key", "apikey", "authorization",
        "credential", "device_credential", "value", "private_key",
    }
)


def mask_value(value: Any) -> Any:
    """递归脱敏：敏感键整体替换，其余保留（审计导出不含 Token/明文密钥）。"""
    if isinstance(value, dict):
        masked: dict[str, Any] = {}
        for key, item in value.items():
            if str(key).lower() in _SENSITIVE_KEYS:
                masked[key] = _MASK
            else:
                masked[key] = mask_value(item)
        return masked
    if isinstance(value, list):
        return [mask_value(item) for item in value[:100]]
    return value


def export_events_masked(
    db: Session,
    *,
    action: str | None = None,
    outcome: str | None = None,
    limit: int = 5000,
) -> list[dict[str, Any]]:
    """按时间正序导出审计事件并附加哈希链，便于离线校验是否被篡改。

    哈希链：``chain_hash = sha256(prev_chain + 事件规范化 JSON)``。链头为 64 个 0。
    """
    from sqlalchemy import select

    query = select(AuditEvent).order_by(AuditEvent.created_at, AuditEvent.id).limit(limit)
    if action:
        query = query.where(AuditEvent.action == action)
    if outcome:
        query = query.where(AuditEvent.outcome == outcome)
    rows = list(db.scalars(query).all())
    previous = "0" * 64
    exported: list[dict[str, Any]] = []
    for row in rows:
        try:
            detail = mask_value(json.loads(row.detail_json or "{}"))
        except ValueError:
            detail = {}
        payload = {
            "id": row.id,
            "actor_id": row.actor_id,
            "actor_type": row.actor_type,
            "action": row.action,
            "target_type": row.target_type,
            "target_id": row.target_id,
            "request_id": row.request_id,
            "ip_address": row.ip_address,
            "before_sha256": row.before_sha256,
            "after_sha256": row.after_sha256,
            "outcome": row.outcome,
            "created_at": row.created_at,
            "detail": detail,
        }
        canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        chain = hashlib.sha256((previous + canonical).encode("utf-8")).hexdigest()
        payload["chain_hash"] = chain
        payload["prev_chain_hash"] = previous
        previous = chain
        exported.append(payload)
    return exported
