"""FastAPI 依赖：数据库会话、当前主体、权限校验。"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy.orm import Session

from console.api.errors import ApiError
from console.security.rbac import Principal
from shared.protocols.roles import Permission


def get_db(request: Request) -> Iterator[Session]:
    factory = request.app.state.session_factory
    db = factory()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


DbSession = Annotated[Session, Depends(get_db)]


def current_principal(request: Request) -> Principal:
    principal = getattr(request.state, "principal", None)
    if principal is None:
        raise ApiError(401, "UNAUTHENTICATED", "未登录或会话已失效")
    return principal


PrincipalDep = Annotated[Principal, Depends(current_principal)]


def require_permission(permission: Permission):
    def _guard(principal: PrincipalDep) -> Principal:
        principal.require(permission)
        return principal

    return _guard


def request_id(request: Request) -> str:
    return getattr(request.state, "request_id", "")


def client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[0].strip()[:64]
    return (request.client.host if request.client else "")[:64]
