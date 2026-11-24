"""B-07 SecretRef API（SEC-004）。

- 默认只返回脱敏元数据（algorithm/key_version/指纹/是否配置）；
- 明文仅经 ``POST /secrets/{id}:reveal`` 返回，必须 system_admin 且写审计；
- 主密钥 rekey、轮换、绑定解绑全部审计。
"""

from __future__ import annotations

from fastapi import APIRouter, Header, Query, Request

from console.api.deps import DbSession, PrincipalDep, client_ip, request_id
from console.api.errors import ApiError
from console.api.responses import ok, page
from console.api.schemas import (
    DataEnvelope,
    PageEnvelope,
    SecretBindingCreate,
    SecretBindingOut,
    SecretCreate,
    SecretOut,
    SecretReferrersOut,
    SecretRotate,
)
from console.db.models import Confirmation, Secret, SecretBinding
from console.services import confirmation_service, secret_service
from console.services.audit_service import NO_POST_VALUE, NO_PRIOR_VALUE, record_audit
from shared.protocols.roles import Permission

router = APIRouter(tags=["secrets"])


def _audit(request: Request, db, principal, action: str, target_id: str, *,  # noqa: ANN001
           before: dict | None = NO_PRIOR_VALUE, after: dict | None = NO_POST_VALUE,
           outcome: str = "success",
           detail: dict | None = None) -> None:
    """SEC-005：密钥类审计**永不记录明文**，只记元数据快照（name/key_version/轮换时间）。

    默认 before=「不存在」、after=「已不存在」；更新与命令类调用必须显式传两者。
    """
    record_audit(
        db, action=action, target_type="secret", target_id=target_id, outcome=outcome,
        actor_id=principal.user_id, request_id=request_id(request) or None,
        ip_address=client_ip(request) or None, before=before, after=after, detail=detail,
    )


def _require_confirmation(
    db, request: Request, principal, *, action: str, target_id: str,  # noqa: ANN001
    intent: dict | None, confirmation_id: str | None, token: str | None,
) -> Confirmation:
    """SEC-007：密钥轮换/删除/rekey 属高风险，必须有已确认的一次性凭据。"""
    return confirmation_service.enforce(
        db, principal=principal, action=action, target_type="secret",
        target_id=target_id, intent=intent or {}, confirmation_id=confirmation_id,
        token=token, request_id=request_id(request) or None,
        ip_address=client_ip(request) or None,
    )


def _secret_out(secret: Secret, *, value: str | None = None) -> dict:
    return SecretOut(**secret_service.secret_payload(secret, reveal=value)).model_dump()


@router.get("/secrets", response_model=PageEnvelope[SecretOut], summary="密钥列表（脱敏）")
def list_secrets(
    request: Request, db: DbSession, principal: PrincipalDep,
    page_no: int = Query(1, alias="page", ge=1),
    page_size: int = Query(20, ge=1, le=100),
):
    principal.require_global(Permission.SECRETS_READ)
    query = db.query(Secret).order_by(Secret.created_at)
    total = query.count()
    items = query.offset((page_no - 1) * page_size).limit(page_size).all()
    return page(request, [_secret_out(s) for s in items], total=total,
                page_no=page_no, page_size=page_size)


@router.post("/secrets", response_model=DataEnvelope[SecretOut], status_code=201,
             summary="创建密钥（AES-256-GCM，主密钥外部注入）")
def create_secret(payload: SecretCreate, request: Request, db: DbSession,
                  principal: PrincipalDep):
    principal.require_global(Permission.SECRETS_WRITE)
    secret = secret_service.create_secret(db, name=payload.name, value=payload.value)
    _audit(request, db, principal, "secret.create", secret.id,
           after={"name": secret.name, "key_version": secret.key_version,
                  "algorithm": secret.algorithm})
    return ok(request, _secret_out(secret))


@router.post("/secrets/{secret_id}/rotate", response_model=DataEnvelope[SecretOut],
             summary="轮换密钥值（SEC-007：需二次确认凭据）")
