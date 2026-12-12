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
    ConfigTemplatePatch,
    ConfigVersionCreate,
    ConfigVersionOut,
    ConfigVersionPatch,
    ConfigVersionPublish,
    DataEnvelope,
    DiffOut,
    PageEnvelope,
    PublishOut,
    ValidationIssueOut,
    ValidationOut,
)
from console.db.models import ConfigTemplate, ConfigVersion
from console.security.rbac import resolve_runtime_scope_chain
from console.services import config_service
from console.services.audit_service import NO_POST_VALUE, NO_PRIOR_VALUE, record_audit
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


def _require_scope_write(db, principal, scope_type: str, scope_id: str) -> None:  # noqa: ANN001
    """写作用域校验：创建与编辑（含改 scope）共用同一口径。

    ``configs:write`` 的角色权限由调用方先 ``principal.require()`` 检查；这里只判范围，
    保证「能在哪个 scope 建模板」与「能把模板挪进哪个 scope」完全一致（防越权搬移）。
    """
    if scope_type == "global":
        principal.require_global(Permission.CONFIGS_WRITE)
    elif scope_type == SCOPE_RUNTIME_GROUP:
        principal.require_scoped(Permission.CONFIGS_WRITE, [(SCOPE_RUNTIME_GROUP, scope_id)])
    elif scope_type == SCOPE_RUNTIME:
        principal.require_scoped(
            Permission.CONFIGS_WRITE, resolve_runtime_scope_chain(db, scope_id)
        )
    else:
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
    _require_scope_write(db, principal, payload.scope_type, payload.scope_id)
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
        # SEC-005：创建类操作用显式「不存在」快照，审计里不再出现 null 旧值。
        before=NO_PRIOR_VALUE,
    )
    return ok(request, _template_dict(template))


@router.get("/config-templates/{template_id}", response_model=DataEnvelope[ConfigTemplateOut],
            summary="配置模板详情")
def get_template(template_id: str, request: Request, db: DbSession, principal: PrincipalDep):
    """模板详情（含 ``body`` 与 ``scope``）。

    可见性口径与列表一致：先 ``configs:read``，再按模板自身 scope 做范围校验
    （列表看不到的模板，详情必然 403，不会 200 泄露内容）。
    """
    principal.require(Permission.CONFIGS_READ)
    template = config_service.get_template(db, template_id)
    _require_template_scope(db, principal, template, Permission.CONFIGS_READ)
    return ok(request, _template_dict(template))


@router.patch("/config-templates/{template_id}", response_model=DataEnvelope[ConfigTemplateOut],
              summary="编辑配置模板（name/body/scope）")
def patch_template(
    template_id: str, payload: ConfigTemplatePatch, request: Request, db: DbSession,
    principal: PrincipalDep,
):
    """模板部分更新（DEF-017）。权限 ``configs:write`` + 当前 scope 范围。

    **改 scope 需要同时持有目标 scope 的 ``configs:write``**：否则 scoped 编辑者可以把
    模板「挪进」自己无权管理的分组/运行时，等于绕过 scope 隔离（越权写入）。

    **被版本引用时的 scope 约束**：存在已发布版本 → ``409 TEMPLATE_SCOPE_LOCKED``
    （已下发的配置不能靠改模板归属连带改目标，须新建模板发布新版本）；
    仅 draft/validated 版本 → 允许改 scope（尚未下发，无漂移风险）。
    ``name``/``scope`` 变更仍受 ``(name, scope_type, scope_id)`` 唯一约束（``409 TEMPLATE_EXISTS``）。
    """
    principal.require(Permission.CONFIGS_WRITE)
    template = config_service.get_template(db, template_id)
    _require_template_scope(db, principal, template, Permission.CONFIGS_WRITE)
    # 目标 scope 的写权限（scope 不变的普通编辑也走同一校验，等价于复核当前范围）
    _require_scope_write(
        db, principal,
        payload.scope_type or template.scope_type,
        payload.scope_id if payload.scope_id is not None else template.scope_id,
    )
    before = config_service.template_snapshot(template)
    updated, changed = config_service.update_template(
        db,
        template_id=template_id,
        name=payload.name,
        scope_type=payload.scope_type,
        scope_id=payload.scope_id,
        body=payload.body,
    )
    if changed:
        record_audit(
            db, action="config.template.update", target_type="config_template",
            target_id=template_id, outcome="success", actor_id=principal.user_id,
            request_id=request_id(request) or None, ip_address=client_ip(request) or None,
            before=before, after=config_service.template_snapshot(updated),
            detail={"changed_fields": changed},
        )
    return ok(request, _template_dict(updated))


