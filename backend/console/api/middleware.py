"""HTTP 中间件：请求上下文、会话认证、CSRF、Origin 校验。"""

from __future__ import annotations

import logging
import os
import time
import uuid
from collections.abc import Awaitable, Callable

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool
from starlette.middleware.base import BaseHTTPMiddleware

from console.api.errors import error_payload
from console.db.base import try_begin_immediate
from console.db.models import User, UserSession
from console.security.rbac import load_principal
from console.security.sessions import find_active_session, touch, touch_due, verify_csrf

logger = logging.getLogger("flashagent.console.api.middleware")

#: N-01：会话活跃时间写只等这么久的写闸（秒），超时本次跳过。
TOUCH_GATE_TIMEOUT_SECONDS = float(os.environ.get("FA_TOUCH_GATE_TIMEOUT", "0.2") or 0)

UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

PUBLIC_PATHS = frozenset(
    {
        "/health",
        "/ready",
        "/openapi.json",
        "/docs",
        "/redoc",
        "/api/v1/auth/login",
    }
)
PUBLIC_PREFIXES = (
    "/api/v1/enroll/",
    "/api/v1/devices/rotate",
    # DEF-PV001-01：Runtime 自服务端点用设备凭据鉴权（无用户会话），路由内自查身份。
    "/api/v1/runtimes/self/",
)


class RequestContextMiddleware(BaseHTTPMiddleware):
    async def dispatch(
        self, request: Request, call_next: Callable[[Request], Awaitable]
    ):
        incoming = request.headers.get("X-Request-ID", "")
        request.state.request_id = incoming[:64] if incoming else uuid.uuid4().hex
        started = time.perf_counter()
        response = await call_next(request)
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        response.headers["X-Request-ID"] = request.state.request_id
        response.headers["X-Response-Time-ms"] = str(elapsed_ms)
        return response


class AuthMiddleware(BaseHTTPMiddleware):
    """会话解析 + CSRF/Origin 校验。

    权限（RBAC/scope）由路由依赖执行；本中间件只回答「你是谁」。
    """

    def __init__(self, app, *, settings) -> None:  # noqa: ANN001
        super().__init__(app)
        self.settings = settings

    def _is_public(self, path: str) -> bool:
        if path in PUBLIC_PATHS:
            return True
        return any(path.startswith(prefix) for prefix in PUBLIC_PREFIXES)

    async def dispatch(
        self, request: Request, call_next: Callable[[Request], Awaitable]
    ):
        path = request.url.path
        if self._is_public(path) or not path.startswith("/api/"):
            return await call_next(request)

        token = request.cookies.get(self.settings.session_cookie_name)
        factory = request.app.state.session_factory
        db = factory()
        try:
            record = find_active_session(db, token)
            if record is None:
                return JSONResponse(
                    status_code=401,
                    content=error_payload(request, "UNAUTHENTICATED", "未登录或会话已失效"),
                )
            user = db.get(User, record.user_id)
            if user is None or user.status != "active":
                return JSONResponse(
                    status_code=403,
                    content=error_payload(request, "ACCOUNT_DISABLED", "账号不可用"),
                )

            if request.method in UNSAFE_METHODS:
                presented = request.headers.get(self.settings.csrf_header_name)
                if not verify_csrf(record, presented):
                    return JSONResponse(
                        status_code=403,
                        content=error_payload(request, "CSRF_INVALID", "CSRF 校验失败"),
                    )
                origin = request.headers.get("origin")
                if origin and origin.rstrip("/") not in {
                    item.rstrip("/") for item in self.settings.origins
                }:
                    return JSONResponse(
                        status_code=403,
                        content=error_payload(request, "ORIGIN_NOT_ALLOWED", "来源不被允许"),
                    )

            request.state.principal = load_principal(db, user)
            request.state.session_record = record
            request.state.user_id = user.id
            # C-02：last_seen_at 节流写（默认 60s）—— 读请求不再每次都抢写锁。
            # 关键：写必须发生在**独立会话**里，且 BEGIN IMMEDIATE 必须早于任何
            # SELECT。若在本会话（已因鉴权 SELECT 开启 DEFERRED 事务）里 touch，
            # 事务中途升级写锁会直接 ``database is locked``，把只读请求变成 503
            # （E2E 实测先读后写必然触发）。
            interval = float(getattr(self.settings, "session_touch_interval_seconds", 60) or 0)
            if touch_due(record, min_interval_seconds=interval):
                # N-01：取写闸/写库是**同步阻塞**调用，必须移出事件循环线程。
                # 旧实现直接在 async dispatch 里同步等待写闸，2s 的写事务会把整个
                # ASGI 事件循环停摆（/health 从 6ms 变成 1.68s）。
                await run_in_threadpool(self._touch_last_seen, factory, record.id, interval)
        finally:
            db.close()

        return await call_next(request)

    @staticmethod
    def _touch_last_seen(factory, session_id: str, interval: float) -> None:  # noqa: ANN001
        """在独立事务里更新会话活跃时间（C-02）。

        活跃时间只是审计信息：写闸被长事务占用时**直接跳过**本次更新
        （``try_begin_immediate`` 只等很短时间），绝不因此拖慢请求。
        """
        db = factory()
        try:
            if not try_begin_immediate(db, timeout=TOUCH_GATE_TIMEOUT_SECONDS):
                logger.debug("session touch skipped (write gate busy)")
                return
            row = db.get(UserSession, session_id)
            if row is not None and touch(db, row, min_interval_seconds=interval):
                db.commit()
            else:
                db.rollback()
        except Exception:  # noqa: BLE001 - 活跃时间失败不影响请求
            logger.warning("session touch skipped (db busy or error)")
            try:
                db.rollback()
            except Exception:  # noqa: BLE001
                pass
        finally:
            db.close()
