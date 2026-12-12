"""用户管理路由（system_admin only，需求 §7.3）。"""

from __future__ import annotations

from fastapi import APIRouter, Query, Request
from sqlalchemy import func

from console.api.deps import DbSession, PrincipalDep, client_ip, request_id
from console.api.errors import ApiError
from console.api.responses import ok, page
from console.api.schemas import (
    DataEnvelope,
    PageEnvelope,
    UserCreate,
    UserOut,
    UserPatch,
)
from console.db.bootstrap import utc_now
from console.db.models import Role, User, UserRole
from console.security.passwords import hash_password, validate_password_strength
from console.security.sessions import revoke_all_for_user
from console.services.audit_service import NO_PRIOR_VALUE, record_audit
from shared.protocols.roles import Permission, RoleCode

router = APIRouter(prefix="/users", tags=["users"])


def _serialize(user: User) -> dict:
    return UserOut.model_validate(user).model_dump()


@router.get("", response_model=PageEnvelope[UserOut], summary="用户列表")
def list_users(
    request: Request,
    db: DbSession,
    principal: PrincipalDep,
    page_no: int = Query(1, alias="page", ge=1),
    page_size: int = Query(20, ge=1, le=100),
):
    principal.require_global(Permission.USERS_READ)
    query = db.query(User).order_by(User.created_at)
    total = query.count()
    items = query.offset((page_no - 1) * page_size).limit(page_size).all()
    return page(request, [_serialize(u) for u in items], total=total,
                page_no=page_no, page_size=page_size)


@router.post("", response_model=DataEnvelope[UserOut], status_code=201, summary="创建用户")
def create_user(
    payload: UserCreate, request: Request, db: DbSession, principal: PrincipalDep
):
    principal.require_global(Permission.USERS_WRITE)
    try:
        validate_password_strength(payload.password)
    except ValueError as exc:
        raise ApiError(400, "WEAK_PASSWORD", str(exc))
    if (
        db.query(User)
        .filter(func.lower(User.username) == payload.username.lower())
        .first()
        is not None
    ):
        raise ApiError(409, "USERNAME_TAKEN", "用户名已存在")

    role_codes = payload.roles or [RoleCode.VIEWER.value]
    roles: list[Role] = []
    for code in role_codes:
        if code not in {r.value for r in RoleCode}:
            raise ApiError(400, "UNKNOWN_ROLE", f"未知角色: {code}")
        role = db.query(Role).filter(Role.code == code).first()
        if role is None:
            raise ApiError(409, "ROLES_NOT_SEEDED", "角色未初始化，请先执行 bootstrap")
        roles.append(role)

    if payload.scope_type not in {"global", "runtime_group", "runtime"}:
        raise ApiError(400, "INVALID_SCOPE", "scope_type 非法")
    if payload.scope_type != "global" and not payload.scope_id:
        raise ApiError(400, "INVALID_SCOPE", "非全局授权必须指定 scope_id")

    now = utc_now()
    user = User(
        id=__import__("uuid").uuid4().hex,
        username=payload.username,
        display_name=payload.display_name or payload.username,
        password_hash=hash_password(payload.password),
        status="active",
        created_at=now,
        updated_at=now,
    )
    db.add(user)
    db.flush()
    for role in roles:
        db.add(
            UserRole(
                user_id=user.id,
                role_id=role.id,
                scope_type=payload.scope_type,
                scope_id=payload.scope_id if payload.scope_type != "global" else "",
            )
        )
    db.flush()
    record_audit(
        db,
        action="user.create",
        target_type="user",
        target_id=user.id,
        outcome="success",
        actor_id=principal.user_id,
        request_id=request_id(request) or None,
        ip_address=client_ip(request) or None,
        after={"username": user.username, "roles": role_codes,
               "scope_type": payload.scope_type, "scope_id": payload.scope_id},
        before=NO_PRIOR_VALUE,
    )
    return ok(request, _serialize(user))


@router.patch("/{user_id}", response_model=DataEnvelope[UserOut], summary="状态/角色变更")
def patch_user(
    user_id: str,
    payload: UserPatch,
    request: Request,
    db: DbSession,
    principal: PrincipalDep,
):
    principal.require_global(Permission.USERS_WRITE)
    user = db.get(User, user_id)
    if user is None:
        raise ApiError(404, "USER_NOT_FOUND", "用户不存在")
    before = {"display_name": user.display_name, "status": user.status}

    if payload.display_name is not None:
        user.display_name = payload.display_name
    if payload.status is not None:
        if user.id == principal.user_id and payload.status != "active":
            raise ApiError(409, "SELF_DISABLE_FORBIDDEN", "不能禁用自己的账号")
        user.status = payload.status
        if payload.status != "active":
            # 立即强制退出（SEC-001）
            revoke_all_for_user(db, user.id)
    if payload.password is not None:
        try:
            validate_password_strength(payload.password)
        except ValueError as exc:
            raise ApiError(400, "WEAK_PASSWORD", str(exc))
        user.password_hash = hash_password(payload.password)
        revoke_all_for_user(db, user.id)
    user.updated_at = utc_now()
    db.add(user)
    db.flush()

    record_audit(
        db,
        action="user.update",
        target_type="user",
        target_id=user.id,
        outcome="success",
        actor_id=principal.user_id,
        request_id=request_id(request) or None,
        ip_address=client_ip(request) or None,
        before=before,
        after={"display_name": user.display_name, "status": user.status},
    )
    return ok(request, _serialize(user))