@router.delete("/config-templates/{template_id}", status_code=204, summary="删除配置模板")
def delete_template(template_id: str, request: Request, db: DbSession, principal: PrincipalDep):
    """删除模板（DEF-017）。被 ``config_versions`` 引用 → ``409 TEMPLATE_IN_USE`` + 版本清单。

    引用清单与守卫同源（``config_service.template_versions``），UI 可如实显示「不可删」。
    ``409`` 的 ``message``/``details.guidance`` 指向 v1.3 方案甲的解除路径：先退役可退役
    版本（``POST /config-versions/{id}/retire``）→ 删除这些版本（``DELETE
    /config-versions/{id}``）→ 版本删尽后删除模板。
    """
    principal.require(Permission.CONFIGS_WRITE)
    template = config_service.get_template(db, template_id)
    _require_template_scope(db, principal, template, Permission.CONFIGS_WRITE)
    before = config_service.template_snapshot(template)
    config_service.delete_template(db, template_id)
    record_audit(
        db, action="config.template.delete", target_type="config_template",
        target_id=template_id, outcome="success", actor_id=principal.user_id,
        request_id=request_id(request) or None, ip_address=client_ip(request) or None,
        before=before,
        # SEC-005：删除类操作 → after 用显式「已不存在」快照。
        after=NO_POST_VALUE,
    )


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
        before=NO_PRIOR_VALUE,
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
        # SEC-005：校验 = 未校验态 → 已校验态（结论 valid/errors 一并落快照）。
        before={"validated": False, "status": version.status},
        after={"validated": True, "valid": outcome.valid,
               "error_count": len(outcome.errors), "status": version.status},
        detail={"errors": outcome.errors[:20]},
    )
    return ok(
        request,
        ValidationOut(
            valid=outcome.valid,
            errors=outcome.errors,
            issues=[
                ValidationIssueOut(code=item.code, message=item.message, details=item.details)
                for item in outcome.issues
            ],
        ).model_dump(),
    )


@router.post("/config-versions/{version_id}/publish", response_model=DataEnvelope[PublishOut],
             summary="发布配置版本（runtime_admin）")
def publish_version(
    version_id: str,
    request: Request,
    db: DbSession,
    principal: PrincipalDep,
    payload: ConfigVersionPublish | None = None,
):
    """发布已验证版本；body 可选，仅承载 privileged 技能确认（W2-2）。

    请求体缺省 = 未确认（向后兼容既有调用方）：挂载了 privileged 技能时返回
    ``409 SKILL_PRIVILEGED_ACK_REQUIRED``，需显式
    ``{"acknowledge_privileged_skills": true}`` 重新发布。
    """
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
    acknowledge = bool(payload and payload.acknowledge_privileged_skills)
    published, affected = config_service.publish_version(
        db,
        version_id=version_id,
        publisher_id=principal.user_id,
        acknowledge_privileged_skills=acknowledge,
    )
    publish_delivery = config_service.publish_delivery(db, published, affected)
    record_audit(
        db, action="config.version.publish", target_type="config_version", target_id=version_id,
        outcome="success", actor_id=principal.user_id,
        request_id=request_id(request) or None, ip_address=client_ip(request) or None,
        before={"status": "validated"},
        after={"status": published.status, "affected_runtime_ids": affected,
               # v1.3 B3：灰度门控下 affected 只是 desired 扇出面，审计必须记下发口径
               "distribution_mode": publish_delivery["mode"],
               # SEC-005：确认行为是发布的一部分，成功审计如实记录（未确认时为 False）。
               "acknowledge_privileged_skills": acknowledge},
    )
    return ok(request, PublishOut(
        version=ConfigVersionOut(**config_service.version_payload(published)),
        affected_runtime_ids=affected,
        distribution_mode=publish_delivery["mode"],
        affected_summary=publish_delivery["summary"],
        confirmed_runtime_count=publish_delivery["confirmed_runtime_count"],
        pending_runtime_count=publish_delivery["pending_runtime_count"],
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
