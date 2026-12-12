"""认证服务：登录、会话签发、当前用户信息。"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from console.api.errors import ApiError
from console.db.models import User
from console.security.passwords import hash_password, needs_rehash, verify_dummy_password, verify_password
from console.security.rbac import Principal, grants_payload, permissions_payload
from console.security.sessions import IssuedSession, create_session
from console.services.audit_service import record_audit, utc_now


@dataclass(frozen=True, slots=True)
class LoginOutcome:
    user: User
    session: IssuedSession


def authenticate(db: Session, username: str, password: str) -> User:
    """校验用户名/口令。

    失败原因对外统一为「用户名或密码错误」，避免账号枚举。
    """
    user = db.scalar(select(User).where(func.lower(User.username) == username.lower()))
    if user is None:
        # B-01：仍执行一次**真实**的 Argon2 校验，保持时序一致，降低用户名枚举风险。
        # dummy 哈希由 hash_password() 生成（合法参数），任何异常都在
        # verify_password 内部收敛为 False，绝不会冒泡成 500。
        verify_dummy_password(password)
        raise ApiError(401, "INVALID_CREDENTIALS", "用户名或密码错误")
    if not verify_password(user.password_hash, password):
        raise ApiError(401, "INVALID_CREDENTIALS", "用户名或密码错误")
    if user.status != "active":
        raise ApiError(403, "ACCOUNT_DISABLED", "账号不可用")
    if needs_rehash(user.password_hash):
        user.password_hash = hash_password(password)
    user.last_login_at = utc_now()
    user.updated_at = utc_now()
    db.add(user)
    db.flush()
    return user


def login(
    db: Session,
    *,
    username: str,
    password: str,
    ttl_seconds: int,
    user_agent: str = "",
    ip_address: str = "",
    request_id: str = "",
) -> LoginOutcome:
    user = authenticate(db, username, password)
    session = create_session(
        db,
        user_id=user.id,
        ttl_seconds=ttl_seconds,
        user_agent=user_agent,
        ip_address=ip_address,
    )
    record_audit(
        db,
        action="auth.login",
        target_type="user",
        target_id=user.id,
        outcome="success",
        actor_id=user.id,
        request_id=request_id or None,
        ip_address=ip_address or None,
        # SEC-005：登录是「匿名 → 已认证」的状态迁移，前后态都落哈希。
        before={"authenticated": False},
        after={
            "authenticated": True,
            "user_id": user.id,
            "session_expires_at": session.expires_at,
        },
    )
    return LoginOutcome(user=user, session=session)


def me_payload(principal: Principal) -> dict:
    return {
        "id": principal.user_id,
        "username": principal.username,
        "display_name": principal.display_name,
        "status": principal.status,
        "roles": sorted(role.value for role in principal.roles),
        "grants": grants_payload(principal),
        "permissions": permissions_payload(principal),
    }
