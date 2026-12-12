"""设备侧注册端点（一次性 Token，公开但受令牌约束，需求 §7.3 / RT-002）。

- 这些端点不使用用户会话 Cookie，改为校验一次性 Enrollment Token；
- 明文 Token / 设备凭证绝不出现在 URL、日志或 WebSocket Query String。
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Request

from console.api.deps import DbSession, client_ip, request_id
from console.api.errors import ApiError
from console.api.responses import ok
from console.api.schemas import (
    DataEnvelope,
    DeviceCredentialOut,
    DeviceRotationRequest,
    EnrollmentRequest,
    NodeEnrollmentRequest,
    NodeOut,
    RuntimeRegistrationOut,
    RuntimeOut,
)
from console.db.models import Node
from console.services import node_telemetry_service, runtime_service
from console.services.audit_service import record_audit

router = APIRouter(tags=["enrollment"])


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


@router.post(
    "/enroll/runtime",
    response_model=DataEnvelope[RuntimeRegistrationOut],
    status_code=201,
    summary="Runtime 首次注册（一次性令牌）",
)
def enroll_runtime(payload: EnrollmentRequest, request: Request, db: DbSession):
    enrollment = runtime_service.consume_enrollment_token(
        db, payload.enrollment_token, device_type="runtime"
    )
    if payload.node_id and db.get(Node, payload.node_id) is None:
        raise ApiError(400, "NODE_NOT_FOUND", "指定的 Node 不存在")
    # 预登记的 Runtime 直接绑定注册信息；未预登记的按令牌目标 ID 新建
    runtime, credential = runtime_service.register_runtime(
        db,
        enrollment=enrollment,
        runtime_name=payload.runtime_name,
        node_id=payload.node_id,
        runtime_version=payload.runtime_version,
        protocol_version=payload.protocol_version,
        capabilities=payload.capabilities,
    )
    if runtime.status == "revoked":
        raise ApiError(403, "RUNTIME_REVOKED", "Runtime 已注销，需重新授权注册")
    runtime.status = "online"
    runtime.last_seen_at = utc_now()
    db.add(runtime)
    db.flush()
    # 首次上线：确保有一个可用的公司默认配置作为 desired（CFG-001）
    from console.services import config_service

    config_service.ensure_runtime_desired(db, runtime.id)
    record_audit(
        db, action="runtime.enroll", target_type="runtime", target_id=runtime.id,
        outcome="success", actor_type="runtime",
        request_id=request_id(request) or None, ip_address=client_ip(request) or None,
        # SEC-005：注册 = 未注册 → 上线（凭据首次签发）。无更早的本地状态可用，
        # 旧值取「未注册」这一明确语义快照（口径见 docs/security/audit_before_after.md）。
        before={"enrolled": False, "enrollment_token_id": enrollment.id},
        after={
            "runtime_id": runtime.id,
            "name": runtime.name,
            "node_id": runtime.node_id,
            "status": runtime.status,
            "credential_id": credential.credential_id,
        },
        detail={"name": runtime.name, "node_id": runtime.node_id},
    )
    return ok(
        request,
        {
            "runtime": RuntimeOut.model_validate(runtime).model_dump(),
            "device_credential": DeviceCredentialOut(
                credential_id=credential.credential_id,
                device_credential=credential.raw_credential,
                expires_at=credential.expires_at,
            ).model_dump(),
        },
    )


@router.post(
    "/enroll/node",
    response_model=DataEnvelope[dict],
    status_code=201,
    summary="Node 首次注册（一次性令牌）",
)
def enroll_node(payload: NodeEnrollmentRequest, request: Request, db: DbSession):
    enrollment = runtime_service.consume_enrollment_token(
        db, payload.enrollment_token, device_type="node"
    )
    node = db.get(Node, enrollment.target_id)
    if node is None:
        raise ApiError(404, "NODE_NOT_FOUND", "预登记的 Node 不存在")
    if node.status == "revoked":
        raise ApiError(409, "NODE_REVOKED", "Node 已注销")
    node.name = payload.name
    node.host_label = payload.host_label
    node.version = payload.version[:64]
    node.protocol_version = payload.protocol_version[:32]
    node.capabilities_json = json.dumps(payload.capabilities, ensure_ascii=False)
    # v1.2 OBS N1：注册即采集 Docker 后端 TLS 摘要（形状由服务层收敛，非法值不落库）
    tls_summary = node_telemetry_service.store_docker_tls(node, payload.docker_tls)
    before_state = {
        "status": node.status,
        "version": node.version,
        "enrolled": False,
    }
    node.status = "online"
    node.last_seen_at = utc_now()
    node.updated_at = utc_now()
    db.add(node)
    db.flush()
    credential = runtime_service.issue_device_credential(
        db, device_type="node", device_id=node.id
    )
    record_audit(
        db, action="node.enroll", target_type="node", target_id=node.id,
        outcome="success", actor_type="node",
        request_id=request_id(request) or None, ip_address=client_ip(request) or None,
        # SEC-005：Node 注册 = 预登记态 → 上线态（含新设备凭证）。
        before=before_state,
        after={
            "status": node.status,
            "version": node.version,
            "credential_id": credential.credential_id,
            "enrolled": True,
            "capabilities": payload.capabilities[:32],
            "docker_tls_state": (tls_summary or {}).get("state"),
        },
        detail={"name": node.name, "docker_tls_state": (tls_summary or {}).get("state")},
    )
    return ok(
        request,
        {
            "node": NodeOut.model_validate(node).model_dump()
            | {"capabilities": list(payload.capabilities)[:32]}
            | node_telemetry_service.node_docker_tls_view(node),
            "device_credential": DeviceCredentialOut(
                credential_id=credential.credential_id,
                device_credential=credential.raw_credential,
                expires_at=credential.expires_at,
            ).model_dump(),
        },
    )


@router.post(
    "/devices/rotate",
    response_model=DataEnvelope[DeviceCredentialOut],
    summary="设备凭证轮换",
)
def rotate_device(payload: DeviceRotationRequest, request: Request, db: DbSession):
    credential = runtime_service.rotate_device_credential(
        db,
        raw_credential=payload.device_credential,
        device_type=payload.device_type,
    )
    record_audit(
        db, action="device.credential.rotate", target_type=payload.device_type,
        target_id=credential.credential_id, outcome="success", actor_type="system",
        request_id=request_id(request) or None, ip_address=client_ip(request) or None,
        # SEC-005：轮换 = 旧凭证作废 → 新凭证生效（明文凭据永不进审计）。
        before={"credential_status": "active", "rotated": False},
        after={
            "credential_status": "active",
            "rotated": True,
            "credential_id": credential.credential_id,
            "expires_at": credential.expires_at,
        },
    )
    return ok(
        request,
        DeviceCredentialOut(
            credential_id=credential.credential_id,
            device_credential=credential.raw_credential,
            expires_at=credential.expires_at,
        ).model_dump(),
    )
