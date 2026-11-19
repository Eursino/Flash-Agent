"""配置中心路由（模板 / 版本 / 校验 / 发布 / Diff）。"""

from __future__ import annotations

import json

from fastapi import APIRouter, Header, Query, Request, Response

from console.api.deps import DbSession, PrincipalDep, client_ip, request_id
from console.api.errors import ApiError
from console.api.responses import ok, page
from console.api.schemas import (
    ConfigTemplateCreate,
    ConfigTemplateOut,
    ConfigVersionCreate,
    ConfigVersionOut,
    ConfigVersionPatch,
    DataEnvelope,
    DiffOut,
    PageEnvelope,
    PublishOut,
    ValidationOut,
)
from console.db.models import ConfigTemplate, ConfigVersion
from console.security.rbac import resolve_runtime_scope_chain
from console.services import config_service
from console.services.audit_service import record_audit
from shared.protocols.roles import SCOPE_RUNTIME, SCOPE_RUNTIME_GROUP, Permission

router = APIRouter(tags=["config"])


def _template_dict(template: ConfigTemplate) -> dict:
    return ConfigTemplateOut(
        id=template.id,
        name=template.name,
        scope_type=template.scope_type,
        scope_id=template.scope_id,
        schema_version=template.schema_version,
        body=json.loads(template.body_json),
        created_by=template.created_by,
        created_at=template.created_at,
        updated_at=template.updated_at,
    ).model_dump()


def _version_dict(version: ConfigVersion) -> dict:
    return ConfigVersionOut(**config_service.version_payload(version)).model_dump()


def _require_template_scope(db, principal, template: ConfigTemplate, permission) -> None:  # noqa: ANN001
    """模板 scope 决定谁能读写（RBAC + scope 双重校验）。"""
    if template.scope_type == "global":
        principal.require_global(permission)
        return
    if template.scope_type == SCOPE_RUNTIME_GROUP:
        principal.require_scoped(permission, [(SCOPE_RUNTIME_GROUP, template.scope_id)])
        return
    if template.scope_type == SCOPE_RUNTIME:
        principal.require_scoped(
            permission, resolve_runtime_scope_chain(db, template.scope_id)
        )
        return
    raise ApiError(400, "INVALID_SCOPE", "未知 scope_type")


@router.get("/config-templates", response_model=PageEnvelope[ConfigTemplateOut],
            summary="配置模板列表")
def list_templates(
    request: Request,
    db: DbSession,
    principal: PrincipalDep,
    page_no: int = Query(1, alias="page", ge=1),
    page_size: int = Query(20, ge=1, le=100),
):
    principal.require(Permission.CONFIGS_READ)
    query = db.query(ConfigTemplate).order_by(ConfigTemplate.created_at)
    total = query.count()
    items = query.offset((page_no - 1) * page_size).limit(page_size).all()
    visible = []
    for template in items:
        try:
            _require_template_scope(db, principal, template, Permission.CONFIGS_READ)
        except PermissionError:
            continue
        visible.append(_template_dict(template))
    return page(request, visible, total=len(visible), page_no=page_no, page_size=page_size)


@router.post("/config-templates", response_model=DataEnvelope[ConfigTemplateOut],
             status_code=201, summary="创建配置模板")
def create_template(
    payload: ConfigTemplateCreate, request: Request, db: DbSession, principal: PrincipalDep
):
    principal.require(Permission.CONFIGS_WRITE)
    if payload.scope_type == "global":
        principal.require_global(Permission.CONFIGS_WRITE)
    elif payload.scope_type == SCOPE_RUNTIME_GROUP:
        principal.require_scoped(
            Permission.CONFIGS_WRITE, [(SCOPE_RUNTIME_GROUP, payload.scope_id)]
        )
    else:
        principal.require_scoped(
            Permission.CONFIGS_WRITE, resolve_runtime_scope_chain(db, payload.scope_id)
        )
    template = config_service.create_template(
        db,
        name=payload.name,
        scope_type=payload.scope_type,
        scope_id=payload.scope_id,
        body=payload.body,
        created_by=principal.user_id,
    )
    record_audit(
        db, action="config.template.create", target_type="config_template",
        target_id=template.id, outcome="success", actor_id=principal.user_id,
        request_id=request_id(request) or None, ip_address=client_ip(request) or None,
        after={"name": template.name, "scope_type": template.scope_type,
               "scope_id": template.scope_id},
    )
    return ok(request, _template_dict(template))


