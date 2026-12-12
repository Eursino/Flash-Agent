"""Runtime 分组、批量发布、灰度发布、配置导出/导入（CM-006 / CFG-008 / CFG-009）。"""

from __future__ import annotations

from fastapi import APIRouter, Header, Query, Request, Response

from console.api.deps import DbSession, PrincipalDep, client_ip, request_id
from console.api.errors import ApiError
from console.api.responses import ok, page
from console.api.schemas import (
    BatchPublishRequest,
    CanaryCreate,
    CanaryOut,
    ConfigImportRequest,
    DataEnvelope,
    PageEnvelope,
    RuntimeGroupCreate,
    RuntimeGroupMembers,
    RuntimeGroupOut,
)
from console.db.models import CanaryRelease, ConfigVersion, RuntimeGroup
from console.services import canary_service, export_service
from console.services.audit_service import NO_POST_VALUE, NO_PRIOR_VALUE, record_audit
from shared.protocols.roles import Permission

router = APIRouter(tags=["groups"])


def _require_idempotency(key: str | None) -> str:
    if not key or not key.strip():
        raise ApiError(400, "IDEMPOTENCY_KEY_REQUIRED", "该写操作必须携带 Idempotency-Key")
    return key.strip()[:128]


def _audit(request: Request, db, principal, action: str, target_type: str, target_id: str,  # noqa: ANN001
           *, before=NO_PRIOR_VALUE, after=NO_POST_VALUE, outcome: str = "success") -> None:
    record_audit(
        db, action=action, target_type=target_type, target_id=target_id, outcome=outcome,
        actor_id=principal.user_id, request_id=request_id(request) or None,
        ip_address=client_ip(request) or None, before=before, after=after,
    )


# ---------------------------------------------------------------------------
# Groups
# ---------------------------------------------------------------------------
@router.get("/runtime-groups", response_model=PageEnvelope[RuntimeGroupOut],
            summary="Runtime 分组列表")
def list_groups(
    request: Request, db: DbSession, principal: PrincipalDep,
    page_no: int = Query(1, alias="page", ge=1),
    page_size: int = Query(20, ge=1, le=100),
):
    principal.require(Permission.RUNTIMES_READ)
    query = db.query(RuntimeGroup).order_by(RuntimeGroup.created_at)
    total = query.count()
    items = query.offset((page_no - 1) * page_size).limit(page_size).all()
    return page(request, [canary_service.group_payload(db, g) for g in items],
                total=total, page_no=page_no, page_size=page_size)


@router.post("/runtime-groups", response_model=DataEnvelope[RuntimeGroupOut], status_code=201,
             summary="创建 Runtime 分组")
def create_group(payload: RuntimeGroupCreate, request: Request, db: DbSession,
                 principal: PrincipalDep):
    principal.require_global(Permission.RUNTIMES_WRITE)
    group = canary_service.create_group(
        db, name=payload.name, description=payload.description
    )
    _audit(request, db, principal, "runtime_group.create", "runtime_group", group.id,
           after={"name": group.name})
    return ok(request, canary_service.group_payload(db, group))


@router.get("/runtime-groups/{group_id}", response_model=DataEnvelope[RuntimeGroupOut],
            summary="分组详情")
def get_group(group_id: str, request: Request, db: DbSession, principal: PrincipalDep):
    principal.require(Permission.RUNTIMES_READ)
    group = db.get(RuntimeGroup, group_id)
    if group is None:
        raise ApiError(404, "GROUP_NOT_FOUND", "分组不存在")
    return ok(request, canary_service.group_payload(db, group))


@router.delete("/runtime-groups/{group_id}", status_code=204, summary="删除分组")
def delete_group(group_id: str, request: Request, db: DbSession, principal: PrincipalDep):
    principal.require_global(Permission.RUNTIMES_WRITE)
    group = db.get(RuntimeGroup, group_id)
    if group is None:
        raise ApiError(404, "GROUP_NOT_FOUND", "分组不存在")
    if db.query(CanaryRelease).filter(CanaryRelease.group_id == group_id).count():
        raise ApiError(409, "GROUP_HAS_CANARY", "分组存在灰度发布记录，禁止删除")
    payload = canary_service.group_payload(db, group)
    canary_service.remove_members(db, group_id, payload["member_ids"])
    db.delete(group)
    db.flush()
    _audit(request, db, principal, "runtime_group.delete", "runtime_group", group_id,
           before=payload)


@router.post("/runtime-groups/{group_id}/members", response_model=DataEnvelope[dict],
             summary="批量加入成员")
