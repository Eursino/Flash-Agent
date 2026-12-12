"""F1（v1.2 W2-5）：Console 侧的 Runtime 自动 provisioning 服务层。

职责边界（设计 ``docs/design/v1.2/01_node_provisioning.md`` §4.2/§4.3/§6.2）：

1. **请求校验**：body 只允许 ``image`` / ``timeout_seconds`` / ``idempotency_key``，
   未知键 400 ``PROVISION_PARAMS_INVALID``；镜像走 ``shared.protocols.images.validate_image``
   （禁 latest / 裸引用），失败 400 ``PROVISION_IMAGE_REJECTED``。
2. **Node 前置闸**：Node 必须存在（400 ``NODE_NOT_FOUND``）、在线（400 ``NODE_NOT_ONLINE``）、
   声明 ``container_provision`` 能力（旧 Node → 400 ``NODE_PROVISION_UNSUPPORTED``）、
   未达容量（409 ``PROVISION_CAPACITY_EXCEEDED``）。
3. **provision 段组装**：容器名/卷名只从 ``shared.protocols.enrollment`` 派生（与人工部署命令
   同源），Label 与 ``node.ownership.expected_labels`` 逐字段一致，env 只放白名单键；
   **``FA_ENROLLMENT_TOKEN`` 不进 DB、不进审计**，只在内存里挂到 Operation 上，
   由控制面下发时注入（设计 §4.1 口径 2）。
4. **下发**：``node_payload`` 是控制面唯一入口，按 ``PROVISION_PAYLOAD_KEYS`` 白名单过滤后
   再注入令牌 —— 即使 ``request_json`` 里混进别的键，也不会被透传到 Node。
5. **审计**：``runtime.provision``（success / denied），before/after 显式（SEC-005），
   detail 只记 ``token_id``；令牌明文永不出现在库/审计/日志里。

为什么令牌放在进程内存而不是 ``fa_operations.request_json``
--------------------------------------------------------
设计 §5.3 明确「Operation 参数只存 ``token_id``」。``FA_ENROLLMENT_TOKEN`` 是 Runtime 的
一次性注册凭据，落库等于把明文长期留存（DB 备份/审计导出都会带走）。因此：

- 建 Operation 时签发令牌，明文只进本模块的 ``_PENDING``（进程内、有上限）；
- 控制面下发时取用；进程重启/令牌过期后按设计 §5.3 **重新签发**并把新的 ``token_id``
  回写 ``request_json``（审计留 ``runtime.provision.token_reissue``）。
"""

from __future__ import annotations

import json
import logging
import threading
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from console.api.errors import ApiError
from console.db.models import Node, Operation, Runtime
from console.services import runtime_service
from console.services.audit_service import record_audit
from shared.protocols import enrollment as enrollment_protocol
from shared.protocols import provisioning as provisioning_protocol
from shared.protocols.images import ImageRejected, validate_image

logger = logging.getLogger("flashagent.console.provision")

# --- 能力协商（设计 §4.2）---------------------------------------------------
#: v1.2 F1 W2-7：能力名单与解析收敛到 ``shared/protocols/provisioning.py``。
CAPABILITY_CONTAINER_PROVISION = provisioning_protocol.CAPABILITY_CONTAINER_PROVISION
#: 允许自动 provisioning 的 Node 状态（degraded 仍可接单，与设计 §4.6 候选过滤一致）。
READY_NODE_STATUSES = frozenset({"online", "degraded"})

# --- 请求体白名单 -----------------------------------------------------------
BODY_KEYS = frozenset({"image", "timeout_seconds", "idempotency_key"})

# --- provision 段白名单（与 node.provisioner.PROVISION_KEYS 同源）------------
#: v1.2 F1 W2-7：唯一来源是 ``shared/protocols/provisioning.py``。
PROVISION_PAYLOAD_KEYS = provisioning_protocol.PROVISION_KEYS
#: 下发时由控制面注入、**不允许**出现在 ``request_json`` 里的 env 键。
INJECTED_ENV_KEYS = frozenset({"FA_ENROLLMENT_TOKEN"})