@router.get("/config-versions", response_model=PageEnvelope[ConfigVersionOut],
            summary="配置版本列表")
def list_versions(
    request: Request,
    db: DbSession,
    principal: PrincipalDep,
    template_id: str | None = Query(None),
    page_no: int = Query(1, alias="page", ge=1),
    page_size: int = Query(20, ge=1, le=100),
):
    principal.require(Permission.CONFIGS_READ)
    query = db.query(ConfigVersion)
    if template_id:
        query = query.filter(ConfigVersion.template_id == template_id)
    total = query.count()
    items = (
        query.order_by(ConfigVersion.created_at.desc())
        .offset((page_no - 1) * page_size)
        .limit(page_size)
        .all()
    )
    visible: list[dict] = []
    for version in items:
        template = db.get(ConfigTemplate, version.template_id)
        if template is None:
            continue
        try:
            _require_template_scope(db, principal, template, Permission.CONFIGS_READ)
        except PermissionError:
            continue
        visible.append(_version_dict(version))
    return page(request, visible, total=len(visible), page_no=page_no, page_size=page_size)


@router.post("/config-versions", response_model=DataEnvelope[ConfigVersionOut],
             status_code=201, summary="创建配置草稿版本")
def create_version(
    payload: ConfigVersionCreate, request: Request, db: DbSession, principal: PrincipalDep
):
    principal.require(Permission.CONFIGS_WRITE)
    template = db.get(ConfigTemplate, payload.template_id)
    if template is None:
        raise ApiError(404, "TEMPLATE_NOT_FOUND", "配置模板不存在")
    _require_template_scope(db, principal, template, Permission.CONFIGS_WRITE)
    version = config_service.create_version(
        db,
        template_id=payload.template_id,
        body=payload.body,
        change_summary=payload.change_summary,
        created_by=principal.user_id,
    )
    record_audit(
        db, action="config.version.create", target_type="config_version", target_id=version.id,
        outcome="success", actor_id=principal.user_id,
        request_id=request_id(request) or None, ip_address=client_ip(request) or None,
        after={"template_id": version.template_id, "version_no": version.version_no,
               "sha256": version.body_sha256},
    )
    return ok(request, _version_dict(version))


@router.patch("/config-versions/{version_id}", response_model=DataEnvelope[ConfigVersionOut],
              summary="编辑配置草稿（If-Match 乐观锁）")
def patch_version(
    version_id: str,
    payload: ConfigVersionPatch,
    request: Request,
    response: Response,
    db: DbSession,
    principal: PrincipalDep,
    if_match: str | None = Header(None, alias="If-Match"),
):
    """M-08：草稿原地编辑，配合 ``If-Match``/``etag`` 防丢失更新（需求 §7.2）。

    仅 ``draft`` 可编辑；``If-Match`` 必填，缺失 428、不匹配 409 ``ETAG_MISMATCH``。
    响应体与新 ``ETag`` 头都返回编辑后的 sha，供前端下一次编辑使用。
    """
    principal.require(Permission.CONFIGS_WRITE)
    version = db.get(ConfigVersion, version_id)
    if version is None:
        raise ApiError(404, "VERSION_NOT_FOUND", "配置版本不存在")
    template = db.get(ConfigTemplate, version.template_id)
    if template is None:
        raise ApiError(404, "TEMPLATE_NOT_FOUND", "配置模板不存在")
    _require_template_scope(db, principal, template, Permission.CONFIGS_WRITE)
    before_etag = version.body_sha256
    updated = config_service.update_version(
        db,
        version_id=version_id,
        body=payload.body,
        change_summary=payload.change_summary,
        if_match=if_match,
    )
    response.headers["ETag"] = updated.body_sha256
    record_audit(
        db, action="config.version.update", target_type="config_version", target_id=version_id,
        outcome="success", actor_id=principal.user_id,
        request_id=request_id(request) or None, ip_address=client_ip(request) or None,
        before={"sha256": before_etag}, after={"sha256": updated.body_sha256},
        detail={"change_summary": updated.change_summary[:200]},
    )
    return ok(request, _version_dict(updated))


