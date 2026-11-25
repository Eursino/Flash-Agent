"""v1.1 W2-1b：Profile 多条挂载 API（需求 SKILL-003，design 02 §6）。

端点：

- ``GET /api/v1/profiles/{profile_id}/skills``：按 ``sort_order`` 列出已挂载技能
  （``version_mode: latest | pinned`` + 当前生效已发布版本号 ``resolved_version``）；
- ``PUT /api/v1/profiles/{profile_id}/skills``：批量挂载 / 卸载 / 排序 / 版本模式切换
  （整体替换语义，单事务）。

权限：读 ``profiles:read``，写 ``profiles:write`` + **全局范围**（``require_global``，
与 ``/profiles/{id}/artifacts`` 一致，避免 runtime scope 绕过配置中心治理）。

审计（成功 + 失败双路径）：``profile.skills.mount`` / ``profile.skills.unmount`` /
``profile.skills.reorder``，``target_type='skill_binding'``。失败审计走
``record_failure_audit_committed``（独立提交，否则 ``deps.get_db`` 的 rollback 会吞掉）。
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Request

from console.api.deps import DbSession, PrincipalDep, client_ip, request_id
from console.api.errors import ApiError
from console.api.responses import ok
from console.api.schemas import (
    DataEnvelope,
    ProfileSkillsOut,
    ProfileSkillsPut,
    ProfileSkillsWriteOut,
)
from console.services import skill_mount_service
from console.services.audit_service import (
    NO_POST_VALUE,
    NO_PRIOR_VALUE,
    record_audit,
    record_failure_audit_committed,
)
from shared.protocols.roles import Permission

router = APIRouter(tags=["skill-mounts"])

logger = logging.getLogger("flashagent.console.skill_mounts")

#: PUT 失败时按「意图」写失败审计的动作序列（挂载 → 卸载 → 重排）。
_FAILURE_ACTIONS: tuple[tuple[str, str], ...] = (
    ("profile.skills.mount", "mount"),
    ("profile.skills.unmount", "unmount"),
    ("profile.skills.reorder", "reorder"),
)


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
    """SEC-005：成功审计显式带 before/after（静态门禁逐调用点扫描）。"""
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
    """失败审计：写后立即独立提交（AUD-006 M-1），不随业务异常回滚。"""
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


@router.get(
    "/profiles/{profile_id}/skills",
    response_model=DataEnvelope[ProfileSkillsOut],
    summary="Profile 已挂载技能（按 sort_order，含生效版本号）",
)
def list_profile_skills(
    profile_id: str, request: Request, db: DbSession, principal: PrincipalDep
):
    principal.require(Permission.PROFILES_READ)
    return ok(request, skill_mount_service.list_profile_skills(db, profile_id))


@router.put(
    "/profiles/{profile_id}/skills",
    response_model=DataEnvelope[ProfileSkillsWriteOut],
    summary="批量挂载 / 卸载 / 排序 / 版本模式切换（整体替换）",
)
def replace_profile_skills(
    profile_id: str,
    payload: ProfileSkillsPut,
    request: Request,
    db: DbSession,
    principal: PrincipalDep,
):
    principal.require_global(Permission.PROFILES_WRITE)
    items = [item.model_dump() for item in payload.skills]
    before: Any = {"error": "PROFILE_NOT_FOUND", "profile_id": profile_id}
    intent: dict[str, list[str]] = {}
    try:
        before = skill_mount_service.mount_snapshot(db, profile_id)
        intent = skill_mount_service.intent_summary(db, profile_id, items)
        result = skill_mount_service.replace_profile_skills(
            db, profile_id, items, created_by=principal.user_id
        )
    except ApiError as exc:
        # 失败双路径：按意图逐类写失败审计（校验在服务层，失败时没有任何业务写落库）。
        for action, key in _FAILURE_ACTIONS:
            skill_ids = intent.get(key) or []
            if not skill_ids:
                continue
            _audit_failure(
                request,
                db,
                principal,
                action,
                "skill_binding",
                skill_ids[0],
                before=before,
                after={
                    "error": exc.code,
                    "profile_id": profile_id,
                    "skill_ids": skill_ids,
                },
                detail={"status_code": exc.status_code, **(exc.details or {})},
            )
        raise
    old_mounts = {item["skill_id"]: item for item in before.get("mounts", [])}
    new_mounts = {item["skill_id"]: item for item in result["skills"]}
    for skill_id in result["added"]:
        _audit(
            request,
            db,
            principal,
            "profile.skills.mount",
            "skill_binding",
            new_mounts[skill_id]["binding_id"],
            before=NO_PRIOR_VALUE,
            after=new_mounts[skill_id],
            detail={"profile_id": profile_id, "sort_order": new_mounts[skill_id]["sort_order"]},
        )
    for skill_id in result["removed"]:
        _audit(
            request,
            db,
            principal,
            "profile.skills.unmount",
            "skill_binding",
            old_mounts[skill_id]["binding_id"],
            before=old_mounts[skill_id],
            after=NO_POST_VALUE,
            detail={"profile_id": profile_id},
        )
    if result["updated"]:
        _audit(
            request,
            db,
            principal,
            "profile.skills.reorder",
            "profile",
            profile_id,
            before=before,
            after={
                "profile_id": profile_id,
                "mounts": [
                    {
                        "binding_id": item["binding_id"],
                        "skill_id": item["skill_id"],
                        "version_mode": item["version_mode"],
                        "pinned_version": item["pinned_version"],
                        "sort_order": item["sort_order"],
                        "enabled": item["enabled"],
                    }
                    for item in result["skills"]
                ],
            },
            detail={"updated": result["updated"]},
        )
    return ok(request, result)
