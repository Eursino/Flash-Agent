"""Node / Runtime 注册与管理路由（CM-001~005 的 M1 部分，需求 §7.3）。"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Query, Request

from console.api.deps import DbSession, PrincipalDep, client_ip, request_id
from console.api.errors import ApiError
from console.api.responses import ok, page
from console.api.schemas import (
    DataEnvelope,
    EnrollmentOut,
    NodeCreate,
    NodeOut,
    PageEnvelope,
    RuntimeCreate,
    RuntimeOut,
)
from console.db.models import Node, Runtime
from console.security.rbac import resolve_node_scope_chain, resolve_runtime_scope_chain
from console.services import runtime_service
from console.services.audit_service import record_audit
from shared.protocols.roles import SCOPE_RUNTIME, Permission

router = APIRouter(tags=["fleet"])


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _node_dict(node: Node) -> dict:
    return NodeOut.model_validate(node).model_dump()


def _runtime_dict(runtime: Runtime) -> dict:
    return RuntimeOut.model_validate(runtime).model_dump()


def visible_runtime_ids(db, principal) -> list[str] | None:  # noqa: ANN001
    """返回主体可见的 runtime id 列表；None 表示全局可见。"""
    if principal.has_global_permission(Permission.RUNTIMES_READ):
        return None
    from console.db.models import RuntimeGroupMember

    allowed: set[str] = set()
    for grant in principal.grants:
        if grant.scope_type == SCOPE_RUNTIME:
            allowed.add(grant.scope_id)
        elif grant.scope_type == "runtime_group":
            group_runtimes = db.query(RuntimeGroupMember.runtime_id).filter(
                RuntimeGroupMember.group_id == grant.scope_id
            )
            allowed |= {row[0] for row in group_runtimes}
    return sorted(allowed)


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
    query = db.query(Node).order_by(Node.created_at)
    total = query.count()
    items = query.offset((page_no - 1) * page_size).limit(page_size).all()
    return page(request, [_node_dict(n) for n in items], total=total,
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
    return ok(request, _node_dict(node))


@router.get("/nodes/{node_id}", response_model=DataEnvelope[NodeOut], summary="Node 状态")
def get_node(node_id: str, request: Request, db: DbSession, principal: PrincipalDep):
    principal.require(Permission.NODES_READ)
    node = db.get(Node, node_id)
    if node is None:
        raise ApiError(404, "NODE_NOT_FOUND", "Node 不存在")
    principal.require_scoped(Permission.NODES_READ, resolve_node_scope_chain(db, node_id))
    return ok(request, _node_dict(node))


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
    return page(request, [_runtime_dict(r) for r in items], total=total,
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
    return ok(request, _runtime_dict(runtime))


@router.get("/runtimes/{runtime_id}", response_model=DataEnvelope[RuntimeOut], summary="Runtime 详情")
def get_runtime(runtime_id: str, request: Request, db: DbSession, principal: PrincipalDep):
    principal.require(Permission.RUNTIMES_READ)
    runtime = db.get(Runtime, runtime_id)
    if runtime is None:
        raise ApiError(404, "RUNTIME_NOT_FOUND", "Runtime 不存在")
    principal.require_scoped(Permission.RUNTIMES_READ, resolve_runtime_scope_chain(db, runtime_id))
    return ok(request, _runtime_dict(runtime))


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
    return ok(request, _runtime_dict(runtime))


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
