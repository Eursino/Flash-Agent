"""HTTP 中间件：请求上下文、会话认证、CSRF、Origin 校验。"""

from __future__ import annotations

import time
import uuid
from collections.abc import Awaitable, Callable

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from console.api.errors import error_payload
from console.db.base import begin_immediate
from console.db.models import User
from console.security.rbac import load_principal
from console.security.sessions import find_active_session, touch, verify_csrf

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
PUBLIC_PREFIXES = ("/api/v1/enroll/", "/api/v1/devices/rotate")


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
            # C-02：last_seen_at 节流写（默认 60s）—— 读请求不再每次都抢写锁
            interval = float(getattr(self.settings, "session_touch_interval_seconds", 60) or 0)
            if touch(db, record, min_interval_seconds=interval):
                begin_immediate(db)
                db.commit()
        finally:
            db.close()

        return await call_next(request)
