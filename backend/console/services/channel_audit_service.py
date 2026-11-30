"""通道决策审计落库（Runtime → Console，v1.3.1 AUDIT-FIX P2-1）。

Runtime 在企微原生卡片点击 / 文本审批指令**真的产生决策**（或明确拒绝）后，按设备凭据
调用 ``POST /api/v1/runtimes/self/channel-decisions:audit`` 上报事件；本模块是 Console 侧
唯一落库入口。三条硬口径与 ``tool_audit_service`` 一致：

1. **不信任对端结构**：字段全部过 :func:`shared.protocols.channel_audit.normalize_event`
   白名单；``runtime_id`` 一律用**连接身份**覆盖（事件里自称的 Runtime 不作数）。
2. **SEC-005**：每条走 ``record_audit`` 且显式 ``before=NO_PRIOR_VALUE`` / ``after=<事件
   快照>``，``detail`` 只放同一份已归一化快照。
3. **幂等**：Runtime 上报失败会重发；用 ``(runtime_id, action, target_id, request_id)``
   去重，重发不会产生第二条审计行。

与 Console 内决策审计**同源同格式**：``action=channel.approve``、
``target_type=channel_approval``、``target_id=<approval_id>``；差别只在 ``actor_type``
（``runtime``，因为企微点击者不是 Console 会话用户，``decided_by`` 落在 detail 里）。
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from typing import Any

from sqlalchemy.orm import Session

from console.db.models import AuditEvent, Channel
from console.services.audit_service import NO_PRIOR_VALUE, record_audit
from shared.protocols.channel_audit import (
    AUDIT_ACTION,
    AUDIT_TARGET_TYPE,
    MAX_EVENTS_PER_BATCH,
    normalize_event,
    request_id_for,
)

logger = logging.getLogger("flashagent.console.channel_audit")


def _already_recorded(
    db: Session, *, runtime_id: str, approval_id: str, request_id: str
) -> bool:
    return (
        db.query(AuditEvent.id)
        .filter(
            AuditEvent.actor_type == "runtime",
            AuditEvent.runtime_id == runtime_id,
            AuditEvent.action == AUDIT_ACTION,
            AuditEvent.target_id == approval_id,
            AuditEvent.request_id == request_id,
        )
        .first()
        is not None
    )


def _resolve_channel_id(db: Session, *, runtime_id: str, name: str) -> str:
    """把 Runtime 侧的通道名映射回 Console 通道 id（detail 用，便于按通道检索）。

    名字是唯一的（``fa_channels.name UNIQUE``）；归属 Runtime 不一致时**不**填 id
    （宁缺毋滥：不能把 A 实例的决策挂到 B 实例的通道上）。
    """
    if not name:
        return ""
    channel = db.query(Channel).filter(Channel.name == name).first()
    if channel is None:
        return ""
    if channel.runtime_id and channel.runtime_id != runtime_id:
        return ""
    return str(channel.id)


def ingest_events(db: Session, *, runtime_id: str, events: Iterable[Any]) -> dict[str, int]:
    """落库一批决策事件；返回 ``{"created", "duplicate", "invalid"}`` 计数。

    单条脏数据只跳过（``invalid``），不拒绝整批 —— 与 ``TOOL_AUDIT`` 同口径。
    """
    created = duplicate = invalid = 0
    for raw in list(events)[:MAX_EVENTS_PER_BATCH]:
        event = normalize_event(raw)
        if event is None:
            invalid += 1
            continue
        approval_id = str(event["approval_id"])
        request_id = request_id_for(event)
        # 连接身份是权威来源（事件里的 channel/runtime 只用于 detail 关联）。
        if _already_recorded(
            db, runtime_id=runtime_id, approval_id=approval_id, request_id=request_id
        ):
            duplicate += 1
            continue
        detail: dict[str, Any] = {"runtime_id": runtime_id, **event}
        channel_id = _resolve_channel_id(
            db, runtime_id=runtime_id, name=str(event.get("channel_name") or "")
        )
        if channel_id:
            detail["channel_id"] = channel_id
        record_audit(
            db,
            action=AUDIT_ACTION,
            target_type=AUDIT_TARGET_TYPE,
            target_id=approval_id,
            outcome=str(event["outcome"]),
            actor_type="runtime",
            # ``actor_id`` 有用户外键（PG 强制）；企微决策者不是 Console 用户，
            # 运行期身份走专用 ``runtime_id`` 列，企微 userid 落在 detail。
            runtime_id=runtime_id,
            request_id=request_id,
            # SEC-005：一条观测记录不存在旧值；after 放完整归一化快照。
            before=NO_PRIOR_VALUE,
            after=detail,
            detail=detail,
        )
        created += 1
    if invalid:
        logger.warning(
            "CHANNEL_AUDIT 批内 %s 条事件不可用（字段/来源非法），已跳过 runtime=%s",
            invalid,
            runtime_id,
        )
    return {"created": created, "duplicate": duplicate, "invalid": invalid}


__all__ = ["ingest_events"]