RESTART_POLICY = "unless-stopped"
DEFAULT_OWNER = "10001:10001"
DEFAULT_HEALTH_TIMEOUT_SECONDS = 120
MIN_HEALTH_TIMEOUT_SECONDS = 1
MAX_HEALTH_TIMEOUT_SECONDS = 600
#: 一次性注册令牌 TTL（与 ``POST /runtimes/{id}/enrollment`` 默认值一致）。
TOKEN_TTL_SECONDS = 3600

#: 同一 Runtime 只允许一个在途 provision（设计 §6.2）；``reconcile_required``
#: 是**人工对账出口**，不阻塞重新发起（否则没有 API 能把卡住的 Runtime 救回来）。
OPEN_PROVISION_STATUSES = frozenset({"queued", "accepted", "running", "unknown"})

#: 进程内待下发令牌上限（防极端情况下无界增长；超出按插入序淘汰最旧）。
MAX_PENDING_TOKENS = 256


@dataclass(frozen=True, slots=True)
class ProvisionIntent:
    """请求体规范化结果（只含语义字段，供审计/确认摘要使用）。"""

    image: str | None = None
    timeout_seconds: int | None = None
    idempotency_key: str | None = None

    def as_intent(self) -> dict[str, Any]:
        """二次确认摘要的输入：只含**客户端显式给**的字段（可由请求体原样重算）。

        刻意省略 ``None``：服务端默认值（默认镜像/默认 120s）不该进入摘要，否则
        前端无法在不复制服务端默认值的情况下发起确认。
        """
        payload: dict[str, Any] = {}
        if self.image is not None:
            payload["image"] = self.image
        if self.timeout_seconds is not None:
            payload["timeout_seconds"] = self.timeout_seconds
        return payload


@dataclass(frozen=True, slots=True)
class PendingToken:
    raw_token: str
    token_id: str
    expires_at: str


# --- 进程内令牌表（见模块 docstring）----------------------------------------
_PENDING_LOCK = threading.Lock()
_PENDING: "OrderedDict[str, PendingToken]" = OrderedDict()


def remember_pending_token(operation_id: str, *, raw_token: str, token_id: str, expires_at: str) -> None:
    with _PENDING_LOCK:
        _PENDING[operation_id] = PendingToken(
            raw_token=raw_token, token_id=token_id, expires_at=expires_at
        )
        _PENDING.move_to_end(operation_id)
        while len(_PENDING) > MAX_PENDING_TOKENS:
            _PENDING.popitem(last=False)


def pending_token(operation_id: str) -> PendingToken | None:
    """取尚未过期的待下发令牌；过期视同不存在（交给调用方重新签发）。"""
    with _PENDING_LOCK:
        token = _PENDING.get(operation_id)
    if token is None:
        return None
    if _parse_ts(token.expires_at) <= datetime.now(timezone.utc):
        forget_pending_token(operation_id)
        return None
    return token


def forget_pending_token(operation_id: str) -> None:
    with _PENDING_LOCK:
        _PENDING.pop(operation_id, None)


def reset_pending_tokens() -> None:
    """清空进程内令牌表（测试夹具用；也供运维脚本在轮换后主动失效）。"""
    with _PENDING_LOCK:
        _PENDING.clear()


