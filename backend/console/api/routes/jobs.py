"""测试 Job / Operation 对账 / Runtime 控制状态路由（OPS-005~007、TEST-001~003）。"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from fastapi import APIRouter, Header, Query, Request, Response

from console.api.deps import DbSession, PrincipalDep, client_ip, request_id
from console.api.errors import ApiError
from console.api.responses import ok, page
from console.api.schemas import (
    ConfigReconcileOut,
    DataEnvelope,
    PageEnvelope,
    RuntimeStateOut,
    TestCreate,
    TestOut,
)
from console.db.models import ConfigVersion, Operation, Runtime, TestRun
from console.security.rbac import resolve_runtime_scope_chain
from console.services import config_service, operation_service, test_service
from console.services.audit_service import NO_PRIOR_VALUE, record_audit
from shared.protocols.roles import Permission

router = APIRouter(tags=["jobs"])


def _runtime(db, runtime_id: str) -> Runtime:  # noqa: ANN001
    runtime = db.get(Runtime, runtime_id)
    if runtime is None:
        raise ApiError(404, "RUNTIME_NOT_FOUND", "Runtime 不存在")
    return runtime


def _idempotency(idempotency_key: str | None) -> str:
    if not idempotency_key or not idempotency_key.strip():
        raise ApiError(400, "IDEMPOTENCY_KEY_REQUIRED", "写操作必须携带 Idempotency-Key")
    return idempotency_key.strip()[:128]


@router.post("/runtimes/{runtime_id}/tests", response_model=DataEnvelope[TestOut],
             status_code=202, summary="创建 L1~L4 测试 Job（需 Idempotency-Key）")
def create_test(
    runtime_id: str,
    payload: TestCreate,
    request: Request,
    response: Response,
    db: DbSession,
    principal: PrincipalDep,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    principal.require(Permission.TESTS_WRITE)
    key = _idempotency(idempotency_key)
    runtime = _runtime(db, runtime_id)
    principal.require_scoped(Permission.TESTS_WRITE, resolve_runtime_scope_chain(db, runtime_id))
    existing = test_service.find_idempotent_run(
        db, created_by=principal.user_id, idempotency_key=key
    )
    if existing is not None:
        test_service.ensure_idempotent_replay(
            existing,
            execution_profile=payload.execution_profile,
            profile_id=payload.profile_id,
            synthetic_history=payload.synthetic_history,
        )
        response.status_code = 200
        return ok(request, test_service.serialize(existing))
    defaults = test_service.level_defaults(payload.level)
    mode = payload.mode or defaults["mode"]
    profile_snapshot: dict[str, Any] | None = None
    effective_profile_id = payload.profile_id
    if payload.execution_profile is not None:
        if not test_service.supports_execution_profile(runtime):
            raise ApiError(
                409,
                "RUNTIME_CAPABILITY_UNSUPPORTED",
                "Runtime 不支持 test_execution_profile",
            )
        if payload.execution_profile == "explicit" and payload.profile_id is not None:
            raise ApiError(
                400,
                "PROFILE_REQUIRES_RUNTIME_EQUIVALENT",
                "explicit 执行口径不接受 profile_id",
            )
        if payload.execution_profile == "runtime_equivalent":
            version = (
                db.get(ConfigVersion, runtime.applied_version_id)
                if runtime.applied_version_id else None
            )
            body = config_service.applied_body(db, runtime_id)
            if version is None or version.status != "published" or body is None:
                raise ApiError(
                    409,
                    "PROFILE_NOT_AVAILABLE_FOR_RUNTIME",
                    "Runtime 没有已应用的已发布配置",
                )
            profile = body.get("profile")
            if effective_profile_id is None and isinstance(profile, dict):
                # “按运行时配置复现”的默认形态：未显式选择 Profile 时，
                # 下发当前已发布 applied body 的 Profile，避免 Runtime 把
                # profile_id=None 误判为快照不匹配。
                effective_profile_id = profile.get("profile_id")
            if payload.profile_id is not None and (
                not isinstance(profile, dict)
                or profile.get("profile_id") != payload.profile_id
            ):
                raise ApiError(
                    409,
                    "PROFILE_NOT_AVAILABLE_FOR_RUNTIME",
                    "所选 Profile 不属于 Runtime 当前已应用配置",
                )
            profile_snapshot = {
                "profile_version": version.version_no,
                "profile_digest": (
                    config_service.body_sha256(profile)
                    if isinstance(profile, dict) else None
                ),
                "config_version_id": version.id,
                "config_sha256": config_service.body_sha256(body),
            }
            if payload.mode is None:
                runner = body.get("runner")
                applied_mode = runner.get("mode") if isinstance(runner, dict) else None
                mode = (
                    applied_mode
                    if applied_mode in ("direct", "fast_tool", "complex")
                    else "fast_tool"
                )
    run, replayed = test_service.create_test_run(
        db,
        runtime_id=runtime_id,
        level=payload.level,
        mode=mode,
        prompt=payload.prompt,
        tool_policy=payload.tool_policy,
        timeout_seconds=payload.timeout_seconds or defaults["timeout_seconds"],
        save_transcript=payload.save_transcript,
        idempotency_key=key,
        created_by=principal.user_id,
        tools=payload.tools,
        profile_id=effective_profile_id,
        execution_profile=payload.execution_profile,
        synthetic_history=payload.synthetic_history,
        profile_snapshot=profile_snapshot,
        # FR-013：Dry Run / 对比执行随测试 Job 落库并下发（契约字段）
        dry_run=payload.dry_run,
        compare_engines=payload.compare_engines,
    )
    if replayed:
        response.status_code = 200
    else:
        record_audit(
            db, action="test.run.create", target_type="test_run", target_id=run.id,
            outcome="success", actor_id=principal.user_id,
            request_id=request_id(request) or None, ip_address=client_ip(request) or None,
            before=NO_PRIOR_VALUE,
            after={"runtime_id": runtime_id, "level": payload.level, "mode": mode,
                   "test_run_id": run.id},
            detail={"runtime_id": runtime_id, "level": payload.level},
        )
    return ok(request, test_service.serialize(run))


@router.get("/tests/{test_id}", response_model=DataEnvelope[TestOut], summary="测试详情与真实计数")
def get_test(test_id: str, request: Request, db: DbSession, principal: PrincipalDep):
    principal.require(Permission.TESTS_READ)
    run = db.get(TestRun, test_id)
    if run is None:
        raise ApiError(404, "TEST_RUN_NOT_FOUND", "测试任务不存在")
    principal.require_scoped(Permission.TESTS_READ, resolve_runtime_scope_chain(db, run.runtime_id))
    return ok(request, test_service.serialize(run))


@router.get("/runtimes/{runtime_id}/tests", response_model=PageEnvelope[TestOut],
            summary="Runtime 测试历史")
def list_tests(
    runtime_id: str,
    request: Request,
    db: DbSession,
    principal: PrincipalDep,
    page_no: int = Query(1, alias="page", ge=1),
    page_size: int = Query(20, ge=1, le=100),
):
    principal.require(Permission.TESTS_READ)
    _runtime(db, runtime_id)
    principal.require_scoped(Permission.TESTS_READ, resolve_runtime_scope_chain(db, runtime_id))
    query = db.query(TestRun).filter(TestRun.runtime_id == runtime_id)
    total = query.count()
    items = (
        query.order_by(TestRun.created_at.desc())
        .offset((page_no - 1) * page_size)
        .limit(page_size)
        .all()
    )
    return page(request, [test_service.serialize(item) for item in items], total=total,
                page_no=page_no, page_size=page_size)


@router.post("/operations/{operation_id}/reconcile", response_model=DataEnvelope[dict],
             status_code=202, summary="对结果不确定的 Operation 请求对账")
def reconcile_operation(
    operation_id: str,
    request: Request,
    response: Response,
    db: DbSession,
    principal: PrincipalDep,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    principal.require(Permission.RUNTIMES_OPERATE)
    _idempotency(idempotency_key)
    operation = db.get(Operation, operation_id)
    if operation is None:
        raise ApiError(404, "OPERATION_NOT_FOUND", "操作不存在")
    if operation.runtime_id:
        principal.require_scoped(
            Permission.RUNTIMES_OPERATE, resolve_runtime_scope_chain(db, operation.runtime_id)
        )
    if operation.status not in {"unknown", "reconcile_required", "failed", "timed_out"}:
        raise ApiError(409, "OPERATION_STATE_INVALID",
                       f"当前状态 {operation.status} 不需要对账")
    prior_status = operation.status
    operation_service.transition(
        db, operation, "accepted", phase="reconcile_requested",
        message="人工请求对账，等待 Node 探测实际状态",
    )
    record_audit(
        db, action="operation.reconcile.request", target_type="operation", target_id=operation.id,
        outcome="success", actor_id=principal.user_id,
        request_id=request_id(request) or None, ip_address=client_ip(request) or None,
        # SEC-005：对账请求 = 不确定态 → accepted/reconcile_requested。
        before={"status": prior_status, "phase": "reconcile_required"},
        after={"status": operation.status, "phase": "reconcile_requested"},
    )
    return ok(request, {"operation_id": operation.id, "status": operation.status})


@router.get("/runtimes/{runtime_id}/state", response_model=DataEnvelope[RuntimeStateOut],
            summary="Runtime 控制面状态（在线/版本/对账）")
def runtime_state(runtime_id: str, request: Request, db: DbSession, principal: PrincipalDep):
    principal.require(Permission.RUNTIMES_READ)
    runtime = _runtime(db, runtime_id)
    principal.require_scoped(Permission.RUNTIMES_READ, resolve_runtime_scope_chain(db, runtime_id))
    hub = getattr(request.app.state, "hub", None)
    connected = bool(hub and hub.is_online("runtime", runtime_id))
    try:
        capabilities = json.loads(runtime.capabilities_json or "[]")
    except ValueError:
        capabilities = []
    from console.services import config_service

    return ok(
        request,
        RuntimeStateOut(
            runtime_id=runtime_id,
            status=runtime.status,
            control_connected=connected,
            last_seen_at=runtime.last_seen_at,
            runtime_version=runtime.runtime_version,
            capabilities=capabilities,
            applied_version_id=runtime.applied_version_id,
            desired_version_id=runtime.desired_version_id,
            last_good_version_id=runtime.last_good_version_id,
            effective_config_sha256=runtime.effective_config_sha256,
            reconcile=ConfigReconcileOut(**config_service.reconcile_view(db, runtime_id)),
        ).model_dump(),
    )
