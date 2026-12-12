"""配置中心 M2 路由：三级继承预览、应用、回滚、对账（CFG-001~007）。"""

from __future__ import annotations

import json
import logging

from fastapi import APIRouter, Header, Query, Request, Response

from console.api.deps import DbSession, PrincipalDep, client_ip, request_id
from console.api.errors import ApiError
from console.api.responses import ok
from console.api.schemas import (
    ConfigApplyOut,
    ConfigApplyRequest,
    ConfigReconcileOut,
    ConfigRollbackOut,
    ConfigRollbackRequest,
    ConfigVersionOut,
    DataEnvelope,
    DiffOut,
    EffectiveConfigOut,
)
from console.db.models import ConfigTemplate, ConfigVersion, Runtime
from console.security.rbac import resolve_runtime_scope_chain
from console.services import config_service, operation_service
from console.services.audit_service import NO_POST_VALUE, record_audit
from shared.protocols.roles import SCOPE_RUNTIME, SCOPE_RUNTIME_GROUP, Permission

router = APIRouter(tags=["config"])

logger = logging.getLogger(__name__)


def _load_runtime(db, runtime_id: str) -> Runtime:  # noqa: ANN001
    runtime = db.get(Runtime, runtime_id)
    if runtime is None:
        raise ApiError(404, "RUNTIME_NOT_FOUND", "Runtime 不存在")
    return runtime


def _version_no(db, version_id: str | None) -> int | None:  # noqa: ANN001
    if not version_id:
        return None
    version = db.get(ConfigVersion, version_id)
    return version.version_no if version else None


def _require_idempotency(idempotency_key: str | None) -> str:
    if not idempotency_key or not idempotency_key.strip():
        raise ApiError(400, "IDEMPOTENCY_KEY_REQUIRED", "写操作必须携带 Idempotency-Key")
    return idempotency_key.strip()[:128]


@router.get("/runtimes/{runtime_id}/config:effective", response_model=DataEnvelope[EffectiveConfigOut],
            summary="三级继承合并后的有效配置")
def effective_config(
    runtime_id: str, request: Request, db: DbSession, principal: PrincipalDep
):
    principal.require(Permission.CONFIGS_READ)
    _load_runtime(db, runtime_id)
    principal.require_scoped(Permission.CONFIGS_READ, resolve_runtime_scope_chain(db, runtime_id))
    return ok(request, config_service.effective_config_detail(db, runtime_id))


@router.get("/runtimes/{runtime_id}/config:reconcile", response_model=DataEnvelope[ConfigReconcileOut],
            summary="desired/applied/last_good 对账")
def reconcile_view(runtime_id: str, request: Request, db: DbSession, principal: PrincipalDep):
    principal.require(Permission.CONFIGS_READ)
    _load_runtime(db, runtime_id)
    principal.require_scoped(Permission.CONFIGS_READ, resolve_runtime_scope_chain(db, runtime_id))
    return ok(request, config_service.reconcile_view(db, runtime_id))


@router.get("/runtimes/{runtime_id}/config:diff", response_model=DataEnvelope[DiffOut],
            summary="对账差异（默认 applied vs desired）")
def runtime_config_diff(
    runtime_id: str,
    request: Request,
    db: DbSession,
    principal: PrincipalDep,
    left: str | None = Query(None),
    right: str | None = Query(None),
):
    principal.require(Permission.CONFIGS_READ)
    runtime = _load_runtime(db, runtime_id)
    principal.require_scoped(Permission.CONFIGS_READ, resolve_runtime_scope_chain(db, runtime_id))
    if left and right:
        return ok(request, DiffOut(**config_service.diff_versions(db, left, right)).model_dump())
    # R6-BE-fix MINOR-1：左侧必须是**生效口径**的已应用配置（设备回报优先，没有回报时
    # 用「已应用版本 + 当前组织级段」重建）。旧实现拿裸版本 body，存量未回报
    # ``applied_config_json`` 的机器会凭空出现 ``channels`` 差异。
    applied = config_service.applied_effective_body(db, runtime_id) or {}
    desired = config_service.effective_config(db, runtime_id)
    return ok(
        request,
        DiffOut(
            left=runtime.applied_version_id or "none",
            right=runtime.desired_version_id or "none",
            changes=config_service.diff_bodies(applied, desired),
        ).model_dump(),
    )