def _parse_ts(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat((value or "").replace("Z", "+00:00"))
    except ValueError:
        return datetime.now(timezone.utc)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


# --- 请求体 ----------------------------------------------------------------
def normalize_body(raw: dict[str, Any] | None) -> ProvisionIntent:
    """校验请求体（未知键 / 类型 / 范围），返回规范化结果。"""
    body = dict(raw or {})
    unknown = sorted(set(body) - BODY_KEYS)
    if unknown:
        raise ApiError(
            400,
            "PROVISION_PARAMS_INVALID",
            "provision 请求含未授权字段",
            details={"unknown": unknown, "allowed": sorted(BODY_KEYS)},
        )
    image = body.get("image")
    if image is not None:
        if not isinstance(image, str):
            raise ApiError(400, "PROVISION_PARAMS_INVALID", "image 必须是字符串")
        image = validate_public_image(image)
    timeout = body.get("timeout_seconds")
    if timeout is not None:
        if isinstance(timeout, bool) or not isinstance(timeout, int):
            raise ApiError(400, "PROVISION_PARAMS_INVALID", "timeout_seconds 必须是整数")
        if not MIN_HEALTH_TIMEOUT_SECONDS <= timeout <= MAX_HEALTH_TIMEOUT_SECONDS:
            raise ApiError(
                400,
                "PROVISION_PARAMS_INVALID",
                f"timeout_seconds 必须在 {MIN_HEALTH_TIMEOUT_SECONDS}~{MAX_HEALTH_TIMEOUT_SECONDS} 之间",
            )
    key = body.get("idempotency_key")
    if key is not None and not isinstance(key, str):
        raise ApiError(400, "PROVISION_PARAMS_INVALID", "idempotency_key 必须是字符串")
    return ProvisionIntent(image=image, timeout_seconds=timeout, idempotency_key=key)


def validate_public_image(image: str) -> str:
    """镜像引用校验（禁 latest / 裸引用）；失败映射成 400 ``PROVISION_IMAGE_REJECTED``。"""
    try:
        return validate_image(image)
    except (ImageRejected, ValueError) as exc:
        raise ApiError(
            400, "PROVISION_IMAGE_REJECTED", f"镜像引用被拒绝: {exc}"
        ) from exc


def resolve_image(intent: ProvisionIntent, settings: Any) -> str:
    """请求未指定镜像时用部署默认镜像（``FA_DEPLOYMENT_RUNTIME_IMAGE``）。"""
    image = intent.image or str(getattr(settings, "deployment_runtime_image", "") or "")
    return validate_public_image(image)


# --- Node 前置闸 -----------------------------------------------------------
def node_capabilities(node: Node) -> list[str]:
    """Node 上报的能力集合；解析规则与 Node 侧 / HELLO 落库同源（W2-7）。"""
    try:
        value = json.loads(node.capabilities_json or "[]")
    except (TypeError, ValueError):
        return []
    return provisioning_protocol.normalize_capabilities(value)


def ensure_node_ready(node: Node | None, *, is_online: bool | None = None) -> Node:
    """Node 存在 / 在线 / 声明 provisioning 能力（设计 §5.4 错误码）。"""
    if node is None:
        raise ApiError(400, "NODE_NOT_FOUND", "Runtime 未绑定 Node，无法自动 provisioning")
    if node.status not in READY_NODE_STATUSES:
        raise ApiError(
            400, "NODE_NOT_ONLINE", "Node 不在线，无法 provisioning（不排队等上线，避免令牌过期）",
            details={"node_id": node.id, "status": node.status},
        )
    if is_online is False:
        raise ApiError(
            400, "NODE_NOT_ONLINE", "Node 控制连接已断开，无法 provisioning",
            details={"node_id": node.id, "status": node.status},
        )
    if CAPABILITY_CONTAINER_PROVISION not in node_capabilities(node):
        raise ApiError(
            400,
            "NODE_PROVISION_UNSUPPORTED",
            "Node 未声明 container_provision 能力（旧 Node）：请改用人工部署命令",
            details={"node_id": node.id, "capabilities": node_capabilities(node)},
        )
    return node


def node_capacity(settings: Any) -> int:
    return max(1, int(getattr(settings, "node_default_capacity", 3) or 3))


def managed_runtime_count(db: Session, node_id: str, *, exclude_runtime_id: str | None = None) -> int:
    """Console 视角的「该 Node 受管 Runtime 数」：同 Node 且未注销的 Runtime 行数。

    Node 侧最终闸门用注册表计数（``FA_NODE_MAX_RUNTIMES``）；这里只是**预检**，
    提前把「一定超限」的请求变成 409，避免建 Operation 后才失败。
    """
    query = select(func.count(Runtime.id)).where(
        Runtime.node_id == node_id, Runtime.status != "revoked"
    )
    if exclude_runtime_id:
        query = query.where(Runtime.id != exclude_runtime_id)
    return int(db.scalar(query) or 0)


def ensure_capacity(db: Session, node: Node, settings: Any, *, runtime_id: str) -> None:
    capacity = node_capacity(settings)
    managed = managed_runtime_count(db, node.id, exclude_runtime_id=runtime_id)
    if managed >= capacity:
        # v1.2 W4-FIX P2-1：容量预检是**失败即需自助恢复**的一类 —— 除了提示「换 Node /
        # 先 deprovision」，同时给结构化人工出口（注册令牌端点取 docker run 命令），
        # 与 Operation 失败终态的 ``result_json.manual_fallback`` 同一形状。
        fallback = provisioning_protocol.manual_fallback(
            operation_type="provision",
            runtime_id=runtime_id,
            error_code="PROVISION_CAPACITY_EXCEEDED",
            detail=f"Node 受管 Runtime 已达上限 {managed}/{capacity}",
        )
        raise ApiError(
            409,
            "PROVISION_CAPACITY_EXCEEDED",
            f"Node 受管 Runtime 已达上限 {managed}/{capacity}：请换 Node 或先 deprovision 旧 Runtime",
            details={
                "node_id": node.id,
                "managed_runtimes": managed,
                "max_runtimes": capacity,
                "manual_fallback": fallback,
            },
        )


def assert_no_open_provision(db: Session, runtime_id: str) -> None:
    """同一 Runtime 已有在途 provision → 409（设计 §6.2）。"""
    existing = db.scalar(
        select(Operation)
        .where(
            Operation.runtime_id == runtime_id,
            Operation.operation_type == "provision",
            Operation.status.in_(sorted(OPEN_PROVISION_STATUSES)),
        )
        .order_by(Operation.created_at.desc())
    )
    if existing is None:
        return
    raise ApiError(
        409,
        "OPERATION_IN_PROGRESS",
        "该 Runtime 已有在途 provisioning 操作，请等待其结束或重试同一 Idempotency-Key",
        details={"operation_id": existing.id, "status": existing.status},
    )


# --- provision 段组装 ------------------------------------------------------
def container_labels(node_id: str, runtime_id: str) -> dict[str, str]:
    """与 ``node.ownership.expected_labels`` **逐字段一致**（用例断言两处同源）。"""
    return {
        "com.flashagent.managed": "true",
        "com.flashagent.node_id": node_id,
        "com.flashagent.runtime_id": runtime_id,
    }


def build_provision_spec(
    *, runtime: Runtime, node: Node, settings: Any, image: str, intent: ProvisionIntent
) -> dict[str, Any]:
    """组装下发 Node 的 ``provision`` 段（设计 §4.2 字段逐一对应）。"""
    state_volume, workspace_volume = enrollment_protocol.runtime_volume_names(runtime.id)
    env = {
        "FA_RUNTIME_ID": runtime.id,
        "FA_RUNTIME_NAME": runtime.name,
        "FA_CONSOLE_URL": str(getattr(settings, "deployment_console_url", "") or ""),
        "FA_RUNTIME_STATE_DIR": enrollment_protocol.RUNTIME_STATE_DIR,
        "FA_RUNTIME_WORKSPACE": enrollment_protocol.RUNTIME_WORKSPACE_DIR,
    }
    provider_base_url = str(getattr(settings, "provider_base_url", "") or "")
    provider_model = str(getattr(settings, "provider_model", "") or "")
    if provider_base_url:
        env["FA_PROVIDER_BASE_URL"] = provider_base_url
    if provider_model:
        env["FA_PROVIDER_MODEL"] = provider_model
    return {
        "container_name": enrollment_protocol.runtime_container_name(runtime.id),
        "image": image,
        "network": str(getattr(settings, "deployment_network", "") or ""),
        "labels": container_labels(node.id, runtime.id),
        "env": env,
        "volumes": [
            {"name": state_volume, "target": enrollment_protocol.RUNTIME_STATE_DIR},
            {"name": workspace_volume, "target": enrollment_protocol.RUNTIME_WORKSPACE_DIR},
        ],
        "restart_policy": RESTART_POLICY,
        "health": {
            "timeout_seconds": intent.timeout_seconds or DEFAULT_HEALTH_TIMEOUT_SECONDS,
        },
        "init": {"chown": DEFAULT_OWNER},
        "limits": {"memory_bytes": 0, "nano_cpus": 0},
    }


def issue_token(
    db: Session, *, runtime_id: str, created_by: str | None
) -> runtime_service.IssuedEnrollment:
    """签发一次性注册令牌（明文只在内存与下发指令里）。"""
    return runtime_service.issue_enrollment_token(
        db,
        device_type="runtime",
        target_id=runtime_id,
        ttl_seconds=TOKEN_TTL_SECONDS,
        created_by=created_by,
    )


# --- 控制面下发 ------------------------------------------------------------
def token_for_dispatch(db: Session, operation: Operation, params: dict[str, Any]) -> PendingToken | None:
    """取本次下发要用的令牌；进程重启/过期时按设计 §5.3 重新签发并回写 token_id。"""
    token = pending_token(operation.id)
    if token is not None:
        return token
    if not operation.runtime_id:
        return None
    try:
        issued = issue_token(db, runtime_id=operation.runtime_id, created_by=operation.requested_by)
    except Exception:  # noqa: BLE001 - 签发失败只跳过本次下发，下一 tick 重试
        logger.warning("provision 令牌重新签发失败 operation=%s", operation.id, exc_info=True)
        return None
    remember_pending_token(
        operation.id, raw_token=issued.raw_token, token_id=issued.token_id, expires_at=issued.expires_at
    )
    previous_token_id = str(params.get("token_id") or "")
    params["token_id"] = issued.token_id
    params["token_expires_at"] = issued.expires_at
    operation.request_json = json.dumps(params, ensure_ascii=False, default=str)
    db.add(operation)
    db.flush()
    record_audit(
        db,
        action="runtime.provision.token_reissue",
        target_type="runtime",
        target_id=operation.runtime_id,
        outcome="success",
        actor_type="system",
        actor_id=None,
        # SEC-005：无令牌 → 有令牌（旧令牌按失效处理，只记 id）。
        before={"token_id": previous_token_id or None, "reason": "missing_or_expired"},
        after={"token_id": issued.token_id, "expires_at": issued.expires_at},
        detail={"operation_id": operation.id, "token_id": issued.token_id,
                "note": "控制面下发时重新签发（进程重启或令牌过期）"},
    )
    return PendingToken(
        raw_token=issued.raw_token, token_id=issued.token_id, expires_at=issued.expires_at
    )


def node_payload(db: Session, operation: Operation, params: dict[str, Any]) -> dict[str, Any] | None:
    """把 Operation 参数里的 provision 段收敛成**可下发**的形状（白名单 + 令牌注入）。

    返回 ``None`` 表示本次不满足下发条件（参数缺失 / 令牌签发失败），调用方可跳过本
    tick 重试；绝不把未经白名单过滤的键透传给 Node。
    """
    spec = params.get("provision")
    if not isinstance(spec, dict):
        return None
    section = {key: spec[key] for key in PROVISION_PAYLOAD_KEYS if key in spec}
    env = section.get("env")
    env = dict(env) if isinstance(env, dict) else {}
    for injected in INJECTED_ENV_KEYS:
        env.pop(injected, None)
    token = token_for_dispatch(db, operation, params)
    if token is None:
        return None
    env["FA_ENROLLMENT_TOKEN"] = token.raw_token
    section["env"] = env
    return section


# --- 审计 ------------------------------------------------------------------
def audit_denied(
    db: Session,
    *,
    principal_id: str | None,
    runtime_id: str,
    node_id: str | None,
    runtime_status: str,
    code: str,
    message: str,
    request_id: str | None,
    ip_address: str | None,
) -> None:
    """拒绝路径审计：写后**立即提交**（``get_db`` 异常路径会 rollback，否则审计丢失）。"""
    try:
        record_audit(
            db,
            action="runtime.provision",
            target_type="runtime",
            target_id=runtime_id,
            outcome="denied",
            actor_id=principal_id,
            request_id=request_id,
            ip_address=ip_address,
            # SEC-005：容器未创建 → 仍不存在（拒绝前后目标状态未变）。
            before={"container_created": False, "status": runtime_status,
                    "node_id": node_id},
            after={"container_created": False, "status": runtime_status,
                   "node_id": node_id, "denied": True, "code": code},
            detail={"code": code, "message": message[:300], "node_id": node_id},
        )
        db.commit()
    except Exception:  # noqa: BLE001 - 审计失败不得改变原错误响应
        logger.warning("provision 拒绝审计写入失败 runtime=%s code=%s", runtime_id, code,
                       exc_info=True)
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            logger.warning("provision 拒绝审计回滚失败 runtime=%s", runtime_id, exc_info=True)
