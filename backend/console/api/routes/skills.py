"""v1.1 W2-1a：Skill 独立资源 REST API（SKILL-002 / design 02 §6）。

端点（全部 ``/api/v1/skills``）：

- ``GET ""`` 列表：分页 + 关键词搜索 + 状态/风险筛选，附最新版本号 / 最新已发布版本号 /
  被挂载引用计数；
- ``POST ""`` 创建技能（name 全局唯一，``^[a-z0-9][a-z0-9_-]{1,62}$``）；
- ``GET /{skill_id}`` 详情 + 引用 Profile 摘要；
- ``PATCH /{skill_id}`` 元数据（名称首次发布后不可改）；
- ``DELETE /{skill_id}`` **引用守卫**：仍被挂载/被依赖 → ``409 SKILL_IN_USE`` + 引用方清单；
- ``GET /{skill_id}/versions`` 版本历史（含 draft / revoked，按版本号倒序）；
- ``POST /{skill_id}/versions`` 新建草稿版本（``skill_md`` 必填 + ``files[]`` 脚本白名单）；
- ``POST /{skill_id}/versions/{version}/publish`` 发布 ``draft → published``（全量复核）。

权限（design §6）：读 ``PROFILES_READ`` / 写 ``PROFILES_WRITE``，写操作一律要求
**全局范围**（``require_global``），避免 runtime scope 绕过全局技能库治理。
审计：成功 + 失败双路径，动作 ``skill.create|update|delete|version.create|version.publish``；
失败审计走 ``record_failure_audit_committed``（``deps.get_db`` 出错即 rollback，普通
``record_audit`` 会被吞 —— AUD-006 M-1）。
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Query, Request

from console.api.deps import DbSession, PrincipalDep, client_ip, request_id
from console.api.errors import ApiError
from console.api.responses import ok, page
from console.api.schemas import (
    DataEnvelope,
    PageEnvelope,
    SkillCreate,
    SkillDependenciesOut,
    SkillDependenciesPut,
    SkillOut,
    SkillPatch,
    SkillUsageOut,
    SkillVersionCreate,
    SkillVersionOut,
)
from console.services import skill_dependency_service, skill_mount_service, skill_service
from console.services.audit_service import (
    NO_PRIOR_VALUE,
    record_audit,
    record_failure_audit_committed,
)
from shared.protocols.roles import Permission

router = APIRouter(prefix="/skills", tags=["skills"])

logger = logging.getLogger("flashagent.console.skills")


def _audit(
    request: Request,
    db,  # noqa: ANN001 - Session
    principal,  # noqa: ANN001 - Principal
    action: str,
    target_type: str,
    target_id: str,
    *,
    before: Any,
    after: Any,
    detail: dict[str, Any] | None = None,
) -> None:
    """SEC-005：成功审计必须显式带 before/after（静态门禁逐调用点扫描）。"""
    record_audit(
        db,
        action=action,
        target_type=target_type,
        target_id=target_id,
        outcome="success",
        actor_id=principal.user_id,
        request_id=request_id(request) or None,
        ip_address=client_ip(request) or None,
        before=before,
        after=after,
        detail=detail,
    )


def _audit_failure(
    request: Request,
    db,  # noqa: ANN001 - Session
    principal,  # noqa: ANN001 - Principal
    action: str,
    target_type: str,
    target_id: str,
    *,
    before: Any,
    after: Any,
    detail: dict[str, Any] | None = None,
) -> bool:
    """失败审计：写后**立即独立提交**（AUD-006 M-1），不随业务异常回滚。"""
    return record_failure_audit_committed(
        db,
        action=action,
        target_type=target_type,
        target_id=target_id,
        actor_id=principal.user_id,
        request_id=request_id(request) or None,
        ip_address=client_ip(request) or None,
        before=before,
        after=after,
        detail=detail,
    )


def _snapshot(skill, *, latest: tuple[int | None, int | None] = (None, None)) -> dict[str, Any]:
    """审计用技能快照（不含正文，避免审计面写入业务内容）。"""
    return skill_service.skill_payload(
        skill, latest_version=latest[0], latest_published_version=latest[1]
    )


# ---------------------------------------------------------------------------
# 列表 / 创建
# ---------------------------------------------------------------------------
@router.get("", response_model=PageEnvelope[SkillOut], summary="技能列表")
def list_skills(
    request: Request,
    db: DbSession,
    principal: PrincipalDep,
    q: str | None = Query(None, max_length=100, description="按 name/display_name/description 模糊搜索"),
    status: str | None = Query(None, description="active | deprecated | archived"),
    risk_level: str | None = Query(None, description="read_only | business_write | privileged"),
    page_no: int = Query(1, alias="page", ge=1),
    page_size: int = Query(20, ge=1, le=100),
):
    principal.require(Permission.PROFILES_READ)
    items, total = skill_service.list_skills(
        db, q=q, status=status, risk_level=risk_level,
        page_no=page_no, page_size=page_size,
    )
    return page(request, items, total=total, page_no=page_no, page_size=page_size)


@router.post("", response_model=DataEnvelope[SkillOut], status_code=201, summary="创建技能")
def create_skill(
    payload: SkillCreate, request: Request, db: DbSession, principal: PrincipalDep
):
    principal.require_global(Permission.PROFILES_WRITE)
    after_intent = {
        "name": payload.name,
        "display_name": payload.display_name,
        "risk_level": payload.risk_level,
        "labels": list(payload.labels),
    }
    try:
        skill = skill_service.create_skill(
            db,
            name=payload.name,
            display_name=payload.display_name,
            description=payload.description,
            labels=list(payload.labels),
            risk_level=payload.risk_level,
            owner_id=principal.user_id,
        )
    except ApiError as exc:
        _audit_failure(
            request, db, principal, "skill.create", "skill", payload.name,
            before=NO_PRIOR_VALUE,
            after={"error": exc.code, **after_intent},
            detail={"status_code": exc.status_code},
        )
        raise
    payload_out = _snapshot(skill, latest=(None, None))
    _audit(
        request, db, principal, "skill.create", "skill", skill.id,
        before=NO_PRIOR_VALUE, after=payload_out,
    )
    return ok(request, payload_out)


# ---------------------------------------------------------------------------
# 详情 / 元数据 / 删除
# ---------------------------------------------------------------------------
@router.get("/{skill_id}", response_model=DataEnvelope[SkillOut], summary="技能详情")
def get_skill(skill_id: str, request: Request, db: DbSession, principal: PrincipalDep):
    principal.require(Permission.PROFILES_READ)
    skill = skill_service.require_skill(db, skill_id)
    latest = skill_service.latest_versions(db, skill.id)
    references = skill_service.skill_references(db, skill.id)
    return ok(
        request,
        _snapshot(skill, latest=latest)
        | {"binding_count": len(references), "references": references},
    )


@router.patch("/{skill_id}", response_model=DataEnvelope[SkillOut], summary="更新技能元数据")
def patch_skill(
    skill_id: str, payload: SkillPatch, request: Request, db: DbSession,
    principal: PrincipalDep,
):
    principal.require_global(Permission.PROFILES_WRITE)
    before: Any = {"error": "SKILL_NOT_FOUND", "skill_id": skill_id}
    try:
        skill = skill_service.require_skill(db, skill_id)
        before = _snapshot(skill, latest=skill_service.latest_versions(db, skill.id))
        skill_service.update_skill(
            db,
            skill,
            name=payload.name,
            display_name=payload.display_name,
            description=payload.description,
            labels=list(payload.labels) if payload.labels is not None else None,
            risk_level=payload.risk_level,
            status=payload.status,
        )
    except ApiError as exc:
        _audit_failure(
            request, db, principal, "skill.update", "skill", skill_id,
            before=before,
            after={"error": exc.code, "skill_id": skill_id},
            detail={"status_code": exc.status_code},
        )
        raise
    latest = skill_service.latest_versions(db, skill.id)
    after = _snapshot(skill, latest=latest)
    _audit(
        request, db, principal, "skill.update", "skill", skill.id,
        before=before, after=after,
    )
    return ok(request, after)


@router.delete("/{skill_id}", response_model=DataEnvelope[SkillOut], summary="删除技能（引用守卫）")
def delete_skill(skill_id: str, request: Request, db: DbSession, principal: PrincipalDep):
    principal.require_global(Permission.PROFILES_WRITE)
    before: Any = {"error": "SKILL_NOT_FOUND", "skill_id": skill_id}
    try:
        skill = skill_service.require_skill(db, skill_id)
        before = _snapshot(skill, latest=skill_service.latest_versions(db, skill.id))
        deleted = skill_service.delete_skill(db, skill)
    except ApiError as exc:
        _audit_failure(
            request, db, principal, "skill.delete", "skill", skill_id,
            before=before,
            after={"error": exc.code, "skill_id": skill_id},
            detail={"status_code": exc.status_code, **(exc.details or {})},
        )
        raise
    _audit(
        request, db, principal, "skill.delete", "skill", skill_id,
        before=before, after={"exists": False},
    )
    return ok(request, deleted)


# ---------------------------------------------------------------------------
# 版本：历史 / 新建 / 发布
# ---------------------------------------------------------------------------
@router.get("/{skill_id}/versions", response_model=PageEnvelope[SkillVersionOut],
            summary="技能版本历史")
def list_versions(
    skill_id: str,
    request: Request,
    db: DbSession,
    principal: PrincipalDep,
    page_no: int = Query(1, alias="page", ge=1),
    page_size: int = Query(50, ge=1, le=100),
    include_body: bool = Query(False, description="是否返回文件正文（SKILL.md/脚本）"),
):
    principal.require(Permission.PROFILES_READ)
    skill_service.require_skill(db, skill_id)
    rows = skill_service.list_versions(db, skill_id, include_body=include_body)
    total = len(rows)
    window = rows[(page_no - 1) * page_size: page_no * page_size]
    return page(request, window, total=total, page_no=page_no, page_size=page_size)


@router.post("/{skill_id}/versions", response_model=DataEnvelope[SkillVersionOut],
             status_code=201, summary="新建草稿版本")
def create_version(
    skill_id: str, payload: SkillVersionCreate, request: Request, db: DbSession,
    principal: PrincipalDep,
):
    principal.require_global(Permission.PROFILES_WRITE)
    before: Any = {"error": "SKILL_NOT_FOUND", "skill_id": skill_id}
    try:
        skill = skill_service.require_skill(db, skill_id)
        before = _snapshot(skill, latest=skill_service.latest_versions(db, skill.id))
        version = skill_service.create_version(
            db,
            skill,
            skill_md=payload.skill_md,
            files=[item.model_dump() for item in payload.files],
            changelog=payload.changelog,
            based_on_version=payload.based_on_version,
            created_by=principal.user_id,
        )
    except ApiError as exc:
        _audit_failure(
            request, db, principal, "skill.version.create", "skill_version", skill_id,
            before=before,
            after={"error": exc.code, "skill_id": skill_id},
            detail={"status_code": exc.status_code, "file_count": 1 + len(payload.files)},
        )
        raise
    after = skill_service.version_payload(db, version)
    _audit(
        request, db, principal, "skill.version.create", "skill_version", version.id,
        before=before,
        after={"skill_id": skill.id, "version": version.version, "status": version.status,
               "manifest_sha256": version.manifest_sha256,
               "file_count": version.file_count, "total_bytes": version.total_bytes},
        detail={"file_count": version.file_count},
    )
    return ok(request, after)


@router.post("/{skill_id}/versions/{version}/publish",
             response_model=DataEnvelope[SkillVersionOut], summary="发布版本（draft → published）")
def publish_version(
    skill_id: str, version: int, request: Request, db: DbSession, principal: PrincipalDep,
):
    principal.require_global(Permission.PROFILES_WRITE)
    skill = skill_service.require_skill(db, skill_id)
    before = {
        "skill_id": skill.id,
        "version": version,
        "risk_level": skill.risk_level,
        "status": "unknown",
    }
    try:
        versions = skill_service.list_versions(db, skill.id)
        current = next((item for item in versions if item["version"] == version), None)
        if current is not None:
            before = {
                "skill_id": skill.id,
                "version": version,
                "status": current["status"],
                "manifest_sha256": current["manifest_sha256"],
                "risk_level": skill.risk_level,
            }
        published = skill_service.publish_version(
            db, skill, version, published_by=principal.user_id
        )
    except ApiError as exc:
        _audit_failure(
            request, db, principal, "skill.version.publish", "skill_version",
            f"{skill_id}:{version}",
            before=before,
            after={"error": exc.code, "skill_id": skill_id, "version": version},
            detail={"status_code": exc.status_code, **(exc.details or {})},
        )
        raise
    after = skill_service.version_payload(db, published, published_by=principal.user_id)
    _audit(
        request, db, principal, "skill.version.publish", "skill_version", published.id,
        before=before,
        after={"skill_id": skill.id, "version": published.version,
               "status": published.status,
               "manifest_sha256": published.manifest_sha256,
               "published_at": published.published_at,
               "published_by": principal.user_id},
        detail={"published_by": principal.user_id},
    )
    return ok(request, after)


# ---------------------------------------------------------------------------
# 使用面 / 依赖（v1.1 W2-1b）
# ---------------------------------------------------------------------------
@router.get(
    "/{skill_id}/usage",
    response_model=DataEnvelope[SkillUsageOut],
    summary="技能使用面（挂载 Profile / 引用配置版本 / 下发 Runtime）",
)
def get_skill_usage(
    skill_id: str, request: Request, db: DbSession, principal: PrincipalDep
):
    principal.require(Permission.PROFILES_READ)
    skill = skill_service.require_skill(db, skill_id)
    return ok(request, skill_mount_service.skill_usage(db, skill))


@router.get(
    "/{skill_id}/dependencies",
    response_model=DataEnvelope[SkillDependenciesOut],
    summary="技能依赖声明（默认当前版本）",
)
def get_skill_dependencies(
    skill_id: str,
    request: Request,
    db: DbSession,
    principal: PrincipalDep,
    version: int | None = Query(None, ge=1, description="不传则取当前版本"),
):
    principal.require(Permission.PROFILES_READ)
    skill = skill_service.require_skill(db, skill_id)
    return ok(request, skill_dependency_service.list_dependencies(db, skill, version=version))


@router.put(
    "/{skill_id}/versions/{version}/dependencies",
    response_model=DataEnvelope[SkillDependenciesOut],
    summary="替换草稿版本的依赖声明",
)
def put_skill_dependencies(
    skill_id: str,
    version: int,
    payload: SkillDependenciesPut,
    request: Request,
    db: DbSession,
    principal: PrincipalDep,
):
    principal.require_global(Permission.PROFILES_WRITE)
    before: Any = {"error": "SKILL_NOT_FOUND", "skill_id": skill_id, "version": version}
    try:
        skill = skill_service.require_skill(db, skill_id)
        try:
            before = skill_dependency_service.list_dependencies(db, skill, version=version)
        except ApiError:
            before = {"skill_id": skill_id, "version": version}
        after = skill_dependency_service.replace_dependencies(
            db, skill, version, [item.model_dump() for item in payload.dependencies]
        )
    except ApiError as exc:
        _audit_failure(
            request, db, principal, "skill.dependency.set", "skill_version",
            f"{skill_id}:{version}",
            before=before,
            after={"error": exc.code, "skill_id": skill_id, "version": version},
            detail={"status_code": exc.status_code, **(exc.details or {})},
        )
        raise
    _audit(
        request, db, principal, "skill.dependency.set", "skill_version", after["version_id"],
        before=before,
        after={
            "skill_id": skill_id,
            "version": after["version"],
            "version_status": after["version_status"],
            "effective_risk_level": after["effective_risk_level"],
            "dependencies": [
                {
                    "depends_on_skill_id": item["depends_on_skill_id"],
                    "version_constraint": item["version_constraint"],
                    "optional": item["optional"],
                    "resolved_version": item["resolved_version"],
                }
                for item in after["dependencies"]
            ],
        },
        detail={"dependency_count": len(after["dependencies"])},
    )
    return ok(request, after)
