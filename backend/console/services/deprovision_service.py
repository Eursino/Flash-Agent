"""F1（v1.2 W2-6）：Console 侧的 Runtime deprovision 服务层。

职责边界（设计 ``docs/design/v1.2/01_node_provisioning.md`` §4.2/§4.3/§5.2/§6.3，
需求 D8）：

1. **请求体白名单**：只允许 ``remove_volumes`` / ``volume_names`` / ``idempotency_key``，
   未知键 400 ``DEPROVISION_PARAMS_INVALID``（与 provision 同风格，不用 pydantic 的 422）。
2. **D8「卷默认保留」**：``remove_volumes`` 缺省 False；显式 ``volume_names`` 只在
   ``remove_volumes=true`` 时允许，且**必须是本 Runtime 自己的派生卷名**（
   ``shared.protocols.enrollment.runtime_volume_names``）—— 不允许拿 Console 当
   「删任意卷」的原语（可能删掉别的 Runtime 或系统卷）。
3. **D8「删卷需二次确认」**：``remove_volumes=true`` 必须带 ``X-Confirmation-Id`` /
   ``X-Confirm-Token``，摘要绑定 ``{remove_volumes, volume_names}``（确认「删哪几个卷」
   不能被执行时偷换）。
4. **生命周期顺序**（设计 §5.2/§6.3）：先软注销再 deprovision，避免「容器还在跑、
   Console 已无记录」。``online``/``degraded`` 的机器直接 409 ``RUNTIME_NOT_REVOKED``，
   要求先 ``DELETE /runtimes/{id}``。
5. **人工回退**：无 Node / Node 离线 / 旧 Node（无 ``container_provision``）时，拒绝
   错误里带 ``manual_command``（``shared.protocols.enrollment.runtime_teardown_command``），
   运维照抄即可在目标主机完成同一件事 —— 与人工部署命令同一派生规则。
6. **审计**：``runtime.deprovision``（success / denied）before/after 显式（SEC-005），
   detail 只记容器名/卷名/操作 id，不含任何凭据。

容器「是否存在」怎么判断（设计 §6.3 ``RUNTIME_CONTAINER_PRESENT``）
------------------------------------------------------------------
Console 控制面没有「同步问 Node 一句」的 RPC（Node 侧只有异步指令通道），所以
``container_state`` 用**操作账本**作为证据：

- 最近一次 ``provision`` 是 ``succeeded`` / ``unknown`` / ``reconcile_required``，
  且其后没有成功的 ``deprovision`` → ``provisioned``（容器可能还在，删库就会成孤儿）；
- 其后有成功的 ``deprovision`` → ``deprovisioned``（容器已清理）；
- 完全没有 ``provision`` 历史 → ``never_provisioned``（人工部署或尚未 provisioning，
  Console 无容器记录，purge 不因此拒绝 —— 保持 v1.1 行为）；
- 最近一次 ``provision`` 是 ``failed`` → ``provision_failed``（Node 回滚已删容器、保留卷）。

这一口径**不依赖 Node 在线**（Node 离线时反而更需要拦），并且只用 Console 自己的
账本 — 与设计「遇未清理容器 409」的意图一致。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from console.api.errors import ApiError
from console.db.models import Node, Operation, Runtime
from console.security.rbac import Principal
from console.services import provision_service
from console.services.audit_service import record_audit
from shared.protocols import enrollment as enrollment_protocol
from shared.protocols import provisioning as provisioning_protocol
from shared.protocols.roles import RoleCode

logger = logging.getLogger("flashagent.console.deprovision")

# --- 请求体 / 下发段白名单 ---------------------------------------------------
BODY_KEYS = frozenset({"remove_volumes", "volume_names", "idempotency_key"})
#: 与 ``node.supervisor.DEPROVISION_KEYS`` 同源（Console 侧过滤后再下发）。
#: v1.2 F1 W2-7：唯一来源是 ``shared/protocols/provisioning.py``。
DEPROVISION_PAYLOAD_KEYS = provisioning_protocol.DEPROVISION_KEYS

#: 允许 deprovision 的 Runtime 状态：待注册（provisioning 失败清理）/ 已注销 / 离线。
#: ``online``/``degraded`` 必须先软注销（设计 §6.3）。
ALLOWED_RUNTIME_STATUSES = frozenset({"pending", "revoked", "offline"})

#: 在途 Operation 状态（与 provision 的并发闸同口径）。
OPEN_OPERATION_STATUSES = frozenset({"queued", "accepted", "running", "unknown"})
#: 「容器可能存在」的 provision 终态（见模块 docstring）。
CONTAINER_PRESENT_STATUSES = frozenset({"succeeded", "unknown", "reconcile_required"})

PRESENCE_PROVISIONED = "provisioned"
PRESENCE_DEPROVISIONED = "deprovisioned"
PRESENCE_NEVER_PROVISIONED = "never_provisioned"
PRESENCE_PROVISION_FAILED = "provision_failed"

#: 需要 deprovision 的 operation 类型集合（并发闸用）。
CONTAINER_OPERATION_TYPES = ("provision", "deprovision")


# ---------------------------------------------------------------------------
# 请求体
# ---------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class DeprovisionIntent:
    """请求体规范化结果（只含语义字段）。"""

    remove_volumes: bool = False
    volume_names: tuple[str, ...] = ()
    idempotency_key: str | None = None

    def as_intent(self) -> dict[str, Any]:
        """二次确认摘要的输入：**卷默认保留时不出现任何卷名**（可原样重算）。"""
        payload: dict[str, Any] = {"remove_volumes": self.remove_volumes}
        if self.remove_volumes:
            payload["volume_names"] = list(self.volume_names)
        return payload


def owned_volume_names(runtime_id: str) -> tuple[str, ...]:
    """本 Runtime 允许被 deprovision 删除的卷（唯一派生点）。"""
    return tuple(enrollment_protocol.runtime_volume_names(runtime_id))


def normalize_body(raw: dict[str, Any] | None, *, runtime_id: str) -> DeprovisionIntent:
    """校验请求体（未知键 / 类型 / 卷归属），返回规范化结果。"""
    body = dict(raw or {})
    unknown = sorted(set(body) - BODY_KEYS)
    if unknown:
        raise ApiError(
            400,
            "DEPROVISION_PARAMS_INVALID",
            "deprovision 请求含未授权字段",
            details={"unknown": unknown, "allowed": sorted(BODY_KEYS)},
        )
    remove_volumes = body.get("remove_volumes", False)
    if remove_volumes is None:
        remove_volumes = False
    if not isinstance(remove_volumes, bool):
        raise ApiError(400, "DEPROVISION_PARAMS_INVALID", "remove_volumes 必须是布尔值")

    raw_names = body.get("volume_names")
    if raw_names is not None and not isinstance(raw_names, (list, tuple)):
        raise ApiError(400, "DEPROVISION_PARAMS_INVALID", "volume_names 必须是数组")
    names: list[str] = []
    for item in raw_names or ():
        if not isinstance(item, str) or not item.strip():
            raise ApiError(400, "DEPROVISION_PARAMS_INVALID", "volume_names 只能是非空字符串")
        name = item.strip()
        if name not in names:
            names.append(name)

    if not remove_volumes and names:
        # 卷默认保留：给了卷名却没说删卷，属于语义歧义 —— 明确拒绝而不是猜。
        raise ApiError(
            400,
            "DEPROVISION_PARAMS_INVALID",
            "remove_volumes=false 时不得给出 volume_names（D8：卷默认保留；要删卷请显式 "
            "remove_volumes=true 并二次确认）",
            details={"volume_names": names},
        )
    if remove_volumes and not names:
        raise ApiError(
            400,
            "DEPROVISION_PARAMS_INVALID",
            "remove_volumes=true 必须显式给出 volume_names（删卷不做隐含推导）",
        )
    if names:
        owned = owned_volume_names(runtime_id)
        foreign = [name for name in names if name not in owned]
        if foreign:
            raise ApiError(
                400,
                "DEPROVISION_VOLUME_NOT_OWNED",
                "只能删除本 Runtime 自己的数据卷（拒绝任意卷删除原语）",
                details={"not_owned": foreign, "owned": list(owned)},
            )
    key = body.get("idempotency_key")
    if key is not None and not isinstance(key, str):
        raise ApiError(400, "DEPROVISION_PARAMS_INVALID", "idempotency_key 必须是字符串")
    return DeprovisionIntent(
        remove_volumes=remove_volumes, volume_names=tuple(names), idempotency_key=key
    )


# ---------------------------------------------------------------------------
# Runtime 状态 / Node 前置闸
# ---------------------------------------------------------------------------
def assert_runtime_deprovisionable(runtime: Runtime) -> None:
    """设计 §6.3：先软注销再 deprovision（在线机器不能被悄悄删掉容器）。"""
    if runtime.status in ALLOWED_RUNTIME_STATUSES:
        return
    raise ApiError(
        409,
        "RUNTIME_NOT_REVOKED",
        f"Runtime 当前状态 {runtime.status} 不能直接 deprovision：请先 "
        "DELETE /runtimes/{id} 软注销（撤销凭证与注册令牌）再清理容器",
        details={"status": runtime.status, "allowed": sorted(ALLOWED_RUNTIME_STATUSES)},
    )


def manual_command(runtime_id: str, *, remove_volumes: bool = False,
                   volume_names: tuple[str, ...] | list[str] | None = None) -> str:
    """人工回退命令（无 Node / 跨网 / 旧 Node 时的出口）。"""
    return enrollment_protocol.runtime_teardown_command(
        runtime_id=runtime_id,
        remove_volumes=remove_volumes,
        volume_names=list(volume_names or ()),
    )


def ensure_node_ready(
    node: Node | None,
    *,
    runtime_id: str,
    is_online: bool | None = None,
    remove_volumes: bool = False,
    volume_names: tuple[str, ...] | list[str] | None = None,
) -> Node:
    """Node 存在 / 在线 / 声明 provisioning 能力；拒绝时给出人工回退命令。"""
    fallback = manual_command(runtime_id, remove_volumes=remove_volumes,
                              volume_names=volume_names)
    if node is None:
        raise ApiError(
            400,
            "NODE_NOT_FOUND",
            "Runtime 未绑定 Node，无法自动 deprovision：请在目标主机执行 manual_command",
            details={"manual_command": fallback},
        )
    if node.status not in provision_service.READY_NODE_STATUSES:
        raise ApiError(
            400,
            "NODE_NOT_ONLINE",
            f"Node 不在线（{node.status}），无法自动 deprovision：请在目标主机执行 manual_command",
            details={"node_id": node.id, "status": node.status, "manual_command": fallback},
        )
    if is_online is False:
        raise ApiError(
            400,
            "NODE_NOT_ONLINE",
            "Node 控制连接已断开，无法自动 deprovision：请在目标主机执行 manual_command",
            details={"node_id": node.id, "status": node.status, "manual_command": fallback},
        )
    if provision_service.CAPABILITY_CONTAINER_PROVISION not in provision_service.node_capabilities(node):
        raise ApiError(
            400,
            "NODE_PROVISION_UNSUPPORTED",
            "Node 未声明 container_provision 能力（旧 Node），无法自动 deprovision："
            "请在目标主机执行 manual_command",
            details={
                "node_id": node.id,
                "capabilities": provision_service.node_capabilities(node),
                "manual_command": fallback,
            },
        )
    return node


def ensure_force_purge_allowed(principal: Principal) -> None:
    """D8 衍生：``:purge?force=true`` 仅限系统管理员（system_admin）。"""
    roles = set(principal.roles) | {grant.role for grant in principal.grants}
    if RoleCode.SYSTEM_ADMIN not in roles:
        raise ApiError(
            403,
            "PURGE_FORCE_FORBIDDEN",
            "强制物理删除（force=true）仅限系统管理员：容器可能仍在运行，需要有人为后果负责",
            details={"required_role": RoleCode.SYSTEM_ADMIN.value},
        )


# ---------------------------------------------------------------------------
# 容器存在性（操作账本口径，见模块 docstring）
# ---------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class ContainerState:
    presence: str
    container_name: str
    provision_operation_id: str | None = None
    provision_status: str | None = None
    deprovision_operation_id: str | None = None
    deprovision_status: str | None = None

    @property
    def may_exist(self) -> bool:
        return self.presence == PRESENCE_PROVISIONED

    def as_dict(self) -> dict[str, Any]:
        return {
            "presence": self.presence,
            "container_name": self.container_name,
            "may_exist": self.may_exist,
            "provision_operation_id": self.provision_operation_id,
            "provision_status": self.provision_status,
            "deprovision_operation_id": self.deprovision_operation_id,
            "deprovision_status": self.deprovision_status,
        }


def container_state(db: Session, runtime_id: str) -> ContainerState:
    """从操作账本推断容器状态（不依赖 Node 在线，见模块 docstring）。"""
    container = enrollment_protocol.runtime_container_name(runtime_id)
    rows = list(
        db.scalars(
            select(Operation)
            .where(
                Operation.runtime_id == runtime_id,
                Operation.operation_type.in_(CONTAINER_OPERATION_TYPES),
            )
            .order_by(Operation.created_at.desc())
        ).all()
    )
    provision = next((row for row in rows if row.operation_type == "provision"), None)
    deprovision = next((row for row in rows if row.operation_type == "deprovision"), None)
    if provision is None:
        presence = PRESENCE_NEVER_PROVISIONED
    elif deprovision is not None and deprovision.status == "succeeded" and (
        deprovision.created_at or ""
    ) >= (provision.created_at or ""):
        presence = PRESENCE_DEPROVISIONED
    elif provision.status in CONTAINER_PRESENT_STATUSES:
        presence = PRESENCE_PROVISIONED
    elif provision.status == "failed":
        presence = PRESENCE_PROVISION_FAILED
    else:
        # queued / accepted / running：在途（purge 先会被 RUNTIME_BUSY 拦住），
        # 保守按「可能存在」处理，绝不因为状态没见过就放行删库。
        presence = PRESENCE_PROVISIONED
    return ContainerState(
        presence=presence,
        container_name=container,
        provision_operation_id=provision.id if provision is not None else None,
        provision_status=provision.status if provision is not None else None,
        deprovision_operation_id=deprovision.id if deprovision is not None else None,
        deprovision_status=deprovision.status if deprovision is not None else None,
    )


# ---------------------------------------------------------------------------
# 下发段 / 并发闸
# ---------------------------------------------------------------------------
def build_deprovision_section(*, state: ContainerState, intent: DeprovisionIntent) -> dict[str, Any]:
    """组装下发 Node 的 ``deprovision`` 段。

    ``container_name`` 只在 Console **有 provisioning 证据**时下发：人工部署的容器名
    由 Node 自己的寻址（注册表 → ``FA_NODE_RUNTIME_CONTAINER`` 回落）决定，写死一个
    Console 侧猜的名字会让 Node 以「容器名与 runtime_id 寻址不一致」拒绝。
    """
    section: dict[str, Any] = {"remove_volumes": intent.remove_volumes}
    if intent.volume_names:
        section["volume_names"] = list(intent.volume_names)
    if state.presence == PRESENCE_PROVISIONED:
        section["container_name"] = state.container_name
    return section


def node_payload(params: dict[str, Any]) -> dict[str, Any] | None:
    """把 Operation 参数里的 ``deprovision`` 段收敛成可下发形状（白名单过滤）。"""
    section = params.get("deprovision")
    if not isinstance(section, dict):
        return None
    return {key: section[key] for key in DEPROVISION_PAYLOAD_KEYS if key in section}


def assert_no_open_operation(db: Session, runtime_id: str) -> None:
    """同一 Runtime 已有在途 provision/deprovision → 409（设计 §6.2 同口径）。"""
    existing = db.scalar(
        select(Operation)
        .where(
            Operation.runtime_id == runtime_id,
            Operation.operation_type.in_(CONTAINER_OPERATION_TYPES),
            Operation.status.in_(sorted(OPEN_OPERATION_STATUSES)),
        )
        .order_by(Operation.created_at.desc())
    )
    if existing is None:
        return
    raise ApiError(
        409,
        "OPERATION_IN_PROGRESS",
        "该 Runtime 已有在途 container 操作（provision/deprovision），请等待其结束",
        details={"operation_id": existing.id, "operation_type": existing.operation_type,
                 "status": existing.status},
    )


# ---------------------------------------------------------------------------
# 审计
# ---------------------------------------------------------------------------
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
            action="runtime.deprovision",
            target_type="runtime",
            target_id=runtime_id,
            outcome="denied",
            actor_id=principal_id,
            request_id=request_id,
            ip_address=ip_address,
            # SEC-005：拒绝 = 容器/卷状态未变（before/after 都是真实快照）。
            before={"status": runtime_status, "node_id": node_id, "container_removed": False},
            after={"status": runtime_status, "node_id": node_id, "container_removed": False,
                   "denied": True, "code": code},
            detail={"code": code, "message": message[:300], "node_id": node_id},
        )
        db.commit()
    except Exception:  # noqa: BLE001 - 审计失败不得改变原错误响应
        logger.warning("deprovision 拒绝审计写入失败 runtime=%s code=%s", runtime_id, code,
                       exc_info=True)
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            logger.warning("deprovision 拒绝审计回滚失败 runtime=%s", runtime_id, exc_info=True)
