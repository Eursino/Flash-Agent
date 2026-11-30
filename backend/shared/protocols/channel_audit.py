"""``channel.approve`` 决策审计事件契约（Runtime → Console，v1.3.1 AUDIT-FIX）。

背景（集成测试 P2-1）：Console 决策会写 ``fa_audit_events`` 的 ``channel.approve``，
而**真实企微卡片/文本决策发生在 Runtime 进程内**（Console 不参与），此前只落在
Runtime 本地 JSONL，Console ``/audit-events`` 审计窗口里**一行都没有** ——
「谁在企微批准/拒绝了什么」在合规主记录上缺失。

本模块定义两端共用的事件结构：Runtime 负责**生成**（``runtime.channels.wecom`` →
``runtime.channel_audit``），Console 负责**落库**（``console/services/channel_audit_service``）。
口径与 Console 侧 ``channel.approve`` 审计一致：

- ``action`` / ``target_type`` 同源（:data:`AUDIT_ACTION` / :data:`AUDIT_TARGET_TYPE`），
  审计面按同一个 action 就能把 Console 决策与企微决策排在同一条时间线；
- ``detail`` 必带 ``source``（``wecom_card`` / ``wecom_command``）、``decided_by``、
  ``approval_id`` 与决策结果（``decision`` / ``status`` / ``executed``）；
- 拒绝类分支（不在审批人名单 / 四眼自批拒绝 / 已处理 / 过期）同样留痕，
  ``outcome=denied``（与 ``record_audit`` 的 outcome 词表一致）。

为什么白名单在 ``shared``：审计表是 append-only 的，Runtime 传什么 Console 就存什么
会把本地日志噪声/意外敏感值固化进合规记录。未列入 :data:`EVENT_FIELDS` 的键一律丢弃。
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

#: Console 审计动作名（与 ``console.api.routes.resources.channel_approve`` 同源）。
AUDIT_ACTION = "channel.approve"
#: Console 审计目标类型（同上）。
AUDIT_TARGET_TYPE = "channel_approval"
#: 单批事件上限（与 ``TOOL_AUDIT`` 同量级；通道决策是低频事件）。
MAX_EVENTS_PER_BATCH = 32

#: 决策路径来源：原生卡片按钮点击 / 企微文本指令。
DECISION_SOURCES: frozenset[str] = frozenset({"wecom_card", "wecom_command"})
#: 决策意图。
DECISIONS: frozenset[str] = frozenset({"approved", "rejected"})
#: ``fa_audit_events.outcome`` 词表里本类事件用到的三种。
OUTCOMES: frozenset[str] = frozenset({"success", "failure", "denied"})

#: 事件字段白名单（顺序即 Console ``detail_json`` 键序，便于人工核对）。
EVENT_FIELDS: tuple[str, ...] = (
    "ts",
    "channel_name",
    "approval_id",
    "approved",
    "decision",
    "status",
    "outcome",
    "source",
    "decided_by",
    "decided_actor",
    "decided_by_verified",
    "msg_id",
    "executed",
    "executed_at",
    "error_code",
)

_STRING_LIMITS: dict[str, int] = {
    "ts": 40,
    "channel_name": 128,
    "approval_id": 64,
    "decision": 16,
    "status": 64,
    "outcome": 16,
    "source": 32,
    "decided_by": 128,
    "decided_actor": 128,
    "msg_id": 128,
    "executed_at": 40,
    "error_code": 64,
}

_BOOLEAN_FIELDS = frozenset({"approved", "decided_by_verified", "executed"})
_CONTROL_CHARS = str.maketrans({chr(code): None for code in range(0x20)})


def _text(value: Any, limit: int) -> str:
    text = str(value if value is not None else "").strip()
    # 去掉控制字符（含换行），避免把日志注入带进审计 detail。
    return text.replace("\x7f", "").translate(_CONTROL_CHARS)[:limit]


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def normalize_event(raw: Any) -> dict[str, Any] | None:
    """把 Runtime 上报的一条原始事件归一化成白名单结构；非法事件返回 ``None``。

    「非法」只针对**结构性**问题（不是映射 / 缺 ``approval_id`` / 未知 ``source`` /
    未知 ``outcome``）—— 这类事件落进审计表只会污染合规记录，Console 侧计数跳过。
    """
    if not isinstance(raw, Mapping):
        return None
    approval_id = _text(raw.get("approval_id"), 64)
    if not approval_id:
        return None
    source = _text(raw.get("source"), 32)
    if source not in DECISION_SOURCES:
        return None
    outcome = _text(raw.get("outcome"), 16)
    if outcome not in OUTCOMES:
        return None
    approved = bool(raw.get("approved"))
    decision = _text(raw.get("decision"), 16) or ("approved" if approved else "rejected")
    if decision not in DECISIONS:
        return None
    event: dict[str, Any] = {}
    for field in EVENT_FIELDS:
        if field not in _STRING_LIMITS and field not in _BOOLEAN_FIELDS:
            continue
        value = raw.get(field)
        if field in _STRING_LIMITS:
            event[field] = _text(value, _STRING_LIMITS[field])
        else:
            event[field] = bool(value)
    event["approval_id"] = approval_id
    event["source"] = source
    event["outcome"] = outcome
    event["decision"] = decision
    event["approved"] = decision == "approved"
    if not event.get("ts"):
        event["ts"] = utc_now()
    return event


def request_id_for(event: Mapping[str, Any]) -> str:
    """审计幂等键：``<source>:<msg_id>``，无 ``msg_id`` 时退化为决策指纹。

    Runtime 侧发送失败会重发同一事件（网络抖动），Console 侧据此去重，避免同一次
    点击在审计面出现两行。
    """
    source = str(event.get("source") or "")
    msg_id = str(event.get("msg_id") or "")
    if msg_id:
        return f"{source}:{msg_id}"[:128]
    stamp = str(event.get("ts") or "")
    return f"{source}:{event.get('approval_id')}:{event.get('status')}:{stamp}"[:128]


__all__ = [
    "AUDIT_ACTION",
    "AUDIT_TARGET_TYPE",
    "DECISIONS",
    "DECISION_SOURCES",
    "EVENT_FIELDS",
    "MAX_EVENTS_PER_BATCH",
    "OUTCOMES",
    "normalize_event",
    "request_id_for",
    "utc_now",
]