def add_members(group_id: str, payload: RuntimeGroupMembers, request: Request, db: DbSession,
                principal: PrincipalDep):
    principal.require_global(Permission.RUNTIMES_WRITE)
    group = db.get(RuntimeGroup, group_id)
    if group is None:
        raise ApiError(404, "GROUP_NOT_FOUND", "分组不存在")
    prior_members = canary_service.group_payload(db, group)["member_ids"]
    result = canary_service.add_members(db, group, payload.runtime_ids)
    _audit(request, db, principal, "runtime_group.members.add", "runtime_group", group_id,
           before={"member_ids": prior_members},
           after=result)
    return ok(request, result)


@router.delete("/runtime-groups/{group_id}/members", response_model=DataEnvelope[dict],
               summary="批量移除成员")
def remove_members(group_id: str, payload: RuntimeGroupMembers, request: Request,
                   db: DbSession, principal: PrincipalDep):
    principal.require_global(Permission.RUNTIMES_WRITE)
    group = db.get(RuntimeGroup, group_id)
    if group is None:
        raise ApiError(404, "GROUP_NOT_FOUND", "分组不存在")
    prior_members = canary_service.group_payload(db, group)["member_ids"]
    deleted = canary_service.remove_members(db, group_id, payload.runtime_ids)
    _audit(request, db, principal, "runtime_group.members.remove", "runtime_group", group_id,
           before={"member_ids": prior_members},
           after={"member_ids": canary_service.group_payload(db, group)["member_ids"],
                  "removed": deleted})
    return ok(request, {"removed": deleted})


@router.post("/runtime-groups/{group_id}/publish", response_model=DataEnvelope[dict],
             summary="批量配置发布（逐台记录结果）")
