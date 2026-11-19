"""登录会话：服务端可撤销 + HTTP-only Secure SameSite Cookie（SEC-001 / SEC-006）。

- Cookie 里只放随机 opaque token，数据库只存其 SHA-256；
- CSRF 采用 double-submit：独立的非 HttpOnly cookie + 请求头，服务端比对摘要；
- 强制退出 = 撤销服务端会话记录（`revoke_all_for_user`）。
"""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from console.db.models import UserSession

TOKEN_BYTES = 32
CSRF_BYTES = 32


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _rfc3339(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def parse_ts(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class IssuedSession:
    session_id: str
    raw_token: str
    csrf_token: str
    expires_at: datetime


def create_session(
    db: Session,
    *,
    user_id: str,
    ttl_seconds: int,
    user_agent: str = "",
    ip_address: str = "",
) -> IssuedSession:
    raw_token = secrets.token_urlsafe(TOKEN_BYTES)
    csrf_token = secrets.token_urlsafe(CSRF_BYTES)
    now = utc_now()
    expires = now + timedelta(seconds=max(60, ttl_seconds))
    record = UserSession(
        id=secrets.token_hex(16),
        user_id=user_id,
        token_hash=digest(raw_token),
        csrf_hash=digest(csrf_token),
        user_agent=(user_agent or "")[:256],
        ip_address=(ip_address or "")[:64],
        created_at=_rfc3339(now),
        expires_at=_rfc3339(expires),
        revoked_at=None,
        last_seen_at=_rfc3339(now),
    )
    db.add(record)
    db.flush()
    return IssuedSession(
        session_id=record.id, raw_token=raw_token, csrf_token=csrf_token, expires_at=expires
    )


def find_active_session(db: Session, raw_token: str | None) -> UserSession | None:
    if not raw_token:
        return None
    record = db.scalar(select(UserSession).where(UserSession.token_hash == digest(raw_token)))
    if record is None or record.revoked_at is not None:
        return None
    if parse_ts(record.expires_at) <= utc_now():
        return None
    return record


def touch_due(record: UserSession, *, min_interval_seconds: float = 0) -> bool:
    """只判断是否需要写 ``last_seen_at``，**不修改对象、不产生语句**（C-02 节流判定）。

    调用方据此决定是否值得开一个写事务：读请求不应为了活跃时间而参与写竞争。
    """
    if min_interval_seconds <= 0 or not record.last_seen_at:
        return True
    try:
        elapsed = (utc_now() - parse_ts(record.last_seen_at)).total_seconds()
    except (ValueError, TypeError):
        return True
    return not (0 <= elapsed < min_interval_seconds)


def touch(db: Session, record: UserSession, *, min_interval_seconds: float = 0) -> bool:
    """更新会话活跃时间；``min_interval_seconds`` 内不重复写（C-02 节流）。

    每个请求都 ``UPDATE fa_user_sessions`` 会让读接口也参与写竞争，是
    ``database is locked`` 的直接成因之一。返回值表示是否真的需要落库。

    注意：本函数会修改 ORM 对象，**只能在已经开启写事务的会话里调用**。
    若先读后写（DEFERRED 事务中途升级）会直接 ``database is locked`` ——
    见 ``console/api/middleware.py`` 的独立 touch 事务。
    """
    if not touch_due(record, min_interval_seconds=min_interval_seconds):
        return False
    record.last_seen_at = _rfc3339(utc_now())
    db.add(record)
    return True


def revoke(db: Session, record: UserSession) -> None:
    record.revoked_at = _rfc3339(utc_now())
    db.add(record)


def revoke_all_for_user(db: Session, user_id: str) -> int:
    """强制退出该用户的全部有效会话。"""
    now = _rfc3339(utc_now())
    records = db.scalars(
        select(UserSession).where(
            UserSession.user_id == user_id, UserSession.revoked_at.is_(None)
        )
    ).all()
    for record in records:
        record.revoked_at = now
        db.add(record)
    db.flush()
    return len(records)


def verify_csrf(record: UserSession, presented: str | None) -> bool:
    if not presented:
        return False
    import hmac

    return hmac.compare_digest(record.csrf_hash, digest(presented))


def cookie_flags(secure: bool) -> dict[str, object]:
    return {
        "httponly": True,
        "secure": secure,
        "samesite": "lax",
        "path": "/",
    }
