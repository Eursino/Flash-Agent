"""SEC-007：高风险操作二次确认 / 审批闸（后端强制）。

需求：高风险 MCP 变更（privileged 工具授权/新增）、容器重建（recreate）、密钥修改
（轮换/删除/主密钥 rekey）必须持有**确认凭据**，缺失即拒绝——闸门在服务端，前端
对话框只是交互糖，绕过前端直接打 API 一样被拒。

三段式流程
----------
1. ``POST /confirmations``：由**将要执行操作的人**发起，服务端生成一次性 token
   （只回显一次，库里只存 sha256），并算出 ``intent_sha256``；
2. ``POST /confirmations/{id}/confirm``：
   - 二次确认（self）：申请人拿 token 确认，证明「我确实持有发起时下发的凭据」；
   - 审批（approval）：**另一个**管理员对同一 ``id`` 确认（无需 token），
     实现四眼原则；
3. 执行接口带 ``X-Confirmation-Id`` + ``X-Confirm-Token``，服务端校验
   「动作/目标/内容摘要/未过期/已确认/未使用」六项全通过才放行，并把它标记为
   ``consumed``（一次性，防重放）。

为什么绑定 ``intent_sha256`` 而不只是目标 id
-------------------------------------------
只绑 id 会出现「拿一次无害确认去执行任意变更」的偷换：确认时写「备注字段改名」，
执行时换成「把 MCP 风险级提到 privileged」。因此执行侧用**同一份 payload**重算摘要，
摘要不符直接 403 ``CONFIRMATION_INTENT_MISMATCH``。

审计
----
- ``confirmation.create``：谁发起、目标、动作（不含明文值，只有摘要）；
- ``confirmation.confirm``：**谁确认**、确认方式（token / approver）；
- ``confirmation.consume``：谁执行、确认人是谁；
- ``confirmation.denied``：缺凭据/摘要不符/过期/重放等拒绝尝试，``outcome=denied``。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from sqlalchemy.orm import Session

from console.api.errors import ApiError
from console.db.models import Confirmation
from console.security import secretbox
from console.security.rbac import Principal
from console.services.audit_service import NO_PRIOR_VALUE, record_audit, utc_now
from shared.protocols.roles import Permission

logger = logging.getLogger("flashagent.console.confirmations")

#: 默认凭据有效期（秒）：够人完成一次确认，过期后必须重新发起。
DEFAULT_TTL_SECONDS = 300
MIN_TTL_SECONDS = 30
MAX_TTL_SECONDS = 3600

#: intent 摘要 HMAC 密钥的显式注入口（推荐生产使用，与主密钥解耦、轮换互不影响）。
INTENT_KEY_ENV = "FA_CONFIRMATION_INTENT_KEY"
_INTENT_HKDF_SALT = b"flashagent-confirmation-intent-v1"
_INTENT_HKDF_INFO = b"fa_confirmations/intent-digest"
_fallback_key_warned = False


@dataclass(frozen=True, slots=True)
class GatedAction:
    """受闸门保护的动作登记表（单一事实源）。

    ``global_scope``：发起/确认凭据时是否要求**全局范围**权限。
    - 全局资源（密钥、MCP 目录）写操作本来就只认全局范围 → ``True``；
    - ``runtime.recreate`` 允许 runtime / runtime_group 范围的运维发起（否则 scoped
      运维会被这道闸门直接「夺权」），执行侧仍由路由的 ``require_scoped`` 复核范围。
    """

    permission: Permission
    target_type: str
    summary: str
    global_scope: bool = True


#: 动作 → 所需权限 / 目标类型。新增受保护动作只改这里，服务层与路由共用。
GATED_ACTIONS: dict[str, GatedAction] = {
    "secret.rotate": GatedAction(Permission.SECRETS_WRITE, "secret", "轮换密钥值"),
    "secret.delete": GatedAction(Permission.SECRETS_WRITE, "secret", "删除密钥"),
    "secret.rekey": GatedAction(Permission.SECRETS_WRITE, "secret", "主密钥 rekey（全库重加密）"),
    "mcp.server.create": GatedAction(Permission.MCP_WRITE, "mcp_server", "新增高风险 MCP Server"),
    "mcp.server.update": GatedAction(Permission.MCP_WRITE, "mcp_server", "高风险 MCP 变更"),
    "mcp.server.delete": GatedAction(Permission.MCP_WRITE, "mcp_server", "删除高风险 MCP Server"),
    "runtime.recreate": GatedAction(
        Permission.RUNTIMES_OPERATE, "runtime", "容器重建（recreate）", global_scope=False
    ),
    # v1.2 F1 W2-5（D8-1）：provisioning 会新建容器并消耗 Node 容量，与 recreate 同级；
    # 与 recreate 同口径**不要求全局范围**（否则 group/runtime 范围的运维无法自助上线）。
    "runtime.provision": GatedAction(
        Permission.RUNTIMES_WRITE, "runtime", "Runtime 自动 provisioning（新建容器）",
        global_scope=False,
    ),
    # v1.2 F1 W2-6（D8）：deprovision 只在「删卷」时要求二次确认（卷默认保留）；
    # 摘要绑定 {remove_volumes, volume_names}，防「确认删一个卷、执行删两个」。
    "runtime.deprovision": GatedAction(
        Permission.RUNTIMES_WRITE, "runtime", "Runtime deprovision（删除数据卷）",
        global_scope=False,
    ),
    # v1.2 F1 W2-6（D8-2）：容器未清理仍要物理删除 = 制造孤儿容器，超管 + 二次确认 + 审计。
    "runtime.purge_force": GatedAction(
        Permission.RUNTIMES_WRITE, "runtime", "强制物理删除 Runtime（容器未清理）",
        global_scope=False,
    ),
}


def gated_action(action: str) -> GatedAction:
    spec = GATED_ACTIONS.get(action)
    if spec is None:
        raise ApiError(
            400, "CONFIRMATION_ACTION_UNKNOWN",
            f"未知的需要二次确认的动作: {action}",
            details={"allowed": sorted(GATED_ACTIONS)},
        )
    return spec


def _require_action_permission(principal: Principal, spec: GatedAction) -> None:
    if spec.global_scope:
        principal.require_global(spec.permission)
    else:
        principal.require(spec.permission)


def _hkdf(raw: bytes) -> bytes:
    return HKDF(
        algorithm=hashes.SHA256(), length=32,
        salt=_INTENT_HKDF_SALT, info=_INTENT_HKDF_INFO,
    ).derive(raw)


def intent_hmac_key() -> bytes:
    """intent 摘要的 **服务端 HMAC 密钥**（SEC-007 R1 MAJOR-2）。

    为什么不能再用裸 ``sha256``：``action / target_type / target_id`` 对读审计的人是
    已知量，裸摘要等价于对明文值的**无盐可穷举摘要**——拿到 ``GET /confirmations``
    的 ``AUDIT_READ`` 角色、或拿到库/备份离线的人，都能用字典逐值验证密钥明文
    （确认性验证 oracle）。加服务端密钥后，没有密钥就无法离线重算摘要。

    密钥来源（按优先级，全部走 HKDF 派生，**永不入库、永不打日志**）：

    1. ``FA_CONFIRMATION_INTENT_KEY``：显式注入，推荐；
    2. ``FA_MASTER_KEY`` 派生的子密钥：``secret.*`` 类操作必然已注入主密钥，
       因此密钥明文类 intent 天然受保护（DB 泄露不产生可验证摘要）；
    3. 兜底：``FA_SESSION_SECRET`` 派生（仅用于「未配置任何密钥的高风险 MCP/重建
       场景」，这类 intent 不含任何密钥明文，摘要只防偷换）。

    注意：密钥/主密钥轮换会让**在途**凭据的 intent 摘要失配（凭据有效期 ≤ 1 小时，
    重新发起即可），这是有意的取舍。
    """
    global _fallback_key_warned
    explicit = (os.environ.get(INTENT_KEY_ENV) or "").strip()
    if explicit:
        return _hkdf(explicit.encode("utf-8"))
    try:
        return _hkdf(secretbox.current_key().key)
    except secretbox.SecretKeyUnavailable:
        pass
    from console.config import get_settings

    fallback = (get_settings().session_secret or "").strip()
    if not fallback:
        # 连会话密钥都没有的部署不该走到这里（启动期已强制），fail-closed 而不是退回裸哈希。
        raise ApiError(
            500, "CONFIRMATION_INTENT_KEY_UNAVAILABLE",
            "缺少 intent 摘要密钥：请注入 FA_CONFIRMATION_INTENT_KEY 或 FA_MASTER_KEY",
        )
    if not _fallback_key_warned:
        logger.warning(
            "未配置 %s 且未注入 FA_MASTER_KEY：intent 摘要密钥降级为 FA_SESSION_SECRET 派生"
            "（建议生产显式注入 %s）",
            INTENT_KEY_ENV, INTENT_KEY_ENV,
        )
        _fallback_key_warned = True
    return _hkdf(fallback.encode("utf-8"))


def intent_sha256(action: str, target_type: str, target_id: str, intent: Any) -> str:
    """把「动作 + 目标 + 变更内容」规范化后取 **HMAC-SHA256** 摘要。

    规范化统一走 ``json.dumps(sort_keys=True, ensure_ascii=False)``，保证
    同一份 payload（键序不同、中文正常）算出同一个摘要；密钥见
    :func:`intent_hmac_key`——摘要对无密钥者**不可离线重算**，因此审计/库里
    即使出现摘要，也无法用来反查或验证密钥明文（MAJOR-2）。
    """
    payload = {
        "action": action,
        "target_type": target_type,
        "target_id": target_id,
        "intent": intent if intent is not None else {},
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return hmac.new(intent_hmac_key(), encoded.encode("utf-8"), hashlib.sha256).hexdigest()


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_ts(value: str) -> datetime:
    text = (value or "").replace("Z", "+00:00")
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def serialize(row: Confirmation, *, confirm_token: str | None = None) -> dict[str, Any]:
    """凭据的可回读视图（**永不回显 token 摘要**，只在创建时回显一次性明文）。"""
    payload: dict[str, Any] = {
        "id": row.id,
        "action": row.action,
        "target_type": row.target_type,
        "target_id": row.target_id,
        "intent_sha256": row.intent_sha256,
        "reason": row.reason,
        "status": row.status,
        "requested_by": row.requested_by,
        "requested_at": row.requested_at,
        "expires_at": row.expires_at,
        "confirmed_by": row.confirmed_by,
        "confirmed_at": row.confirmed_at,
        "confirm_method": row.confirm_method,
        "consumed_by": row.consumed_by,
        "consumed_at": row.consumed_at,
    }
    if confirm_token is not None:
        payload["confirm_token"] = confirm_token
    return payload


def issue(
    db: Session,
    *,
    principal: Principal,
    action: str,
    target_type: str,
    target_id: str,
    intent: Any = None,
    reason: str = "",
    ttl_seconds: int | None = None,
    request_id: str | None = None,
    ip_address: str | None = None,
) -> tuple[Confirmation, str]:
    """发起一次确认：返回 ``(row, 一次性明文 token)``。"""
    spec = gated_action(action)
    if target_type != spec.target_type:
        raise ApiError(
            400, "CONFIRMATION_TARGET_TYPE_INVALID",
            f"动作 {action} 的目标类型必须是 {spec.target_type}",
        )
    if not target_id or not target_id.strip():
        raise ApiError(400, "CONFIRMATION_TARGET_REQUIRED", "缺少 target_id")
    _require_action_permission(principal, spec)

    ttl = DEFAULT_TTL_SECONDS if ttl_seconds is None else ttl_seconds
    if ttl < MIN_TTL_SECONDS or ttl > MAX_TTL_SECONDS:
        raise ApiError(
            400, "CONFIRMATION_TTL_INVALID",
            f"ttl_seconds 必须在 {MIN_TTL_SECONDS}~{MAX_TTL_SECONDS} 之间",
        )

    token = secrets.token_urlsafe(32)
    now = _now()
    row = Confirmation(
        id=str(uuid.uuid4()),
        action=action,
        target_type=target_type,
        target_id=target_id.strip(),
        intent_sha256=intent_sha256(action, target_type, target_id.strip(), intent),
        reason=(reason or "")[:500],
        status="pending",
        token_sha256=_token_hash(token),
        requested_by=principal.user_id,
        request_id=request_id,
        requested_at=now.isoformat().replace("+00:00", "Z"),
        expires_at=(now + timedelta(seconds=ttl)).isoformat().replace("+00:00", "Z"),
        confirm_method="",
    )
    db.add(row)
    db.flush()
    record_audit(
        db, action="confirmation.create", target_type=target_type,
        target_id=row.target_id, outcome="success", actor_id=principal.user_id,
        request_id=request_id, ip_address=ip_address,
        after={"confirmation_id": row.id, "action": action,
               "intent_sha256": row.intent_sha256, "expires_at": row.expires_at},
        before=NO_PRIOR_VALUE,
        detail={"confirmation_id": row.id, "action": action, "target_type": target_type,
                "target_id": row.target_id, "expires_at": row.expires_at},
    )
    return row, token


def _load(db: Session, confirmation_id: str) -> Confirmation:
    row = db.get(Confirmation, confirmation_id)
    if row is None:
        raise ApiError(404, "CONFIRMATION_NOT_FOUND", "确认记录不存在")
    return row


def confirm(
    db: Session,
    *,
    principal: Principal,
    confirmation_id: str,
    token: str | None = None,
    require_second_approver: bool = False,
    request_id: str | None = None,
    ip_address: str | None = None,
) -> Confirmation:
    """确认一条凭据：带 token = 二次确认；不带 token = 另一个管理员审批。"""
    row = _load(db, confirmation_id)
    spec = gated_action(row.action)
    _require_action_permission(principal, spec)

    if row.status == "consumed":
        raise ApiError(409, "CONFIRMATION_ALREADY_USED", "确认凭据已被使用，需重新发起")
    if row.status == "confirmed":
        raise ApiError(409, "CONFIRMATION_ALREADY_DECIDED", "确认凭据已确认，可直接执行")
    if row.status == "cancelled":
        raise ApiError(409, "CONFIRMATION_CANCELLED", "确认凭据已撤销")
    if _parse_ts(row.expires_at) <= _now():
        raise ApiError(409, "CONFIRMATION_EXPIRED", "确认凭据已过期，需重新发起")

    method = "approver"
    if token:
        if not hmac.compare_digest(_token_hash(token), row.token_sha256):
            raise ApiError(403, "CONFIRMATION_TOKEN_INVALID", "确认 token 不正确")
        method = "token"
    elif row.requested_by == principal.user_id:
        # 无 token 又自称确认 → 没有第二个人参与，等价于「没确认」
        raise ApiError(
            403, "CONFIRMATION_TOKEN_REQUIRED",
            "二次确认必须携带发起时下发的 token；无 token 的确认只能由另一位管理员执行",
        )

    if require_second_approver and row.requested_by == principal.user_id:
        raise ApiError(
            403, "CONFIRMATION_SELF_APPROVAL_FORBIDDEN",
            "本部署要求四眼原则：高风险操作的确认人不能是发起人",
        )

    before_state = {"status": row.status, "confirmed_by": row.confirmed_by,
                    "confirmed_at": row.confirmed_at}
    row.confirmed_by = principal.user_id
    row.confirmed_at = utc_now()
    row.confirm_method = method
    row.status = "confirmed"
    db.add(row)
    db.flush()
    record_audit(
        db, action="confirmation.confirm", target_type=row.target_type,
        target_id=row.target_id, outcome="success", actor_id=principal.user_id,
        request_id=request_id, ip_address=ip_address,
        before=before_state,
        after={"confirmation_id": row.id, "action": row.action, "method": method,
               "requested_by": row.requested_by, "confirmed_by": row.confirmed_by,
               "intent_sha256": row.intent_sha256, "status": row.status},
        detail={"confirmation_id": row.id, "action": row.action, "method": method,
                "requested_by": row.requested_by, "confirmed_by": row.confirmed_by,
                "target_id": row.target_id},
    )
    return row


def _deny(
    db: Session,
    *,
    principal: Principal | None,
    action: str,
    target_type: str,
    target_id: str,
    confirmation_id: str | None,
    exc: ApiError,
    request_id: str | None,
    ip_address: str | None,
) -> None:
    """拒绝也要留痕：先落审计并提交，再把错误抛给调用方。

    ``get_db`` 依赖在异常路径会 ``rollback``，不显式 commit 的话失败审计会静默丢失
    （见 docs 中「失败路径审计」约定）。
    """
    record_audit(
        db, action="confirmation.denied", target_type=target_type or "unknown",
        target_id=target_id or "", outcome="denied",
        actor_id=principal.user_id if principal else None,
        request_id=request_id, ip_address=ip_address,
        # SEC-005：拒绝 = 决策待定 → 拒绝（被拒的目标状态不变，改动的是授权决策）。
        before={"decision": "pending"},
        after={"decision": "denied", "attempted_action": action,
               "code": exc.code, "status_code": exc.status_code},
        detail={"attempted_action": action, "confirmation_id": confirmation_id or "",
                "code": exc.code, "status_code": exc.status_code},
    )
    db.commit()


def enforce(
    db: Session,
    *,
    principal: Principal,
    action: str,
    target_type: str,
    target_id: str,
    intent: Any = None,
    confirmation_id: str | None = None,
    token: str | None = None,
    request_id: str | None = None,
    ip_address: str | None = None,
) -> Confirmation:
    """执行侧闸门：六项校验全过才返回凭据行，任一不过 → 403/409 并审计。

    校验顺序刻意「先便宜后贵」：缺凭据 → 不存在 → 归属 → token → 状态 → 摘要。
    """
    if not confirmation_id or not token:
        exc = ApiError(
            403, "CONFIRMATION_REQUIRED",
            "该操作被判定为高风险，需要二次确认：请先 POST /api/v1/confirmations "
            "发起确认，并携带 X-Confirmation-Id / X-Confirm-Token 重试",
            details={"action": action, "target_type": target_type,
                     "target_id": target_id},
        )
        _deny(db, principal=principal, action=action, target_type=target_type,
              target_id=target_id, confirmation_id=confirmation_id, exc=exc,
              request_id=request_id, ip_address=ip_address)
        raise exc

    try:
        row = _load(db, confirmation_id)
        if row.action != action or row.target_type != target_type or row.target_id != target_id:
            raise ApiError(
                403, "CONFIRMATION_MISMATCH",
                "确认凭据与本次操作的动作/目标不一致",
                details={"confirmation_action": row.action,
                         "confirmation_target_id": row.target_id},
            )
        if row.requested_by != principal.user_id:
            raise ApiError(
                403, "CONFIRMATION_OWNER_MISMATCH",
                "确认凭据只能由其发起人使用",
            )
        if not hmac.compare_digest(_token_hash(token), row.token_sha256):
            raise ApiError(403, "CONFIRMATION_TOKEN_INVALID", "确认 token 不正确")
        if row.status == "consumed":
            raise ApiError(409, "CONFIRMATION_ALREADY_USED", "确认凭据已被使用，需重新发起")
        if row.status != "confirmed":
            raise ApiError(
                409, "CONFIRMATION_NOT_CONFIRMED",
                "确认凭据尚未确认：请先 POST /confirmations/{id}/confirm",
                details={"status": row.status},
            )
        if _parse_ts(row.expires_at) <= _now():
            raise ApiError(409, "CONFIRMATION_EXPIRED", "确认凭据已过期，需重新发起")
        if not hmac.compare_digest(
            row.intent_sha256, intent_sha256(action, target_type, target_id, intent)
        ):
            raise ApiError(
                403, "CONFIRMATION_INTENT_MISMATCH",
                "本次请求的内容与确认时的内容不一致（确认凭据绑定具体变更）",
            )
    except ApiError as exc:
        _deny(db, principal=principal, action=action, target_type=target_type,
              target_id=target_id, confirmation_id=confirmation_id, exc=exc,
              request_id=request_id, ip_address=ip_address)
        raise
    return row


def consume(
    db: Session,
    row: Confirmation,
    *,
    principal: Principal,
    request_id: str | None = None,
    ip_address: str | None = None,
) -> None:
    """把凭据标记为已用（一次性）：执行成功后调用。"""
    before_state = {"status": row.status, "consumed_by": row.consumed_by,
                    "consumed_at": row.consumed_at}
    row.status = "consumed"
    row.consumed_by = principal.user_id
    row.consumed_at = utc_now()
    db.add(row)
    db.flush()
    record_audit(
        db, action="confirmation.consume", target_type=row.target_type,
        target_id=row.target_id, outcome="success", actor_id=principal.user_id,
        request_id=request_id, ip_address=ip_address,
        before=before_state,
        after={"confirmation_id": row.id, "action": row.action,
               "confirmed_by": row.confirmed_by, "consumed_by": row.consumed_by,
               "status": row.status},
    )


def audit_detail(row: Confirmation) -> dict[str, Any]:
    """放进被保护操作审计里的「确认链」摘要（确认人可追溯到具体账号）。"""
    return {"confirmation_id": row.id, "confirmed_by": row.confirmed_by,
            "confirm_method": row.confirm_method, "intent_sha256": row.intent_sha256}


def mcp_change_is_high_risk(
    cached_tools: list[dict[str, Any]],
    resulting_risk: str,
    stored_risk: str | None = None,
) -> bool:
    """MCP 变更是否属于高风险（SEC-007 的 privileged 口径）。

    判定用**变更涉及的有效风险级** = max(变更后的配置值, **变更前的存储值**,
    缓存快照里最坏的一档)，口径集中在 ``resource_service.effective_mcp_risk`` /
    ``worst_risk_level``（避免两处算法漂移）。

    SEC-007 R2 MAJOR-1：``cached_tools`` 是**缓存快照**形状
    ``{name, description, risk_level, allowed}``，必须按快照自己的 ``risk_level``
    标签判定；套只认 fetch 规格（``_meta``/``annotations``）的分类器会把
    privileged 一律读成 read_only，等于给「无凭据洗白 privileged 服务器」开后门。
    形状不可识别 → fail-closed 按最高风险处理。

    ``stored_risk`` 是库里当前的权威 ``risk_level``：降级/改端点/换密钥引用这些
    变更即使把「变更后」的档位压低，也仍然是对 privileged 资源的高风险变更
    （否则「先无凭据降级、再无凭据改端点」就是一条完整洗白链）。
    """
    from console.services.resource_service import effective_mcp_risk, worst_risk_level

    effective = effective_mcp_risk(resulting_risk, cached_tools)
    return worst_risk_level(effective, stored_risk) == "privileged"
