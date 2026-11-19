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
