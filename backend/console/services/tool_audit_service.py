"""``TOOL_AUDIT`` 入站事件 → ``fa_audit_events``（v1.2 F2 · W1-4 / D6）。

Runtime 每次 ``http_request`` / ``http_request_write`` / ``local_exec`` 调用发一条脱敏
事件；本模块是 Console 侧唯一落库入口。三条硬口径：

1. **不信任对端已脱敏**：字段/长度/指纹形态全部过
   :func:`shared.protocols.tool_audit.normalize_event`（白名单 + 现场哈希明文头值），
   ``runtime_id`` 一律用**连接身份**覆盖（事件里自称的 runtime 不作数）。
2. **SEC-005**：每条都走 ``record_audit`` 且显式 ``before=NO_PRIOR_VALUE`` /
   ``after=<事件快照>``；``detail`` 只放脱敏后的同一份快照（URL 已打码、头值只有
   ``sha256[:16]``）。
3. **幂等**：Runtime 侧「先 peek 后 ACK」，ACK 丢失会重发同一批；用
   ``request_id = call_id`` + action + actor 去重，重发不会产生第二条审计行。
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from typing import Any

from sqlalchemy.orm import Session

from console.db.models import AuditEvent
from console.services.audit_service import NO_PRIOR_VALUE, record_audit
from shared.protocols.tool_audit import (
    AUDIT_ACTION,
    AUDIT_TARGET_TYPE,
    MAX_EVENTS_PER_BATCH,
    normalize_event,
)

logger = logging.getLogger("flashagent.console.tool_audit")


def _already_recorded(db: Session, *, runtime_id: str, tool: str, call_id: str) -> bool:
    return (
        db.query(AuditEvent.id)
        .filter(
            AuditEvent.actor_type == "runtime",
            AuditEvent.runtime_id == runtime_id,
            AuditEvent.action == AUDIT_ACTION,
            AuditEvent.target_id == tool,
            AuditEvent.request_id == call_id,
        )
        .first()
        is not None
    )


def ingest_batch(
    db: Session, *, runtime_id: str, events: Iterable[Any]
) -> dict[str, int]:
    """落库一批事件；返回 ``{"created", "duplicate", "invalid"}`` 计数。

    单条脏数据只跳过（``invalid``），不 NACK 整批 —— 丢掉 31 条真审计去惩罚 1 条脏数据
    是更差的结果。整批结构问题（非数组/超 32 条）由 handler 在调用本函数前拒绝。
    """
    created = duplicate = invalid = 0
    for raw in list(events)[:MAX_EVENTS_PER_BATCH]:
        event = normalize_event(raw)
        if event is None:
            invalid += 1
            continue
        call_id = str(event.get("call_id") or "")
        tool = str(event.get("tool") or "")
        # 连接身份是权威来源（事件里的 runtime_id 只用于日志/对账，不决定归属）。
        event["runtime_id"] = runtime_id
        if _already_recorded(db, runtime_id=runtime_id, tool=tool, call_id=call_id):
            duplicate += 1
            continue
        record_audit(
            db,
            action=AUDIT_ACTION,
            target_type=AUDIT_TARGET_TYPE,
            target_id=tool,
            outcome=str(event["outcome"]),
            actor_type="runtime",
            # ``actor_id`` 是用户外键（PG 强制），设备归属走专用 ``runtime_id`` 列。
            runtime_id=runtime_id,
            request_id=call_id,
            # SEC-005：审计事件是「一条观测记录」，不存在旧值；after 放完整脱敏快照，
            # 抽查时 before/after 两个哈希都必须非空（全库不变式）。
            before=NO_PRIOR_VALUE,
            after=event,
            detail=event,
        )
        created += 1
    if invalid:
        logger.warning(
            "TOOL_AUDIT 批内 %s 条事件不可用（字段/工具名非法），已跳过 runtime=%s",
            invalid,
            runtime_id,
        )
    return {"created": created, "duplicate": duplicate, "invalid": invalid}


__all__ = ["ingest_batch"]
