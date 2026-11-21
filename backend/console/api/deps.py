"""FastAPI 依赖：数据库会话、当前主体、权限校验。"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy.orm import Session

from console.api.errors import ApiError
from console.db.base import WRITE_SEEN_KEY, begin_immediate
from console.db.storage import StorageFullError, assert_engine_storage
from console.security.rbac import Principal
from shared.protocols.roles import Permission

logger = logging.getLogger("flashagent.console.api.deps")

WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def get_db(request: Request) -> Iterator[Session]:
    settings = request.app.state.settings
    if request.method in WRITE_METHODS and getattr(settings, "storage_guard_enabled", True):
        # C-05：磁盘满时 fail-closed —— 写请求在进入业务逻辑前就被拒绝，避免半截事务
        try:
            assert_engine_storage(
                request.app.state.engine,
                min_free=int(settings.min_free_disk_bytes),
            )
        except StorageFullError as exc:
            raise ApiError(
                507, "STORAGE_FULL", str(exc),
                details={**exc.details, "retryable": False},
            ) from exc
    factory = request.app.state.session_factory
    db = factory()
    try:
        if request.method in WRITE_METHODS:
            # C-02：写请求在进入业务逻辑前显式取写锁（读请求保持 DEFERRED，不持写锁）
            begin_immediate(db)
        yield db
        db.commit()
        if request.method not in WRITE_METHODS and db.info.get(WRITE_SEEN_KEY):
            # C-02 回归护栏：只读请求写了库 → 事务会以 DEFERRED 快照中途升级写锁，
            # 并发写者存在时直接 ``database is locked``（503）。这里只告警不改变响应，
            # 便于在 E2E/回归日志里立刻发现新的「GET 写库」路径。
            logger.warning(
                "read request performed write path=%s method=%s", request.url.path, request.method
            )
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


DbSession = Annotated[Session, Depends(get_db, scope="function")]
#: INFO-05：``scope="function"`` 让 ``get_db`` 的收尾代码（``commit``）在**响应发出之前**
#: 执行。FastAPI 默认 ``scope="request"`` 是「先发响应、后提交」，压测下客户端拿到 202/201
#: 立刻读详情时会读不到刚创建的行（R2：3/983 次 ``GET /tests/{id}`` 即建即 404）。
#: 另外失败路径也变正确：提交失败不会再出现「已回 201、库里没有」。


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
