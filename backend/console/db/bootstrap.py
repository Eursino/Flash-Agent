"""初始化数据：6 个角色 + 首个系统管理员（不在 DDL 中硬编码，需求 §8.1 生产说明 1）。

密码使用 Argon2id；`password` 只从参数或环境变量读取，禁止硬编码。
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from console.db.models import Role, User
from console.security.passwords import hash_password
from shared.protocols.roles import ROLE_DISPLAY_NAMES, ROLE_PERMISSIONS, RoleCode


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True, slots=True)
class BootstrapReport:
    roles_created: int
    admin_created: bool
    admin_username: str | None


def seed_roles(session: Session) -> int:
    """幂等写入 6 个角色与其权限清单。"""
    created = 0
    for code in RoleCode:
        existing = session.scalar(select(Role).where(Role.code == code.value))
        if existing is not None:
            continue
        session.add(
            Role(
                id=str(uuid.uuid4()),
                code=code.value,
                name=ROLE_DISPLAY_NAMES[code],
                permissions_json=json.dumps(
                    sorted(p.value for p in ROLE_PERMISSIONS[code]), ensure_ascii=False
                ),
                created_at=utc_now(),
            )
        )
        created += 1
    session.flush()
    return created


def ensure_admin(session: Session, username: str, password: str, *, display_name: str = "系统管理员") -> bool:
    """创建首个 system_admin；已存在同名用户时返回 False。"""
    if not username or not password:
        raise ValueError("bootstrap 管理员用户名与口令不能为空")
    existing = session.scalar(select(User).where(func.lower(User.username) == username.lower()))
    if existing is not None:
        return False
    admin_role = session.scalar(select(Role).where(Role.code == RoleCode.SYSTEM_ADMIN.value))
    if admin_role is None:
        raise RuntimeError("角色未初始化，请先执行 seed_roles")
    now = utc_now()
    user = User(
        id=str(uuid.uuid4()),
        username=username,
        display_name=display_name,
        password_hash=hash_password(password),
        status="active",
        created_at=now,
        updated_at=now,
    )
    session.add(user)
    session.flush()
    from console.db.models import UserRole

    session.add(
        UserRole(user_id=user.id, role_id=admin_role.id, scope_type="global", scope_id="")
    )
    session.flush()
    return True


def bootstrap(session: Session, *, admin_username: str | None, admin_password: str | None) -> BootstrapReport:
    roles_created = seed_roles(session)
    admin_created = False
    if admin_username and admin_password:
        admin_created = ensure_admin(session, admin_username, admin_password)
    return BootstrapReport(
        roles_created=roles_created,
        admin_created=admin_created,
        admin_username=admin_username if admin_created else None,
    )
