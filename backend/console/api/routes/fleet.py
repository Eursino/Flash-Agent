"""Node / Runtime 注册与管理路由（CM-001~005 的 M1 部分，需求 §7.3）。"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Query, Request
from sqlalchemy import func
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


def _nodes_payload(nodes: list[Node], db: Session) -> list[dict]:
    """M-11 / UI-04 批量版（N-08）：一次查询取回所有 Node 承载的 Runtime。

    ``capabilities`` 早已在库内，只是此前未出参；``runtime_ids`` 供 UI 展示与跳转。
    """
    if not nodes:
        return []
    node_ids = [node.id for node in nodes]
    rows = (
        db.query(Runtime.id, Runtime.node_id)
        .filter(Runtime.node_id.in_(node_ids))
        .order_by(Runtime.id)
        .all()
    )
    runtime_ids_by_node: dict[str, list[str]] = {}
    for runtime_id, node_id in rows:
        runtime_ids_by_node.setdefault(node_id, []).append(runtime_id)
    payload: list[dict] = []
    for node in nodes:
        runtime_ids = runtime_ids_by_node.get(node.id, [])
        payload.append(
            NodeOut.model_validate(node).model_dump()
            | {
                "capabilities": _json_list(node.capabilities_json),
                "runtime_count": len(runtime_ids),
                "runtime_ids": runtime_ids,
            }
        )
    return payload


def _node_dict(node: Node, db: Session) -> dict:
    """单对象包装（详情/创建路径），复用批量实现保证列表与详情字段一致。"""
    return _nodes_payload([node], db)[0]


#: 非终态 Operation：这些状态的任务仍在设备上"在途"，重启会造成中断（UI-04 安全提示）。
_OPEN_OPERATION_STATUSES = ("queued", "accepted", "running", "unknown", "reconcile_required")
#: 非终态 TestRun。
_OPEN_TEST_STATUSES = ("queued", "running")


def _runtimes_payload(runtimes: list[Runtime], db: Session) -> list[dict]:
    """M-11 / UI-04/06 批量版（N-08）：固定 5 次聚合查询，与页大小无关。

    旧实现每行 5 次查询（``page_size=100`` ⇒ 500+ 次），SQLite 本地尚可，但属可预期扩展瓶颈。
    ``in_flight_tasks`` 仍是实时统计（重启前必须确认的安全信息），只是改为一次分组计数。
    """
    if not runtimes:
        return []
    runtime_ids = [runtime.id for runtime in runtimes]

    group_rows = (
        db.query(RuntimeGroupMember.runtime_id, RuntimeGroupMember.group_id)
        .filter(RuntimeGroupMember.runtime_id.in_(runtime_ids))
        .order_by(RuntimeGroupMember.group_id)
        .all()
    )
    group_ids_by_runtime: dict[str, list[str]] = {}
    for runtime_id, group_id in group_rows:
        group_ids_by_runtime.setdefault(runtime_id, []).append(group_id)

    version_ids = {runtime.desired_version_id for runtime in runtimes if runtime.desired_version_id}
    versions: dict[str, ConfigVersion] = {}
    if version_ids:
        versions = {
            version.id: version
            for version in db.query(ConfigVersion).filter(ConfigVersion.id.in_(version_ids)).all()
        }

    operation_counts = dict(
        db.query(Operation.runtime_id, func.count(Operation.id))
        .filter(
            Operation.runtime_id.in_(runtime_ids),
            Operation.status.in_(_OPEN_OPERATION_STATUSES),
        )
        .group_by(Operation.runtime_id)
        .all()
    )
    test_counts = dict(
        db.query(TestRun.runtime_id, func.count(TestRun.id))
        .filter(
            TestRun.runtime_id.in_(runtime_ids),
            TestRun.status.in_(_OPEN_TEST_STATUSES),
        )
        .group_by(TestRun.runtime_id)
        .all()
    )

    payload: list[dict] = []
    for runtime in runtimes:
        desired = versions.get(runtime.desired_version_id) if runtime.desired_version_id else None
        # DEF-013（口径统一）：「是否已应用期望版本」以**版本指针**为锚 ——
        # ``applied_version_id == desired_version_id`` 与 Runtime 在 HELLO/心跳里上报的
        # applied_version_id 同源，也正是 ``reconcile_view.has_drift`` /
        # ``effective_config_detail.in_sync`` 的指针判定口径。
        #
        # 旧实现拿 ``runtime.effective_config_sha256``（设备**有效配置**哈希：三级继承
        # 合并 + ``channels`` 运行态资源）直接比 ``desired.body_sha256``（**版本 body
        # 快照**哈希）：只要存在通道就永远不等，fleet 列表恒 ``pending``，而同口径的
        # drift 扫描（``applied_hash_mismatch``/``effective_changed_since_apply``）与
        # ``in_sync`` 都已经是 false —— 两个结论互相矛盾（DEF-013 实测）。
        #
        # 内容级一致性（哈希不符 = 内容漂移）仍由 drift 扫描单列，不在列表状态里重复
        # 判定：它是「内容是否与你以为的一致」，与「这个版本应用了没有」是两个问题，
        # 混在一起既不准也不便宜（列表里逐台重算三级合并会回到 N+1）。
        applied = bool(
            desired is not None
            and runtime.applied_version_id
            and runtime.applied_version_id == desired.id
        )
        if desired is None:
            config_status = "unmanaged"
        elif applied:
            config_status = "applied"
        elif desired.apply_status == "failed":
            config_status = "failed"
        else:
            config_status = "pending"
        payload.append(
            RuntimeOut.model_validate(runtime).model_dump()
            | {
                "capabilities": _json_list(runtime.capabilities_json),
                "group_ids": group_ids_by_runtime.get(runtime.id, []),
                "effective_config_sha256": runtime.effective_config_sha256,
                "config_status": config_status,
                "in_flight_tasks": operation_counts.get(runtime.id, 0)
                + test_counts.get(runtime.id, 0),
            }
        )
    return payload


def _runtime_dict(runtime: Runtime, db: Session) -> dict:
    """单对象包装（详情/创建路径）。"""
    return _runtimes_payload([runtime], db)[0]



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
    return page(request, _nodes_payload(items, db), total=total,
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
    return page(request, _runtimes_payload(items, db), total=total,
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