def batch_publish(
    group_id: str,
    payload: BatchPublishRequest,
    request: Request,
    db: DbSession,
    principal: PrincipalDep,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    principal.require_global(Permission.CONFIGS_PUBLISH)
    _require_idempotency(idempotency_key)
    group = db.get(RuntimeGroup, group_id)
    if group is None:
        raise ApiError(404, "GROUP_NOT_FOUND", "分组不存在")
    version = db.get(ConfigVersion, payload.config_version_id)
    if version is None:
        raise ApiError(404, "VERSION_NOT_FOUND", "配置版本不存在")
    # MAJOR-N1：活跃灰度期间不得向灰度成员发布另一个版本（同版本重复下发由批次门控收敛）。
    canary_service.guard_publish_targets(
        db, [member.id for member in canary_service.members(db, group.id)],
        target_version_id=version.id,
    )
    result = canary_service.batch_publish(
        db, group, version, require_ready=payload.require_ready
    )
    _audit(request, db, principal, "config.batch_publish", "runtime_group", group_id,
           before={"published": False,
                   "member_ids": canary_service.group_payload(db, group)["member_ids"]},
           after={"config_version_id": version.id, "summary": result["summary"]})
    return ok(request, result)


# ---------------------------------------------------------------------------
# Canary
# ---------------------------------------------------------------------------
@router.post("/runtime-groups/{group_id}/canary", response_model=DataEnvelope[CanaryOut],
             status_code=201, summary="创建灰度发布（1 台试点）")
def create_canary(
    group_id: str,
    payload: CanaryCreate,
    request: Request,
    response: Response,
    db: DbSession,
    principal: PrincipalDep,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    """创建灰度：**只把目标版本下发给试点一台**，其余成员退回当前已应用版本。

    幂等：同一 ``Idempotency-Key`` 重放返回原灰度（200 + 同一条记录），不会建出第二条；
    同组已有进行中的灰度 → 409 ``CANARY_ALREADY_ACTIVE``（互斥，避免两条灰度互踩 desired）。
    """
    principal.require_global(Permission.CONFIGS_PUBLISH)
    key = _require_idempotency(idempotency_key)
    group = db.get(RuntimeGroup, group_id)
    if group is None:
        raise ApiError(404, "GROUP_NOT_FOUND", "分组不存在")
    canary, replayed = canary_service.create_canary(
        db, group=group, version_id=payload.config_version_id,
        pilot_runtime_id=payload.pilot_runtime_id, created_by=principal.user_id,
        batch_size=payload.batch_size, idempotency_key=key,
    )
    if replayed:
        response.status_code = 200
    else:
        _audit(request, db, principal, "config.canary.create", "canary_release", canary.id,
               after={"group_id": group_id, "version_id": payload.config_version_id,
                      "pilot_runtime_id": canary.pilot_runtime_id,
                      "batch_size": canary.batch_size,
                      "idempotency_key": key})
    return ok(request, canary_service.canary_payload(db, canary))


@router.post("/canary/{canary_id}/advance", response_model=DataEnvelope[CanaryOut],
             summary="推进灰度（试点验证后逐批扩大；失败停止）")
def advance_canary(
    canary_id: str,
    request: Request,
    db: DbSession,
    principal: PrincipalDep,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    """一次调用 = 一次人工确认。

    - 试点阶段：校验试点已应用且健康观察通过，不通过即停止（后续一台都不下发）；
    - 扩大阶段：先复核已下发成员健康（异常即停）→ 结算上一批（未应用完不放下一批，
      超观察窗口判 ``MEMBER_APPLY_TIMEOUT``）→ 再向下一批（``batch_size`` 台）下发；
    - 全量应用后转 ``succeeded``。每批都会写入 ``config.canary.batch`` 审计行。

    同一个 ``Idempotency-Key`` 重放不会重复扩批（客户端重试不会整批跳过观察窗口）。
    """
    principal.require_global(Permission.CONFIGS_PUBLISH)
    canary = db.get(CanaryRelease, canary_id)
    if canary is None:
        raise ApiError(404, "CANARY_NOT_FOUND", "灰度发布不存在")
    canary_service.advance(
        db, canary, idempotency_key=idempotency_key,
        apply_timeout_seconds=float(
            getattr(request.app.state.settings, "canary_apply_timeout_seconds",
                    canary_service.DEFAULT_CANARY_APPLY_TIMEOUT_SECONDS)
        ),
        actor_id=principal.user_id,
        request_id=request_id(request) or None, ip_address=client_ip(request) or None,
    )
    _audit(request, db, principal, "config.canary.advance", "canary_release", canary.id,
           after={"status": canary.status, "phase": canary.phase,
                  "stop_reason": canary.stop_reason})
    return ok(request, canary_service.canary_payload(db, canary))


@router.post("/canary/{canary_id}/abort", response_model=DataEnvelope[CanaryOut],
             summary="取消进行中的灰度（收口为 stopped，不再永驻 expanding）")
def abort_canary(canary_id: str, request: Request, db: DbSession, principal: PrincipalDep):
    """人工取消：``stopped`` + ``stop_reason=ABORTED``，写 ``config.canary.abort`` 审计。

    已下发的命令撤回不了，但未下发的成员保持原配置，且状态机有明确终态；
    非活跃状态 → 409（不让运维误以为取消成功）。
    """
    principal.require_global(Permission.CONFIGS_PUBLISH)
    canary = db.get(CanaryRelease, canary_id)
    if canary is None:
        raise ApiError(404, "CANARY_NOT_FOUND", "灰度发布不存在")
    canary_service.abort(
        db, canary, actor_id=principal.user_id,
        request_id=request_id(request) or None, ip_address=client_ip(request) or None,
    )
    return ok(request, canary_service.canary_payload(db, canary))


@router.get("/canary/{canary_id}", response_model=DataEnvelope[CanaryOut], summary="灰度状态")
def get_canary(canary_id: str, request: Request, db: DbSession, principal: PrincipalDep):
    principal.require(Permission.CONFIGS_READ)
    canary = db.get(CanaryRelease, canary_id)
    if canary is None:
        raise ApiError(404, "CANARY_NOT_FOUND", "灰度发布不存在")
    return ok(request, canary_service.canary_payload(db, canary))


# ---------------------------------------------------------------------------
# Export / import（CFG-009）
# ---------------------------------------------------------------------------
@router.get("/config-export", response_model=DataEnvelope[dict], summary="配置导出（脱敏）")
def export_config(request: Request, db: DbSession, principal: PrincipalDep):
    principal.require_global(Permission.CONFIGS_READ)
    bundle = export_service.export_bundle(db)
    _audit(request, db, principal, "config.export", "config", "bundle",
           before={"exported": False},
           after={"profiles": len(bundle["profiles"]),
                  "provider_presets": len(bundle["provider_presets"]),
                  "mcp_servers": len(bundle["mcp_servers"]),
                  "channels": len(bundle["channels"])})
    return ok(request, bundle)


@router.post("/config-import", response_model=DataEnvelope[dict], summary="配置导入")
def import_config(payload: ConfigImportRequest, request: Request, db: DbSession,
                  principal: PrincipalDep):
    principal.require_global(Permission.CONFIGS_WRITE)
    result = export_service.import_bundle(
        db, payload.bundle, created_by=principal.user_id, dry_run=payload.dry_run
    )
    if payload.dry_run:
        # dry-run 只校验：回滚本次事务写入（由 get_db 的 rollback 不可用，显式 rollback）
        db.rollback()
        return ok(request, {"dry_run": True, **result})
    _audit(request, db, principal, "config.import", "config", "bundle",
           before={"imported": False},
           after={"created": {k: len(v) for k, v in result["created"].items()},
                  "skipped": len(result["skipped"]), "warnings": len(result["warnings"])})
    return ok(request, {"dry_run": False, **result})
