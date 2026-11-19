"""Node / Runtime 注册与管理路由（CM-001~005 的 M1 部分，需求 §7.3）。"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Query, Request
from sqlalchemy.orm import Session

from console.api.deps import DbSession, PrincipalDep, client_ip, request_id
from console.api.errors import ApiError
from console.api.responses import ok, page
from console.api.schemas import (
    AuditEventOut,
    DataEnvelope,
    EnrollmentOut,
    NodeCreate,
    NodeOut,
    PageEnvelope,
    RuntimeCreate,
    RuntimeLogOut,
    RuntimeOut,
)
from console.db.models import (
    AuditEvent,
    ConfigVersion,
    Node,
    Operation,
    OperationEvent,
    Runtime,
    RuntimeGroupMember,
    TestRun,
)
from console.security.rbac import resolve_node_scope_chain, resolve_runtime_scope_chain
from console.services import runtime_service
from console.services.audit_service import record_audit
from shared.protocols.roles import SCOPE_RUNTIME, Permission

router = APIRouter(tags=["fleet"])


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _json_list(raw: str | None) -> list[str]:
    """``*_json`` 列是 TEXT 存储的 JSON 数组；坏值按空集处理，不让 DTO 组装失败。"""
    if not raw:
        return []
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return [str(item) for item in value] if isinstance(value, list) else []


def _node_dict(node: Node, db: Session) -> dict:
    """M-11 / UI-04：补充能力集与承载的 Runtime（``capabilities`` 早已在库内，仅未出参）。"""
    runtime_ids = [
        row[0]
        for row in db.query(Runtime.id).filter(Runtime.node_id == node.id).order_by(Runtime.id)
    ]
    return NodeOut.model_validate(node).model_dump() | {
        "capabilities": _json_list(node.capabilities_json),
        "runtime_count": len(runtime_ids),
        "runtime_ids": runtime_ids,
    }


#: 非终态 Operation：这些状态的任务仍在设备上"在途"，重启会造成中断（UI-04 安全提示）。
_OPEN_OPERATION_STATUSES = ("queued", "accepted", "running", "unknown", "reconcile_required")
#: 非终态 TestRun。
_OPEN_TEST_STATUSES = ("queued", "running")


def _runtime_dict(runtime: Runtime, db: Session) -> dict:
    """M-11 / UI-04/06：补齐能力集、分组、生效配置摘要与在途任务数。

    ``in_flight_tasks`` 是"重启/升级前必须确认"的安全信息（前端 C-02 的根因），
    因此按「非终态 Operation + 非终态 TestRun」实时统计，不做缓存。
    """
    group_ids = [
        row[0]
        for row in db.query(RuntimeGroupMember.group_id)
        .filter(RuntimeGroupMember.runtime_id == runtime.id)
        .order_by(RuntimeGroupMember.group_id)
    ]
    desired = (
        db.get(ConfigVersion, runtime.desired_version_id) if runtime.desired_version_id else None
    )
    if desired is None:
        config_status = "unmanaged"
    elif runtime.effective_config_sha256 == desired.body_sha256:
        config_status = "applied"
    elif desired.apply_status == "failed":
        config_status = "failed"
    else:
        config_status = "pending"
    open_operations = (
        db.query(Operation.id)
        .filter(Operation.runtime_id == runtime.id, Operation.status.in_(_OPEN_OPERATION_STATUSES))
        .count()
    )
    open_tests = (
        db.query(TestRun.id)
        .filter(TestRun.runtime_id == runtime.id, TestRun.status.in_(_OPEN_TEST_STATUSES))
        .count()
    )
    return RuntimeOut.model_validate(runtime).model_dump() | {
        "capabilities": _json_list(runtime.capabilities_json),
        "group_ids": group_ids,
        "effective_config_sha256": runtime.effective_config_sha256,
        "config_status": config_status,
        "in_flight_tasks": open_operations + open_tests,
    }


# 结构性 scope 过滤统一由 console.security.rbac 提供（B-02），
# 路由只负责应用，避免「逐端点手写」导致的列表/详情结论不一致。
from console.security.rbac import visible_node_ids, visible_runtime_ids  # noqa: E402


# --- nodes ---
@router.get("/nodes", response_model=PageEnvelope[NodeOut], summary="Node 列表")
def list_nodes(
    request: Request,
    db: DbSession,
    principal: PrincipalDep,
    page_no: int = Query(1, alias="page", ge=1),
    page_size: int = Query(20, ge=1, le=100),
):
    principal.require(Permission.NODES_READ)
    query = db.query(Node)
    allowed = visible_node_ids(db, principal)
    if allowed is not None:
        query = query.filter(Node.id.in_(allowed or ["__none__"]))
    query = query.order_by(Node.created_at)
    total = query.count()
    items = query.offset((page_no - 1) * page_size).limit(page_size).all()
    return page(request, [_node_dict(n, db) for n in items], total=total,
                page_no=page_no, page_size=page_size)


@router.post("/nodes", response_model=DataEnvelope[NodeOut], status_code=201, summary="预登记 Node")
def create_node(payload: NodeCreate, request: Request, db: DbSession, principal: PrincipalDep):
    principal.require_global(Permission.NODES_WRITE)
    if db.query(Node).filter(Node.name == payload.name).first() is not None:
        raise ApiError(409, "NODE_NAME_TAKEN", "Node 名称已存在")
    now = utc_now()
    node = Node(
        id=str(uuid.uuid4()),
        name=payload.name,
        host_label=payload.host_label,
        status="pending",
        version="",
        protocol_version="",
        capabilities_json="[]",
        created_at=now,
        updated_at=now,
    )
    db.add(node)
    db.flush()
    record_audit(
        db, action="node.create", target_type="node", target_id=node.id, outcome="success",
        actor_id=principal.user_id, request_id=request_id(request) or None,
        ip_address=client_ip(request) or None, after={"name": node.name},
    )
    return ok(request, _node_dict(node, db))


@router.get("/nodes/{node_id}", response_model=DataEnvelope[NodeOut], summary="Node 状态")
def get_node(node_id: str, request: Request, db: DbSession, principal: PrincipalDep):
    principal.require(Permission.NODES_READ)
    node = db.get(Node, node_id)
    if node is None:
        raise ApiError(404, "NODE_NOT_FOUND", "Node 不存在")
    principal.require_scoped(Permission.NODES_READ, resolve_node_scope_chain(db, node_id))
    return ok(request, _node_dict(node, db))


# --- runtimes ---
@router.get("/runtimes", response_model=PageEnvelope[RuntimeOut], summary="Runtime 列表")
def list_runtimes(
    request: Request,
    db: DbSession,
    principal: PrincipalDep,
    page_no: int = Query(1, alias="page", ge=1),
    page_size: int = Query(20, ge=1, le=100),
):
    principal.require(Permission.RUNTIMES_READ)
    query = db.query(Runtime)
    allowed = visible_runtime_ids(db, principal)
    if allowed is not None:
        query = query.filter(Runtime.id.in_(allowed or ["__none__"]))
    total = query.count()
    items = query.order_by(Runtime.created_at).offset((page_no - 1) * page_size).limit(page_size).all()
    return page(request, [_runtime_dict(r, db) for r in items], total=total,
                page_no=page_no, page_size=page_size)


@router.post("/runtimes", response_model=DataEnvelope[RuntimeOut], status_code=201,
             summary="预登记 Runtime")
def create_runtime(
    payload: RuntimeCreate, request: Request, db: DbSession, principal: PrincipalDep
):
    principal.require_global(Permission.RUNTIMES_WRITE)
    if payload.node_id and db.get(Node, payload.node_id) is None:
        raise ApiError(400, "NODE_NOT_FOUND", "指定的 Node 不存在")
    if db.query(Runtime).filter(Runtime.name == payload.name).first() is not None:
        raise ApiError(409, "RUNTIME_NAME_TAKEN", "Runtime 名称已存在")
    now = utc_now()
    runtime = Runtime(
        id=str(uuid.uuid4()),
        node_id=payload.node_id,
        name=payload.name,
        status="pending",
        runtime_version="",
        protocol_version="",
        capabilities_json="[]",
        created_at=now,
        updated_at=now,
    )
    db.add(runtime)
    db.flush()
    record_audit(
        db, action="runtime.create", target_type="runtime", target_id=runtime.id,
        outcome="success", actor_id=principal.user_id,
        request_id=request_id(request) or None, ip_address=client_ip(request) or None,
        after={"name": runtime.name, "node_id": runtime.node_id},
    )
    return ok(request, _runtime_dict(runtime, db))


@router.get("/runtimes/{runtime_id}", response_model=DataEnvelope[RuntimeOut], summary="Runtime 详情")
def get_runtime(runtime_id: str, request: Request, db: DbSession, principal: PrincipalDep):
    principal.require(Permission.RUNTIMES_READ)
    runtime = db.get(Runtime, runtime_id)
    if runtime is None:
        raise ApiError(404, "RUNTIME_NOT_FOUND", "Runtime 不存在")
    principal.require_scoped(Permission.RUNTIMES_READ, resolve_runtime_scope_chain(db, runtime_id))
    return ok(request, _runtime_dict(runtime, db))


@router.get("/runtimes/{runtime_id}/logs", response_model=PageEnvelope[RuntimeLogOut],
            summary="Runtime 日志/事件摘要")
def runtime_logs(
    runtime_id: str,
    request: Request,
    db: DbSession,
    principal: PrincipalDep,
    limit: int = Query(50, ge=1, le=200),
    before: str | None = Query(None, max_length=40, description="只返回该时间点之前的事件"),
    level: str | None = Query(None, pattern="^(debug|info|warn|error)$"),
):
    """M-08 / UI-16：Runtime 的脱敏日志摘要。

    数据来源只有**已持久化的事件表**——``fa_audit_events``（按 target=runtime 命中）与
    ``fa_operation_events``（该 Runtime 的 Operation 阶段流转）；不读取设备文件、
    不返回请求正文、配置内容或任何凭据。若后续接入真实 stdout 采集，同结构扩展即可。
    """
    principal.require(Permission.RUNTIMES_READ)
    runtime = db.get(Runtime, runtime_id)
    if runtime is None:
        raise ApiError(404, "RUNTIME_NOT_FOUND", "Runtime 不存在")
    principal.require_scoped(Permission.RUNTIMES_READ, resolve_runtime_scope_chain(db, runtime_id))

    entries: list[dict] = []
    audit_query = db.query(AuditEvent).filter(
        AuditEvent.target_type == "runtime", AuditEvent.target_id == runtime_id
    )
    if before:
        audit_query = audit_query.filter(AuditEvent.created_at < before)
    for event in audit_query.order_by(AuditEvent.created_at.desc()).limit(limit).all():
        entries.append(
            {
                "ts": event.created_at,
                "level": "error" if event.outcome in {"failure", "denied"} else "info",
                # 只拼接动作与结果，绝不回显 detail_json（可能含路径/配置摘要）
                "message": f"{event.action} -> {event.outcome}",
                "runtime_id": runtime_id,
                "source": "audit",
                "operation_id": None,
            }
        )
    operation_query = (
        db.query(OperationEvent, Operation.id)
        .join(Operation, Operation.id == OperationEvent.operation_id)
        .filter(Operation.runtime_id == runtime_id)
    )
    if before:
        operation_query = operation_query.filter(OperationEvent.created_at < before)
    for event, operation_id in (
        operation_query.order_by(OperationEvent.created_at.desc()).limit(limit).all()
    ):
        entries.append(
            {
                "ts": event.created_at,
                "level": "error" if event.status in {"failed", "timed_out", "unknown"} else "info",
                "message": f"{event.phase}/{event.status}: {event.message or ''}".strip(),
                "runtime_id": runtime_id,
                "source": "operation",
                "operation_id": operation_id,
            }
        )
    entries.sort(key=lambda item: item["ts"], reverse=True)
    if level:
        entries = [item for item in entries if item["level"] == level]
    entries = entries[:limit]
    payload = [RuntimeLogOut(**entry).model_dump() for entry in entries]
    # 事件流不做全量 count（会与 before/limit 语义冲突），total 即本页条数。
    return page(request, payload, total=len(payload), page_no=1, page_size=len(payload) or limit)


@router.delete("/runtimes/{runtime_id}", response_model=DataEnvelope[RuntimeOut], summary="注销 Runtime")
def revoke_runtime(runtime_id: str, request: Request, db: DbSession, principal: PrincipalDep):
    principal.require(Permission.RUNTIMES_WRITE)
    runtime = db.get(Runtime, runtime_id)
    if runtime is None:
        raise ApiError(404, "RUNTIME_NOT_FOUND", "Runtime 不存在")
    principal.require_scoped(Permission.RUNTIMES_WRITE, resolve_runtime_scope_chain(db, runtime_id))
    now = utc_now()
    runtime.status = "revoked"
    runtime.updated_at = now
    db.add(runtime)
    # CM-007：注销后撤销全部有效凭证与未使用注册令牌，不能再接入
    from console.db.models import DeviceCredential, EnrollmentToken

    credentials = db.query(DeviceCredential).filter(
        DeviceCredential.device_type == "runtime",
        DeviceCredential.device_id == runtime_id,
        DeviceCredential.status.in_(["active", "rotating"]),
    ).all()
    for credential in credentials:
        credential.status = "revoked"
        credential.revoked_at = now
        db.add(credential)
    tokens = db.query(EnrollmentToken).filter(
        EnrollmentToken.device_type == "runtime",
        EnrollmentToken.target_id == runtime_id,
        EnrollmentToken.revoked_at.is_(None),
    ).all()
    for token in tokens:
        token.revoked_at = now
        db.add(token)
    db.flush()
    record_audit(
        db, action="runtime.revoke", target_type="runtime", target_id=runtime.id,
        outcome="success", actor_id=principal.user_id,
        request_id=request_id(request) or None, ip_address=client_ip(request) or None,
        detail={"revoked_credentials": len(credentials), "revoked_enrollment_tokens": len(tokens)},
    )
    return ok(request, _runtime_dict(runtime, db))


@router.post(
    "/nodes/{node_id}/enrollment",
    response_model=DataEnvelope[EnrollmentOut],
    status_code=201,
    summary="签发 Node 一次性注册凭证",
)
def issue_node_enrollment(
    node_id: str,
    request: Request,
    db: DbSession,
    principal: PrincipalDep,
    ttl_seconds: int = Query(3600, ge=60, le=86400),
):
    principal.require_global(Permission.NODES_WRITE)
    node = db.get(Node, node_id)
    if node is None:
        raise ApiError(404, "NODE_NOT_FOUND", "Node 不存在")
    issued = runtime_service.issue_enrollment_token(
        db,
        device_type="node",
        target_id=node_id,
        ttl_seconds=ttl_seconds,
        created_by=principal.user_id,
    )
    record_audit(
        db, action="node.enrollment.issue", target_type="node", target_id=node_id,
        outcome="success", actor_id=principal.user_id,
        request_id=request_id(request) or None, ip_address=client_ip(request) or None,
        detail={"token_id": issued.token_id, "expires_at": issued.expires_at,
                "ttl_seconds": ttl_seconds},
    )
    return ok(
        request,
        {
            "token_id": issued.token_id,
            "enrollment_token": issued.raw_token,
            "expires_at": issued.expires_at,
            "device_type": "node",
            "target_id": node_id,
        },
    )


@router.post(
    "/runtimes/{runtime_id}/enrollment",
    response_model=DataEnvelope[EnrollmentOut],
    status_code=201,
    summary="签发一次性注册凭证",
)
def issue_enrollment(
    runtime_id: str,
    request: Request,
    db: DbSession,
    principal: PrincipalDep,
    ttl_seconds: int = Query(3600, ge=60, le=86400),
):
    principal.require(Permission.RUNTIMES_WRITE)
    runtime = db.get(Runtime, runtime_id)
    if runtime is None:
        raise ApiError(404, "RUNTIME_NOT_FOUND", "Runtime 不存在")
    principal.require_scoped(Permission.RUNTIMES_WRITE, resolve_runtime_scope_chain(db, runtime_id))
    if runtime.status == "revoked":
        raise ApiError(409, "RUNTIME_REVOKED", "Runtime 已注销；重新接入需重新授权注册")
    issued = runtime_service.issue_enrollment_token(
        db,
        device_type="runtime",
        target_id=runtime_id,
        ttl_seconds=ttl_seconds,
        created_by=principal.user_id,
    )
    record_audit(
        db, action="runtime.enrollment.issue", target_type="runtime", target_id=runtime_id,
        outcome="success", actor_id=principal.user_id,
        request_id=request_id(request) or None, ip_address=client_ip(request) or None,
        detail={"token_id": issued.token_id, "expires_at": issued.expires_at,
                "ttl_seconds": ttl_seconds},
    )
    return ok(
        request,
        {
            "token_id": issued.token_id,
            "enrollment_token": issued.raw_token,
            "expires_at": issued.expires_at,
            "device_type": "runtime",
            "target_id": runtime_id,
        },
    )