def rotate_secret(secret_id: str, payload: SecretRotate, request: Request, db: DbSession,
                  principal: PrincipalDep,
                  confirmation_id: str | None = Header(default=None, alias="X-Confirmation-Id"),
                  confirm_token: str | None = Header(default=None, alias="X-Confirm-Token")):
    principal.require_global(Permission.SECRETS_WRITE)
    if db.get(Secret, secret_id) is None:
        raise ApiError(404, "SECRET_NOT_FOUND", "密钥不存在")
    # 凭据绑定「这次要写入的新值」：确认了 A 值就换不成 B 值。
    confirmation = _require_confirmation(
        db, request, principal, action="secret.rotate", target_id=secret_id,
        intent={"value": payload.value}, confirmation_id=confirmation_id, token=confirm_token,
    )
    raw = db.get(Secret, secret_id)
    prior = {"name": raw.name, "key_version": raw.key_version, "rotated_at": raw.rotated_at}
    secret = secret_service.rotate_secret(db, secret_id, value=payload.value)
    confirmation_service.consume(db, confirmation, principal=principal,
                                 request_id=request_id(request) or None,
                                 ip_address=client_ip(request) or None)
    _audit(request, db, principal, "secret.rotate", secret.id,
           before=prior,
           after={"name": secret.name, "key_version": secret.key_version,
                  "rotated_at": secret.rotated_at,
                  "confirmation": confirmation_service.audit_detail(confirmation)},
           detail={"confirmation": confirmation_service.audit_detail(confirmation)})
    return ok(request, _secret_out(secret))


@router.get("/secrets/{secret_id}/referrers", response_model=DataEnvelope[SecretReferrersOut],
            summary="密钥引用方（Provider/MCP/通道经 secret_ref_id 直接引用）")
def list_secret_referrers(secret_id: str, request: Request, db: DbSession,
                          principal: PrincipalDep):
    # 与 GET /secrets 同权限（secrets:read）：只读、脱敏，不含明文/密文
    principal.require_global(Permission.SECRETS_READ)
    return ok(request, secret_service.list_referrers(db, secret_id))


@router.post("/secrets/{secret_id}:reveal", response_model=DataEnvelope[SecretOut],
             summary="读取明文（system_admin + 审计；仅用于装配/排障）")
def reveal_secret(secret_id: str, request: Request, db: DbSession, principal: PrincipalDep):
    principal.require_global(Permission.SECRETS_WRITE)
    secret = db.get(Secret, secret_id)
    if secret is None:
        raise ApiError(404, "SECRET_NOT_FOUND", "密钥不存在")
    plaintext = secret_service.decrypt_secret(secret)
    # 审计只记录「发生了 reveal」，绝不记录明文
    _audit(request, db, principal, "secret.reveal", secret.id,
           before={"revealed": False},
           after={"revealed": True, "name": secret.name, "key_version": secret.key_version})
    return ok(request, _secret_out(secret, value=plaintext))


@router.delete("/secrets/{secret_id}", status_code=204,
               summary="删除密钥（需先解绑；SEC-007：需二次确认凭据）")
def delete_secret(secret_id: str, request: Request, db: DbSession, principal: PrincipalDep,
                  confirmation_id: str | None = Header(default=None, alias="X-Confirmation-Id"),
                  confirm_token: str | None = Header(default=None, alias="X-Confirm-Token")):
    principal.require_global(Permission.SECRETS_WRITE)
    # 删除的「内容」就是目标本身，intent 为空对象；凭据仍绑定 action+target_id。
    confirmation = _require_confirmation(
        db, request, principal, action="secret.delete", target_id=secret_id,
        intent={}, confirmation_id=confirmation_id, token=confirm_token,
    )
    secret = db.get(Secret, secret_id)
    prior = {"name": secret.name if secret else "",
             "key_version": secret.key_version if secret else None}
    secret_service.delete_secret(db, secret_id)
    confirmation_service.consume(db, confirmation, principal=principal,
                                 request_id=request_id(request) or None,
                                 ip_address=client_ip(request) or None)
    # SEC-005：删除 = 有该密钥（元数据快照）→ 已不存在；明文从不进审计。
    _audit(request, db, principal, "secret.delete", secret_id,
           before={**prior, "confirmation": confirmation_service.audit_detail(confirmation)},
           detail={"confirmation": confirmation_service.audit_detail(confirmation)})