@router.post("/runtimes/{runtime_id}/config:apply", response_model=DataEnvelope[ConfigApplyOut],
             status_code=202, summary="对目标 Runtime 下发配置版本（需 Idempotency-Key）")
def apply_config(
    runtime_id: str,
    payload: ConfigApplyRequest,
    request: Request,
    response: Response,
    db: DbSession,
    principal: PrincipalDep,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    principal.require(Permission.CONFIGS_PUBLISH)
    key = _require_idempotency(idempotency_key)
    runtime = _load_runtime(db, runtime_id)
    principal.require_scoped(
        Permission.CONFIGS_PUBLISH, resolve_runtime_scope_chain(db, runtime_id)
    )
    version = db.get(ConfigVersion, payload.config_version_id)
    if version is None:
        raise ApiError(404, "VERSION_NOT_FOUND", "配置版本不存在")
    template = db.get(ConfigTemplate, version.template_id)
    if template is None or not config_service.version_applies_to_runtime(db, runtime_id, version.id):
        raise ApiError(409, "VERSION_NOT_APPLICABLE", "该版本不属于此 Runtime 的配置范围")
    if version.status != "published":
        raise ApiError(409, "VERSION_NOT_PUBLISHED", "只能应用已发布版本")
    # R6-BE-fix MINOR-3：存量的已发布越界版本（如 fast_tool 4/3/180）仍可被下发，
    # 运行期会被 clamp() 夹到硬上限。修复**不回溯存量**（已发布 body 是不可变快照），
    # 但 apply 必须当场告警：随响应返回 warnings + 落审计，提示一键纠正。
    warnings = config_service.version_mode_ceiling_warnings(version)
    # v1.3.2 FIX-DEEPSEEK-TOOLCALL P2：通道工具目录为空 / tools 未启用却教它调工具
    # 时，下发当场告警（防「tools 未下发」触发 DSML 文本工具调用）。
    warnings += config_service.version_tool_delivery_warnings(version)
    if warnings:
        logger.warning(
            "config apply: version %s declares budget above runtime hard limits: %s",
            version.id,
            [(item["field"], item["value"], item["limit"]) for item in warnings],
        )
    applied_no = _version_no(db, runtime.applied_version_id)
    if payload.if_applied_version is not None and applied_no != payload.if_applied_version:
        raise ApiError(
            409, "CONFIG_CONFLICT",
            f"条件不满足：当前 applied version_no={applied_no}，"
            f"请求 if_applied_version={payload.if_applied_version}",
        )

    if payload.dry_run:
        preview = config_service.classify_preview(db, runtime_id, version.id)
        response.status_code = 200
        return ok(
            request,
            ConfigApplyOut(
                accepted=False,
                operation_id=None,
                runtime_id=runtime_id,
                desired_version_id=version.id,
                desired_version_no=version.version_no,
                change_class=preview["change_class"],
                previous_applied_version_id=runtime.applied_version_id,
                dry_run=preview,
                warnings=warnings,
            ).model_dump(),
        )

    operation, replayed = operation_service.create_operation(
        db,
        runtime_id=runtime_id,
        node_id=runtime.node_id,
        operation_type="config_apply",
        idempotency_key=key,
        requested_by=principal.user_id,
        params={
            "config_version_id": version.id,
            "if_applied_version": payload.if_applied_version,
            "deployment_strategy": payload.deployment_strategy,
        },
    )
    if replayed:
        response.status_code = 200
    else:
        prior = {
            "desired_version_id": runtime.desired_version_id,
            "applied_version_id": runtime.applied_version_id,
        }
        config_service.set_desired(db, runtime_id, version.id)
        # RT-001 / MAJOR-1：desired 一旦推进，下一次 CONFIG_FETCH 就会把合并后的有效配置
        # 下发给 Runtime 热应用。因此在**推进指针的同一事务里**用与启动期相同的口径复核；
        # 不合规则整笔 apply 拒绝（异常 → 回滚，desired 不前进，不会出现「已下发坏配置」）。
        outcome = config_service.validate_effective_config(db, runtime_id)
        if not outcome.valid:
            raise ApiError(
                400,
                "CONFIG_INVALID",
                "该版本应用后有效配置未通过 Schema 校验（缺关键字段不得静默回落）: "
                + "; ".join(outcome.errors[:5]),
                details={"errors": outcome.errors[:20], "runtime_id": runtime_id,
                         "version_id": version.id},
            )
        operation_service.transition(
            db, operation, "accepted", phase="config_pending",
            message="等待 Runtime 拉取并应用配置",
        )
        record_audit(
            db, action="config.apply.request", target_type="config_version", target_id=version.id,
            outcome="success", actor_id=principal.user_id,
            request_id=request_id(request) or None, ip_address=client_ip(request) or None,
            # SEC-005：下发 = desired 指针迁移（applied 由 Runtime 回报后再变）。
            before=prior,
            after={
                "desired_version_id": version.id,
                "applied_version_id": runtime.applied_version_id,
                "operation_id": operation.id,
            },
            detail={"runtime_id": runtime_id, "operation_id": operation.id,
                    "mode_ceiling_warnings": warnings},
        )
    manifest = config_service.desired_manifest(db, runtime_id) or {}
    return ok(
        request,
        ConfigApplyOut(
            accepted=True,
            operation_id=operation.id,
            runtime_id=runtime_id,
            desired_version_id=version.id,
            desired_version_no=version.version_no,
            change_class=manifest.get("change_class", "hot_reload"),
            previous_applied_version_id=runtime.applied_version_id,
            replayed=replayed,
            warnings=warnings,
        ).model_dump(),
    )


@router.post("/runtimes/{runtime_id}/config:rollback", response_model=DataEnvelope[ConfigRollbackOut],
             status_code=202, summary="回滚到 last_good 或指定已发布版本")
def rollback_config(
    runtime_id: str,
    payload: ConfigRollbackRequest,
    request: Request,
    response: Response,
    db: DbSession,
    principal: PrincipalDep,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    principal.require(Permission.CONFIGS_PUBLISH)
    key = _require_idempotency(idempotency_key)
    runtime = _load_runtime(db, runtime_id)
    principal.require_scoped(
        Permission.CONFIGS_PUBLISH, resolve_runtime_scope_chain(db, runtime_id)
    )
    operation, replayed = operation_service.create_operation(
        db,
        runtime_id=runtime_id,
        node_id=runtime.node_id,
        operation_type="config_rollback",
        idempotency_key=key,
        requested_by=principal.user_id,
        params={"target_version_id": payload.target_version_id, "reason": payload.reason},
    )
    if replayed:
        response.status_code = 200
        manifest = config_service.desired_manifest(db, runtime_id) or {}
        replay_target = db.get(ConfigVersion, runtime.desired_version_id) if runtime.desired_version_id else None
        return ok(
            request,
            ConfigRollbackOut(
                accepted=True,
                operation_id=operation.id,
                runtime_id=runtime_id,
                from_version_id=runtime.applied_version_id,
                target_version_id=runtime.desired_version_id or "",
                target_version_no=_version_no(db, runtime.desired_version_id) or 0,
                change_class=manifest.get("change_class", "hot_reload"),
                replayed=True,
                warnings=config_service.version_mode_ceiling_warnings(replay_target)
                + config_service.version_tool_delivery_warnings(replay_target),
            ).model_dump(),
        )
    prior_rollback = {
        "applied_version_id": runtime.applied_version_id,
        "desired_version_id": runtime.desired_version_id,
    }
    result = config_service.rollback_runtime(db, runtime_id, payload.target_version_id)
    # R6-BE-fix MINOR-3：回滚目标同样可能是存量的越界版本 —— 与 apply 同口径告警。
    rollback_warnings = config_service.version_mode_ceiling_warnings(
        db.get(ConfigVersion, result["target_version_id"])
    )
    rollback_warnings += config_service.version_tool_delivery_warnings(
        db.get(ConfigVersion, result["target_version_id"])
    )
    if rollback_warnings:
        logger.warning(
            "config rollback: version %s declares budget above runtime hard limits: %s",
            result["target_version_id"],
            [(item["field"], item["value"], item["limit"]) for item in rollback_warnings],
        )
    # DEF-006R：回滚目标可能是「last_good」（请求里 target_version_id 为空），
    # 解析结果必须写回操作参数，否则 CONFIG_APPLIED 回报按版本号匹配不到这条操作，
    # 它会永远停在 accepted/config_pending，把 in_flight_tasks 与重启门禁一起卡住。
    operation_service.update_request_params(
        db,
        operation,
        config_version_id=result["target_version_id"],
        target_version_id=result["target_version_id"],
    )
    # INFO-06：「回滚到当前已应用版本」是**空操作** —— Runtime 无需重新应用，也就永远
    # 不会上报 CONFIG_APPLIED，旧实现只能靠 2×TTL（120s）的补偿扫描收敛为 succeeded。
    # 目标与当前 applied/desired 一致时直接给终态，避免 in_flight_tasks 假性挂 2 分钟。
    already_applied = (
        runtime.applied_version_id == result["target_version_id"]
        and runtime.desired_version_id == result["target_version_id"]
    )
    if already_applied:
        operation_service.transition(
            db, operation, "succeeded", phase="applied",
            message="回滚目标与当前已应用版本一致，无需重新下发",
        )
    else:
        operation_service.transition(
            db, operation, "accepted", phase="config_pending", message="等待 Runtime 应用回滚配置"
        )
    record_audit(
        db, action="config.rollback.request", target_type="runtime", target_id=runtime_id,
        outcome="success", actor_id=principal.user_id,
        request_id=request_id(request) or None, ip_address=client_ip(request) or None,
        # SEC-005：回滚请求 = desired 指针迁移到回滚目标（含原 applied 基线）。
        before=prior_rollback,
        after={
            "applied_version_id": runtime.applied_version_id,
            "desired_version_id": result["target_version_id"],
            "operation_id": operation.id,
        },
        detail={"target_version_id": result["target_version_id"], "operation_id": operation.id,
                "mode_ceiling_warnings": rollback_warnings},
    )
    manifest = result["desired_manifest"] or {}
    return ok(
        request,
        ConfigRollbackOut(
            accepted=True,
            operation_id=operation.id,
            runtime_id=runtime_id,
            from_version_id=result["from_version_id"],
            target_version_id=result["target_version_id"],
            target_version_no=result["target_version_no"],
            change_class=manifest.get("change_class", "hot_reload"),
            warnings=rollback_warnings,
        ).model_dump(),
    )


# ---------------------------------------------------------------------------
# v1.3 方案甲：配置版本退役（published/applying/applied/failed/rolled_back → retired）
# ---------------------------------------------------------------------------
@router.post("/config-versions/{version_id}/retire", response_model=DataEnvelope[ConfigVersionOut],
             summary="退役已停用的配置版本（转 retired，之后可删除）")
def retire_config_version(
    version_id: str, request: Request, db: DbSession, principal: PrincipalDep
):
    """把已停用的已发布版本转为 ``retired``（v1.3 方案甲 A1/A2）。

    可退役条件（全满足）：无 Runtime/配置分配的 ``desired`` / ``applied`` / ``last_good``
    引用；无活跃灰度（pending/pilot_applied/expanding）以它为目标。不满足 →
    ``409 VERSION_RETIRE_PROTECTED`` + 逐条 blockers/guidance（与删除保护同源）。

    历史灰度**不再**阻止退役（方案甲：终态流水保留审计，不锁死版本实体）。
    ``retired`` 是 D10 可删态：随后 ``DELETE /config-versions/{id}`` 物理删除，
    删尽版本后模板也能删。权限与 scope 口径同删除：``configs:write`` + 模板所在 scope。
    """
    # 复用配置路由的 scope 守卫：退役与删除/模板删除是同一套 RBAC/scope 口径。
    from console.api.routes.configs import _require_template_scope

    principal.require(Permission.CONFIGS_WRITE)
    version = db.get(ConfigVersion, version_id)
    if version is None:
        raise ApiError(404, "VERSION_NOT_FOUND", "配置版本不存在")
    template = db.get(ConfigTemplate, version.template_id)
    if template is None:
        raise ApiError(404, "TEMPLATE_NOT_FOUND", "配置模板不存在")
    _require_template_scope(db, principal, template, Permission.CONFIGS_WRITE)
    before = config_service.version_snapshot(version)
    config_service.retire_version(db, version_id)
    record_audit(
        db, action="config.version.retire", target_type="config_version",
        target_id=version_id, outcome="success", actor_id=principal.user_id,
        request_id=request_id(request) or None, ip_address=client_ip(request) or None,
        before=before,
        # SEC-005：退役 = 版本不再生效（实体保留）→ after 用显式「不再生效」快照。
        after=NO_POST_VALUE,
    )
    return ok(request, config_service.version_payload(version))


# ---------------------------------------------------------------------------
# v1.1.2 D10：配置版本删除（可删态 draft/validated/retired；受保护态 409）
# ---------------------------------------------------------------------------
@router.delete("/config-versions/{version_id}", status_code=204,
               summary="删除配置版本（仅 draft/validated/retired）")
def delete_config_version(
    version_id: str, request: Request, db: DbSession, principal: PrincipalDep
):
    """删除可删态配置版本；受保护版本 → ``409 VERSION_DELETE_PROTECTED`` + 逐条指引。

    可删：``draft`` / ``validated`` / ``retired``。**保护**：``published`` / ``applying`` /
    ``applied``（含 published 派生的 ``rolled_back``）、活跃灰度目标版本、被 Runtime 的
    desired/applied/last_good（或配置分配记录）引用的版本。

    **历史灰度（终态 succeeded/stopped/failed）不保护**（v1.3 **方案甲**）：灰度流水保留为
    审计记录，删除版本时 ``config_version_id`` 由外键 ``ON DELETE SET NULL`` 置空、
    ``config_version_no`` 快照留痕 —— 历史灰度不锁死版本实体。已进入发布链的版本走
    「先退役（``POST /config-versions/{id}/retire``）→ 再删除」；删尽版本后模板即可删除
    （``TEMPLATE_IN_USE`` 解除）。

    「能不能删」的权威判定在 ``config_service.version_delete_blockers``（与错误 ``details``
    同源）；删除写 ``config.version.delete`` 审计（``before`` = 版本摘要，``after`` =
    显式「已不存在」快照，SEC-005）。权限与 scope 口径同模板删除：``configs:write`` +
    模板所在 scope。
    """
    # 复用配置路由的 scope 守卫：版本删除与模板删除必须是同一套 RBAC/scope 口径。
    from console.api.routes.configs import _require_template_scope

    principal.require(Permission.CONFIGS_WRITE)
    version = db.get(ConfigVersion, version_id)
    if version is None:
        raise ApiError(404, "VERSION_NOT_FOUND", "配置版本不存在")
    template = db.get(ConfigTemplate, version.template_id)
    if template is None:
        raise ApiError(404, "TEMPLATE_NOT_FOUND", "配置模板不存在")
    _require_template_scope(db, principal, template, Permission.CONFIGS_WRITE)
    before = config_service.version_snapshot(version)
    config_service.delete_version(db, version_id)
    record_audit(
        db, action="config.version.delete", target_type="config_version",
        target_id=version_id, outcome="success", actor_id=principal.user_id,
        request_id=request_id(request) or None, ip_address=client_ip(request) or None,
        before=before,
        # SEC-005：删除类操作 → after 用显式「已不存在」快照。
        after=NO_POST_VALUE,
    )
