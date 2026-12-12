"""统一错误响应与异常处理（需求 §7.2）。

错误形状：{"error": {"code","message","details"}, "request_id": "..."}
生产环境不暴露堆栈、SQL、内部路径。
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import DBAPIError as SqlalchemyDBAPIError
from sqlalchemy.exc import OperationalError as SqlalchemyOperationalError
from starlette.concurrency import run_in_threadpool

from console.db.base import begin_immediate
from console.db.errors import DbErrorKind, classify, driver_error_types
from console.db.storage import StorageFullError
from console.security.rbac import AuthorizationError

logger = logging.getLogger("flashagent.console")


class ApiError(Exception):
    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details or {}


def error_payload(request: Request, code: str, message: str, details: dict[str, Any] | None = None) -> dict:
    return {
        "error": {"code": code, "message": message, "details": details or {}},
        "request_id": getattr(request.state, "request_id", ""),
    }


def _busy_detail(exc: BaseException) -> str:
    """busy 错误的诊断摘要（**只进服务端日志**，绝不返回客户端）。"""
    original = getattr(exc, "orig", exc)
    head = str(original).splitlines()[0] if str(original) else ""
    parts = [type(original).__name__, head[:160]]
    statement = getattr(exc, "statement", None)
    if statement:
        parts.append("sql=" + " ".join(str(statement).split())[:100])
    return " | ".join(parts)


def _database_error_response(request: Request, exc: BaseException) -> JSONResponse:
    """把「磁盘满 / busy / 暂不可用 / 并发冲突 / 其它数据库错误」映射为稳定的 HTTP 语义。

    M-1（W3-6 R1 MAJOR）：分类统一走 :func:`console.db.errors.classify` —— SQLite 与
    PostgreSQL 共用一份 ``DbErrorKind`` 口径（``53100/53200 → 507``、
    ``53300/57P03/57014 → 503``、``40001/40P01``（重试耗尽）→ 503）。
    旧实现只认 ``sqlite3.Error``，PG 异常一律落到末尾 500，``map_db_error`` 成死代码。
    同时接受裸驱动异常与 SQLAlchemy 包装异常（``exc.orig`` 解包在 ``classify`` 里）。
    """
    request_id = getattr(request.state, "request_id", "")
    kind = classify(exc)
    if kind is DbErrorKind.DISK_FULL:
        logger.error(
            "db disk full kind=%s request_id=%s path=%s",
            kind.value, request_id, request.url.path,
        )
        return JSONResponse(
            status_code=507,
            content=error_payload(
                request, "STORAGE_FULL", "磁盘已满，本次写入未生效（fail-closed）",
                {"retryable": False},
            ),
        )
    if kind is DbErrorKind.BUSY:
        logger.warning(
            "db busy kind=%s request_id=%s path=%s detail=%s",
            kind.value, request_id, request.url.path, _busy_detail(exc),
        )
        return JSONResponse(
            status_code=503,
            content=error_payload(
                request, "DB_BUSY", "数据库繁忙，请稍后重试", {"retryable": True},
            ),
            headers={"Retry-After": "1"},
        )
    if kind is DbErrorKind.UNAVAILABLE:
        # 连接被拒 / 启动中 / 网络中断：客户端应退避重试，而不是当成「服务器内部错误」。
        logger.error(
            "db unavailable kind=%s request_id=%s path=%s detail=%s",
            kind.value, request_id, request.url.path, _busy_detail(exc),
        )
        return JSONResponse(
            status_code=503,
            content=error_payload(
                request, "DB_UNAVAILABLE", "数据库暂不可用，请稍后重试", {"retryable": True},
            ),
            headers={"Retry-After": "5"},
        )
    if kind is DbErrorKind.CONFLICT_RETRY:
        # 走到这里说明 run_with_retry 的有界重试已经耗尽（40001/40P01 未被消化）。
        logger.warning(
            "db conflict retry exhausted kind=%s request_id=%s path=%s detail=%s",
            kind.value, request_id, request.url.path, _busy_detail(exc),
        )
        return JSONResponse(
            status_code=503,
            content=error_payload(
                request, "DB_BUSY", "数据库并发冲突（重试已耗尽），请稍后重试",
                {"retryable": True},
            ),
            headers={"Retry-After": "1"},
        )
    logger.error(
        "database error kind=%s request_id=%s path=%s error=%s",
        kind.value, request_id, request.url.path, type(exc).__name__,
    )
    return JSONResponse(
        status_code=500, content=error_payload(request, "INTERNAL_ERROR", "数据库错误")
    )


def install_error_handlers(app: FastAPI, *, debug: bool = False) -> None:
    @app.exception_handler(ApiError)
    async def _api_error(request: Request, exc: ApiError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content=error_payload(request, exc.code, exc.message, exc.details),
        )

    @app.exception_handler(AuthorizationError)
    async def _authorization_error(request: Request, exc: AuthorizationError) -> JSONResponse:
        # AT-012 / SEC-005：越权尝试必须留审计（即使响应 403）。
        # N-01：审计写要取写闸（同步等待），必须放线程池执行 —— 旧实现在事件循环里
        # 同步等待，长写事务期间会阻塞整个 ASGI 事件循环（/health 一起被拖慢）。
        await run_in_threadpool(_record_denied, request, str(exc))
        return JSONResponse(
            status_code=403,
            content=error_payload(request, "FORBIDDEN", str(exc)),
        )

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse(
            status_code=400,
            content=error_payload(
                request,
                "VALIDATION_ERROR",
                "请求参数校验失败",
                {"fields": _sanitize_errors(exc.errors())},
            ),
        )

    @app.exception_handler(HTTPException)
    async def _http_error(request: Request, exc: HTTPException) -> JSONResponse:
        code = "NOT_FOUND" if exc.status_code == 404 else f"HTTP_{exc.status_code}"
        return JSONResponse(
            status_code=exc.status_code,
            content=error_payload(request, code, str(exc.detail)),
            headers=getattr(exc, "headers", None) or {},
        )

    @app.exception_handler(StorageFullError)
    async def _storage_full(request: Request, exc: StorageFullError) -> JSONResponse:
        # C-05：磁盘满 fail-closed —— 明确告知操作未生效，绝不静默重试或返回成功
        logger.error(
            "storage full request_id=%s path=%s details=%s",
            getattr(request.state, "request_id", ""), request.url.path, exc.details,
        )
        return JSONResponse(
            status_code=507,
            content=error_payload(
                request, "STORAGE_FULL", "磁盘可用空间不足，本次操作未生效",
                {**exc.details, "retryable": False},
            ),
        )

    async def _driver_error(request: Request, exc: Exception) -> JSONResponse:
        # 裸驱动异常（未经 SQLAlchemy 包装）：按驱动族分类后映射 503/507/500。
        return _database_error_response(request, exc)

    # v1.1 W3-7：handler 的「驱动类型清单」由 console/db/errors 提供，console/api
    # 不再 import sqlite3（业务层对 SQLite 零直接依赖）；psycopg 基类同样覆盖。
    # 注册顺序在通用 Exception 之前 —— Starlette 按 MRO 精确匹配，不会互相抢。
    for _driver_error_type in driver_error_types():
        app.exception_handler(_driver_error_type)(_driver_error)

    @app.exception_handler(SqlalchemyOperationalError)
    async def _sqlalchemy_operational_error(request: Request, exc: Exception) -> JSONResponse:
        # C-01：SQLAlchemy 包装后的驱动异常（``exc.orig`` 才是 sqlite3/psycopg 异常）
        return _database_error_response(request, exc)

    @app.exception_handler(SqlalchemyDBAPIError)
    async def _sqlalchemy_dbapi_error(request: Request, exc: Exception) -> JSONResponse:
        return _database_error_response(request, exc)

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception) -> JSONResponse:
        logger.exception(
            "unhandled error request_id=%s path=%s",
            getattr(request.state, "request_id", ""),
            request.url.path,
        )
        message = f"{type(exc).__name__}: {exc}" if debug else "服务器内部错误"
        return JSONResponse(
            status_code=500, content=error_payload(request, "INTERNAL_ERROR", message)
        )


def _record_denied(request: Request, reason: str) -> None:
    """403 审计（尽力而为：审计写失败不得改变 403 响应）。"""
    principal = getattr(request.state, "principal", None)
    factory = getattr(request.app.state, "session_factory", None)
    if factory is None:
        return
    try:
        from console.services.audit_service import record_audit

        db = factory()
        try:
            # 写事务必须先取锁（C-02）：审计是 INSERT，deferred 首语句直接写会
            # 在并发写者存在时忙等到超时，丢掉 SEC-005 的越权证据。
            begin_immediate(db)
            record_audit(
                db,
                action="authorization.denied",
                target_type="http_request",
                target_id=f"{request.method} {request.url.path}"[:200],
                outcome="denied",
                actor_id=getattr(principal, "user_id", None),
                actor_type="user" if principal is not None else "system",
                request_id=getattr(request.state, "request_id", None),
                ip_address=(request.client.host if request.client else None),
                # SEC-005：拒绝 = 决策待定 → 拒绝（被拒请求不改业务状态，改的是授权决策）。
                before={"decision": "pending"},
                after={"decision": "denied", "reason": reason[:300],
                       "method": request.method},
                detail={"reason": reason[:300], "path": request.url.path[:200]},
            )
            db.commit()
        finally:
            db.close()
    except Exception:  # pragma: no cover - 审计失败不影响主响应
        logger.exception("记录 403 审计失败")


def _sanitize_errors(errors: list[dict[str, Any]]) -> list[dict[str, Any]]:
    sanitized = []
    for item in errors[:20]:
        sanitized.append(
            {
                "loc": [str(part) for part in item.get("loc", [])],
                "type": item.get("type", ""),
                "msg": item.get("msg", ""),
            }
        )
    return sanitized
