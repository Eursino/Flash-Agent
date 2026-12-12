"""追加式审计（SEC-005 / SEC-009）。

只记录摘要哈希，不写入 Token、明文密钥或完整业务内容。
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.orm import Session

from console.db.models import AuditEvent

logger = logging.getLogger("flashagent.console.audit")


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
    runtime_id: str | None = None,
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
        runtime_id=runtime_id,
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


def record_failure_audit_committed(
    db: Session,
    *,
    action: str,
    target_type: str,
    target_id: str,
    before: Any,
    after: Any,
    actor_id: str | None = None,
    actor_type: str = "user",
    request_id: str | None = None,
    ip_address: str | None = None,
    detail: dict[str, Any] | None = None,
) -> bool:
    """写一条 **failure** 审计并**立即提交**（AUD-006 M-1）。

    为什么必须单独提交：``console/api/deps.py::get_db`` 在请求以异常结束时执行
    ``db.rollback()``，所以「写审计 → 抛错」的路径若不自己 commit，审计行会跟着业务
    事务一起消失 —— 审计面（``GET /audit-events``）因此完全看不到失败（discover 失败
    即此缺陷：攻击者反复探测不可达/SSRF 目标可做到零审计痕迹）。``auth.login`` 失败
    审计里的显式 ``db.commit()`` 就是这条口径的先例。

    审计写失败**只告警**：合规审计是旁路，不能把原本的 401/502 变成 500。返回是否落库。

    静态扫描口径（``tests/test_sec005_audit_before_after.py``）要求 ``record_audit``
    调用点显式带 ``before=``/``after=``，所以本函数的形参是同名关键字参数，不吞
    ``**kwargs``。
    """
    try:
        record_audit(
            db,
            action=action,
            target_type=target_type,
            target_id=target_id,
            outcome="failure",
            actor_id=actor_id,
            actor_type=actor_type,
            request_id=request_id,
            ip_address=ip_address,
            before=before,
            after=after,
            detail=detail,
        )
        db.commit()
        return True
    except Exception:  # noqa: BLE001 - 审计失败不得改变原错误响应
        logger.warning("失败审计写入失败 action=%s target=%s", action, target_id, exc_info=True)
        try:
            db.rollback()
        except Exception:  # noqa: BLE001 - 回滚失败也无处可去，只保留原始告警
            logger.warning("失败审计回滚失败 action=%s", action, exc_info=True)
        return False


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
