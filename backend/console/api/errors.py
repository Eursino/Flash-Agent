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


def install_error_handlers(app: FastAPI, *, debug: bool = False) -> None:
    @app.exception_handler(ApiError)
    async def _api_error(request: Request, exc: ApiError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content=error_payload(request, exc.code, exc.message, exc.details),
        )

    @app.exception_handler(AuthorizationError)
    async def _authorization_error(request: Request, exc: AuthorizationError) -> JSONResponse:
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
