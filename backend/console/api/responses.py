"""响应包装：统一 {"data":..., "request_id":...} / {"items","total","page","page_size"}。"""

from __future__ import annotations

from typing import Any, Sequence

from fastapi import Request, Response


def ok(request: Request, data: Any, *, status_code: int = 200) -> dict[str, Any]:
    body = {"data": data, "request_id": getattr(request.state, "request_id", "")}
    if status_code != 200:
        # FastAPI 允许在路由内直接设置 response.status_code；此处仅保证结构一致
        pass
    return body


def page(
    request: Request,
    items: Sequence[Any],
    *,
    total: int,
    page_no: int,
    page_size: int,
) -> dict[str, Any]:
    return {
        "items": list(items),
        "total": total,
        "page": page_no,
        "page_size": page_size,
        "request_id": getattr(request.state, "request_id", ""),
    }


def set_session_cookies(
    response: Response,
    *,
    settings,
    session_token: str,
    csrf_token: str,
    max_age: int,
) -> None:
    response.set_cookie(
        settings.session_cookie_name,
        session_token,
        max_age=max_age,
        httponly=True,
        secure=settings.cookie_secure,
        samesite="lax",
        path="/",
        domain=settings.cookie_domain or None,
    )
    # CSRF cookie 必须可被前端 JS 读取（double-submit）
    response.set_cookie(
        settings.csrf_cookie_name,
        csrf_token,
        max_age=max_age,
        httponly=False,
        secure=settings.cookie_secure,
        samesite="lax",
        path="/",
        domain=settings.cookie_domain or None,
    )


def clear_session_cookies(response: Response, *, settings) -> None:
    response.delete_cookie(settings.session_cookie_name, path="/")
    response.delete_cookie(settings.csrf_cookie_name, path="/")