@router.post("/config-versions/{version_id}/validate", response_model=DataEnvelope[ValidationOut],
             summary="校验配置版本")
def validate_version(version_id: str, request: Request, db: DbSession, principal: PrincipalDep):
    principal.require(Permission.CONFIGS_WRITE)
    version = db.get(ConfigVersion, version_id)
    if version is None:
        raise ApiError(404, "VERSION_NOT_FOUND", "配置版本不存在")
    template = db.get(ConfigTemplate, version.template_id)
    if template is None:
        raise ApiError(404, "TEMPLATE_NOT_FOUND", "配置模板不存在")
    _require_template_scope(db, principal, template, Permission.CONFIGS_WRITE)
    outcome = config_service.validate_version(db, version_id)
    record_audit(
        db, action="config.version.validate", target_type="config_version", target_id=version_id,
        outcome="success" if outcome.valid else "failure", actor_id=principal.user_id,
        request_id=request_id(request) or None, ip_address=client_ip(request) or None,
        detail={"errors": outcome.errors[:20]},
    )
    return ok(request, ValidationOut(valid=outcome.valid, errors=outcome.errors).model_dump())


@router.post("/config-versions/{version_id}/publish", response_model=DataEnvelope[PublishOut],
             summary="发布配置版本（runtime_admin）")
def publish_version(version_id: str, request: Request, db: DbSession, principal: PrincipalDep):
    principal.require(Permission.CONFIGS_PUBLISH)
    version = db.get(ConfigVersion, version_id)
    if version is None:
        raise ApiError(404, "VERSION_NOT_FOUND", "配置版本不存在")
    template = db.get(ConfigTemplate, version.template_id)
    if template is None:
        raise ApiError(404, "TEMPLATE_NOT_FOUND", "配置模板不存在")
    # 发布属于高权限动作：必须有覆盖该模板范围的发布授权
    if template.scope_type == "global":
        principal.require_global(Permission.CONFIGS_PUBLISH)
    else:
        principal.require_scoped(
            Permission.CONFIGS_PUBLISH, [(template.scope_type, template.scope_id)]
        )
    published, affected = config_service.publish_version(
        db, version_id=version_id, publisher_id=principal.user_id
    )
    record_audit(
        db, action="config.version.publish", target_type="config_version", target_id=version_id,
        outcome="success", actor_id=principal.user_id,
        request_id=request_id(request) or None, ip_address=client_ip(request) or None,
        before={"status": "validated"},
        after={"status": published.status, "affected_runtime_ids": affected},
    )
    return ok(request, PublishOut(
        version=ConfigVersionOut(**config_service.version_payload(published)),
        affected_runtime_ids=affected,
    ).model_dump())


@router.get("/config-versions/diff", response_model=DataEnvelope[DiffOut], summary="版本差异")
def diff_versions(
    request: Request,
    db: DbSession,
    principal: PrincipalDep,
    left: str = Query(..., min_length=1),
    right: str = Query(..., min_length=1),
):
    principal.require(Permission.CONFIGS_READ)
    result = config_service.diff_versions(db, left, right)
    return ok(request, DiffOut(**result).model_dump())
