"""SEC-007：高风险操作二次确认 / 审批 API。

端点（前缀 ``/api/v1``）：

- ``POST /confirmations``              发起确认，返回一次性 ``confirm_token``；
- ``POST /confirmations/{id}/confirm`` 确认（本人带 token 二次确认 / 另一位管理员审批）；
- ``GET  /confirmations``              待办列表（审批人视角，可按 status/action 过滤）；
- ``GET  /confirmations/{id}``         单条状态（前端轮询用）。

执行侧闸门不在这里，而是分别在 ``secrets`` / ``resources``（MCP）/ ``ops``（recreate）
路由里调用 ``confirmation_service.enforce``——闸门跟着被保护的操作走，避免
「只在某个集中式中间件里拦一下就以为安全」的漏网路径。
"""

from __future__ import annotations

from fastapi import APIRouter, Query, Request

from console.api.deps import DbSession, PrincipalDep, client_ip, request_id
from console.api.responses import ok, page
from console.api.schemas import (
    ConfirmationConfirm,
    ConfirmationCreate,
    ConfirmationCreatedOut,
    ConfirmationOut,
    DataEnvelope,
    PageEnvelope,
)
from console.db.models import Confirmation
from console.services import confirmation_service
from shared.protocols.roles import Permission

router = APIRouter(tags=["confirmations"])


@router.post("/confirmations", response_model=DataEnvelope[ConfirmationCreatedOut],
             status_code=201,
             summary="发起高风险操作确认（返回一次性 confirm_token）")
def create_confirmation(payload: ConfirmationCreate, request: Request, db: DbSession,
                        principal: PrincipalDep):
    row, token = confirmation_service.issue(
        db,
        principal=principal,
        action=payload.action,
        target_type=payload.target_type,
        target_id=payload.target_id,
        intent=payload.intent,
        reason=payload.reason,
        ttl_seconds=payload.ttl_seconds
        or int(getattr(request.app.state.settings, "confirmation_ttl_seconds",
                       confirmation_service.DEFAULT_TTL_SECONDS)),
        request_id=request_id(request) or None,
        ip_address=client_ip(request) or None,
    )
    return ok(request, confirmation_service.serialize(row, confirm_token=token))


@router.post("/confirmations/{confirmation_id}/confirm",
             response_model=DataEnvelope[ConfirmationOut],
             summary="确认凭据（本人 token 二次确认 / 另一位管理员审批）")
def confirm_confirmation(confirmation_id: str, payload: ConfirmationConfirm, request: Request,
                         db: DbSession, principal: PrincipalDep):
    settings = request.app.state.settings
    row = confirmation_service.confirm(
        db,
        principal=principal,
        confirmation_id=confirmation_id,
        token=payload.token,
        require_second_approver=bool(
            getattr(settings, "confirmation_require_second_approver", False)
        ),
        request_id=request_id(request) or None,
        ip_address=client_ip(request) or None,
    )
    return ok(request, confirmation_service.serialize(row))


@router.get("/confirmations", response_model=PageEnvelope[ConfirmationOut],
            summary="确认凭据列表（审批待办）")
def list_confirmations(
    request: Request,
    db: DbSession,
    principal: PrincipalDep,
    status: str | None = Query(None, max_length=16),
    action: str | None = Query(None, max_length=64),
    page_no: int = Query(1, alias="page", ge=1),
    page_size: int = Query(20, ge=1, le=100),
):
    principal.require(Permission.AUDIT_READ)
    query = db.query(Confirmation)
    if status:
        query = query.filter(Confirmation.status == status)
    if action:
        query = query.filter(Confirmation.action == action)
    total = query.count()
    rows = (
        query.order_by(Confirmation.requested_at.desc())
        .offset((page_no - 1) * page_size)
        .limit(page_size)
        .all()
    )
    return page(request, [confirmation_service.serialize(r) for r in rows], total=total,
                page_no=page_no, page_size=page_size)


@router.get("/confirmations/{confirmation_id}", response_model=DataEnvelope[ConfirmationOut],
            summary="确认凭据状态")
def get_confirmation(confirmation_id: str, request: Request, db: DbSession,
                     principal: PrincipalDep):
    principal.require(Permission.AUDIT_READ)
    row = db.get(Confirmation, confirmation_id)
    if row is None:
        from console.api.errors import ApiError

        raise ApiError(404, "CONFIRMATION_NOT_FOUND", "确认记录不存在")
    return ok(request, confirmation_service.serialize(row))
