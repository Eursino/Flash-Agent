"""Operation Job：状态机、幂等、事件日志与对账（OPS-001~007）。

状态机（需求 §7.6）：

    queued → accepted → running → succeeded / failed / timed_out / cancelled
    任意非终态在断连不确定时 → unknown → reconcile_required

- ``Idempotency-Key`` 在 **API 层强制**，``(requested_by, idempotency_key)`` 唯一；
- 重复提交同一 Key 返回既有 Job 且 ``replayed=True``，绝不重复执行（AT-009）；
- 每次阶段变化都写 ``fa_operation_events``（sequence 单调），以数据库为准；
- 设备断连 / ACK 超时 → ``unknown``；再次失败或离线超过阈值 → ``reconcile_required``。
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import Any, Callable

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from console.api.errors import ApiError
from console.db.models import Operation, OperationEvent
from shared.protocols.images import validate_image

TERMINAL_STATUSES = frozenset({"succeeded", "failed", "timed_out", "cancelled"})
OPERATION_TYPES = frozenset(
    {
        "config_apply", "config_rollback", "restart", "start", "stop", "recreate", "upgrade",
        "rollback",
        # v1.2 F1 W2-5：provision 由 ``POST /runtimes/{id}:provision`` 创建（DB CHECK 见迁移 0017）；
        # v1.2 F1 W2-6：deprovision 由 ``POST /runtimes/{id}:deprovision`` 创建（同一次迁移的 CHECK）。
        "provision", "deprovision",
    }
)
# 允许从 API 透传到 Node Supervisor 的参数白名单（与 node.supervisor allowed_keys 对齐）
ALLOWED_OPERATION_PARAMS = frozenset(
    {
        "grace_period_seconds",
        "target_image",
        "backup_id",
        "reason",
        "require_healthy_after",
        "skip_backup",
    }
)
IMAGE_OPERATIONS = frozenset({"recreate", "upgrade", "rollback"})
# 幂等键落库长度上限：查询与写入必须使用同一个截断值，否则长 Key 永远查不到既有 Job
IDEMPOTENCY_KEY_MAX_LENGTH = 128

ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    "queued": {"accepted", "running", "succeeded", "cancelled", "unknown", "failed"},
    "accepted": {"running", "succeeded", "failed", "timed_out", "cancelled", "unknown"},
    "running": {"succeeded", "failed", "timed_out", "cancelled", "unknown"},
    "unknown": {"reconcile_required", "accepted", "succeeded", "failed", "timed_out"},
    "reconcile_required": {"accepted", "unknown", "succeeded", "failed"},
    "succeeded": set(),
    "failed": set(),
    "timed_out": set(),
    "cancelled": set(),
}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class InvalidTransition(ValueError):
    pass


def normalize_operation_params(operation_type: str, params: dict[str, Any] | None) -> dict[str, Any]:
    """校验并规范化 Operation 参数（C-04 镜像类操作）。

    - 只允许白名单键；未知键直接拒绝，避免向 Node 透传任意参数；
    - ``target_image`` 必须是固定 tag 或 sha256 digest（禁止 latest）；
    - ``upgrade`` 必须提供 target_image，且备份由 API 层负责（见 ops 路由）；
      ``skip_backup`` 必须写明 reason，便于审计追责。
    """
    clean = dict(params or {})
    unknown = set(clean) - ALLOWED_OPERATION_PARAMS
    if unknown:
        raise ApiError(
            400, "INVALID_OPERATION_PARAMS", "包含未授权的操作参数",
            details={"unknown": sorted(unknown)},
        )
    if clean.get("target_image"):
        try:
            clean["target_image"] = validate_image(str(clean["target_image"]))
        except ValueError as exc:
            raise ApiError(400, "INVALID_IMAGE", str(exc)) from exc
    if operation_type in {"upgrade", "rollback"} and not clean.get("target_image"):
        raise ApiError(
            400, "TARGET_IMAGE_REQUIRED", f"{operation_type} 必须提供固定版本镜像（target_image）"
        )
    if operation_type == "upgrade" and clean.get("skip_backup") and not clean.get("reason"):
        raise ApiError(400, "BACKUP_SKIP_REASON_REQUIRED", "跳过升级前备份必须写明 reason")
    return clean


def find_replay(
    db: Session,
    *,
    requested_by: str | None,
    idempotency_key: str,
    runtime_id: str | None,
    node_id: str | None,
    operation_type: str,
) -> Operation | None:
    """只读幂等查重（命中即校验目标/类型一致，否则 409）。

    v1.2 F1 W2-5：``POST /runtimes/{id}:provision`` 需要在**二次确认闸门之前**判定
    「这是不是一次重放」—— 重放不得再要求一次确认（原凭据已被 consume，重放会 403
    ``CONFIRMATION_ALREADY_USED``，等于幂等失效）。因此把查重逻辑抽成独立函数，
    与 ``create_operation`` 共用同一份目标校验（``_assert_idempotent_target``）。
    """
    key = (idempotency_key or "")[:IDEMPOTENCY_KEY_MAX_LENGTH]
    existing = db.scalar(
        select(Operation).where(
            Operation.requested_by == requested_by,
            Operation.idempotency_key == key,
        )
    )
    if existing is None:
        return None
    _assert_idempotent_target(
        existing,
        runtime_id=runtime_id,
        node_id=node_id,
        operation_type=operation_type,
        idempotency_key=key,
    )
    return existing


def create_operation(
    db: Session,
    *,
    runtime_id: str | None,
    node_id: str | None,
    operation_type: str,
    idempotency_key: str,
    requested_by: str | None,
    params: dict[str, Any],
    prepare_params: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> tuple[Operation, bool]:
    """创建（或幂等返回）Operation。返回 ``(operation, replayed)``。

    M-07 / OPS-003：幂等键绑定「目标 + 操作类型」。``(requested_by, idempotency_key)``
    命中后必须比对 ``runtime_id`` / ``node_id`` / ``operation_type``，任一不一致即抛
    409 ``IDEMPOTENCY_KEY_CONFLICT``——绝不把旧 Job 当作本次请求的结果静默返回。

    这是幂等判定的**唯一**实现，所有写 Operation 的路由都必须走这里。
    ``prepare_params`` 仅在**真正新建**时调用（如升级前备份这类路由级副作用），
    因此幂等重放不会重复产生备份/审计；其返回值即落库的 ``request_json``。
    """
    if operation_type not in OPERATION_TYPES:
        raise ApiError(400, "INVALID_OPERATION_TYPE", "不支持的操作类型")
    key = (idempotency_key or "")[:IDEMPOTENCY_KEY_MAX_LENGTH]
    existing = find_replay(
        db,
        requested_by=requested_by,
        idempotency_key=idempotency_key,
        runtime_id=runtime_id,
        node_id=node_id,
        operation_type=operation_type,
    )
    if existing is not None:
        return existing, True
    final_params = dict(params or {})
    if prepare_params is not None:
        final_params = dict(prepare_params(final_params) or {})
    now = utc_now()
    operation = Operation(
        id=str(uuid.uuid4()),
        runtime_id=runtime_id,
        node_id=node_id,
        operation_type=operation_type,
        idempotency_key=key,
        status="queued",
        phase="queued",
        requested_by=requested_by,
        request_json=json.dumps(final_params, ensure_ascii=False, default=str),
        created_at=now,
    )
    db.add(operation)
    db.flush()
    append_event(db, operation, phase="queued", status="queued", message="已受理，等待下发")
    return operation, False


def _assert_idempotent_target(
    existing: Operation,
    *,
    runtime_id: str | None,
    node_id: str | None,
    operation_type: str,
    idempotency_key: str,
) -> None:
    """校验同一 Idempotency-Key 的复用请求与既有 Operation 目标/类型一致（M-07）。"""
    existing_target = {
        "runtime_id": existing.runtime_id or None,
        "node_id": existing.node_id or None,
        "operation_type": existing.operation_type,
    }
    requested_target = {
        "runtime_id": runtime_id or None,
        "node_id": node_id or None,
        "operation_type": operation_type,
    }
    conflicts = [
        field
        for field in ("runtime_id", "node_id", "operation_type")
        if existing_target[field] != requested_target[field]
    ]
    if not conflicts:
        return
    raise ApiError(
        409,
        "IDEMPOTENCY_KEY_CONFLICT",
        "同一 Idempotency-Key 已用于不同的目标或操作类型",
        details={
            "idempotency_key": idempotency_key,
            "operation_id": existing.id,
            "conflict_fields": conflicts,
            "existing": existing_target,
            "requested": requested_target,
        },
    )


def append_event(
    db: Session, operation: Operation, *, phase: str, status: str, message: str = ""
) -> OperationEvent:
    next_seq = (
        db.scalar(
            select(func.max(OperationEvent.sequence)).where(
                OperationEvent.operation_id == operation.id
            )
        )
        or 0
    ) + 1
    event = OperationEvent(
        id=str(uuid.uuid4()),
        operation_id=operation.id,
        sequence=next_seq,
        phase=phase[:64],
        status=status[:32],
        message=message[:500],
        created_at=utc_now(),
    )
    db.add(event)
    db.flush()
    return event


def transition(
    db: Session,
    operation: Operation,
    status: str,
    *,
    phase: str | None = None,
    error_code: str | None = None,
    error_message: str | None = None,
    message: str = "",
    force: bool = False,
) -> Operation:
    if status != operation.status:
        allowed = ALLOWED_TRANSITIONS.get(operation.status, set())
        if status not in allowed and not force:
            raise InvalidTransition(f"{operation.status} → {status} 非法")
        operation.status = status
    if phase is not None:
        operation.phase = phase[:64]
    if error_code is not None:
        operation.error_code = error_code[:64]
    if error_message is not None:
        operation.error_message = error_message[:1000]
    now = utc_now()
    if status in {"accepted", "running"} and not operation.started_at:
        operation.started_at = now
    if status in TERMINAL_STATUSES and not operation.finished_at:
        operation.finished_at = now
    db.add(operation)
    db.flush()
    append_event(
        db,
        operation,
        phase=operation.phase or status,
        status=status,
        message=message or error_message or status,
    )
    return operation


def record_progress(
    db: Session,
    operation: Operation,
    *,
    phase: str,
    status: str,
    message: str = "",
    error_code: str | None = None,
) -> Operation:
    """记录设备上报的阶段；只允许向终态或 running 推进。

    ``error_code``（v1.2 F1 W2-7）为可选结构化失败码：只有真正落到 ``failed`` 时才写库，
    用于 Node 进度路径上的旧 Node 降级（``NODE_PROVISION_UNSUPPORTED``）等场景 ——
    否则前端只能从自由文本里猜错误类型。
    """
    if operation.status in TERMINAL_STATUSES:
        # 幂等：终态后的重复进度不改变状态，但保留为审计事件
        append_event(db, operation, phase=phase, status=status,
                     message=f"[ignored-after-terminal] {message}")
        return operation
    if status in {"queued", "accepted"}:
        target = "accepted"
    elif status in {"running", "started"}:
        target = "running"
    elif status in {"succeeded", "ok", "online", "done"}:
        target = "succeeded"
    elif status in {"failed", "error"}:
        target = "failed"
    elif status in {"reconcile_required", "unknown"}:
        target = status
    else:
        target = operation.status
    if target != operation.status:
        allowed = ALLOWED_TRANSITIONS.get(operation.status, set())
        if target not in allowed:
            append_event(db, operation, phase=phase, status=status,
                         message=f"[ignored-transition {operation.status}->{target}] {message}")
            return operation
        operation.status = target
    operation.phase = phase[:64]
    now = utc_now()
    if target in {"accepted", "running"} and not operation.started_at:
        operation.started_at = now
    if target in TERMINAL_STATUSES and not operation.finished_at:
        operation.finished_at = now
    if target in {"failed", "reconcile_required", "unknown"} and message:
        operation.error_message = message[:1000]
    if error_code and target == "failed":
        # v1.2 F1 W2-7：结构化失败码只随真正的 failed 落库（进度事件保留原文）。
        operation.error_code = error_code[:64]
    db.add(operation)
    db.flush()
    append_event(db, operation, phase=phase, status=target, message=message or phase)
    return operation


def mark_unknown(db: Session, operation: Operation, reason: str) -> Operation:
    if operation.status in TERMINAL_STATUSES:
        return operation
    return transition(
        db, operation, "unknown", phase="unknown", error_code="OUTCOME_UNKNOWN",
        error_message=reason, message=f"结果不确定：{reason}",
    )


def mark_reconcile_required(db: Session, operation: Operation, reason: str) -> Operation:
    if operation.status in TERMINAL_STATUSES:
        return operation
    return transition(
        db, operation, "reconcile_required", phase="reconcile_required",
        error_code="RECONCILE_REQUIRED", error_message=reason,
        message=f"需要对账：{reason}",
    )


def request_params(operation: Operation) -> dict[str, Any]:
    try:
        return json.loads(operation.request_json or "{}")
    except ValueError:
        return {}


def result_payload(operation: Operation) -> dict[str, Any] | None:
    """设备上报的最终结果（C-04：卷保留、前后镜像等），供详情页与审计查看。"""
    if not operation.result_json:
        return None
    try:
        payload = json.loads(operation.result_json)
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


def record_result(db: Session, operation: Operation, details: dict[str, Any]) -> Operation:
    operation.result_json = json.dumps(details, ensure_ascii=False, default=str)[:8000]
    db.add(operation)
    db.flush()
    return operation


def serialize(db: Session, operation: Operation, *, include_events: bool = True) -> dict[str, Any]:
    events: list[dict[str, Any]] = []
    if include_events:
        rows = db.scalars(
            select(OperationEvent)
            .where(OperationEvent.operation_id == operation.id)
            .order_by(OperationEvent.sequence)
        ).all()
        events = [
            {
                "id": row.id,
                "sequence": row.sequence,
                "phase": row.phase,
                "status": row.status,
                "message": row.message,
                "created_at": row.created_at,
            }
            for row in rows
        ]
    return {
        "id": operation.id,
        "runtime_id": operation.runtime_id,
        "node_id": operation.node_id,
        "operation_type": operation.operation_type,
        "status": operation.status,
        "phase": operation.phase,
        "requested_by": operation.requested_by,
        "error_code": operation.error_code,
        "error_message": operation.error_message,
        "created_at": operation.created_at,
        "started_at": operation.started_at,
        "finished_at": operation.finished_at,
        "params": request_params(operation),
        "result": result_payload(operation),
        "events": events,
    }


def update_request_params(db: Session, operation: Operation, **updates: Any) -> Operation:
    """就地补充 Operation 的 ``request_json``（只增不改语义，用于**落定后**才可确定的目标）。

    DEF-006R：``config_rollback`` 的 ``target_version_id`` 允许为空（= 回滚到 last_good），
    真正的目标只有 ``config_service.rollback_runtime`` 解析完才知道。这里把解析结果写回
    操作参数，让「操作参数」与「实际指针」一致，后续按版本号匹配才不会再落空。
    """
    params = request_params(operation)
    for key, value in updates.items():
        if value is None:
            params.pop(key, None)
        else:
            params[key] = value
    operation.request_json = json.dumps(params, ensure_ascii=False, default=str)
    db.add(operation)
    db.flush()
    return operation


#: 配置类操作里承载「目标版本」的参数键。``config_apply`` 用 ``config_version_id``，
#: ``config_rollback`` 历史上只写 ``target_version_id``（DEF-006R 的匹配失败根因），
#: 修复后两者都会写，但匹配必须两种键都认，才能兼容存量数据。
CONFIG_VERSION_PARAM_KEYS = ("config_version_id", "target_version_id")


def operation_version_ids(row: Operation) -> set[str]:
    """操作声明的目标版本集合（去空值）。"""
    params = request_params(row)
    return {
        str(params.get(key))
        for key in CONFIG_VERSION_PARAM_KEYS
        if params.get(key)
    }


def config_operation_for(
    db: Session, runtime_id: str, version_id: str, *, types: tuple[str, ...] = ("config_apply",)
) -> Operation | None:
    rows = db.scalars(
        select(Operation)
        .where(
            Operation.runtime_id == runtime_id,
            Operation.operation_type.in_(types),
            Operation.status.notin_(list(TERMINAL_STATUSES)),
        )
        .order_by(Operation.created_at.desc())
    ).all()
    for row in rows:
        if version_id in operation_version_ids(row):
            return row
    return None


def finish_config_operation(
    db: Session, runtime_id: str, version_id: str, *, ok: bool, error_code: str | None = None,
    message: str = "",
) -> Operation | None:
    operation = config_operation_for(
        db, runtime_id, version_id, types=("config_apply", "config_rollback")
    )
    if operation is None:
        return None
    if ok:
        return transition(
            db, operation, "succeeded", phase="applied", message=message or "配置已应用"
        )
    return transition(
        db, operation, "failed", phase="failed", error_code=error_code or "CONFIG_APPLY_FAILED",
        error_message=message, message=message or "配置应用失败",
    )


def pending_for_device(db: Session, *, runtime_id: str | None = None,
                       node_id: str | None = None) -> list[Operation]:
    query = select(Operation).where(Operation.status.in_(["queued", "accepted", "running"]))
    if runtime_id:
        query = query.where(Operation.runtime_id == runtime_id)
    if node_id:
        query = query.where(Operation.node_id == node_id)
    return list(db.scalars(query.order_by(Operation.created_at)).all())