@router.post("/secrets:rekey", response_model=DataEnvelope[dict],
             summary="主密钥轮换后重新加密全部密文（SEC-007：需二次确认凭据）")
def rekey_secrets(request: Request, db: DbSession, principal: PrincipalDep,
                  confirmation_id: str | None = Header(default=None, alias="X-Confirmation-Id"),
                  confirm_token: str | None = Header(default=None, alias="X-Confirm-Token")):
    principal.require_global(Permission.SECRETS_WRITE)
    confirmation = _require_confirmation(
        db, request, principal, action="secret.rekey", target_id="all",
        intent={}, confirmation_id=confirmation_id, token=confirm_token,
    )
    result = secret_service.rekey_all(db)
    confirmation_service.consume(db, confirmation, principal=principal,
                                 request_id=request_id(request) or None,
                                 ip_address=client_ip(request) or None)
    _audit(request, db, principal, "secret.rekey", "all",
           before={"rekeyed": False},
           after={**result, "rekeyed": True,
                  "confirmation": confirmation_service.audit_detail(confirmation)},
           detail={"confirmation": confirmation_service.audit_detail(confirmation)})
    return ok(request, result)


@router.get("/secret-bindings", response_model=PageEnvelope[SecretBindingOut],
            summary="密钥绑定列表")
def list_bindings(
    request: Request, db: DbSession, principal: PrincipalDep,
    secret_id: str | None = Query(None, max_length=64),
    page_no: int = Query(1, alias="page", ge=1),
    page_size: int = Query(50, ge=1, le=100),
):
    principal.require_global(Permission.SECRETS_READ)
    rows = secret_service.list_bindings(db, secret_id=secret_id)
    window = rows[(page_no - 1) * page_size: page_no * page_size]
    items = [SecretBindingOut(
        id=r.id, secret_id=r.secret_id, resource_type=r.resource_type,
        resource_id=r.resource_id, purpose=r.purpose, created_at=r.created_at,
    ).model_dump() for r in window]
    return page(request, items, total=len(rows), page_no=page_no, page_size=page_size)


@router.post("/secret-bindings", response_model=DataEnvelope[SecretBindingOut],
             status_code=201, summary="绑定密钥到资源")
def create_binding(payload: SecretBindingCreate, request: Request, db: DbSession,
                   principal: PrincipalDep):
    principal.require_global(Permission.SECRETS_WRITE)
    binding = secret_service.bind_secret(
        db, secret_id=payload.secret_id, resource_type=payload.resource_type,
        resource_id=payload.resource_id, purpose=payload.purpose,
    )
    _audit(request, db, principal, "secret.bind", binding.id,
           after={"secret_id": binding.secret_id, "resource_type": binding.resource_type,
                  "resource_id": binding.resource_id, "purpose": binding.purpose})
    return ok(request, SecretBindingOut(
        id=binding.id, secret_id=binding.secret_id, resource_type=binding.resource_type,
        resource_id=binding.resource_id, purpose=binding.purpose,
        created_at=binding.created_at,
    ).model_dump())


@router.delete("/secret-bindings/{binding_id}", status_code=204, summary="解除密钥绑定")
def delete_binding(binding_id: str, request: Request, db: DbSession, principal: PrincipalDep):
    principal.require_global(Permission.SECRETS_WRITE)
    binding = db.get(SecretBinding, binding_id)
    if binding is None:
        raise ApiError(404, "SECRET_BINDING_NOT_FOUND", "密钥绑定不存在")
    info = {"secret_id": binding.secret_id, "resource_type": binding.resource_type,
            "resource_id": binding.resource_id}
    db.delete(binding)
    db.flush()
    _audit(request, db, principal, "secret.unbind", binding_id, before=info)
