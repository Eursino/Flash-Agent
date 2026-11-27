"""操作 Job / 备份 / 审计 / 指标路由（OPS-001~003、SEC-005/009 的 M1 骨架）。"""

from __future__ import annotations

import json
from datetime import timezone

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
from console.db.models import AuditEvent, MetricSample, Operation, Runtime, User
from console.security.rbac import (
    resolve_runtime_scope_chain,
    visible_runtime_ids,
)
from console.services import backup_service, confirmation_service, operation_service
from console.services.audit_service import NO_PRIOR_VALUE, record_audit
from shared.protocols.envelope import parse_rfc3339
from shared.protocols.roles import Permission

router = APIRouter(tags=["ops"])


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


def _actor_name(db, actor_id: str | None) -> str | None:  # noqa: ANN001
    """M-11 / UI-18：审计列表需要展示"谁做的"，actor_id 对前端不可读。"""
    if not actor_id:
        return None
    user = db.get(User, actor_id)
    return user.username if user is not None else None


def _audit_detail(detail_json: str | None) -> dict:
    """``detail_json`` 是写入时已脱敏的摘要；坏值降级为空对象，不让列表 500。"""
    if not detail_json:
        return {}
    try:
        value = json.loads(detail_json)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


@router.get("/operations", response_model=PageEnvelope[OperationOut], summary="Operation 列表")
def list_operations(
    request: Request,
    db: DbSession,
    principal: PrincipalDep,
    runtime_id: str | None = Query(None, description="按 Runtime 过滤"),
    status: str | None = Query(None, max_length=24),
    operation_type: str | None = Query(None, max_length=24),
    page_no: int = Query(1, alias="page", ge=1),
    page_size: int = Query(20, ge=1, le=100),
):
    """M-11 / UI-15：Operation 列表（前端"任务中心"需要，此前只能按 id 查单条）。

    只返回调用者可见 Runtime 的 Operation；``runtime_id`` 指定范围外 Runtime 时
    结果为空而不是 403——避免通过"空/非空"差异探测范围外资源是否存在。
    """
    principal.require(Permission.RUNTIMES_READ)
    query = db.query(Operation)
    if runtime_id:
        try:
            principal.require_scoped(
                Permission.RUNTIMES_READ, resolve_runtime_scope_chain(db, runtime_id)
            )
        except PermissionError:
            return page(request, [], total=0, page_no=page_no, page_size=page_size)
        query = query.filter(Operation.runtime_id == runtime_id)
    else:
        allowed = visible_runtime_ids(db, principal)
        if allowed is not None:
            query = query.filter(Operation.runtime_id.in_(allowed or ["__none__"]))
    if status:
        query = query.filter(Operation.status == status)
    if operation_type:
        query = query.filter(Operation.operation_type == operation_type)
    total = query.count()
    items = (
        query.order_by(Operation.created_at.desc())
        .offset((page_no - 1) * page_size)
        .limit(page_size)
        .all()
    )
    return page(request, [_operation_dict(o) for o in items], total=total,
                page_no=page_no, page_size=page_size)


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
    confirmation_id: str | None = Header(default=None, alias="X-Confirmation-Id"),
    confirm_token: str | None = Header(default=None, alias="X-Confirm-Token"),
):
    principal.require(Permission.RUNTIMES_OPERATE)
    if not idempotency_key or not idempotency_key.strip():
        raise ApiError(400, "IDEMPOTENCY_KEY_REQUIRED", "写操作必须携带 Idempotency-Key")
    key = idempotency_key.strip()[: operation_service.IDEMPOTENCY_KEY_MAX_LENGTH]
    runtime = db.get(Runtime, runtime_id)
    if runtime is None:
        raise ApiError(404, "RUNTIME_NOT_FOUND", "Runtime 不存在")
    principal.require_scoped(
        Permission.RUNTIMES_OPERATE, resolve_runtime_scope_chain(db, runtime_id)
    )

    params = operation_service.normalize_operation_params(payload.operation_type, payload.params)

    # SEC-007：容器重建（recreate）会重建容器并重新挂载卷，属不可逆高风险动作。
    # 闸门放在参数校验之后（非法参数先出 400，不占用一次确认凭据）、建 Operation 之前。
    confirmation = None
    if payload.operation_type == "recreate":
        confirmation = confirmation_service.enforce(
            db, principal=principal, action="runtime.recreate", target_type="runtime",
            target_id=runtime_id, intent={"params": params},
            confirmation_id=confirmation_id, token=confirm_token,
            request_id=request_id(request) or None,
            ip_address=client_ip(request) or None,
        )

    def prepare_params(current: dict) -> dict:
        """路由级副作用：升级前必须先完成一次在线备份并校验（C-04）。

        M-07：幂等判定唯一入口是 ``operation_service.create_operation``，它只在新
        Operation 真正创建时回调本函数——重放同 Key 不会重复备份，也不会重复审计。
        """
        if payload.operation_type != "upgrade":
            return current
        if not current.get("skip_backup"):
            backup = backup_service.run_backup(
                db,
                engine=request.app.state.engine,
                backup_dir=request.app.state.settings.backup_dir,
                label=f"pre-upgrade:{runtime_id}",
                min_free=int(request.app.state.settings.min_free_disk_bytes),
            )
            current = {**current, "backup_id": backup.id}
            record_audit(
                db, action="backup.create", target_type="backup", target_id=backup.id,
                outcome="success", actor_id=principal.user_id,
                request_id=request_id(request) or None, ip_address=client_ip(request) or None,
                after={"reason": "pre_upgrade", "runtime_id": runtime_id,
                       "file_path": backup.file_path, "checksum": backup.checksum},
                before=NO_PRIOR_VALUE,
            )
            return current
        record_audit(
            db, action="operation.upgrade_skip_backup", target_type="runtime",
            target_id=runtime_id, outcome="success", actor_id=principal.user_id,
            request_id=request_id(request) or None, ip_address=client_ip(request) or None,
            # SEC-005：升级跳备份 = 备份未创建（显式）→ 记录跳过原因。
            before={"backup_created": False, "reason": None},
            after={"backup_created": False, "skipped": True,
                   "reason": str(current.get("reason", ""))[:200]},
        )
        return current

    operation, replayed = operation_service.create_operation(
        db,
        runtime_id=runtime_id,
        node_id=runtime.node_id,
        operation_type=payload.operation_type,
        idempotency_key=key,
        requested_by=principal.user_id,
        params=params,
        prepare_params=prepare_params,
    )
    if replayed:
        # 幂等重放：返回既有结果（目标/类型已由 service 校验一致），不重复执行（AT-009）
        response.status_code = 200
        return ok(request, _operation_dict(operation))

    audit_after: dict = {"type": operation.operation_type, "runtime_id": runtime_id,
                         "node_id": operation.node_id, "idempotency_key": key}
    audit_detail: dict = {}
    if confirmation is not None:
        confirmation_service.consume(db, confirmation, principal=principal,
                                     request_id=request_id(request) or None,
                                     ip_address=client_ip(request) or None)
        audit_after["confirmation"] = confirmation_service.audit_detail(confirmation)
        audit_detail["confirmation"] = confirmation_service.audit_detail(confirmation)

    record_audit(
        db, action="operation.create", target_type="operation", target_id=operation.id,
        outcome="success", actor_id=principal.user_id,
        request_id=request_id(request) or None, ip_address=client_ip(request) or None,
        before=NO_PRIOR_VALUE,
        after=audit_after, detail=audit_detail or None,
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
        before=NO_PRIOR_VALUE,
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


def _audit_time_bound(value: str, *, end: bool) -> str:
    """把用户给的 RFC3339 时间归一化成 ``created_at`` 的文本比较边界。

    ``created_at`` 存的是 ``datetime.isoformat()``（带微秒、无微秒时为 ``...:00Z``）。
    直接字符串比较会在「秒整点」处错位（``'.'`` < ``'Z'``），所以 start 补齐
    ``.000000``、end 补齐 ``.999999`` —— 语义是「用户给秒级时间 = 覆盖整秒」。
    """
    try:
        moment = parse_rfc3339(value)
    except (TypeError, ValueError) as exc:
        raise ApiError(400, "INVALID_TIME", "时间必须是 RFC3339（如 2026-11-27T03:40:00Z）") from exc
    # 必须**显式**带微秒：``isoformat`` 在微秒为 0 时会省略 ``.000000``，而存储值是
    # ``...:12.123456Z``；字符串比较下 ``'.' < 'Z'``，省掉微秒会让上界/下界错位。
    moment = moment.replace(microsecond=999999 if end else 0)
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


@router.get("/audit-events", response_model=PageEnvelope[AuditEventOut], summary="审计查询")
def list_audit_events(
    request: Request,
    db: DbSession,
    principal: PrincipalDep,
    action: str | None = Query(None, max_length=64),
    outcome: str | None = Query(None, max_length=16),
    actor_id: str | None = Query(None, max_length=64),
    runtime_id: str | None = Query(None, max_length=64, description="Runtime 归属（设备审计用它）"),
    target_type: str | None = Query(None, max_length=32),
    target_id: str | None = Query(None, max_length=64, description="目标 ID（工具审计用它按工具过滤）"),
    start: str | None = Query(None, max_length=40, description="起始时间（RFC3339，含）"),
    end: str | None = Query(None, max_length=40, description="结束时间（RFC3339，含）"),
    page_no: int = Query(1, alias="page", ge=1),
    page_size: int = Query(20, ge=1, le=100),
):
    """审计查询（v1.2 W1-4 起支持按 runtime / 时间 / 工具过滤）。

    ``created_at`` 是文本列（既有契约），时间比较用「归一化到微秒边界」的 RFC3339 字符串：
    ``start`` 补 ``.000000``、``end`` 补 ``.999999``，因此用户给「秒级」时间也能覆盖整秒
    （直接字符串比较会在 ``.`` / ``Z`` 处错位，见本卡工程日志）。
    """
    principal.require(Permission.AUDIT_READ)
    query = db.query(AuditEvent)
    if action:
        query = query.filter(AuditEvent.action == action)
    if outcome:
        query = query.filter(AuditEvent.outcome == outcome)
    if actor_id:
        query = query.filter(AuditEvent.actor_id == actor_id)
    if runtime_id:
        query = query.filter(AuditEvent.runtime_id == runtime_id)
    if target_type:
        query = query.filter(AuditEvent.target_type == target_type)
    if target_id:
        query = query.filter(AuditEvent.target_id == target_id)
    if start:
        query = query.filter(AuditEvent.created_at >= _audit_time_bound(start, end=False))
    if end:
        query = query.filter(AuditEvent.created_at <= _audit_time_bound(end, end=True))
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
            runtime_id=e.runtime_id,
            target_type=e.target_type, target_id=e.target_id, request_id=e.request_id,
            ip_address=e.ip_address, outcome=e.outcome, created_at=e.created_at,
            # M-11 / UI-18：补齐操作者名称与变更摘要哈希。
            # detail 是审计表里已脱敏的 detail_json（不含 Token/业务正文），
            # 列表端点直接回放，便于前端"展开看变更"而无需再查库。
            actor_name=_actor_name(db, e.actor_id),
            before_sha256=e.before_sha256,
            after_sha256=e.after_sha256,
            detail=_audit_detail(e.detail_json),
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
