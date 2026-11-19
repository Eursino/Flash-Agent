"""操作 Job / 备份 / 审计 / 指标路由（OPS-001~003、SEC-005/009 的 M1 骨架）。"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Header, Query, Request, Response
from fastapi.responses import JSONResponse

from console.api.deps import DbSession, PrincipalDep, client_ip, request_id
from console.api.errors import ApiError
from console.api.responses import ok, page
from console.api.schemas import (
    AuditEventOut,
    BackupOut,
    DataEnvelope,
    MetricOut,
    OperationCreate,
    OperationDetailOut,
    OperationOut,
    PageEnvelope,
)
from console.db.models import AuditEvent, MetricSample, Operation, OperationEvent, Runtime
from console.security.rbac import resolve_runtime_scope_chain
from console.services import backup_service, operation_service
from console.services.audit_service import record_audit
from shared.protocols.roles import Permission

router = APIRouter(tags=["ops"])


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _operation_dict(operation: Operation) -> dict:
    return OperationOut(
        id=operation.id,
        runtime_id=operation.runtime_id,
        node_id=operation.node_id,
        operation_type=operation.operation_type,
        status=operation.status,
        phase=operation.phase,
        requested_by=operation.requested_by,
        error_code=operation.error_code,
        error_message=operation.error_message,
        created_at=operation.created_at,
        started_at=operation.started_at,
        finished_at=operation.finished_at,
    ).model_dump()


@router.post(
    "/runtimes/{runtime_id}/operations",
    response_model=DataEnvelope[OperationOut],
    status_code=201,
    summary="创建重启/重建/升级 Job（需 Idempotency-Key）",
)
def create_operation(
    runtime_id: str,
    payload: OperationCreate,
    request: Request,
    response: Response,
    db: DbSession,
    principal: PrincipalDep,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    principal.require(Permission.RUNTIMES_OPERATE)
    if not idempotency_key or not idempotency_key.strip():
        raise ApiError(400, "IDEMPOTENCY_KEY_REQUIRED", "写操作必须携带 Idempotency-Key")
    key = idempotency_key.strip()[:128]
    runtime = db.get(Runtime, runtime_id)
    if runtime is None:
        raise ApiError(404, "RUNTIME_NOT_FOUND", "Runtime 不存在")
    principal.require_scoped(
        Permission.RUNTIMES_OPERATE, resolve_runtime_scope_chain(db, runtime_id)
    )

    existing = (
        db.query(Operation)
        .filter(Operation.requested_by == principal.user_id, Operation.idempotency_key == key)
        .first()
    )
    if existing is not None:
        # 幂等重放：返回既有结果，不重复执行（AT-009 的基础）
        response.status_code = 200
        return ok(request, _operation_dict(existing))

    params = operation_service.normalize_operation_params(payload.operation_type, payload.params)
    if payload.operation_type == "upgrade" and not params.get("skip_backup"):
        # C-04：升级前必须先完成一次在线备份并校验，backup_id 随命令下发（失败即不创建 Operation）
        backup = backup_service.run_backup(
            db,
            engine=request.app.state.engine,
            backup_dir=request.app.state.settings.backup_dir,
            label=f"pre-upgrade:{runtime_id}",
            min_free=int(request.app.state.settings.min_free_disk_bytes),
        )
        params["backup_id"] = backup.id
        record_audit(
            db, action="backup.create", target_type="backup", target_id=backup.id,
            outcome="success", actor_id=principal.user_id,
            request_id=request_id(request) or None, ip_address=client_ip(request) or None,
            after={"reason": "pre_upgrade", "runtime_id": runtime_id,
                   "file_path": backup.file_path, "checksum": backup.checksum},
        )
    elif payload.operation_type == "upgrade" and params.get("skip_backup"):
        record_audit(
            db, action="operation.upgrade_skip_backup", target_type="runtime",
            target_id=runtime_id, outcome="success", actor_id=principal.user_id,
            request_id=request_id(request) or None, ip_address=client_ip(request) or None,
            after={"reason": str(params.get("reason", ""))[:200]},
        )

    now = utc_now()
    operation = Operation(
        id=str(uuid.uuid4()),
        runtime_id=runtime_id,
        node_id=runtime.node_id,
        operation_type=payload.operation_type,
        idempotency_key=key,
        status="queued",
        phase="queued",
        requested_by=principal.user_id,
        request_json=json.dumps(params, ensure_ascii=False),
        created_at=now,
    )
    db.add(operation)
    db.flush()
    db.add(
        OperationEvent(
            id=str(uuid.uuid4()),
            operation_id=operation.id,
            sequence=1,
            phase="queued",
            status="queued",
            message="已受理",
            created_at=now,
        )
    )
    db.flush()
    record_audit(
        db, action="operation.create", target_type="operation", target_id=operation.id,
        outcome="success", actor_id=principal.user_id,
        request_id=request_id(request) or None, ip_address=client_ip(request) or None,
        after={"type": operation.operation_type, "runtime_id": runtime_id,
               "idempotency_key": key},
    )
    return ok(request, _operation_dict(operation))


@router.get("/operations/{operation_id}", response_model=DataEnvelope[OperationDetailOut],
            summary="操作详情（含阶段事件）")
def get_operation(operation_id: str, request: Request, db: DbSession, principal: PrincipalDep):
    principal.require(Permission.RUNTIMES_READ)
    operation = db.get(Operation, operation_id)
    if operation is None:
        raise ApiError(404, "OPERATION_NOT_FOUND", "操作不存在")
    if operation.runtime_id:
        principal.require_scoped(
            Permission.RUNTIMES_READ, resolve_runtime_scope_chain(db, operation.runtime_id)
        )
    return ok(request, operation_service.serialize(db, operation))


@router.post("/backups", response_model=DataEnvelope[BackupOut], status_code=201,
             summary="创建在线备份")
def create_backup(request: Request, db: DbSession, principal: PrincipalDep):
    principal.require_global(Permission.BACKUPS_WRITE)
    settings = request.app.state.settings
    record = backup_service.run_backup(
        db, engine=request.app.state.engine, backup_dir=settings.backup_dir,
        min_free=int(settings.min_free_disk_bytes),
    )
    record_audit(
        db, action="backup.create", target_type="backup", target_id=record.id,
        outcome="success", actor_id=principal.user_id,
        request_id=request_id(request) or None, ip_address=client_ip(request) or None,
        after={"file_path": record.file_path, "checksum": record.checksum},
    )
    return ok(request, backup_service.backup_payload(record))


@router.get("/backups", response_model=PageEnvelope[BackupOut], summary="备份状态")
def list_backups(
    request: Request,
    db: DbSession,
    principal: PrincipalDep,
    page_no: int = Query(1, alias="page", ge=1),
    page_size: int = Query(20, ge=1, le=100),
):
    principal.require(Permission.BACKUPS_READ)
    records = backup_service.list_backups(db, limit=page_size)
    items = [backup_service.backup_payload(r) for r in records]
    return page(request, items, total=len(items), page_no=page_no, page_size=page_size)


@router.get("/backups/{backup_id}/verify", response_model=DataEnvelope[dict],
            summary="校验备份完整性")
def verify_backup(backup_id: str, request: Request, db: DbSession, principal: PrincipalDep):
    principal.require(Permission.BACKUPS_READ)
    return ok(request, backup_service.verify(backup_id, db))


@router.get("/audit-events", response_model=PageEnvelope[AuditEventOut], summary="审计查询")
def list_audit_events(
    request: Request,
    db: DbSession,
    principal: PrincipalDep,
    action: str | None = Query(None, max_length=64),
    outcome: str | None = Query(None, max_length=16),
    page_no: int = Query(1, alias="page", ge=1),
    page_size: int = Query(20, ge=1, le=100),
):
    principal.require(Permission.AUDIT_READ)
    query = db.query(AuditEvent)
    if action:
        query = query.filter(AuditEvent.action == action)
    if outcome:
        query = query.filter(AuditEvent.outcome == outcome)
    total = query.count()
    items = (
        query.order_by(AuditEvent.created_at.desc())
        .offset((page_no - 1) * page_size)
        .limit(page_size)
        .all()
    )
    payload = [
        AuditEventOut(
            id=e.id, actor_id=e.actor_id, actor_type=e.actor_type, action=e.action,
            target_type=e.target_type, target_id=e.target_id, request_id=e.request_id,
            ip_address=e.ip_address, outcome=e.outcome, created_at=e.created_at,
        ).model_dump()
        for e in items
    ]
    return page(request, payload, total=total, page_no=page_no, page_size=page_size)


@router.get("/runtimes/{runtime_id}/metrics", response_model=PageEnvelope[MetricOut],
            summary="Runtime 指标")
def runtime_metrics(
    runtime_id: str,
    request: Request,
    db: DbSession,
    principal: PrincipalDep,
    page_no: int = Query(1, alias="page", ge=1),
    page_size: int = Query(50, ge=1, le=100),
):
    principal.require(Permission.METRICS_READ)
    if db.get(Runtime, runtime_id) is None:
        raise ApiError(404, "RUNTIME_NOT_FOUND", "Runtime 不存在")
    principal.require_scoped(
        Permission.METRICS_READ, resolve_runtime_scope_chain(db, runtime_id)
    )
    query = db.query(MetricSample).filter(MetricSample.runtime_id == runtime_id)
    total = query.count()
    items = (
        query.order_by(MetricSample.bucket_start.desc())
        .offset((page_no - 1) * page_size)
        .limit(page_size)
        .all()
    )
    payload = [
        MetricOut(
            runtime_id=m.runtime_id, bucket_start=m.bucket_start, sample_count=m.sample_count,
            ttft_p95_ms=m.ttft_p95_ms, ttfv_p95_ms=m.ttfv_p95_ms, total_p95_ms=m.total_p95_ms,
            model_calls_avg=m.model_calls_avg, success_count=m.success_count,
            error_count=m.error_count,
        ).model_dump()
        for m in items
    ]
    return page(request, payload, total=total, page_no=page_no, page_size=page_size)
