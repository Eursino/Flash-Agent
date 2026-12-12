"""RBAC + 资源 scope 双重校验（SEC-002 / 需求 §3.1）。

工作方式：
1. `load_principal()` 从 fa_users / fa_user_roles / fa_roles 组装主体；
2. 路由依赖检查「动作权限」（角色维度）；
3. 服务层/路由再检查「资源范围」（scope 维度），两者都通过才放行。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from console.db.models import Role, RuntimeGroupMember, User, UserRole
from shared.protocols.roles import (
    SCOPE_GLOBAL,
    SCOPE_RUNTIME,
    SCOPE_RUNTIME_GROUP,
    Permission,
    RoleCode,
    RoleGrant,
)


class AuthorizationError(PermissionError):
    """权限不足（映射为 403）。"""


@dataclass(slots=True)
class Principal:
    user_id: str
    username: str
    display_name: str
    status: str
    roles: set[RoleCode] = field(default_factory=set)
    grants: list[RoleGrant] = field(default_factory=list)

    @property
    def is_active(self) -> bool:
        return self.status == "active"

    def has_permission(self, permission: Permission) -> bool:
        inner = {g.role for g in self.grants} | self.roles
        return any(permission in _perms_for(role) for role in inner)

    def has_global_permission(self, permission: Permission) -> bool:
        return any(
            grant.scope_type == SCOPE_GLOBAL
            and permission in _perms_for(grant.role)
            for grant in self.grants
        )

    def has_scoped_permission(
        self, permission: Permission, scope_chain: list[tuple[str, str]]
    ) -> bool:
        """scope_chain 是覆盖目标资源的候选范围（由近及远）。"""
        candidates = set(scope_chain)
        for grant in self.grants:
            if permission not in _perms_for(grant.role):
                continue
            if grant.scope_type == SCOPE_GLOBAL:
                return True
            if (grant.scope_type, grant.scope_id) in candidates:
                return True
        return False

    def require(self, permission: Permission) -> None:
        if not self.has_permission(permission):
            raise AuthorizationError(f"缺少权限: {permission.value}")

    def require_global(self, permission: Permission) -> None:
        if not self.has_global_permission(permission):
            raise AuthorizationError(f"需要全局范围权限: {permission.value}")

    def require_any(self, *permissions: Permission) -> None:
        """满足任一权限即可（用于"配置编辑者或资源写入者"这类并列授权）。"""
        if not any(self.has_permission(permission) for permission in permissions):
            raise AuthorizationError(
                "缺少任一所需权限: " + ", ".join(permission.value for permission in permissions)
            )

    def require_any_global(self, *permissions: Permission) -> None:
        # MINOR-01：``require_any`` 只看角色、忽略 grant 的 scope_type/scope_id，
        # 会让 group-scope 编辑者拿到全局能力（例如让 Console 向外发起任意 HTTP
        # 连接）。全局资源（ProviderPreset 等）必须用这个版本。
        if not any(self.has_global_permission(permission) for permission in permissions):
            raise AuthorizationError(
                "需要以下任一权限的全局范围: "
                + ", ".join(permission.value for permission in permissions)
            )

    def require_scoped(self, permission: Permission, scope_chain: list[tuple[str, str]]) -> None:
        if not self.has_scoped_permission(permission, scope_chain):
            raise AuthorizationError(
                f"缺少权限 {permission.value} 或超出资源范围 {sorted(scope_chain)}"
            )


_PERMISSION_CACHE: dict[RoleCode, frozenset[Permission]] = {}


def _perms_for(role: RoleCode) -> frozenset[Permission]:
    from shared.protocols.roles import ROLE_PERMISSIONS

    cached = _PERMISSION_CACHE.get(role)
    if cached is None:
        cached = ROLE_PERMISSIONS[role]
        _PERMISSION_CACHE[role] = cached
    return cached


def load_principal(db: Session, user: User) -> Principal:
    rows = db.execute(
        select(UserRole.scope_type, UserRole.scope_id, Role.code)
        .join(Role, Role.id == UserRole.role_id)
        .where(UserRole.user_id == user.id)
    ).all()
    principal = Principal(
        user_id=user.id,
        username=user.username,
        display_name=user.display_name,
        status=user.status,
    )
    for scope_type, scope_id, role_code in rows:
        try:
            role = RoleCode(role_code)
        except ValueError:  # 未知角色视为无授权
            continue
        principal.roles.add(role)
        principal.grants.append(
            RoleGrant(role=role, scope_type=scope_type, scope_id=scope_id or "")
        )
    return principal


def resolve_runtime_scope_chain(db: Session, runtime_id: str) -> list[tuple[str, str]]:
    """Runtime 的候选 scope：自身 + 所属分组（可能多个）+ 全局。"""
    chain: list[tuple[str, str]] = [(SCOPE_RUNTIME, runtime_id), (SCOPE_GLOBAL, "")]
    group_ids = db.scalars(
        select(RuntimeGroupMember.group_id).where(RuntimeGroupMember.runtime_id == runtime_id)
    ).all()
    for group_id in group_ids:
        chain.append((SCOPE_RUNTIME_GROUP, group_id))
    return chain


def resolve_node_scope_chain(db: Session, node_id: str) -> list[tuple[str, str]]:
    """Node 没有独立 scope 类型：受其下所有 runtime 所属分组授权约束，或全局授权。"""
    chain: list[tuple[str, str]] = [(SCOPE_GLOBAL, "")]
    from console.db.models import Runtime

    runtime_ids = db.scalars(select(Runtime.id).where(Runtime.node_id == node_id)).all()
    for runtime_id in runtime_ids:
        for entry in resolve_runtime_scope_chain(db, runtime_id):
            if entry not in chain:
                chain.append(entry)
    return chain


# --- 列表端点的结构性 scope 过滤（SEC-002 / B-02） -------------------------------
#
# 结论必须与详情端点的 ``require_scoped`` 一致：列表可见 ⇔ 详情 200。
# 逐个端点手写过滤是 B-02 的根因，因此这里集中提供两个助手，路由只负责应用。


def _grants_with(principal: Principal, permission: Permission) -> list[RoleGrant]:
    return [grant for grant in principal.grants if permission in _perms_for(grant.role)]


def visible_runtime_ids(db: Session, principal: Principal) -> list[str] | None:
    """主体可见的 Runtime id；``None`` 表示全局可见（无过滤）。

    与 ``resolve_runtime_scope_chain`` 等价：自身 scope、所属分组 scope、全局 scope。
    """
    if principal.has_global_permission(Permission.RUNTIMES_READ):
        return None
    from console.db.models import Runtime

    allowed: set[str] = set()
    for grant in _grants_with(principal, Permission.RUNTIMES_READ):
        if grant.scope_type == SCOPE_RUNTIME:
            if db.get(Runtime, grant.scope_id) is not None:
                allowed.add(grant.scope_id)
        elif grant.scope_type == SCOPE_RUNTIME_GROUP:
            allowed |= set(
                db.scalars(
                    select(RuntimeGroupMember.runtime_id).where(
                        RuntimeGroupMember.group_id == grant.scope_id
                    )
                ).all()
            )
    return sorted(allowed)


def visible_node_ids(db: Session, principal: Principal) -> list[str] | None:
    """主体可见的 Node id；``None`` 表示全局可见（无过滤）。

    Node 无独立 scope 类型：可见性由其下 Runtime 的可见性推导，
    因此「列表看不到的 Node，详情必然 403」（与 ``resolve_node_scope_chain`` 一致）。
    """
    if principal.has_global_permission(Permission.NODES_READ):
        return None
    from console.db.models import Runtime

    runtime_ids = visible_runtime_ids(db, principal)
    query = select(Runtime.node_id).where(Runtime.node_id.is_not(None))
    if runtime_ids is not None:
        if not runtime_ids:
            return []
        query = query.where(Runtime.id.in_(runtime_ids))
    return sorted({node_id for node_id in db.scalars(query).all() if node_id})


def grants_payload(principal: Principal) -> list[dict[str, str]]:
    return [
        {"role": g.role.value, "scope_type": g.scope_type, "scope_id": g.scope_id}
        for g in principal.grants
    ]


def permissions_payload(principal: Principal) -> list[str]:
    permissions: set[str] = set()
    for grant in principal.grants:
        permissions |= {p.value for p in _perms_for(grant.role)}
    return sorted(permissions)


def role_permissions_from_json(permissions_json: str) -> list[str]:
    try:
        value = json.loads(permissions_json)
    except json.JSONDecodeError:
        return []
    return [item for item in value if isinstance(item, str)]
