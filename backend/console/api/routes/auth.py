"""认证路由：登录 / 退出 / 当前用户（需求 §7.3）。"""

from __future__ import annotations

from fastapi import APIRouter, Request, Response

from console.api.deps import DbSession, PrincipalDep, client_ip, request_id
from console.api.responses import clear_session_cookies, ok, set_session_cookies
from console.api.schemas import DataEnvelope, LoginOut, LoginRequest, MeOut
from console.api.errors import ApiError
from console.security.sessions import revoke
from console.services import auth_service
from console.services.audit_service import record_audit

router = APIRouter(prefix="/auth", tags=["auth"])


@router.post(
    "/login",
    response_model=DataEnvelope[LoginOut],
    summary="登录（公开、限流）",
)
def login(payload: LoginRequest, request: Request, response: Response, db: DbSession):
    settings = request.app.state.settings
    limiter = request.app.state.login_limiter
    ip = client_ip(request)

    if limiter.is_blocked(payload.username, ip):
        record_audit(
            db,
            action="auth.login",
            target_type="user",
            target_id=payload.username,
            outcome="denied",
            request_id=request_id(request) or None,
            ip_address=ip or None,
            before={"authenticated": False},
            after={"authenticated": False, "rate_limited": True},
            detail={"reason": "rate_limited"},
        )
        db.commit()
        raise ApiError(
            429,
            "RATE_LIMITED",
            "登录尝试过于频繁，请稍后再试",
            details={"retry_after_seconds": limiter.retry_after(payload.username, ip)},
        )

    try:
        outcome = auth_service.login(
            db,
            username=payload.username,
            password=payload.password,
            ttl_seconds=settings.session_ttl_seconds,
            user_agent=request.headers.get("user-agent", ""),
            ip_address=ip,
            request_id=request_id(request),
        )
    except ApiError as exc:
        if exc.status_code == 401:
            limiter.record_failure(payload.username, ip)
            record_audit(
                db,
                action="auth.login",
                target_type="user",
                target_id=payload.username,
                outcome="failure",
                request_id=request_id(request) or None,
                ip_address=ip or None,
                before={"authenticated": False},
                after={"authenticated": False, "attempt": "failed"},
            )
            db.commit()
        raise

    limiter.reset(payload.username, ip)
    # 立即提交会话行：依赖的 commit 在响应开始流式发送之后才执行，
    # 客户端拿到 200 后立刻发起的下一个请求可能读不到尚未提交的会话（401 竞态）。
    db.commit()
    max_age = max(60, settings.session_ttl_seconds)
    set_session_cookies(
        response,
        settings=settings,
        session_token=outcome.session.raw_token,
        csrf_token=outcome.session.csrf_token,
        max_age=max_age,
    )
    data = LoginOut(
        user=MeOut(**auth_service.me_payload(_principal_for(db, outcome.user.id))),
        csrf_token=outcome.session.csrf_token,
        expires_at=outcome.session.expires_at.isoformat().replace("+00:00", "Z"),
    )
    return ok(request, data.model_dump())


@router.post("/logout", summary="退出登录")
def logout(request: Request, response: Response, db: DbSession, principal: PrincipalDep):
    record = getattr(request.state, "session_record", None)
    if record is not None:
        revoke(db, record)
    record_audit(
        db,
        action="auth.logout",
        target_type="user",
        target_id=principal.user_id,
        outcome="success",
        actor_id=principal.user_id,
        request_id=request_id(request) or None,
        ip_address=client_ip(request) or None,
        # SEC-005：注销 = 会话态迁移（active → revoked），前后态都要可核验。
        before={"session_active": record is not None, "user_id": principal.user_id},
        after={"session_active": False, "user_id": principal.user_id},
    )
    clear_session_cookies(response, settings=request.app.state.settings)
    return ok(request, {"logged_out": True})


@router.get("/me", response_model=DataEnvelope[MeOut], summary="当前用户与权限")
def me(request: Request, principal: PrincipalDep):
    return ok(request, auth_service.me_payload(principal))


def _principal_for(db, user_id: str):  # noqa: ANN001
    from console.db.models import User
    from console.security.rbac import load_principal

    user = db.get(User, user_id)
    if user is None:  # pragma: no cover - 登录后立即查询，理论上不会发生
        raise ApiError(401, "UNAUTHENTICATED", "用户不存在")
    return load_principal(db, user)
