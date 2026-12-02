"""企业微信 Channel 适配器（WC-001~006，开发期使用 Mock 长连接）。

协议语义按需求实现，真实 SDK 验证留到测试阶段：

- 长连接：``WeComLongConnection`` 带心跳、指数退避重连、断线补发/去重；
- 消息去重/幂等：``msg_id`` 持久化去重（TTL），重复消息不重复响应/不重复业务写入；
- 白名单：allowed_users **留空 = 允许所有入站用户**、非空 = 仅白名单内用户
  （v1.1.1 FIX-D9 人类裁决 2026-11-27，**覆盖** AUD-004/需求 §6.4 的 fail-closed 默认）；
  allowed_groups（群聊白名单）语义不变，群聊 ``@`` 触发（require_mention）；
- Session 隔离：``runtime|wecom|user_id|conversation_id``，私聊 ``dm:<user>``、
  群聊 ``group:<chat_id>`` 互不串话；
- 即时确认：ack_message 单独发送，且不表示任务成功；
- 分段回复：按 ``max_segment_chars`` 切分，段间保留顺序与 trace 关联；
- 写任务审批：**工具风险级驱动**（``risk_level`` = business_write/privileged → 执行前
  挂起），审批通过后由 Runtime 真实执行那批工具调用并把结果回执（AUD-001/002/003）。
  文本关键词启发式 ``is_write_task`` 只保留为**无工具场景兜底** —— 仅当通道 runner
  没有工具能力（未接 Runtime 审批链路 / MCP 不可达）时才会被用到。
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterable, Mapping, Protocol

from runtime.approvals import (
    RISK_BUSINESS_WRITE,
    RISK_PRIVILEGED,
    CallFingerprintError,
    describe_risk,
    highest_risk,
    issue_approval_credential,
    normalize_risk_level,
)
from runtime.config_store import RuntimeStateStore
from runtime.context_budget import SessionKey, is_reset_command
from runtime.session_journal import record_approval_outcome
from runtime.channels.media import (
    Attachment,
    IngestResult,
    MediaIngestor,
    MediaLimits,
    MediaRef,
)
from runtime.channels.runner_result import (
    ChannelRunContext,
    ChannelRunResult,
    normalize_runner_result,
)
from runtime.channels.wecom_protocol import (
    AuthenticationError,
    Callback,
    CARD_ACTIONS,
    CARD_ACTION_APPROVE,
    CARD_ACTION_REJECT,
    CARD_TYPE_BUTTON_INTERACTION,
    CardAction,
    HeartbeatTimeout,
    MEDIA_MSG_TYPES,
    ProtocolError,
    RespondError,
    SUPPORTED_MSG_TYPES,
    extract_media_refs,
    extract_text,
    mentions_bot,
    message_type,
    parse_card_action,
    stream_body,
    template_card_body,
    update_template_card_body,
)
from shared.protocols.channel_schema import apply_channel_defaults

logger = logging.getLogger("flashagent.runtime.channels.wecom")

WRITE_HINTS = ("创建", "新建", "提交", "修改", "删除", "写入", "create", "update", "delete",
               "submit", "insert", "patch", "write")

#: **安全策略变更（v1.1.1 FIX-D9，人类裁决 2026-11-27）**：``allowed_users``
#: **留空 = 不做用户限制（放行所有入站用户）**；一旦登记用户，则仅白名单内用户可触发。
#: 这**明确覆盖** AUD-004（需求 §6.4「禁止默认任意用户」）的 fail-closed 默认 ——
#: 安全权衡已告知人类，人类选择「留空=允许所有人」以换取开箱可用（不必先登记 userid）。
#: 通道处于该开放状态时，首次入站会打一条 WARNING（见 ``OPEN_WHITELIST_WARNING``），
#: 让「这台通道对所有人开放」在运行日志/审计面可见；放行语义本身不因此改变。
OPEN_WHITELIST_WARNING = (
    "通道 %s 的 allowed_users 为空：按 v1.1.1 FIX-D9 人类裁决放行所有入站用户"
    "（覆盖 AUD-004 fail-closed）；如需限制访问，请在通道配置中登记允许用户"
)

#: 断线重连退避的硬上限（需求 WC-002：≤30s）。契约层已拒绝 >30 的配置，
#: 这里再夹一次，保证历史库中已存的大值也不会让退避突破 30 秒。
RECONNECT_MAX_CAP_SECONDS: float = 30.0

# ---------------------------------------------------------------------------
# 企微文本指令审批（v1.1.1 FIX-F3P0）
#
# 根因（已取证）：企微入站**没有任何审批命令路由** —— 「批准 xxx」「/approve」等文本
# 被逐字喂给 agent LLM 当普通消息，而真实审批链路是
#   Console POST /channels/{id}/approve → CHANNEL_COMMAND(approve) → WeComChannel.approve()
#     → ApprovalStore.decide 落库 →（批准时）带审批凭据重放工具调用
# 企微文本根本不经过这条链路，人类批复从未落库，local_exec 于是永远被拦。
#
# 修复口径：在 ``handle()`` 的文本入口**最前面**识别审批指令，命中则走
# ``WeComChannel.approve()``（与 Console 审批同一个函数、同一状态机、同一凭据），
# 并立刻回执 —— 审批指令不再进 LLM（LLM 无法也不应该把文本识别成审批信号）。
# ---------------------------------------------------------------------------

#: 审批指令的两种动作词（大小写不敏感；斜杠前缀已归一）。
#: v1.3.5 FIX-SKILL-WORKDIR-UX：「确认/确定」是真人最常用的批准词，旧词表没有它 →
#: 回复「确认」被当作普通业务消息喂给 LLM（白烧一次调用且永远批不下来）。
_APPROVE_COMMAND_VERBS = frozenset({"批准", "同意", "通过", "确认", "确定", "approve"})
_REJECT_COMMAND_VERBS = frozenset({"拒绝", "驳回", "否决", "reject", "deny"})

#: 裸动词允许的句末标点（「确认。」「批准！」等价于「确认」）。
_BARE_COMMAND_TRAILING = "。．.!！?？"


def parse_bare_approval_verb(text: str) -> bool | None:
    """整句只有一个动作词（可带 ``/`` 前缀与句末标点）→ ``True/False``；否则 ``None``。

    与 :func:`parse_approval_command` 分开：带单号的指令仍走严格语法；裸动词由通道层
    结合「本通道 pending 数量」解析（唯一 pending 才命中，多 pending 要求单号，避免误批）。
    纯业务话术（「确认一下地址」「批准这个方案」）不是裸动词，照常进 agent。
    """
    raw = str(text or "").strip()
    if not raw:
        return None
    normalized = raw.replace("\u3000", " ").strip()
    if normalized.startswith("/"):
        normalized = normalized[1:].strip()
    normalized = normalized.rstrip(_BARE_COMMAND_TRAILING).strip()
    if not normalized:
        return None
    lowered = normalized.lower()
    if lowered in _APPROVE_COMMAND_VERBS:
        return True
    if lowered in _REJECT_COMMAND_VERBS:
        return False
    return None

#: 审批单号形态（UUID 或 6~64 位 id 串）。刻意**不含中文**：像「批准这个方案」这类
#: 普通业务消息因此不会被误判成审批指令吞掉（仍然照常进 agent）。
APPROVAL_COMMAND_ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,64}$")

#: ``<动作> <单号>`` 的语法骨架：动作词 + 可选冒号/空白 + 可选用 ``<>`` 包裹的单号。
_APPROVAL_COMMAND_RE = re.compile(
    r"^(?P<verb>[^<>\s:：]+)\s*[:：]?\s*(?:<(?P<angle_id>[^<>\s]{1,64})>|(?P<id>[^\s<>]{1,64}))$"
)

#: ``ApprovalStore`` 未显式给 ttl 时的默认有效期（与 Channel 设置 ``approval_ttl_seconds``
#: 的默认值同口径；生产路径一律从通道配置注入）。
DEFAULT_APPROVAL_TTL_SECONDS = 900

#: 审批指令被拒绝（非审批人/过期/终态重放）时的统一回执前缀，便于用例与运维检索。
APPROVAL_COMMAND_DENIED_PREFIX = "审批指令未执行"

#: ``self.approve()`` 的机器结果 → 入站回执的 ``HandleResult.status``（可观测、可断言）。
_APPROVAL_COMMAND_STATUSES = {
    "executed": "approval_executed",
    "rejected": "approval_rejected",
    "pending_more": "approval_pending_more",
    "failed": "approval_failed",
    "already_decided": "approval_already_decided",
    "already_executed": "approval_already_executed",
    "in_progress": "approval_in_progress",
    "not_found": "approval_not_found",
    "no_runner": "approval_no_runner",
}

#: 决策审计口径（v1.3.1 AUDIT-FIX P2-1）：``HandleResult.status`` → ``fa_audit_events.outcome``。
#: 与 Console 侧 ``channel_approve`` 的 success/failure/denied 同词表：
#: - ``success``：决策落地（执行成功 / 拒绝生效 / 挂起续审）；
#: - ``failure``：已批准但执行失败 / runner 不可用（可重试）；
#: - ``denied``：**没有产生决策**（非审批人 / 四眼自批拒绝 / 已处理 / 过期 / 不存在）。
_DECISION_AUDIT_OUTCOMES = {
    "approval_executed": "success",
    "approval_rejected": "success",
    "approval_pending_more": "success",
    "approval_failed": "failure",
    "approval_no_runner": "failure",
    "approval_denied": "denied",
    "approval_self_forbidden": "denied",
    "approval_already_decided": "denied",
    "approval_already_executed": "denied",
    "approval_in_progress": "denied",
    "approval_expired": "denied",
    "approval_not_found": "denied",
}


def parse_approval_command(text: str) -> tuple[bool, str] | None:
    """把入站文本解析成审批指令 ``(approved, approval_id)``；非指令返回 ``None``。

    接受的写法（大小写不敏感、可带 ``/`` 前缀、单号可用 ``<>`` 包裹、全角空格/冒号等价）::

        批准 <approval_id>    同意 <approval_id>    通过 <approval_id>
        拒绝 <approval_id>    驳回 <approval_id>
        /approve <approval_id>   approve <approval_id>
        /reject <approval_id>    reject <approval_id>   deny <approval_id>

    **刻意从严**：单号必须是 6~64 位 ``[A-Za-z0-9_-]``，且动作词必须位于句首。
    因此「批准这个方案」「帮我拒绝供应商」「approve all」都**不是**审批指令 ——
    它们照常进入 agent，不会被静默吃掉；审批指令的误吞代价（任务消失）远高于多一次
    自然语言往返。
    """
    raw = str(text or "").strip()
    if not raw:
        return None
    normalized = raw.replace("\u3000", " ").strip()
    if normalized.startswith("/"):
        normalized = normalized[1:].strip()
    match = _APPROVAL_COMMAND_RE.match(normalized)
    if match is None:
        return None
    verb = match.group("verb").strip().lower()
    approval_id = (match.group("angle_id") or match.group("id") or "").strip()
    if not APPROVAL_COMMAND_ID_RE.match(approval_id):
        return None
    if verb in _APPROVE_COMMAND_VERBS:
        return True, approval_id
    if verb in _REJECT_COMMAND_VERBS:
        return False, approval_id
    return None


def approver_mapping(approvers: Iterable[str] | None) -> dict[str, str]:
    """把 Channel 设置 ``approvers``（``["wecom_userid=console_username", ...]``）解析成表。

    - 条目没有 ``=`` 时，userid 自己即决策人标识（Console 用户名可后续补登）；
    - 空条目/空 userid 直接忽略（不产生「万能审批人」）；
    - **不做任何身份猜测**：表里没有的 userid 就是非审批人（fail-closed）。
    """
    mapping: dict[str, str] = {}
    for entry in approvers or []:
        value = str(entry).strip()
        if not value:
            continue
        userid, _, username = value.partition("=")
        userid = userid.strip()
        if not userid:
            continue
        mapping[userid] = username.strip() or userid
    return mapping


def resolve_approver(
    approvers: Iterable[str] | None, allowed_users: Iterable[str] | None, user_id: str
) -> tuple[str | None, str]:
    """判定企微发送者能否审批，返回 ``(decided_by, 拒绝原因)``。

    权限口径（v1.3.5 FIX-CONVERSATION-APPROVAL：会话者模式）：

    1. 配置了 ``approvers`` → **只有名单内的企微 userid 能审批**，``decided_by`` 用映射到的
       Console 用户名（没写映射值时用 userid 本身）；名单外一律 ``NOT_APPROVER``。
    2. 未配置 ``approvers`` → **回落通道既有的 ``allowed_users``**（入站白名单即是本通道
       被授权的用户集合，也是升级前的既有权限口径）；名单外一律 ``NOT_APPROVER``。
    3. 两者都没有 → **会话者模式**：任何入站会话用户都能审批（``decided_by`` = 该企微
       userid）。人类裁决（v1.3.5）：「不要白名单权限设置，谁用企微会话谁就能审批」。

    会话者模式与 v1.1.1 FIX-D9 同口径：D9 已把「``allowed_users`` 留空」改成**放行所有
    入站用户**，此时「谁能触发任务」本就是「任何能跟 bot 对话的人」；再把「谁能审批」
    fail-closed 成「没人」，只会让挂起的写操作永远停在 pending（v1.3.4 现网「卡片不弹、
    文本审批被拒」的真因之一）。因此两者皆空时**审批权与会话权同宽**，不再有第二种
    隐藏白名单。

    安全边界仍然存在（不因本模式消失）：

    - 有白名单（``approvers`` 或 ``allowed_users``）时口径不变，名单外一律拒绝；
    - 审批单号是 ``uuid4``（6~64 位），未收到卡片/回执的人无从枚举；
    - 审计照旧记录 ``decided_by``（企微 userid 或映射账号）与 ``decided_actor``；
    - 四眼 ``require_four_eyes`` 若开启仍然生效（:func:`self_approval_forbidden`）：
      **审批人 ≠ 发起人**。单用户部署开四眼时，会话者模式下属实无人可批 —— 这是四眼
      的语义而不是缺陷，部署侧须二选一（关四眼，或用第二个企微账号审批）。
    """
    mapping = approver_mapping(approvers)
    if mapping:
        decided_by = mapping.get(user_id)
        return (decided_by, "") if decided_by else (None, "NOT_APPROVER")
    allowed = {str(user).strip() for user in (allowed_users or []) if str(user).strip()}
    if allowed:
        if user_id in allowed:
            return user_id, ""
        return None, "NOT_APPROVER"
    # v1.3.5 FIX-CONVERSATION-APPROVAL：两者皆空 = 会话者模式（开放入站 = 开放审批）。
    actor = str(user_id or "").strip()
    if actor:
        return actor, ""
    return None, "NOT_APPROVER"


def approver_identity_verified(
    approvers: Iterable[str] | None, user_id: str
) -> bool:
    """决策人身份是否**显式登记**（MINOR-3，security）：只回答可核验性，不放宽授权。

    ``approvers=["ZhuJun"]`` / 未配 ``approvers`` 回落 ``allowed_users`` 两种口径下，
    ``decided_by`` 只是把企微 userid 当 Console 用户名用 —— 这个用户名是否真的存在、
    是否 active、是否具备 ``channels:write`` **这里无法判定**（需要 Console DB/RBAC，
    属 v1.2 F3 P1 的保存侧校验）。因此审批项必须显式标记「该身份未经核验」：
    ``decided_by_verified=false``，避免审计把配置里编出来的用户名当成真实账号。
    """
    for entry in approvers or []:
        value = str(entry).strip()
        if not value:
            continue
        entry_userid, sep, username = value.partition("=")
        if entry_userid.strip() != str(user_id).strip():
            continue
        return bool(sep and username.strip())
    return False


def self_approval_forbidden(
    item: Mapping[str, Any], decided_by: str, approvers: Iterable[str] | None
) -> bool:
    """四眼原则（D9）：审批人是否就是**发起人**（同一映射账号）。

    发起人身份取审批项落盘的 ``user_id``（企微 userid，P0 ``ApprovalStore.create``
    写入）；两边都先经 ``approvers`` 映射成 Console 账号再比较，避免
    「企微 userid = 发起人」「Console 用户名 = 审批人」两种口径对不上。

    只在 ``require_four_eyes`` 开启时由调用方使用（D9：默认关闭 —— 单人小团队
    默认开启会导致无人能审批）；这里是**纯判定**，不做授权放宽。
    """
    initiator = str(item.get("user_id") or "").strip()
    if not initiator or not str(decided_by or "").strip():
        return False
    initiator_account = approver_mapping(approvers).get(initiator, initiator)
    return initiator_account == str(decided_by).strip()


def _looks_like_business_number(approval_id: str) -> bool:
    """单号形如业务数字（``20241127`` / ``12345678``）而不是审批单号（MINOR-5）。

    真实审批单号是 ``uuid4``（含字母或连字符）。纯数字 6~64 位绝不可能是审批单号，
    因此「同意 20241127」这类业务话术在单号不存在时必须**回落 agent**，不能被审批
    路由吞掉（旧实现回执「未找到审批单」，用户的业务消息凭空消失）。
    """
    text = str(approval_id or "").strip()
    return len(text) >= 6 and text.isdigit()


def _parse_iso(value: str) -> datetime | None:
    """解析 ``utc_now()`` 产出的 ISO 时间串（``...Z`` 或带偏移）；失败返回 ``None``。"""
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def approval_expires_at(item: dict[str, Any], ttl_seconds: int | float) -> str:
    """审批项的有效期（ISO 串）。

    新审批项在 ``create()`` 时就写入 ``expires_at``；**历史审批项**（升级前创建的
    JSON 里没有该字段）按 ``created_at + ttl`` 现算，语义一致且不需要迁移。
    时间不可解析时返回空串（= 不做过期判定，绝不因脏数据把审批卡成永久不可批）。
    """
    explicit = str(item.get("expires_at") or "").strip()
    if explicit:
        return explicit
    created = _parse_iso(str(item.get("created_at") or ""))
    if created is None:
        return ""
    return (created + timedelta(seconds=float(ttl_seconds))).isoformat().replace("+00:00", "Z")


def approval_is_expired(
    item: dict[str, Any], ttl_seconds: int | float, *, now: datetime | None = None
) -> bool:
    """审批项是否已过有效期（无 ``expires_at`` 可解析时视为未过期）。"""
    expires = _parse_iso(approval_expires_at(item, ttl_seconds))
    if expires is None:
        return False
    return (now or datetime.now(timezone.utc)) >= expires


def approval_remaining_seconds(
    item: dict[str, Any], ttl_seconds: int | float, *, now: datetime | None = None
) -> float | None:
    """审批项**真实剩余**有效秒数（MINOR-1）；时间不可解析返回 ``None``。

    回执文案此前按**配置 TTL** 写「N 分钟内有效」，对已挂起一段时间的审批项是错的
    （构造一个「已过 800s / TTL 900」的项，回执仍写「15 分钟内有效」）。这里按
    ``expires_at``（历史项按 ``created_at + ttl`` 现算）扣掉已流逝时间；已过期返回
    ``<= 0``，调用方据此给出「已过期」而不是虚假的有效期。
    """
    expires = _parse_iso(approval_expires_at(item, ttl_seconds))
    if expires is None:
        return None
    return (expires - (now or datetime.now(timezone.utc))).total_seconds()


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


# ---------------------------------------------------------------------------
# v1.3.1 F3 P1：企微原生审批卡片（U1–U4 真机取证后的实现层）
#
# 约束来源 docs/f3_u1_probe_report.md §7：
#   1) 事件必须 5 秒内回帧（回帧 = 更新卡片）；
#   2) 平台对重复点击完全不去重 → 业务侧 msgid/approval_id 一次性消费；
#   3) 更新体必须是同类型完整 button_interaction 卡（text_notice 兜底 40058）；
#   4) 不 ACK 不会重投 → 事件先落「待处理事件」台账再决策；
#   5) 离线期间点击会丢 → 卡片带时效 + 断线可观测 + 重连按 approval_id 刷新；
#   6) from.userid 明文依赖超管创建 → 加密 userid fail-closed。
# ---------------------------------------------------------------------------

#: 事件回帧预算（秒）。官方窗口 5 秒；留 1.5 秒余量给落盘/回帧网络开销。
CARD_ACK_BUDGET_SECONDS = 3.5
#: 单次审批最多给多少个企微审批人各发一张卡（task_id 逐个唯一）。
CARD_MAX_RECIPIENTS = 20
#: 卡片「参数摘要」里最多列出的工具数。
CARD_MAX_TOOLS = 5

#: 卡片状态 → 标题（更新卡片时只改标题/副标题，按钮与 task_id 保持同类型）。
CARD_TITLES = {
    "pending": "FlashAgent 高危操作待审批",
    "processing": "FlashAgent 审批处理中",
    "approved": "FlashAgent 审批已同意",
    "rejected": "FlashAgent 审批已拒绝",
    "expired": "FlashAgent 审批已过期",
    "decided": "FlashAgent 审批已处理",
    "denied": "FlashAgent 审批未执行",
    "self_forbidden": "FlashAgent 审批未执行（四眼）",
    "failed": "FlashAgent 审批执行失败",
}
#: 卡片状态 → 副标题（人可见的最终口径）。
CARD_STATUS_LINES = {
    "pending": "请点击下方「同意」或「拒绝」按钮；本卡片在有效期内可用。",
    "processing": "已收到你的点击，正在处理，请稍候…",
    "approved": "已同意，审批通过（任务已/正在执行）。",
    "rejected": "已拒绝，本次写操作不会执行。",
    "expired": "已过期，本次点击未执行；请让发起人重新发起任务。",
    "decided": "该审批单已被处理（重复点击不会重复执行）。",
    "denied": "你不在本通道审批人名单内（或身份无法识别），本次点击未执行。",
    "self_forbidden": "四眼原则：发起人不能审批自己发起的任务，本次点击未执行。",
    "failed": "审批已通过，但本次执行失败（可再次点击「同意」重试）。",
}


def tool_argument_digest(tool: dict[str, Any]) -> str:
    """工具参数的 ``sha256`` 摘要（前 8 位）。

    卡片**绝不展示参数值**（可能含令牌/命令）；只给「工具名 + 参数指纹」，人类可据此
    核对「批准的是哪一次调用」，同时不把敏感值写进企微消息历史（D13）。
    """
    arguments = tool.get("arguments")
    payload = json.dumps(arguments, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:8]


def card_ineligible_reason(item: dict[str, Any], config: "WeComConfig") -> str | None:
    """不推卡的**可观测原因码**；可以推卡时返回 ``None``。

    三类（v1.3.5 FIX-SKILL-WORKDIR-UX，与 ``approval_card_enabled`` 一起落 ``channel.log``
    与通道 status 的 ``last_card_skip_reason``，让「不弹」一眼可判）：

    - ``flag_off``：``approval_card_enabled=false``；
    - ``no_pending_tool_calls``：关键词兜底审批（没有可批准的具体调用）；
    - ``risk_gated``：风险级不是 privileged 且 ``approval_card_business_write=false``。
    """
    if not config.approval_card_enabled:
        return "flag_off"
    if not (item.get("pending_tool_calls") or []):
        return "no_pending_tool_calls"
    risk = approval_risk_level(item)
    if risk == "privileged":
        return None
    if config.approval_card_business_write and risk == "business_write":
        return None
    return "risk_gated"


def card_eligible(item: dict[str, Any], config: "WeComConfig") -> bool:
    """该审批项是否应推原生卡片（feature flag + 风险级门控）。

    - flag 关闭 → 一律不推（回退 P0 文本指令审批，审批链路不变）；
    - 默认只推 ``privileged``（D12）；``approval_card_business_write=true`` 时
      ``business_write`` 也推；
    - 无工具调用的关键词兜底审批（``approval_reason=keyword_fallback``）不推卡
      —— 卡片的价值是「批准具体调用」，没有调用就没有可批准的内容。
    """
    return card_ineligible_reason(item, config) is None


def looks_like_encrypted_userid(user_id: str) -> bool:
    """判断 ``from.userid`` 是否像**加密 userid**（约束5）。

    官方语义：智能机器人创建者**不是**企业超管时，事件里的 ``from.userid`` 是加密
    userid（需走 ``path/101521`` 转换），而明文 userid 最长 64 字符。这里只做形态
    提示（长且 base64 字符集），**授权判定永远以 approvers 映射为准**：映射表里没有
    就是 ``NOT_APPROVER``（fail-closed），这个判断只用于给出「加密 userid」的明确
    错误文案，避免运维把「全拒」误诊为配置笔误。
    """
    text = str(user_id or "").strip()
    if len(text) <= 64:
        return False
    return re.fullmatch(r"[A-Za-z0-9_\-+/=]+", text) is not None


def card_recipients(config: "WeComConfig", *, session_user: str | None = None) -> list[str]:
    """卡片收件人（企微 userid 列表）：``approvers`` → ``allowed_users`` → **会话发起者**。

    与 P0 文本指令审批的授权口径**同源**（``resolve_approver``）：卡片只发给有审批权
    的人。前两级（白名单）照旧；两者都空时进入**会话者模式**（v1.3.5
    FIX-CONVERSATION-APPROVAL）：收件人 = 本次会话的发起者 ``session_user``（触发这批
    工具调用的入站用户，由 ``ApprovalStore`` 把消息 ``user_id`` 落进审批项）。

    修复的真因（``docs/diag_local_exec_issues_20261202.md``）：v1.3.4 现网
    ``approvers`` 与 ``allowed_users`` 皆空 → 旧实现返回 ``[]`` → ``no_approver``
    静默跳过 → 卡片永不弹出，人类只能看到文本回执。现在卡片发给发起者本人，
    「谁发起、谁批准」在同一段企微会话里闭环；有白名单时仍严格按白名单（不回归）。

    ``session_user`` 为空（历史审批项缺 ``user_id``）时返回 ``[]`` —— 没有收件人就
    如实走 ``no_approver`` 可观测分支，绝不猜一个人发出去。
    """
    mapping = approver_mapping(config.approvers)
    if mapping:
        candidates = list(mapping)
    else:
        candidates = [
            str(user).strip() for user in (config.allowed_users or []) if str(user).strip()
        ]
    if not candidates:
        initiator = str(session_user or "").strip()
        candidates = [initiator] if initiator else []
    seen: set[str] = set()
    result: list[str] = []
    for user_id in candidates:
        if user_id in seen:
            continue
        seen.add(user_id)
        result.append(user_id)
    return result[:CARD_MAX_RECIPIENTS]


def approval_card_task_id(approval_id: str, index: int) -> str:
    """第 N 个收件人的 ``task_id``。

    真机约束：``task_id`` 同 bot **不可重复**，因此多审批人时不能都用 ``approval_id``。
    第一个收件人用 ``approval_id``（单审批人部署 = 字面要求），后续用
    ``<approval_id>-<n>``；映射关系落在审批项 ``card_tasks`` 上（事件按 task_id 反查）。
    """
    return approval_id if index <= 0 else f"{approval_id}-{index + 1}"


def card_followup_task_id(base_task_id: str, seq: int) -> str:
    """刷新/补发用的**派生新** ``task_id``（MINOR-3）。

    真机约束：``task_id`` 同 bot **不可重复**。而重连刷新与「超 5 秒预算补发」都是
    ``aibot_send_msg``（**新消息**，不是更新帧），沿用原 ``task_id`` 会在真机被拒
    （展示静默失败）。因此每次新消息都派生一个全新 id，并登记进审批项 ``card_tasks``
    —— 事件按 task_id 反查（``get_by_task_id``）仍然命中同一审批单。

    ``seq`` 由 :meth:`ApprovalStore.allocate_card_task` 单调分配并随审批项落盘，
    进程重启后继续递增（不会与历史 id 撞车）。
    """
    return f"{base_task_id}#r{seq}"


def build_approval_card(
    item: dict[str, Any],
    *,
    task_id: str,
    ttl_seconds: int | float,
    state: str = "pending",
    actor: str = "",
    note: str = "",
) -> dict[str, Any]:
    """构造 ``button_interaction`` 审批卡片体（无敏感信息，带时效文案）。

    卡片可见内容：任务摘要（用户自己发的原文，≤200 字符）、风险级、工具名、
    **参数 sha256 摘要**、有效窗口；按钮 ``key`` 只有 ``approve``/``reject``，
    ``task_id`` 承载审批单定位。令牌/参数值/凭据一律不进卡片（D13）。
    """
    approval_id = str(item.get("id") or "")
    summary = " ".join(str(item.get("text") or "").split())[:200]
    pending = list(item.get("pending_tool_calls") or [])
    risk = approval_risk_level(item) or RISK_BUSINESS_WRITE
    names = list(dict.fromkeys(str(tool.get("name") or "tool") for tool in pending))
    tool_text = "、".join(names[:CARD_MAX_TOOLS]) or "（无工具调用）"
    if len(names) > CARD_MAX_TOOLS:
        tool_text += f" 等 {len(names)} 个"
    digests = [
        f"{str(tool.get('name') or 'tool')}:sha256:{tool_argument_digest(tool)}"
        for tool in pending[:CARD_MAX_TOOLS]
    ]
    ttl = int(ttl_seconds or DEFAULT_APPROVAL_TTL_SECONDS)
    remaining = approval_remaining_seconds(item, ttl)
    if remaining is None:
        window = f"约 {max(1, int(round(ttl / 60)))} 分钟内有效"
    elif remaining <= 0:
        window = "已过期"
    else:
        window = f"约 {max(1, int(round(remaining / 60)))} 分钟内有效"
    status_line = CARD_STATUS_LINES.get(state, CARD_STATUS_LINES["pending"])
    if actor:
        status_line = f"{status_line}（操作人：{actor}）"
    if note:
        status_line = f"{status_line}\n{note}"
    card = {
        "card_type": CARD_TYPE_BUTTON_INTERACTION,
        "source": {"desc": "FlashAgent", "desc_color": 0},
        "main_title": {
            "title": CARD_TITLES.get(state, CARD_TITLES["pending"]),
            "desc": f"任务：{summary or '（无内容）'}",
        },
        "sub_title_text": status_line,
        "horizontal_content_list": [
            {"keyname": "单号", "value": approval_id[:8] or task_id[:8]},
            {"keyname": "风险级", "value": risk},
            {"keyname": "待执行工具", "value": tool_text},
            {"keyname": "参数摘要", "value": "；".join(digests) or "无"},
            {"keyname": "时效", "value": window},
        ],
        "button_list": [
            {"text": "同意", "style": 1, "key": CARD_ACTION_APPROVE},
            {"text": "拒绝", "style": 2, "key": CARD_ACTION_REJECT},
        ],
        "task_id": task_id,
    }
    if state != "pending" and note:
        card["horizontal_content_list"].append({"keyname": "处理说明", "value": note[:80]})
    return card


#: 文本指令/Console 决策后的 ``HandleResult.status`` 集合：命中的话卡片要同步到
#: 最终展示状态（否则用户在企微看到一张「还能点」的卡）。
CARD_DECISION_RESULT_STATUSES = frozenset({
    "approval_executed", "approval_rejected", "approval_failed",
    "approval_pending_more", "approval_already_decided",
    "approval_already_executed", "approval_expired",
})


def card_state_for_result(status: str) -> str:
    """``WeComChannel.approve`` 的机器状态 → 卡片展示状态。"""
    mapping = {
        "executed": "approved",
        "rejected": "rejected",
        "pending_more": "approved",
        "failed": "failed",
        "already_decided": "decided",
        "already_executed": "approved",
        "in_progress": "processing",
        "not_found": "decided",
        "no_runner": "failed",
        "approval_executed": "approved",
        "approval_rejected": "rejected",
        "approval_pending_more": "approved",
        "approval_failed": "failed",
        "approval_already_decided": "decided",
        "approval_already_executed": "approved",
        "approval_in_progress": "processing",
        "approval_not_found": "decided",
        "approval_expired": "expired",
        "approval_denied": "denied",
        "approval_self_forbidden": "self_forbidden",
        "approval_no_runner": "failed",
    }
    return mapping.get(str(status or ""), "decided")


def _fsync_directory(directory: Path) -> None:
    """``rename`` 之后 fsync 父目录（MINOR-4：目录项落盘才叫持久化）。

    ``fsync(file)`` 只保证**文件内容**不撕裂；``os.replace`` 改的是目录项，断电时
    目录项可能还没落盘，重启后会回退到**旧文件**（丢最新事件/审批状态）。因此原子写
    必须在 rename 后 fsync 父目录。个别文件系统不支持对目录 fsync：只告警不中断写
    （总不能因为 fsync 不支持就让审批状态写不进去）。
    """
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    try:
        dir_fd = os.open(str(directory), flags)
    except OSError as exc:  # pragma: no cover - 平台/文件系统边界
        logger.warning(
            "directory fsync open failed path=%s error=%s", directory, type(exc).__name__
        )
        return
    try:
        os.fsync(dir_fd)
    except OSError as exc:  # pragma: no cover - 平台/文件系统边界
        logger.warning(
            "directory fsync failed path=%s error=%s", directory, type(exc).__name__
        )
    finally:
        os.close(dir_fd)


def _atomic_write(path: Path, payload: dict[str, Any]) -> None:
    """原子写 JSON：临时文件 → fsync(file) → rename → fsync(dir)。

    台账/审批项靠本函数实现「先持久化后决策」，断电也不能回退到旧版本
    （MINOR-4：rename 之后补目录 fsync）。
    """
    import tempfile

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
    _fsync_directory(path.parent)


@dataclass(slots=True)
class WeComConfig:
    bot_id: str
    runtime_id: str
    name: str = ""
    allowed_users: list[str] = field(default_factory=list)
    allowed_groups: list[str] = field(default_factory=list)
    require_mention: bool = True
    ack_message: str = ""
    max_segment_chars: int = 1200
    write_approval_required: bool = True
    #: 企微文本指令审批的授权名单（``wecom_userid=console_username``）；空 = 回落
    #: ``allowed_users``；两者皆空 = **会话者模式**（v1.3.5 FIX-CONVERSATION-APPROVAL：
    #: 任何入站会话用户可审批，卡片发给会话发起者）。见 :func:`resolve_approver`。
    approvers: list[str] = field(default_factory=list)
    #: 企微文本审批指令的有效期（秒）：超期指令一律拒绝（防重放/防陈旧授权）。
    approval_ttl_seconds: int = DEFAULT_APPROVAL_TTL_SECONDS
    #: 四眼原则（设计 D9，默认关闭）：开启后**发起人不能审批自己发起的任务**
    #: （卡片点击与文本指令共用同一判定，拒绝原因 ``SELF_APPROVAL_FORBIDDEN``）。
    require_four_eyes: bool = False
    #: v1.3.1 F3 P1：审批挂起时是否向审批人发送企微原生按钮卡片。
    approval_card_enabled: bool = True
    #: 是否也把 ``business_write`` 风险级推成卡片（默认只推 ``privileged``）。
    approval_card_business_write: bool = False
    dedupe_ttl_seconds: int = 300
    reconnect_max_seconds: float = 30.0
    heartbeat_seconds: float = 15.0
    long_connection_url: str = ""
    #: 出站发送地址（http(s)）；空表示走长连接回帧
    outbound_url: str = ""
    #: BotSecret 所在环境变量名（SecretRef 注入点）；空表示不注入凭据（仅 Mock 允许）
    secret_env: str = ""
    #: BotSecret 的 SecretRef 名（v1.3.1 方案乙）：非空时**优先**于 ``secret_env``，
    #: 由 Console 在 CONFIG_FETCH 应答里注入、Runtime 从 0600 ``secrets.json`` 解析；
    #: 解析失败 fail-closed（绝不回落容器 env/别的密钥）。只含引用名，绝不含明文。
    bot_secret_ref: str = ""
    #: SecretRef 名称（仅用于日志/可观测，绝不含明文）
    secret_ref_name: str = ""

    @classmethod
    def from_settings(
        cls, settings: dict[str, Any], *, runtime_id: str, name: str = ""
    ) -> "WeComConfig":
        # MINOR-05：默认值只从契约源 ``shared.protocols.channel_schema`` 取，
        # 适配器不再硬编码第二套默认值（避免「契约改了、Runtime 没改」的漂移）。
        settings = apply_channel_defaults("wecom", settings)
        return cls(
            bot_id=str(settings.get("bot_id") or ""),
            runtime_id=runtime_id,
            name=name,
            allowed_users=list(settings.get("allowed_users") or []),
            allowed_groups=list(settings.get("allowed_groups") or []),
            require_mention=bool(settings.get("require_mention", True)),
            ack_message=str(settings.get("ack_message") or ""),
            max_segment_chars=int(settings.get("max_segment_chars", 1200)),
            write_approval_required=bool(settings.get("write_approval_required", True)),
            approvers=[
                str(entry) for entry in (settings.get("approvers") or []) if str(entry).strip()
            ],
            approval_ttl_seconds=int(
                settings.get("approval_ttl_seconds") or DEFAULT_APPROVAL_TTL_SECONDS
            ),
            require_four_eyes=bool(settings.get("require_four_eyes", False)),
            approval_card_enabled=bool(settings.get("approval_card_enabled", True)),
            approval_card_business_write=bool(
                settings.get("approval_card_business_write", False)
            ),
            dedupe_ttl_seconds=int(settings.get("dedupe_ttl_seconds", 300)),
            reconnect_max_seconds=float(settings.get("reconnect_max_seconds", 30)),
            heartbeat_seconds=float(settings.get("heartbeat_seconds", 15)),
            long_connection_url=str(settings.get("long_connection_url") or ""),
            outbound_url=str(settings.get("outbound_url") or ""),
            secret_env=str(settings.get("secret_env") or ""),
            bot_secret_ref=str(settings.get("bot_secret_ref") or ""),
            secret_ref_name=str(settings.get("secret_ref_name") or ""),
        )


@dataclass(slots=True)
class InboundMessage:
    msg_id: str
    user_id: str
    chat_type: str  # single | group
    chat_id: str = ""
    text: str = ""
    mentions_bot: bool = False
    timestamp: str = ""
    #: 回调 ``msgtype``（text/image/file/voice/mixed/...）：WC-002 的分类日志与
    #: 「未知类型如实回执」都以此为准，不再靠「文本是否为空」猜测。
    msg_type: str = ""
    #: 待下载的媒体引用（协议解析结果，未落盘）；由通道异步下载后填进 attachments。
    media_refs: list[MediaRef] = field(default_factory=list)
    #: 已下载并落盘到工作区的附件（图片/文件/语音/视频）。
    attachments: list[Attachment] = field(default_factory=list)
    #: 媒体接收失败明细（``kind/name/code/detail``）：必须回执给用户，不许静默。
    media_errors: list[dict[str, Any]] = field(default_factory=list)
    #: 是否被强制转成可读回复的「不支持类型」消息（如 location/miniprogram）。
    unsupported_type: str = ""

    @property
    def conversation_id(self) -> str:
        return f"group:{self.chat_id}" if self.chat_type == "group" else f"dm:{self.user_id}"

    @property
    def supported_type(self) -> bool:
        return not self.msg_type or self.msg_type in SUPPORTED_MSG_TYPES

    def session_key(self, runtime_id: str) -> str:
        return SessionKey(
            runtime_id=runtime_id, channel="wecom", user_id=self.user_id,
            conversation_id=self.conversation_id,
        ).as_string()


def inbound_from_callback(callback: Callback) -> InboundMessage:
    """把真实协议回调（``aibot_msg_callback`` 的 ``body``）映射成 ``InboundMessage``。

    字段依据官方 SDK ``types/message.py`` / ``client.py``：``msgid``、``from.userid``、
    ``chattype``、``chatid``、``create_time``、``msgtype`` + 各类型内容对象。

    媒体消息（image/file/voice/video/mixed）的 ``url`` + ``aeskey`` 解析成
    :attr:`InboundMessage.media_refs`，由通道在**白名单/去重校验之后**下载并落盘
    （人类实测缺口 t_fd917460：旧实现只生成 ``[图片]`` 占位符，媒体从未下载）。
    """
    body = callback.body
    chat_type = str(body.get("chattype") or "single")
    from_info = body.get("from")
    user_id = ""
    if isinstance(from_info, dict):
        user_id = str(from_info.get("userid") or "")
    user_id = user_id or str(body.get("from_userid") or "unknown")
    chat_id = str(body.get("chatid") or (user_id if chat_type == "single" else ""))
    msg_id = str(body.get("msgid") or "")
    if not msg_id:
        msg_id = f"{chat_id}_{body.get('create_time') or ''}"
    msg_type = message_type(body)
    return InboundMessage(
        msg_id=msg_id,
        user_id=user_id,
        chat_type=chat_type,
        chat_id=chat_id,
        text=extract_text(body),
        mentions_bot=mentions_bot(body),
        timestamp=str(body.get("create_time") or ""),
        msg_type=msg_type,
        media_refs=[MediaRef(**item) for item in extract_media_refs(body)],
    )


class DedupeStore:
    """按 msg_id 的去重（TTL）；持久化保证断线重连/进程重启后仍有效。"""

    def __init__(self, path: str | Path | None, *, ttl_seconds: int = 300) -> None:
        self.path = Path(path) if path else None
        self.ttl_seconds = ttl_seconds
        self._seen: dict[str, float] = {}
        if self.path is not None:
            try:
                value = json.loads(self.path.read_text(encoding="utf-8"))
                self._seen = {str(k): float(v) for k, v in (value.get("seen") or {}).items()}
            except (OSError, ValueError, AttributeError):
                self._seen = {}

    def _prune(self, now: float) -> None:
        cutoff = now - self.ttl_seconds
        self._seen = {k: v for k, v in self._seen.items() if v >= cutoff}

    def seen(self, msg_id: str) -> bool:
        now = time.time()
        self._prune(now)
        return msg_id in self._seen

    def mark(self, msg_id: str) -> None:
        now = time.time()
        self._seen[msg_id] = now
        if self.path is not None:
            _atomic_write(self.path, {"seen": self._seen})


class CardEventStore:
    """模板卡片事件台账（v1.3.1 F3 P1：先持久化后决策 + 一次性消费）。

    真机约束（U4，``docs/f3_u1_probe_report.md`` §5.3/§5.4）：

    - 企微对重复点击**完全不去重**，不 ACK 也不重投 —— 事件丢了没有任何平台兜底；
    - 因此收到事件后**第一件事**是落盘（本台账），再做校验/决策；
    - ``msgid`` 是平台每次点击生成的唯一标志，作为幂等键：同一帧被重放/进程重启后
      再次处理时，``record()`` 返回 ``(entry, False)``，调用方只更新卡片不再决策。

    运行时不接 PG（无数据库凭据），台账是与 ``ApprovalStore`` 同口径的**原子 JSON**
    （``_atomic_write`` + fsync + rename），单写者进程内串行；唯一性由 ``msgid`` 键
    保证。决策失败时保留 ``status=pending`` + ``error``，「无自动重投、失败不丢」。
    """

    #: 台账上限（超出丢弃最旧的**已处理**条目；pending 条目永不丢弃）。
    MAX_ITEMS = 500

    def __init__(self, path: str | Path | None, *, max_items: int | None = None) -> None:
        self.path = Path(path) if path else None
        self.max_items = int(max_items or self.MAX_ITEMS)
        self._items: dict[str, dict[str, Any]] = {}
        if self.path is not None:
            try:
                payload = json.loads(self.path.read_text(encoding="utf-8"))
                self._items = {
                    str(key): dict(value)
                    for key, value in (payload.get("events") or {}).items()
                    if isinstance(value, dict)
                }
            except (OSError, ValueError, AttributeError):
                self._items = {}

    def _persist(self) -> None:
        if self.path is not None:
            _atomic_write(self.path, {"events": self._items})

    def _prune(self) -> None:
        if len(self._items) <= self.max_items:
            return
        done = [
            key for key, value in self._items.items()
            if str(value.get("status") or "") not in {"pending", "processing"}
        ]
        overflow = len(self._items) - self.max_items
        for key in done[:overflow]:
            self._items.pop(key, None)

    def record(self, event: Mapping[str, Any]) -> tuple[dict[str, Any], bool]:
        """持久化一条事件（**决策之前**调用）；返回 ``(entry, created)``。"""
        key = str(event.get("msgid") or "").strip()
        if not key:
            raise ValueError("卡片事件缺少 msgid，无法做幂等消费")
        existing = self._items.get(key)
        if existing is not None:
            existing["duplicates"] = int(existing.get("duplicates") or 0) + 1
            existing["last_seen_at"] = utc_now()
            self._persist()
            return dict(existing), False
        entry = {**dict(event), "msgid": key, "status": "pending",
                 "attempts": 0, "recorded_at": utc_now(), "duplicates": 0}
        self._items[key] = entry
        self._prune()
        self._persist()
        return dict(entry), True

    def mark(
        self,
        msgid: str,
        *,
        status: str,
        approval_id: str = "",
        outcome: str = "",
        error: str = "",
    ) -> dict[str, Any] | None:
        entry = self._items.get(str(msgid or "").strip())
        if entry is None:
            return None
        entry["status"] = status
        entry["attempts"] = int(entry.get("attempts") or 0) + 1
        entry["processed_at"] = utc_now()
        if approval_id:
            entry["approval_id"] = approval_id
        if outcome:
            entry["outcome"] = outcome
        if error:
            entry["error"] = error
        self._persist()
        return dict(entry)

    def get(self, msgid: str) -> dict[str, Any] | None:
        entry = self._items.get(str(msgid or "").strip())
        return dict(entry) if entry is not None else None

    def pending(self) -> list[dict[str, Any]]:
        return [
            dict(entry) for entry in self._items.values()
            if str(entry.get("status") or "") in {"pending", "processing"}
        ]

    def count(self) -> int:
        return len(self._items)

    def pending_count(self) -> int:
        return len(self.pending())


class ApprovalStore:
    """写任务审批（WC-006）：挂起 → 批准/拒绝 → 最多执行一次。"""

    def __init__(self, path: str | Path | None, *, ttl_seconds: int = DEFAULT_APPROVAL_TTL_SECONDS) -> None:
        self.path = Path(path) if path else None
        #: 审批项的有效期（秒）。只用于**写入** ``expires_at`` 与文本指令的过期判定；
        #: Console 审批路径的行为不变（RBAC + CSRF + 审计仍由 Console 强制）。
        self.ttl_seconds = int(ttl_seconds or DEFAULT_APPROVAL_TTL_SECONDS)
        self._items: dict[str, dict[str, Any]] = {}
        if self.path is not None:
            try:
                self._items = json.loads(self.path.read_text(encoding="utf-8")).get("items", {})
            except (OSError, ValueError, AttributeError):
                self._items = {}

    def _persist(self) -> None:
        if self.path is not None:
            _atomic_write(self.path, {"items": self._items})

    def create(
        self,
        *,
        message: InboundMessage,
        session_key: str,
        text: str,
        pending_tool_calls: list[dict[str, Any]] | None = None,
        approval_reason: str = "",
    ) -> dict[str, Any]:
        approval_id = str(uuid.uuid4())
        # AUD-001/003：待审批的**具体工具调用**随审批项落盘 —— 批准后 Runtime 按原
        # call_id/参数真实执行，审批状态机不再空转。``approval_reason`` 区分
        # ``risk_level``（工具风险级驱动）与 ``keyword_fallback``（无工具场景兜底）。
        pending = [dict(item) for item in (pending_tool_calls or [])]
        created_at = utc_now()
        item = {
            "id": approval_id,
            "status": "pending",
            "msg_id": message.msg_id,
            "user_id": message.user_id,
            "chat_type": message.chat_type,
            "chat_id": message.chat_id,
            "session_key": session_key,
            "text": text,
            "approval_reason": approval_reason or ("risk_level" if pending else ""),
            "pending_tool_calls": pending,
            # MAJOR-1：本次审批单**真实执行过**的调用（挂起续审时逐批累积），
            # 事后可从审批单核验「批准 A 之后到底执行了哪些工具」。
            "executed_tool_calls": [],
            "risk_level": approval_risk_level({"pending_tool_calls": pending}) if pending else "",
            # 附件随审批项一起持久化：批准后的重放必须仍带附件上下文
            # （否则「带图写任务」批准后图片凭空消失，等于静默丢弃）。
            "attachments": [item.to_payload() for item in message.attachments],
            "created_at": created_at,
            # v1.1.1 FIX-F3P0：审批项有效期（TTL）。文本指令审批超期即拒绝；
            # 历史审批项没有该字段时由 ``approval_expires_at`` 按 created_at + ttl 现算。
            "expires_at": approval_expires_at({"created_at": created_at}, self.ttl_seconds),
            "decided_at": None,
            "decided_by": None,
            # v1.1.1 FIX-F3P0：决策来源（Console UI / 企微文本指令），供审计与回执核验。
            "decided_via": None,
            "decision_msg_id": None,
            # v1.3.1 F3 P1：原生卡片投递台账（task_id → 收件人）。一卡一单时
            # task_id 就是 approval_id；多审批人时逐个派生（approval_card_task_id）。
            "card_tasks": {},
            # MINOR-3：刷新/补发用**新 task_id**（同 bot 不可重复）。seq 随审批项
            # 落盘单调递增，进程重启后继续（事件按 task_id 反查仍命中本单）。
            "card_task_seq": 0,
            "card_state": None,
            "card_sent_at": None,
            "card_updated_at": None,
            "executed": False,
            # v1.3.1 AUDIT-FIX P3-2：**执行时间**（真实执行完成时刻；未执行/被拒绝为
            # null）。落库后 Console 列表直接展示，不再靠前端推断。
            "executed_at": None,
            # MINOR-03：执行前先原子 claim，避免两个并发 approve 在 await runner()
            # 期间都通过 ``executed=False`` 检查而重复执行业务写。
            "claimed": False,
            "claimed_at": None,
            # MAJOR-01：执行失败（runner 抛错/不可用）时释放领取权并标记 failed，
            # 让列表如实呈现「执行失败、可再次批准」，而不是报成 approved/in_progress。
            "failed": False,
            "failed_at": None,
            "failed_error": None,
            "result": None,
        }
        self._items[approval_id] = item
        self._persist()
        return item

    def get(self, approval_id: str) -> dict[str, Any] | None:
        return self._items.get(approval_id)

    def pending(self) -> list[dict[str, Any]]:
        """待审批列表（``status == "pending"``），供控制面/API 查询。"""
        return [dict(item) for item in self._items.values() if item.get("status") == "pending"]

    def snapshot(self) -> list[dict[str, Any]]:
        """全部审批项（按创建顺序），供控制面列表查询（DEF-015）。"""
        return [dict(item) for item in self._items.values()]

    # ---------------------------------------------------------- 原生卡片台账
    def get_by_task_id(self, task_id: str) -> dict[str, Any] | None:
        """按卡片 ``task_id`` 反查审批项（事件 → 审批单的唯一映射）。

        单审批人部署 ``task_id = approval_id``（直接命中）；多审批人时派生
        ``<approval_id>-<n>`` 登记在 ``card_tasks`` 上。映射**只信我方发送时落盘
        的值**，不解析字符串（避免 ``approval_id-x`` 被伪造事件猜出）。
        """
        key = str(task_id or "").strip()
        if not key:
            return None
        item = self._items.get(key)
        if item is not None:
            return item
        for candidate in self._items.values():
            tasks = candidate.get("card_tasks")
            if isinstance(tasks, dict) and key in tasks:
                return candidate
        return None

    def note_card(
        self,
        approval_id: str,
        *,
        tasks: Mapping[str, Mapping[str, Any]],
        state: str = "pending",
    ) -> dict[str, Any]:
        """登记已投递的卡片（task_id → {userid, chat_id, sent_at, state}）。"""
        item = self._items.get(approval_id)
        if item is None:
            raise KeyError(approval_id)
        merged = dict(item.get("card_tasks") or {})
        for task_id, entry in tasks.items():
            merged[str(task_id)] = dict(entry)
        item["card_tasks"] = merged
        item["card_state"] = state
        item["card_sent_at"] = item.get("card_sent_at") or utc_now()
        self._persist()
        return item

    def allocate_card_task(
        self,
        approval_id: str,
        *,
        base_task_id: str,
        userid: str,
        chat_id: str = "",
        state: str = "pending",
    ) -> str | None:
        """为一次**新消息**（刷新/补发）派生并登记一个全新 ``task_id``（MINOR-3）。

        真机约束：``task_id`` 同 bot 不可重复。刷新/补发走 ``aibot_send_msg``（新消息），
        沿用原 id 会在真机被拒；这里按审批项单调 ``card_task_seq`` 派生
        ``<base>#r<seq>``，并**先登记再发送** —— 事件按 task_id 反查（``get_by_task_id``）
        仍命中同一审批单，登记项以 ``derived_from`` 标记（不参与后续刷新的根卡遍历）。

        返回 ``None`` 表示审批项已不存在（调用方沿用原 id，展示侧不阻塞审批）。
        """
        item = self._items.get(approval_id)
        if item is None:
            return None
        tasks = dict(item.get("card_tasks") or {})
        seq = int(item.get("card_task_seq") or 0)
        new_task_id = ""
        while True:
            seq += 1
            candidate = card_followup_task_id(base_task_id, seq)
            if candidate not in tasks:
                new_task_id = candidate
                break
        item["card_task_seq"] = seq
        tasks[new_task_id] = {
            "userid": userid,
            "chat_id": chat_id or userid,
            "sent_at": utc_now(),
            "state": state,
            "derived_from": base_task_id,
            "seq": seq,
        }
        item["card_tasks"] = tasks
        self._persist()
        return new_task_id

    def set_card_state(self, approval_id: str, state: str) -> dict[str, Any] | None:
        """更新卡片展示状态（决策/刷新后调用；不改变审批状态机）。"""
        item = self._items.get(approval_id)
        if item is None:
            return None
        item["card_state"] = state
        item["card_updated_at"] = utc_now()
        self._persist()
        return item

    def cards(self) -> list[dict[str, Any]]:
        """所有已发过卡片的审批项（重连刷新用）。"""
        return [
            dict(item) for item in self._items.values()
            if isinstance(item.get("card_tasks"), dict) and item.get("card_tasks")
        ]

    def decide(
        self,
        approval_id: str,
        *,
        approved: bool,
        decided_by: str,
        decided_via: str = "console",
    ) -> dict[str, Any]:
        item = self._items.get(approval_id)
        if item is None:
            raise KeyError(approval_id)
        if item["status"] == "pending":
            item["status"] = "approved" if approved else "rejected"
            item["decided_at"] = utc_now()
            item["decided_by"] = decided_by
            # MINOR-3（security）：到这里为止 ``decided_by`` 来自**已认证的调用方**
            # （Console 会话用户，或企微路径随后由 ``record_decision_source`` 按
            # ``approvers`` 映射复核并改写成显式登记与否）。
            item["decided_by_verified"] = True
            # v1.3.1 AUDIT-FIX P3-2：来源**落库**（不再留 null 让 UI 推断）：
            # Console 命令路径 = ``console``；企微卡片/文本路径由调用方传
            # ``wecom_card`` / ``wecom_command``（``record_decision_source`` 仍会
            # 补 actor/msg_id/verified，但 decided_via 在首次决策就已是真值）。
            item["decided_via"] = decided_via
            self._persist()
        return item

    def record_decision_source(
        self,
        approval_id: str,
        *,
        source: str,
        actor: str = "",
        msg_id: str = "",
        verified: bool = True,
    ) -> dict[str, Any] | None:
        """记录「这次决策是从哪条路径进来的」（审计：谁在企微批准了什么）。

        只在 ``decide()`` 之后调用（``decided_via`` 不参与状态机，纯留痕）：
        ``source="wecom_command"`` + 企微 ``userid`` + 触发决策的消息 ``msg_id``，
        让事后核验能回答「这条审批是谁、以什么身份、通过什么通道拍板的」。

        ``verified``（MINOR-3，security）：``decided_by`` 是**配置里给的字符串**，
        不是经过 Console DB/RBAC 核验的账号。未显式登记 ``userid=username`` 映射
        （含回落 ``allowed_users``）时落 ``decided_by_verified=False``，事后核验不会
        把「配置里编出来的用户名」当成真实账号。
        """
        item = self._items.get(approval_id)
        if item is None:
            return None
        item["decided_via"] = source
        item["decided_actor"] = actor or None
        item["decision_msg_id"] = msg_id or None
        item["decided_by_verified"] = bool(verified)
        self._persist()
        return item

    def mark_executed(self, approval_id: str, result: dict[str, Any]) -> None:
        item = self._items[approval_id]
        item["executed"] = True
        # v1.3.1 AUDIT-FIX P3-2：执行时间落库（Console 列表/审计按它展示「何时执行」，
        # 不再用 decided_at / 前端推断替代）。重试成功时以最近一次成功为准。
        item["executed_at"] = utc_now()
        # 执行成功即清除失败标记：``failed`` 只描述「最近一次执行尝试失败」。
        item["failed"] = False
        item["failed_at"] = None
        item["failed_error"] = None
        item["result"] = result
        # MAJOR-1：执行过的调用纳入审批单可核验范围（回执/控制面都能看到）。
        # 与上一批的已执行调用**合并**（挂起续审时逐批累积），不是覆盖。
        #
        # P1-1（v1.1.1 F3）：同一 ``(name, call_id)`` 的重试**以最新回执为准**（替换而不是
        # 跳过）。失败一次后重试成功时，重放的是同一个 call_id：沿用旧的 ``ok=false``
        # 条目会让审批单在「已执行」状态下继续显示失败，回执与事实再次不一致。
        if result.get("executed_tool_calls"):
            merged = [dict(tool) for tool in (item.get("executed_tool_calls") or [])]
            index = {
                (str(entry.get("name") or ""), str(entry.get("call_id") or entry.get("id") or "")): pos
                for pos, entry in enumerate(merged)
            }
            for tool in result["executed_tool_calls"]:
                key = (
                    str(tool.get("name") or ""),
                    str(tool.get("call_id") or tool.get("id") or ""),
                )
                if key in index:
                    merged[index[key]] = dict(tool)
                    continue
                index[key] = len(merged)
                merged.append(dict(tool))
            item["executed_tool_calls"] = merged
        self._persist()

    def extend(
        self,
        approval_id: str,
        *,
        pending_tool_calls: list[dict[str, Any]],
        approval_reason: str = "risk_level",
        executed_call_ids: Iterable[str] = (),
        executed_tool_calls: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """把**新的**待审批调用并入同一条审批项并重新挂起（挂起续审，WC-006 多工具任务）。

        触发场景（MAJOR-1）：批准一批调用后，模型在后续轮次请求了**审批单未列出**的
        工具调用（新的破坏性工具 / 更高风险级）。这时绝不能把已经执行的部分报成
        ``failed``（用户看到的应是「还需再确认这一批」），也绝不能免审执行；这里把
        新一批调用设为该审批单的待执行范围、清空上一轮决策与领取权、状态回到
        ``pending``，下一次批准从同一审批单继续。

        重放幂等：调用按 ``(name, call_id)`` 去重合并（同一 call_id 换参数是**另一条**
        待审批调用，R2 MAJOR-N1）；重复执行由 ``NonIdempotentWriteGuard`` 的效果账本
        （``name:call_id``）兜底。

        **待执行范围只保留尚未执行的那批**（R4）：旧批里已经真实执行过的调用记入
        ``executed_tool_calls`` 供事后核验，并从 ``pending_tool_calls`` 移除 —— 合并重放
        已执行的调用只会重复执行（虽然效果账本会挡掉重复写），也会让审批单显示的
        「将执行什么」与事实不符。旧批里**尚未执行**、也不在新一批中的调用仍需批准
        （只去重，不丢弃未执行项）。

        ``executed_call_ids``（MAJOR-3）：上一批**已经真实执行成功**的 call_id（旧调用方
        只给 id）；``executed_tool_calls``（MAJOR-1/R4）：逐条回执（call_id/name/ok/
        error_code），两者都会并入 ``executed_tool_calls`` 并从待执行范围移除。
        """
        item = self._items.get(approval_id)
        if item is None:
            raise KeyError(approval_id)
        if item.get("executed"):
            return item
        already = {str(call_id) for call_id in executed_call_ids if str(call_id)}
        existing = [dict(tool) for tool in (item.get("pending_tool_calls") or [])]

        def _call_key(tool: dict[str, Any]) -> tuple[str, str]:
            # 待审批项用 ``id``，执行结果用 ``call_id``：两边都归一成同一把键。
            return (
                str(tool.get("name") or ""),
                str(tool.get("id") or tool.get("call_id") or ""),
            )

        merged_executed = [dict(tool) for tool in (item.get("executed_tool_calls") or [])]
        # P1-1（v1.1.1 F3）：只有**成功**（``ok`` 不是 False）的调用才算「已执行」并从
        # 待执行范围移出。旧实现把 ``executed_tool_calls`` 里的失败条目也当成已执行：
        # 工具失败后又出现新的高危调用时，失败的那条会被悄悄从待执行范围删掉、并在
        # 回执里被标成「已执行（批准也不会重复执行）」—— 同一个「假成功」缺陷的续审分支。
        recorded_keys = {_call_key(entry) for entry in merged_executed}
        executed_keys = {
            _call_key(entry) for entry in merged_executed if entry.get("ok") is not False
        }
        for tool in executed_tool_calls or []:
            key = _call_key(tool)
            receipt = dict(tool)
            if key in recorded_keys:
                # 同一调用的最新回执覆盖旧回执（失败后重试成功时以成功为准）。
                merged_executed = [
                    receipt if _call_key(entry) == key else entry for entry in merged_executed
                ]
            else:
                recorded_keys.add(key)
                merged_executed.append(receipt)
            if receipt.get("ok") is not False:
                executed_keys.add(key)
            else:
                executed_keys.discard(key)
        # MAJOR-3：``executed_call_ids``（成功执行过的 call_id）同样记为「已执行」并
        # 从待执行范围移除（旧调用方只给 id，不传逐条回执）。
        for tool in existing:
            if str(tool.get("id") or "") not in already:
                continue
            key = _call_key(tool)
            receipt = {
                "call_id": str(tool.get("id") or ""),
                "name": str(tool.get("name") or ""),
                "ok": True,
                "error_code": None,
            }
            if key in recorded_keys:
                merged_executed = [
                    receipt if _call_key(entry) == key else entry for entry in merged_executed
                ]
            else:
                recorded_keys.add(key)
                merged_executed.append(receipt)
            executed_keys.add(key)
        item["executed_tool_calls"] = merged_executed
        new_batch = [dict(tool) for tool in pending_tool_calls]
        # 旧批里尚未执行、也不在新一批中的调用仍需批准（只去重，不丢弃未执行项）。
        for tool in existing:
            if _call_key(tool) in {_call_key(entry) for entry in new_batch}:
                continue
            if _call_key(tool) in executed_keys:
                continue  # 已执行过，不再要求批准第二次
            new_batch.append(dict(tool))
        item["pending_tool_calls"] = new_batch
        item["risk_level"] = (
            approval_risk_level({"pending_tool_calls": new_batch}) if new_batch else ""
        )
        item["approval_reason"] = item.get("approval_reason") or approval_reason
        # 重新挂起：等待下一个人工确认（清空上一轮决策/领取/失败标记）。
        item["status"] = "pending"
        item["decided_at"] = None
        item["decided_by"] = None
        item["claimed"] = False
        item["claimed_at"] = None
        item["failed"] = False
        item["failed_at"] = None
        item["failed_error"] = None
        # MINOR-1：重新挂起即**重新计时**。旧实现不刷新 ``expires_at``，首批执行耗时较长
        # 时第二批「刚挂起就可能已经过期」—— 企微文本批准会被判 APPROVAL_EXPIRED
        # （Console 仍可批，两条路径行为不一致），人类必须回 Console。
        item["expires_at"] = approval_expires_at({"created_at": utc_now()}, self.ttl_seconds)
        self._persist()
        return item

    def claim(self, approval_id: str) -> bool:
        """原子领取执行权（同步字典操作，不跨 await）；只有第一个调用者返回 True。"""
        item = self._items.get(approval_id)
        if item is None:
            raise KeyError(approval_id)
        if item.get("executed") or item.get("claimed"):
            return False
        if item.get("status") != "approved":
            return False
        item["claimed"] = True
        item["claimed_at"] = utc_now()
        self._persist()
        return True

    def release(self, approval_id: str, *, error: str = "") -> dict[str, Any]:
        """释放执行权并标记本次执行失败（MAJOR-01：失败路径不得永久占用 claim）。

        语义：``claimed=False`` 且 ``failed=True`` 落盘；``claimed_at`` 清空、失败原因
        记在 ``failed_error``（不对外暴露）。释放后该项在派生状态上为 ``failed``，
        可再次批准（``claim()`` 只拦 ``executed``/``claimed``，存储状态仍是 ``approved``）。
        """
        return self.mark_failed(approval_id, error=error)

    def mark_failed(
        self,
        approval_id: str,
        *,
        error: str = "",
        executed_tool_calls: Iterable[Mapping[str, Any]] = (),
        result: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """一次失败的执行尝试：释放领取权 + 派生 ``failed``（可重试）。

        P1-1（v1.1.1 F3）：批准后重放的工具调用返回 ``is_error=true`` 说明**业务写
        没有发生**。旧实现只用 ``succeeded``（模型是否收尾）分流，工具失败于是落成
        ``executed`` 终态：回执宣称「已批准并真实执行」、再批准被终态拒，privileged
        写操作「假成功」且没有重试入口。工具级失败必须走这里。

        ``executed_tool_calls``（逐条回执 call_id/name/ok/error_code）有两个作用：

        1. 并入 ``executed_tool_calls`` 供事后核验「这次到底执行了什么」；
        2. **已成功**（``ok=true``）的调用从 ``pending_tool_calls`` 移出 —— 重试只重放
           失败的那批，已落库/已产生副作用的调用不会被重复执行（非幂等命令安全）。

        ``result`` 记录本次失败尝试的结果（``status=failed`` + 逐条回执），审批单
        因此可事后核验，而不是 ``result=null``。
        """
        item = self._items.get(approval_id)
        if item is None:
            raise KeyError(approval_id)
        if item.get("executed"):
            # 已执行成功是终态，不允许被失败路径覆盖。
            return item
        item["claimed"] = False
        item["claimed_at"] = None
        item["failed"] = True
        item["failed_at"] = utc_now()
        item["failed_error"] = error or None
        receipts = [dict(tool) for tool in executed_tool_calls]
        if receipts:
            merged = [dict(tool) for tool in (item.get("executed_tool_calls") or [])]
            index = {
                (str(entry.get("name") or ""), str(entry.get("call_id") or entry.get("id") or "")): pos
                for pos, entry in enumerate(merged)
            }
            for tool in receipts:
                key = (
                    str(tool.get("name") or ""),
                    str(tool.get("call_id") or tool.get("id") or ""),
                )
                if key in index:
                    # 同一调用的第 N 次尝试：以**最新**回执为准（失败码可能变了）。
                    merged[index[key]] = dict(tool)
                    continue
                index[key] = len(merged)
                merged.append(dict(tool))
            item["executed_tool_calls"] = merged
            # 重试安全性：只保留**尚未成功**的调用（失败的调用仍可再次批准）。
            done = {
                (
                    str(tool.get("name") or ""),
                    str(tool.get("call_id") or tool.get("id") or ""),
                )
                for tool in receipts
                if tool.get("ok")
            }
            if done:
                item["pending_tool_calls"] = [
                    dict(tool)
                    for tool in (item.get("pending_tool_calls") or [])
                    if (
                        str(tool.get("name") or ""),
                        str(tool.get("id") or tool.get("call_id") or ""),
                    )
                    not in done
                ]
        if result is not None:
            item["result"] = result
        self._persist()
        return item



#: 审批项对外的字段集（DEF-015：Runtime ``approvals`` 动作与 Console 列表/详情同源）。
#: ``failed`` 表示「最近一次执行尝试失败且已释放领取权」（可再次批准，成功后被
#: ``executed`` 覆盖）。
APPROVAL_STATES = ("pending", "approved", "rejected", "executed", "failed")


def approval_state(item: dict[str, Any]) -> str:
    """派生对外状态：已执行优先于失败，失败优先于存储状态。

    存储里已执行项仍记为 ``approved``，执行失败项也仍是 ``approved``（审批已通过），
    因此对外状态必须由 ``executed``/``failed`` 标记推导，不能直接回读存储状态。
    """
    if item.get("executed"):
        return "executed"
    if item.get("failed"):
        return "failed"
    status = str(item.get("status") or "pending")
    return status if status in APPROVAL_STATES else "pending"


def approval_risk_level(item: dict[str, Any]) -> str:
    """审批单的**权威风险级**（P3-1 v1.3.4）：落库值优先，缺失时按待执行调用取最高档。

    背景（v1.3.3 复测 P3-1）：审批弹窗把 privileged 调用显示成「业务写」，而 Runtime
    日志对同一次调用标注 ``risk=privileged``。Runtime 判定本身是对的 —— 但历史审批单
    / 早期工具项没有 ``risk_level`` 字段时，旧实现一律按 ``business_write`` 展示，
    把高危**降级**了。这里统一口径：

    - 有 ``risk_level``：原样归一（这就是 Runtime 的判定值，不再二次推断）；
    - 缺该字段但有待执行调用：按 ``pending_tool_calls[].risk_level`` 取**最高**档；
    - 工具项也没有风险级：``privileged``（**fail-closed，绝不降级成 business_write**）；
    - 没有待执行调用（关键词兜底审批）：``""``，不编造风险档。
    """
    stored = str(item.get("risk_level") or "").strip()
    if stored:
        return normalize_risk_level(stored)
    pending = [tool for tool in (item.get("pending_tool_calls") or []) if isinstance(tool, dict)]
    if not pending:
        return ""
    return highest_risk(
        str(tool.get("risk_level") or "").strip() or RISK_PRIVILEGED for tool in pending
    )


def approval_payload(
    item: dict[str, Any], *, ttl_seconds: int | float | None = None
) -> dict[str, Any]:
    """审批项的对外结构（``GET /channels/{id}/approvals`` 与 ``approve`` 响应共用）。

    只暴露控制面需要的字段；``status`` 是派生状态
    （``pending|approved|rejected|executed|failed``），``executed`` 单独给出，保证 WC-006
    「明确最终执行状态」可判定。``failed`` 表示最近一次执行尝试失败且已释放领取权
    （可再次批准），成功执行后由 ``executed`` 覆盖。

    ``expires_at``（MINOR-1）：历史审批项（升级前 JSON 无该字段）按 ``created_at + ttl``
    现算，因此控制面列表也能看到真实有效期，而不是 ``null``。``decided_by_verified``
    （MINOR-3，security）明确 ``decided_by`` 是否来自显式登记的身份映射。
    """
    expires_at = item.get("expires_at")
    if not expires_at and ttl_seconds is not None:
        expires_at = approval_expires_at(item, ttl_seconds) or None
    return {
        "id": str(item.get("id") or ""),
        "status": approval_state(item),
        "executed": bool(item.get("executed")),
        # v1.3.1 AUDIT-FIX P3-2：真实执行时间（未执行/被拒绝为 null）。
        "executed_at": item.get("executed_at"),
        "user_id": str(item.get("user_id") or ""),
        "chat_type": str(item.get("chat_type") or "single"),
        "chat_id": str(item.get("chat_id") or ""),
        "msg_id": str(item.get("msg_id") or ""),
        "text": str(item.get("text") or ""),
        "session_key": str(item.get("session_key") or ""),
        "created_at": item.get("created_at"),
        "expires_at": expires_at,
        "decided_at": item.get("decided_at"),
        "decided_by": item.get("decided_by"),
        # v1.1.1 FIX-F3P0：决策来源（console / wecom_command）与企业微信操作者 userid，
        # 让控制面能核验「谁在企微批的」，无需翻 JSON 文件。
        "decided_via": item.get("decided_via"),
        "decided_actor": item.get("decided_actor"),
        # MINOR-3（security）：``decided_by`` 是否来自显式 ``userid=username`` 映射；
        # False = 配置字符串/回落白名单里的用户名，未经 Console 账号存在性核验。
        "decided_by_verified": item.get("decided_by_verified"),
        # v1.3.1 F3 P1：原生卡片投递/刷新状态（Console 可见「决策来源」与卡片时效）。
        "card_state": item.get("card_state"),
        "card_sent_at": item.get("card_sent_at"),
        "card_updated_at": item.get("card_updated_at"),
        "card_recipients": sorted(
            str(entry.get("userid") or "")
            for entry in (item.get("card_tasks") or {}).values()
            if isinstance(entry, dict) and entry.get("userid")
        ),
        "result": item.get("result"),
        # AUD-001/003：审批项必须能看出「批准后到底会执行什么」，否则控制面只能看到
        # 一句自然语言任务描述，无法核验「批准 = 真实工具调用」。
        "approval_reason": str(item.get("approval_reason") or ""),
        # P3-1 v1.3.4：风险级走**权威解析**（落库值 → 待执行调用最高档 → fail-closed），
        # 历史审批单缺字段也不得降级成 business_write。
        "risk_level": approval_risk_level(item),
        "pending_tool_calls": [dict(tool) for tool in (item.get("pending_tool_calls") or [])],
        # MAJOR-1：已真实执行过的调用（含 call_id），审批单因此可事后核验授权范围。
        "executed_tool_calls": [
            dict(tool) for tool in (item.get("executed_tool_calls") or [])
        ],
        "tool_calls": [
            str(tool.get("name") or "") for tool in (item.get("pending_tool_calls") or [])
        ],
    }


#: 拒绝回执里的任务摘要上限（字符）。全文已在审批项里，回执只需可辨识。
REJECTION_TASK_SUMMARY_CHARS = 300


def approval_notice(item: dict[str, Any], *, command_ttl_seconds: int | None = None) -> str:
    """审批挂起回执（AUD-001/003 的用户可见面）：说清「审批什么、批准后才会执行」。

    旧实现的挂起回执只有一句「该任务涉及写操作，需人工审批」，用户/管理员无法判断
    批准后到底会发生什么（实测批准后什么都没发生，AUD-001）。这里列出待执行的工具
    与风险级；``keyword_fallback``（无工具场景兜底）如实说明「没有可执行的工具调用」。
    """
    pending = item.get("pending_tool_calls") or []
    lines = ["该任务涉及业务写入，需人工审批后才能执行。"]
    # v1.1.1 FIX-F3P0：**审批单号与批准入口放在最前面**。旧回执只有开头一句 + 末尾
    # 一行 ``approval_id``，一旦按 ``max_segment_chars`` 分段，可操作的那一行就可能落到
    # 第二段（人类看到的首页没有任何「怎么批」的信息）。现在「批准/拒绝 <approval_id>」
    # 紧跟单号，保证首段一定能看到真实可用的入口（LLM 瞎提示的 /approve 在修复前根本没有
    # 处理器，绝不能继续由回执暗示它有效）。
    approval_id = str(item.get("id") or "")
    if approval_id:
        ttl = int(command_ttl_seconds or DEFAULT_APPROVAL_TTL_SECONDS)
        lines.append(f"approval_id={approval_id}")
        # MINOR-1：有效期文案必须反映**真实剩余时间**，不能永远照抄配置 TTL
        # （「已过 800s / TTL 900」的项只剩约 100s，旧文案仍写「15 分钟内有效」）。
        # 时间不可解析（历史脏数据）时退回配置 TTL，保持既有开箱文案。
        remaining = approval_remaining_seconds(item, ttl)
        if remaining is not None and remaining <= 0:
            window = "已过期，请重新发起任务后再审批"
        else:
            seconds = ttl if remaining is None else remaining
            minutes = max(1, int(round(seconds / 60)))
            window = f"{minutes} 分钟内有效"
        lines.append(
            f"在企微回复「批准 {approval_id}」（也可用「同意/确认」）即执行，"
            f"回复「拒绝 {approval_id}」即取消"
            f"（{window}；仅本通道审批人可用）。"
        )
    if pending:
        for tool in pending[:5]:
            name = str(tool.get("name") or "")
            # P3-1 v1.3.4：单个工具缺 ``risk_level`` 时不得按 business_write 展示 ——
            # 回落到审批单的权威风险档（没有就按 fail-closed 的 privileged）。
            raw_risk = str(tool.get("risk_level") or "").strip()
            risk = (
                normalize_risk_level(raw_risk)
                if raw_risk
                else (approval_risk_level(item) or RISK_BUSINESS_WRITE)
            )
            if tool.get("executed"):
                # MAJOR-3：上一批已真实执行的调用 —— 如实标注「不会再执行」，
                # 不让审批人以为批准后它会再跑一次（效果账本按 call_id 去重）。
                lines.append(f"已执行工具：{name}（已执行，批准也不会重复执行）")
                continue
            lines.append(
                f"待执行工具：{name}（风险级 {risk}：{describe_risk(risk)}；仅限此调用）"
            )
        if len(pending) > 5:
            lines.append(f"（另有 {len(pending) - 5} 个工具调用同批待审批）")
    else:
        lines.append("当前未接入可执行的工具调用（无工具场景兜底审批）。")
    executed = item.get("executed_tool_calls") or []
    # P1-1（v1.1.1 F3）：失败的回执绝不能混进「已执行」——失败的调用仍在待执行范围，
    # 批准后会重试；把它报成「已执行（批准也不会重复执行）」会让人类以为它已经跑过。
    done = [tool for tool in executed if tool.get("ok") is not False]
    failed = [tool for tool in executed if tool.get("ok") is False]
    if done:
        names = "、".join(str(tool.get("name") or "") for tool in done[:5])
        lines.append(
            f"本次审批单已执行：{names}（已执行工具，批准也不会重复执行；其余调用需另行确认）"
        )
    if failed:
        names = "、".join(
            f"{tool.get('name') or ''}（{tool.get('error_code') or 'TOOL_CALL_ERROR'}）"
            for tool in failed[:5]
        )
        lines.append(f"上次尝试失败的调用：{names}（仍在待执行范围，批准后会重试）")
    # MAJOR-1：回执必须明示授权范围 —— 人批准的是上面列出的调用，不是整个任务。
    lines.append("批准后才会真正执行；拒绝则不产生任何业务变更。")
    return "\n".join(lines)


def rejection_notice(item: dict[str, Any]) -> str:
    """拒绝回执文案（BUG-R4-002）：与批准回执对称，用户必须知道「被拒了、没执行」。

    批准路径把 runner 结果作为回执投递，拒绝路径此前**什么都不发**，用户被拒后
    收不到任何说明。这里给出「审批已拒绝」+ 任务摘要（让用户确认是哪条任务），
    长任务摘要截断，避免拒绝回执本身超长。
    """
    task = " ".join(str(item.get("text") or "").split())
    if len(task) > REJECTION_TASK_SUMMARY_CHARS:
        task = task[:REJECTION_TASK_SUMMARY_CHARS].rstrip() + "…"
    decided_by = str(item.get("decided_by") or "").strip()
    lines = [
        "审批已拒绝：本次写操作未执行，未产生任何业务变更。",
        f"任务摘要：{task or '（无内容）'}",
    ]
    if decided_by:
        lines.append(f"审批人：{decided_by}")
    approval_id = str(item.get("id") or "")
    if approval_id:
        lines.append(f"审批单号：{approval_id}")
    return "\n".join(lines)


def chunk_message(text: str, *, max_chars: int) -> list[str]:
    """按字符上限分段，尽量在换行处切分；保证顺序且不丢内容。"""
    limit = max(50, int(max_chars))
    if len(text) <= limit:
        return [text] if text else []
    segments: list[str] = []
    remaining = text
    while len(remaining) > limit:
        window = remaining[:limit]
        cut = window.rfind("\n")
        if cut < limit // 2:
            cut = limit
        segments.append(remaining[:cut])
        remaining = remaining[cut:]
    if remaining:
        segments.append(remaining)
    return segments


def is_write_task(text: str) -> bool:
    lowered = (text or "").lower()
    return any(hint in lowered for hint in WRITE_HINTS)


def _text_without_media_placeholders(message: InboundMessage) -> str:
    """去掉协议层的媒体占位符（``[图片]`` / ``[文件: x]``）。

    媒体消息的最终上下文是「附件说明（类型 + 名称 + 工作区路径）」，占位符只在
    没有媒体管线时才有意义；两者同时出现会让模型以为有第二份内容。
    """
    text = message.text or ""
    if message.msg_type in {"image", "file", "video"}:
        return ""
    if message.msg_type == "mixed":
        import re as _re

        text = text.replace("[图片]", "")
        text = _re.sub(r"\[文件:[^\]]*\]", "", text)
    return text


#: 通道 runner 回调：返回 :class:`ChannelRunResult`（推荐，可表达失败）或纯文本
#: （兼容旧的 ``Callable[..., str]`` 注入）。BUG-R3-001 之前只允许字符串，
#: Provider 故障无法表达「失败」，于是被通道记成「已执行」。
RunnerCallback = Callable[
    [str, str], Awaitable[ChannelRunResult | str] | ChannelRunResult | str
]

#: 带上下文的 runner（AUD-002/003）：第三条参数携带本通道审批开关与人已批准的工具调用。
ApprovalRunnerCallback = Callable[
    [str, str, ChannelRunContext],
    Awaitable[ChannelRunResult | str] | ChannelRunResult | str,
]

#: 决策审计出口（v1.3.1 AUDIT-FIX P2-1）：收一条白名单事件，同步/异步均可。
AuditSink = Callable[[dict[str, Any]], Awaitable[Any] | Any]


@dataclass(slots=True)
class HandleResult:
    status: str
    trace_id: str
    session_key: str
    segments: list[str] = field(default_factory=list)
    approval_id: str | None = None
    reply: str = ""
    reason: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "trace_id": self.trace_id,
            "session_key": self.session_key,
            "segments": self.segments,
            "approval_id": self.approval_id,
            "reply": self.reply,
            "reason": self.reason,
        }


class WeComChannel:
    def __init__(
        self,
        config: WeComConfig,
        *,
        store: RuntimeStateStore | None = None,
        runner: RunnerCallback | None = None,
        approval_runner: "ApprovalRunnerCallback | None" = None,
        dedupe: DedupeStore | None = None,
        approvals: ApprovalStore | None = None,
        state_dir: str | Path | None = None,
        media: MediaIngestor | None = None,
        media_root: str | Path | None = None,
        audit_sink: AuditSink | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.runner = runner
        #: v1.3.1 AUDIT-FIX P2-1：决策审计出口（Runtime 装配时指向
        #: ``runtime.channel_audit.ChannelDecisionAuditClient.record``）。未装配时
        #: 决策照常执行，本地 ``self.log`` 仍是留档载体。
        self.audit_sink = audit_sink
        #: 带上下文的 runner（AUD-002/003）：符号为 ``(session_key, text, context)``。
        #: 装配后由 Runtime 的工具链 + 风险级审批决定是否挂起；未装配时退回关键词兜底。
        self.approval_runner = approval_runner
        base = Path(state_dir) if state_dir else None
        self.dedupe = dedupe or DedupeStore(
            base / "wecom_dedupe.json" if base else None,
            ttl_seconds=config.dedupe_ttl_seconds,
        )
        self.approvals = approvals or ApprovalStore(
            base / "wecom_approvals.json" if base else None,
            ttl_seconds=config.approval_ttl_seconds,
        )
        # v1.3.1 F3 P1：卡片点击事件台账（先持久化后决策；msgid 一次性消费）。
        self.card_events = CardEventStore(
            base / "wecom_card_events.json" if base else None
        )
        #: 卡片投递/决策计数（Console 通道状态可观测）。
        self.cards_sent = 0
        self.card_send_failures = 0
        self.card_decisions = 0
        self.card_decision_denied = 0
        self.card_refreshes = 0
        #: v1.3.5 FIX-SKILL-WORKDIR-UX：最近一次**未发卡**的原因码
        #: （``flag_off`` / ``risk_gated`` / ``no_pending_tool_calls`` / ``no_approver``）。
        #: Console 通道 status 暴露该字段，值班人不用翻日志就能判断「为什么不弹」。
        self.last_card_skip_reason: str | None = None
        self.last_card_skip_at: str | None = None
        self.last_card_skip_approval_id: str | None = None
        # 入站媒体（图片/文件/语音/视频）：下载 → AES 解密 → 工作区落盘。
        # 未注入 media 且未给 media_root 时不做下载（只保留占位符 + 如实回执），
        # 绝不静默丢消息。
        if media is not None:
            self.media = media
        elif media_root is not None:
            self.media = MediaIngestor(root=media_root, limits=MediaLimits.from_env())
        else:
            self.media = None
        self.log: list[dict[str, Any]] = []
        #: v1.1.1 FIX-D9：空白名单告警只打一次（每条入站都 WARNING 会在被扫描时刷屏）。
        self._open_whitelist_noted = False
        #: WC-002 分类计数：按 ``msgtype`` 统计入站条数（可观测「到底收到了什么」）。
        self.type_counts: dict[str, int] = {}
        #: 入站媒体统计：成功落盘数 / 失败数（``/v1/channels`` 快照会带出去）。
        self.media_ingested = 0
        self.media_failed = 0

    def note_card_skip(self, approval_id: str, reason: str) -> None:
        """记录一次「审批已挂起、但没有发卡」的原因（channel.log + 通道 status 可见）。

        v1.3.5 FIX-SKILL-WORKDIR-UX：旧实现只有 ``NO_APPROVER`` 落日志，其余三类静默
        早退 → 现网「卡片不弹」只能靠猜。现在 ``flag_off`` / ``risk_gated`` /
        ``no_pending_tool_calls`` / ``no_approver`` 全部落日志，并暴露
        ``last_card_skip_reason``（Console status 一眼可判）。
        """
        at = utc_now()
        self.last_card_skip_reason = reason
        self.last_card_skip_at = at
        self.last_card_skip_approval_id = approval_id
        self.log.append({
            "event": "approval_card_skipped", "approval_id": approval_id,
            "reason": reason, "at": at,
        })

    # --- 校验 ---
    def _normalized_allowed_users(self) -> list[str]:
        """规范化用户白名单：空白字符条目（``["  ", ""]``）等于没登记任何人。

        v1.1.1 FIX-D9 起「留空」不是配置缺失，而是**明确的不限制用户**语义。
        """
        return [
            str(user).strip()
            for user in (self.config.allowed_users or [])
            if str(user).strip()
        ]

    def _allowed(self, message: InboundMessage) -> tuple[bool, str]:
        # v1.1.1 FIX-D9（人类裁决 2026-11-27，**覆盖** AUD-004/需求 §6.4 的 fail-closed 默认）：
        # ``allowed_users`` 留空 = 不限制用户 → 放行所有入站；一旦登记用户 → 仅白名单内用户。
        # 群聊门禁（allowed_groups / require_mention）与用户白名单正交：两条路径都要过，
        # 空白名单不会绕过群/@ 门禁（否则开放用户白名单等于同时开放任意群任意消息）。
        allowed_users = self._normalized_allowed_users()
        if allowed_users and message.user_id not in allowed_users:
            return False, "USER_NOT_ALLOWED"
        gate = self._group_gate_reason(message)
        if gate:
            return False, gate
        return True, ""

    def _group_gate_reason(self, message: InboundMessage) -> str:
        """群聊门禁（``allowed_groups`` / ``require_mention``）判定，返回原因或空串。

        与 ``_allowed`` 的群聊分支同一口径：用户白名单留空（允许所有用户）时，
        群聊仍然只响应白名单群 + 被 @ 的消息，两者互不替代。
        """
        if message.chat_type != "group":
            return ""
        if self.config.allowed_groups and message.chat_id not in self.config.allowed_groups:
            return "GROUP_NOT_ALLOWED"
        if self.config.require_mention and not message.mentions_bot:
            return "MENTION_REQUIRED"
        return ""

    # --- 媒体 ---
    async def _ingest_media(self, message: InboundMessage) -> None:
        """下载 + 解密 + 落盘；把附件说明并入消息文本（占位符 → 工作区路径）。

        - 下载发生在**白名单/去重校验之后**（未授权发送者的附件绝不落地）；
        - 失败逐条记录在 ``message.media_errors``，由调用方如实回执；
        - 成功时消息文本里是「类型 + 名称 + 工作区路径」，不再只有 ``[图片]``。
        """
        if self.media is None:
            message.media_errors = [
                {
                    "kind": ref.kind,
                    "name": ref.name,
                    "code": "WRITE_FAILED",
                    "detail": "Runtime 未配置工作区（media_root），无法保存附件",
                }
                for ref in message.media_refs
            ]
            self.media_failed += len(message.media_errors)
            return
        result = await self.media.ingest(
            message.media_refs,
            session_id=message.conversation_id,
            msg_id=message.msg_id,
        )
        message.attachments = result.attachments
        message.media_errors = result.errors
        self.media_ingested += len(result.attachments)
        self.media_failed += len(result.errors)
        base = _text_without_media_placeholders(message)
        lines = [line for line in [base.strip(), *result.context_lines()] if line]
        message.text = "\n".join(lines)

    # --- 入口 ---
    async def _invoke_runner(
        self,
        session_key: str,
        text: str,
        context: ChannelRunContext | None = None,
        attachments: list[Attachment] | list[dict[str, Any]] | None = None,
    ) -> Any:
        """调用 runner：审批上下文（AUD-002/003）与入站附件（t_fd917460）同时生效。

        - 装配了审批 runner（真 Runtime 工具链）→ ``approval_runner(session_key, text, context)``；
          附件挂到 ``context.attachments`` 一路带到 Runtime（批准后的重放同样要带附件，
          否则「带图写任务」批准后图片凭空消失）。
        - 否则退回两参旧契约；旧 runner 若声明 ``accepts_media``（Runtime 的
          ``_channel_runner`` 早期三参约定）则把附件作为第三参传入。
        """
        items = list(attachments or [])
        if context is not None and self.approval_runner is not None:
            if items:
                context.attachments = items
            result = self.approval_runner(session_key, text, context)
        elif self.runner is not None:
            if items and getattr(self.runner, "accepts_media", False):
                result = self.runner(session_key, text, items)  # type: ignore[call-arg]
            else:
                result = self.runner(session_key, text)
        else:
            raise RuntimeError("runner_unavailable")
        if asyncio.iscoroutine(result):
            result = await result
        return result

    async def handle(self, message: InboundMessage) -> HandleResult:
        trace_id = f"wecom-{uuid.uuid4().hex[:12]}"
        session_key = message.session_key(self.config.runtime_id)
        msg_type = message.msg_type or ("text" if message.text else "")
        message.msg_type = msg_type
        # WC-002：按消息类型分类计数 + 分类日志（旧实现只有「收到一条消息」，
        # 媒体/未知类型到底收到了什么完全不可观测）。
        self.type_counts[msg_type or "unknown"] = self.type_counts.get(msg_type or "unknown", 0) + 1
        self.log.append({
            "msg_id": message.msg_id, "chat_type": message.chat_type,
            "user_id": message.user_id, "trace_id": trace_id, "at": utc_now(),
            "msg_type": msg_type, "media_refs": len(message.media_refs),
        })
        logger.info(
            "channel inbound msg_id=%s type=%s chat_type=%s media_refs=%d",
            message.msg_id, msg_type or "unknown", message.chat_type, len(message.media_refs),
        )
        if self.dedupe.seen(message.msg_id):
            return HandleResult(status="duplicate", trace_id=trace_id,
                                session_key=session_key, reason="DUPLICATE_MSG_ID")

        allowed, reason = self._allowed(message)
        if not allowed:
            # 白名单/群 @ 校验在**媒体下载之前**：未授权发送者的附件绝不落地。
            # v1.1.1 FIX-D9 起这里只剩两类原因：``USER_NOT_ALLOWED``（登记了用户但
            # 发送者不在其中）/ 群聊门禁（``GROUP_NOT_ALLOWED`` / ``MENTION_REQUIRED``）；
            # 「空白名单」不再是被拒原因 —— 它是放行所有用户的开放态。
            logger.info(
                "channel inbound rejected msg_id=%s type=%s reason=%s",
                message.msg_id, msg_type or "unknown", reason,
            )
            return HandleResult(status="ignored", trace_id=trace_id,
                                session_key=session_key, reason=reason)

        # v1.1.1 FIX-D9：空白名单 = 通道对所有人开放。放行是既定语义，但「开放态」
        # 必须可审计 —— 首次入站打一条 WARNING（只打一次，避免每条消息刷屏）。
        if not self._normalized_allowed_users() and not self._open_whitelist_noted:
            self._open_whitelist_noted = True
            logger.warning(
                OPEN_WHITELIST_WARNING,
                self.config.name or self.config.bot_id or self.config.runtime_id,
            )

        # MINOR-3（AUD-005 审查 R1）：去重标记必须在**鉴权通过之后**。
        # 旧实现先 mark 再鉴权：被拒消息的 msg_id 已被消费，管理员补上白名单后网关按
        # 同一 msg_id 重投会被判 duplicate 且无任何回执（用户以为消息丢了）。
        if self.dedupe.seen(message.msg_id):
            return HandleResult(status="duplicate", trace_id=trace_id,
                                session_key=session_key, reason="DUPLICATE_MSG_ID")
        self.dedupe.mark(message.msg_id)

        # 未知/暂不支持的 msgtype：如实回执 + 分类日志，禁止静默丢弃（WC-002）。
        if not message.supported_type:
            message.unsupported_type = msg_type
            reply = (
                f"暂不支持该消息类型（{msg_type or 'unknown'}）。"
                "目前支持：文本、图片、文件、语音、视频。"
            )
            logger.warning(
                "channel inbound unsupported msg_id=%s type=%s", message.msg_id, msg_type,
            )
            return HandleResult(
                status="unsupported", trace_id=trace_id, session_key=session_key,
                segments=chunk_message(reply, max_chars=self.config.max_segment_chars),
                reply=reply, reason=f"UNSUPPORTED_MSG_TYPE:{msg_type or 'unknown'}",
            )

        # 媒体：下载 → AES 解密 → 落盘工作区 → 把「类型 + 名称 + 工作区路径」写进上下文。
        if message.media_refs:
            await self._ingest_media(message)
            if not message.attachments and message.media_errors:
                # 全部媒体都失败了：如实回执（不再继续拿占位符去问模型）。
                lines = IngestResult(errors=message.media_errors).context_lines()
                reply = "\n".join(
                    ["收到媒体消息，但未能接收附件：", *lines, "请重新发送或改用文本描述。"]
                )
                return HandleResult(
                    status="media_failed", trace_id=trace_id, session_key=session_key,
                    segments=chunk_message(reply, max_chars=self.config.max_segment_chars),
                    reply=reply, reason="MEDIA_INGEST_FAILED",
                )

        text = (message.text or "").strip()
        if not text:
            # 既没有文本也没有成功附件（例如纯图片但未配置媒体管线）：不静默丢。
            reply = "收到空消息，未执行任何操作。"
            return HandleResult(
                status="empty", trace_id=trace_id, session_key=session_key,
                segments=chunk_message(reply, max_chars=self.config.max_segment_chars),
                reply=reply, reason="EMPTY_MESSAGE",
            )
        if is_reset_command(text):
            if self.store is not None:
                self.store.reset_session(session_key)
            reply = "会话已重置（/new）。"
            return HandleResult(
                status="reset", trace_id=trace_id, session_key=session_key,
                segments=chunk_message(reply, max_chars=self.config.max_segment_chars),
                reply=reply,
            )

        # v1.1.1 FIX-F3P0（企微审批解阻断）：**审批指令绝不进 LLM**。
        # 「批准 <approval_id>」/「拒绝 <approval_id>」（兼容 /approve /reject）在文本入口
        # 最前面被识别，直接走 ``self.approve()`` —— 与 Console 审批同一个决策函数、同一
        # 状态机（decide/claim/凭据重放），因此批复真的落库、agent 真的执行；而 LLM 从来
        # 不需要（也不可能正确）把一段文本理解成「人类的授权动作」。
        approval_command = parse_approval_command(text)
        if approval_command is None:
            # v1.3.5 FIX-SKILL-WORKDIR-UX：裸动词（「确认」「批准」不带单号）在
            # **本通道唯一 pending** 时直接命中该审批；0 条/多条给出明确回执。
            bare = parse_bare_approval_verb(text)
            if bare is not None:
                resolved = self._resolve_bare_approval_command(
                    bare, message, session_key, trace_id
                )
                if isinstance(resolved, HandleResult):
                    return resolved
                approval_command = resolved
        if approval_command is not None:
            handled = await self._handle_approval_command(
                message, session_key, trace_id, approval_command
            )
            if handled is not None:
                return handled
            # MINOR-5：单号不存在且形如业务数字（「同意 20241127」）→ 不吞消息，回落 agent。
            # 日志已记下落回原因，业务话术照常进 agent（有响应、可追问），
            # 而不是收到一句「未找到审批单」然后任务凭空消失。

        # 即时确认（WC-004）：确认不代表任务已成功
        ack = self.config.ack_message
        channel_label = self.config.name or self.config.bot_id or self.config.runtime_id
        # AUD-003：**关键词启发式只在无工具场景兜底**。装配了审批 runner（真 Runtime +
        # 工具链）时不再预判文本 —— 是否挂起由工具 ``risk_level`` 在执行端决定，措辞
        # 无法绕过；未装配审批 runner（历史弱接线/测试注入）时保留旧的关键词闸门。
        if (
            self.approval_runner is None
            and self.config.write_approval_required
            and is_write_task(text)
        ):
            approval = self.approvals.create(
                message=message, session_key=session_key, text=text,
                approval_reason="keyword_fallback",
            )
            reply = approval_notice(
                approval, command_ttl_seconds=self.config.approval_ttl_seconds
            )
            segments = ([ack] if ack else []) + chunk_message(
                reply, max_chars=self.config.max_segment_chars
            )
            return HandleResult(
                status="approval_required", trace_id=trace_id, session_key=session_key,
                segments=segments, approval_id=approval["id"], reply=reply,
            )

        if self.runner is None and self.approval_runner is None:
            reply = "Runner 未接入，无法处理该消息。"
            return HandleResult(status="no_runner", trace_id=trace_id,
                                session_key=session_key, reply=reply)

        context = ChannelRunContext(
            write_approval_required=self.config.write_approval_required,
            channel=channel_label,
        )
        # 附件随 context 一起进 Runtime（视觉模型走多模态、不支持视觉时如实回执）。
        result = await self._invoke_runner(
            session_key, text, context, message.attachments
        )
        run = normalize_runner_result(result)
        if run.approval_required:
            # 执行端按风险级挂起（未调用任何写工具）：创建审批项并把待执行的工具调用
            # 固化下来，批准后 Runtime 真实执行（AUD-001 闭环）。
            approval = self.approvals.create(
                message=message, session_key=session_key, text=text,
                pending_tool_calls=run.pending_tool_calls,
                approval_reason=run.approval_reason or "risk_level",
            )
            reply = approval_notice(
                approval, command_ttl_seconds=self.config.approval_ttl_seconds
            )
            logger.info(
                "channel approval required tools=%s risk=%s",
                [tool.get("name") for tool in run.pending_tool_calls],
                approval.get("risk_level"),
            )
            segments = ([ack] if ack else []) + chunk_message(
                reply, max_chars=self.config.max_segment_chars
            )
            return HandleResult(
                status="approval_required", trace_id=trace_id, session_key=session_key,
                segments=segments, approval_id=approval["id"], reply=reply,
            )
        if not run.succeeded:
            # BUG-R3-001：Provider/Runner 内部故障不是「已回复」。旧实现取
            # ``str(result or "")`` 得到空串仍报 ``replied``，用户收不到任何说明；
            # 现在如实标记 failed，并把 Runtime 的 user_message 作为故障提示发给用户。
            notice = run.notice
            logger.warning("channel inbound runner failed code=%s", run.failure_code)
            segments = ([ack] if ack else []) + chunk_message(
                notice, max_chars=self.config.max_segment_chars
            )
            return HandleResult(status="failed", trace_id=trace_id,
                                session_key=session_key, segments=segments,
                                reply=notice, reason=run.failure_code)
        reply = run.reply
        segments = ([ack] if ack else []) + chunk_message(
            reply, max_chars=self.config.max_segment_chars
        )
        return HandleResult(status="replied", trace_id=trace_id, session_key=session_key,
                            segments=segments, reply=reply)

    def _resolve_bare_approval_command(
        self,
        approved: bool,
        message: InboundMessage,
        session_key: str,
        trace_id: str,
    ) -> tuple[bool, str] | HandleResult:
        """裸动词解析：唯一 pending 才命中（多 pending 要求单号，避免误批）。

        - 恰好 1 条 pending → 返回 ``(approved, approval_id)``，仍走同一决策入口
          （``resolve_approver`` + 四眼 + TTL + 原子 decide 全部照旧，不放松授权）；
        - 0 条 → 明确回执「当前没有待审批」（**不再静默进 agent**）；
        - 多条 → 回执列出单号让人选（不猜、不按时间自动批）。
        """
        action = "批准" if approved else "拒绝"
        pending = self.approvals.pending()
        if not pending:
            reply = (
                f"当前没有待审批的审批单（收到「{action}」）。"
                "请先在对话或 Console 发起需要审批的任务。"
            )
            return self._bare_approval_result(
                "approval_no_pending", reply, trace_id, session_key, "NO_PENDING_APPROVAL"
            )
        if len(pending) > 1:
            lines = [
                f"当前有 {len(pending)} 条待审批单，裸「{action}」不会执行（避免误批）。"
                f"请回复「{action} <单号>」："
            ]
            for item in pending[:3]:
                names = list(dict.fromkeys(
                    str(tool.get("name") or "tool")
                    for tool in (item.get("pending_tool_calls") or [])
                ))
                lines.append(f"- {item.get('id')}（{'、'.join(names) if names else '关键词兜底'}）")
            if len(pending) > 3:
                lines.append(f"- …另有 {len(pending) - 3} 条，请在 Console 审批页查看")
            return self._bare_approval_result(
                "approval_needs_id", "\n".join(lines), trace_id, session_key,
                "APPROVAL_ID_REQUIRED",
            )
        item = pending[0]
        approval_id = str(item.get("id") or "")
        if not approval_id:
            return self._bare_approval_result(
                "approval_no_pending",
                f"当前没有可执行的审批单（收到「{action}」）。",
                trace_id, session_key, "NO_PENDING_APPROVAL",
            )
        logger.info(
            "approval command bare verb resolved approval=%s action=%s actor=%s",
            approval_id, action, message.user_id,
        )
        return (approved, approval_id)

    def _bare_approval_result(
        self, status: str, reply: str, trace_id: str, session_key: str, reason: str
    ) -> HandleResult:
        return HandleResult(
            status=status, trace_id=trace_id, session_key=session_key,
            segments=chunk_message(reply, max_chars=self.config.max_segment_chars),
            reply=reply, reason=reason,
        )

    async def _handle_approval_command(
        self,
        message: InboundMessage,
        session_key: str,
        trace_id: str,
        command: tuple[bool, str],
        *,
        source: str = "wecom_command",
    ) -> HandleResult | None:
        """决策入口（企微文本 / 原生卡片共用）+ **决策审计**（v1.3.1 AUDIT-FIX P2-1）。

        状态机本身在 :meth:`_decide_approval_command`；本方法只做一件事：无论决策
        成功、执行失败还是被拒绝（非审批人/四眼自批/已处理/过期），都把
        「谁、从哪条路径、对哪张审批单做了什么、结果如何」写进 Console
        ``fa_audit_events``（``action=channel.approve``，与 Console 内决策审计同源）。
        审计是旁路：写失败只告警，绝不改变决策结果。
        """
        result = await self._decide_approval_command(
            message, session_key, trace_id, command, source=source
        )
        await self._emit_decision_audit(
            message=message, command=command, source=source, result=result
        )
        return result

    async def _emit_decision_audit(
        self,
        *,
        message: InboundMessage,
        command: tuple[bool, str],
        source: str,
        result: HandleResult | None,
    ) -> None:
        """把一次决策尝试写进决策审计（成功 / 失败 / 拒绝均一条）。

        ``result is None`` 表示这不是一条可判定的审批指令（业务数字回落 agent），
        没有发生任何决策，不写审计（避免把普通对话刷进合规记录）。
        """
        if result is None or self.audit_sink is None:
            return
        approved, approval_id = command
        item = self.approvals.get(approval_id) or {}
        status = str(result.status or "")
        resolved, _ = resolve_approver(
            self.config.approvers, self.config.allowed_users, message.user_id
        )
        event = {
            "ts": utc_now(),
            "channel_name": self.config.name or self.config.bot_id,
            "approval_id": approval_id,
            "approved": approved,
            "decision": "approved" if approved else "rejected",
            "status": status,
            "outcome": _DECISION_AUDIT_OUTCOMES.get(status, "failure"),
            "source": source,
            "decided_by": str(item.get("decided_by") or resolved or ""),
            "decided_actor": str(item.get("decided_actor") or message.user_id or ""),
            "decided_by_verified": (
                item.get("decided_by_verified")
                if item.get("decided_by_verified") is not None
                else approver_identity_verified(self.config.approvers, message.user_id)
            ),
            "msg_id": str(message.msg_id or ""),
            "executed": bool(item.get("executed")),
            "executed_at": str(item.get("executed_at") or ""),
            "error_code": str(result.reason or ""),
        }
        try:
            pending = self.audit_sink(event)
            if inspect.isawaitable(pending):
                await pending
        except Exception as exc:  # noqa: BLE001 - 审计旁路不得改变决策结果
            logger.warning(
                "channel decision audit failed approval=%s source=%s error=%s",
                approval_id, source, type(exc).__name__,
            )

    async def _decide_approval_command(
        self,
        message: InboundMessage,
        session_key: str,
        trace_id: str,
        command: tuple[bool, str],
        *,
        source: str = "wecom_command",
    ) -> HandleResult | None:
        """企微入站文本审批指令（v1.1.1 FIX-F3P0）：校验 → 落库 → 执行 → 如实回执。

        与 Console 审批**同一个决策函数** ``self.approve()``：
        批准时同样先 ``decide`` 再原子 ``claim``、再签审批凭据重放固化的工具调用；
        因此「企微批准」与「Console 批准」在状态机/执行/幂等上没有第二条路径。

        拒绝（``reason`` 明确可判定，且每个拒绝分支都落结构化事件，见 :meth:`_log_approval_denial`）：
        - ``APPROVAL_NOT_FOUND``：单号不存在（不回显其它通道的审批内容）；
        - ``NOT_APPROVER``：发送者不在 ``approvers``（未配置时回落 ``allowed_users``）；
        - ``ALREADY_DECIDED``：**真终态**不可翻转（已执行/已拒绝）—— 重复指令不重复执行；
        - ``APPROVAL_EXPIRED``：超过 ``approval_ttl_seconds``（防陈旧授权/重放）。

        **``failed`` 是可重试态而不是终态**（R1 MAJOR-1）：执行失败回执明示「可再次回复
        『批准 <id>』重试」，Console 同一 id 也确实可重试，因此企微内同样必须放行 —— 否则
        回执把人类引向一条必然被自己拒掉的死路（失败后企微内没有任何恢复路径）。

        返回 ``None`` 表示「这不是一条可判定的审批指令」：单号不存在且形如业务数字
        （MINOR-5，如「同意 20241127」），调用方回落 agent，绝不静默吞掉业务话术。
        """
        approved, approval_id = command
        action = "批准" if approved else "拒绝"
        item = self.approvals.get(approval_id)
        if item is None:
            if _looks_like_business_number(approval_id):
                logger.info(
                    "approval command id looks like business text, falling back to agent "
                    "approval=%s actor=%s", approval_id, message.user_id,
                )
                return None
            reply = (
                f"{APPROVAL_COMMAND_DENIED_PREFIX}：未找到审批单 {approval_id}。"
                "请核对审批回执里的完整 approval_id，或到 Console 审批页处理。"
            )
            self._log_approval_denial(
                approval_id, message, trace_id, "APPROVAL_NOT_FOUND",
                approved=approved,
            )
            return self._approval_command_result(
                "approval_not_found", reply, trace_id, session_key, approval_id,
                "APPROVAL_NOT_FOUND",
            )

        decided_by, deny_reason = resolve_approver(
            self.config.approvers, self.config.allowed_users, message.user_id
        )
        if decided_by is None:
            logger.warning(
                "channel approval command denied approval=%s actor=%s reason=%s",
                approval_id, message.user_id, deny_reason or "NOT_APPROVER",
            )
            reply = (
                f"{APPROVAL_COMMAND_DENIED_PREFIX}：你不在本通道审批人名单内，"
                f"审批单 {approval_id} 保持待审批状态。请联系管理员把你的企微 userid "
                "加入通道设置 approvers，或到 Console 审批页处理。"
            )
            self._log_approval_denial(
                approval_id, message, trace_id, deny_reason or "NOT_APPROVER",
                approved=approved,
            )
            return self._approval_command_result(
                "approval_denied", reply, trace_id, session_key, approval_id,
                deny_reason or "NOT_APPROVER",
            )

        # 四眼（设计 D9 / MINOR-1）：开启后**发起人不能审批自己发起的任务**。
        # 卡片点击与文本指令共用本入口，因此两条路径都继承这条判定；默认关闭
        # （单人团队默认开启会导致无人能审批），开关是 Channel 设置
        # ``require_four_eyes``（契约键，见 shared/protocols/channel_schema.py）。
        if self.config.require_four_eyes and self_approval_forbidden(
            item, decided_by, self.config.approvers
        ):
            logger.warning(
                "channel approval command denied self-approval approval=%s actor=%s "
                "source=%s",
                approval_id, message.user_id, source,
            )
            if source == "wecom_card":
                self.card_decision_denied += 1
            reply = (
                f"{APPROVAL_COMMAND_DENIED_PREFIX}：四眼原则已开启，发起人不能审批自己"
                f"发起的任务（审批单 {approval_id} 保持待审批状态）。请由其他审批人处理，"
                "或到 Console 审批页由其他有权限的账号审批。"
            )
            self._log_approval_denial(
                approval_id, message, trace_id, "SELF_APPROVAL_FORBIDDEN",
                approved=approved, state=approval_state(item),
            )
            return self._approval_command_result(
                "approval_self_forbidden", reply, trace_id, session_key, approval_id,
                "SELF_APPROVAL_FORBIDDEN",
            )

        state = approval_state(item)
        # R1 MAJOR-1：``failed`` 是「上次执行失败、已释放领取权」的**可重试态**
        # （release() 文档/Console 502 文案/本通道回执都这么承诺），必须放行；
        # 真正的终态只有 executed / rejected / 执行中(claimed)。
        if state not in {"pending", "failed"}:
            reply = (
                f"{APPROVAL_COMMAND_DENIED_PREFIX}：审批单 {approval_id} 已处理过"
                f"（当前状态：{state}），本次「{action}」不会改变结果，也不会重复执行。"
            )
            self._log_approval_denial(
                approval_id, message, trace_id, "ALREADY_DECIDED",
                approved=approved, state=state,
            )
            return self._approval_command_result(
                "approval_already_decided", reply, trace_id, session_key, approval_id,
                "ALREADY_DECIDED",
            )

        ttl = int(self.config.approval_ttl_seconds or DEFAULT_APPROVAL_TTL_SECONDS)
        if approval_is_expired(item, ttl):
            minutes = max(1, int(round(ttl / 60)))
            reply = (
                f"{APPROVAL_COMMAND_DENIED_PREFIX}：审批单 {approval_id} 已超过 {minutes} 分钟"
                "有效期，请重新发起任务后再审批（已过期的授权不能被执行）。"
            )
            logger.warning(
                "channel approval command expired approval=%s actor=%s ttl=%d",
                approval_id, message.user_id, ttl,
            )
            self._log_approval_denial(
                approval_id, message, trace_id, "APPROVAL_EXPIRED",
                approved=approved, state=state,
            )
            return self._approval_command_result(
                "approval_expired", reply, trace_id, session_key, approval_id,
                "APPROVAL_EXPIRED",
            )

        # 只有**本次真的产生了决策**（批准前的存储状态仍是 pending）才写决策来源：
        # failed 重试者不得覆盖首次决策人的 ``decided_actor``/``decision_msg_id``（审计串台）。
        made_decision = item.get("status") == "pending"
        verified = approver_identity_verified(self.config.approvers, message.user_id)
        logger.info(
            "channel approval command approval=%s action=%s actor=%s decided_by=%s retry=%s",
            approval_id, action, message.user_id, decided_by, state == "failed",
        )
        result = await self.approve(
            approval_id, approved=approved, decided_by=decided_by, decided_via=source
        )
        status = str(result.get("status") or "")
        if made_decision and status in {
            "executed", "rejected", "pending_more", "failed",
        }:
            # 审计：谁在企微批准了什么（来源 + 企微 userid + 触发消息），随审批项落盘。
            self.approvals.record_decision_source(
                approval_id,
                source=source,
                actor=message.user_id,
                msg_id=message.msg_id,
                verified=verified,
            )
        reply = self._approval_command_reply(status, result, approved=approved, item=item)
        if status in {"executed", "rejected", "failed"}:
            # AUD-007：终态回执补记进同一会话历史（与 Console 审批路径同口径）。
            record_approval_outcome(self.store, item, status=status, reply=reply)
        self.log.append({
            "event": "approval_command", "msg_id": message.msg_id,
            "user_id": message.user_id, "trace_id": trace_id, "at": utc_now(),
            "approval_id": approval_id, "approved": approved, "result": status or "unknown",
            # v1.3.1 F3 P1：``wecom_card``（原生卡片点击）与 ``wecom_command``（文本）
            # 共用本决策入口，审计可区分来源。
            "source": source,
            # R1 MAJOR-1：failed 重试单独可见（同一审批单第 N 次尝试），便于运维核对
            # 「失败 → 重试 → 成功」的完整时间线。
            "retry": state == "failed",
        })
        logger.info(
            "channel approval command done approval=%s action=%s result=%s",
            approval_id, action, status or "unknown",
        )
        return self._approval_command_result(
            _APPROVAL_COMMAND_STATUSES.get(status, f"approval_{status or 'unknown'}"),
            reply, trace_id, session_key, approval_id, status.upper() or "UNKNOWN",
        )

    # ------------------------------------------------------------------
    # v1.3.1 F3 P1：原生审批卡片（出站构造 / 事件处理 / 重连刷新）
    # ------------------------------------------------------------------
    def render_approval_card(
        self,
        item: Mapping[str, Any],
        *,
        task_id: str,
        state: str = "pending",
        actor: str = "",
        note: str = "",
    ) -> dict[str, Any]:
        """构造卡片体（出站与更新共用；``task_id`` 必须与事件/原卡一致）。"""
        return build_approval_card(
            dict(item),
            task_id=task_id,
            ttl_seconds=self.config.approval_ttl_seconds,
            state=state,
            actor=actor,
            note=note,
        )

    def render_card_for_task(
        self, task_id: str, *, state: str = "decided", actor: str = "", note: str = ""
    ) -> dict[str, Any]:
        """按 ``task_id``（事件带回）渲染卡片；审批项已不存在时也给一张同类型状态卡。"""
        item = self.approvals.get_by_task_id(task_id) or {}
        return self.render_approval_card(
            item, task_id=task_id, state=state, actor=actor, note=note
        )

    def card_display_state(self, item: Mapping[str, Any]) -> str:
        """审批项当前应展示的卡片状态（重连刷新用）。

        待审批项按 TTL 派生 ``expired``（离线期间点不了、重连后卡片必须显示已过期）；
        已决策项按 ``approval_state`` 派生；``failed`` 可重试仍显示失败 + 可再点同意。
        """
        state = approval_state(dict(item))
        if state == "pending":
            if approval_is_expired(dict(item), self.config.approval_ttl_seconds):
                return "expired"
            current = str(item.get("card_state") or "")
            if current in {"pending", "processing", "approved", "failed", "expired"}:
                # pending_more 已展示过「已同意下一批待审批」时不强行翻回 pending。
                return current
            return "pending"
        return {
            "approved": "approved",
            "executed": "approved",
            "rejected": "rejected",
            "failed": "failed",
        }.get(state, "decided")

    async def handle_card_action(self, action: CardAction) -> dict[str, Any]:
        """处理一次卡片按钮点击：**先持久化事件**，再走 P0 同一决策入口。

        返回 ``{status, reason, approval_id, state, actor, card}``；``card`` 是可直接
        作为 ``aibot_respond_update_msg`` 卡片体回帧的 ``button_interaction`` 卡片。

        幂等（约束2）：同一 ``msgid`` 只消费一次 —— 重复帧只回状态卡，不重复决策；
        不同 ``msgid`` 的重复点击由审批状态机兜底（``already_decided``）。
        身份（约束5）：授权照旧走 :func:`resolve_approver`——有白名单按白名单
        （fail-closed），两者皆空时为会话者模式（v1.3.5 FIX-CONVERSATION-APPROVAL：
        入站会话用户可批，四眼仍生效）；加密 userid 给明确错误，避免运维把「全拒」
        误诊成配置笔误。
        """
        event = {
            "msgid": action.msg_id,
            "req_id": action.req_id,
            "task_id": action.task_id,
            "event_key": action.event_key,
            "userid": action.user_id,
            "card_type": action.card_type,
            "chat_type": action.chat_type,
            "chat_id": action.chat_id,
            "received_at": utc_now(),
        }
        try:
            entry, created = self.card_events.record(event)
        except ValueError:
            # 无 msgid 的事件无法做幂等消费：不决策（宁可让人再点一次，也不重复执行）。
            return {
                "status": "invalid_event", "reason": "CARD_EVENT_NO_MSGID",
                "approval_id": "", "state": "decided", "actor": action.user_id,
                "card": self.render_card_for_task(action.task_id, state="decided"),
                "decided": False,
            }
        item = self.approvals.get_by_task_id(action.task_id)
        approval_id = str((item or {}).get("id") or "")
        task_id = action.task_id
        base = {
            "msgid": action.msg_id, "task_id": task_id,
            "approval_id": approval_id, "actor": action.user_id,
        }
        if not created:
            # 约束2：同一事件（msgid）只消费一次；只回卡片状态，不再决策。
            state = self.card_display_state(item) if item else "decided"
            self.log.append({
                "event": "approval_card_duplicate", "msg_id": action.msg_id,
                "user_id": action.user_id, "at": utc_now(), "task_id": task_id,
                "approval_id": approval_id,
            })
            return {
                **base, "status": "duplicate", "reason": "DUPLICATE_EVENT",
                "state": state, "decided": False,
                "card": self.render_card_for_task(
                    task_id, state=state, actor=action.user_id,
                    note="同一事件已处理，未重复决策。",
                ),
            }
        if action.event_key not in CARD_ACTIONS:
            self.card_events.mark(
                action.msg_id, status="denied", approval_id=approval_id,
                outcome="UNKNOWN_CARD_ACTION",
            )
            state = self.card_display_state(item) if item else "decided"
            return {
                **base, "status": "unknown_action", "reason": "UNKNOWN_CARD_ACTION",
                "state": state, "decided": False,
                "card": self.render_card_for_task(
                    task_id, state=state, actor=action.user_id,
                    note="按钮动作无法识别，未执行任何审批。",
                ),
            }
        if item is None:
            self.card_events.mark(
                action.msg_id, status="denied", outcome="APPROVAL_NOT_FOUND"
            )
            self.log.append({
                "event": "approval_card_denied", "msg_id": action.msg_id,
                "user_id": action.user_id, "at": utc_now(), "task_id": task_id,
                "reason": "APPROVAL_NOT_FOUND",
            })
            return {
                **base, "status": "approval_not_found", "reason": "APPROVAL_NOT_FOUND",
                "state": "decided", "decided": False,
                "card": self.render_card_for_task(
                    task_id, state="decided", actor=action.user_id,
                    note="未找到该审批单（可能已清理或不属于本通道）。",
                ),
            }
        mapping = approver_mapping(self.config.approvers)
        if (
            mapping
            and action.user_id not in mapping
            and looks_like_encrypted_userid(action.user_id)
        ):
            # 约束5：bot 非超管创建时 from.userid 是加密值 → 映射必然 miss。
            # fail-closed（不决策），并给出可运维定位的明确错误。
            self.card_decision_denied += 1
            self.card_events.mark(
                action.msg_id, status="denied", approval_id=approval_id,
                outcome="WECOM_USERID_ENCRYPTED",
            )
            self.log.append({
                "event": "approval_card_denied", "msg_id": action.msg_id,
                "user_id": action.user_id, "at": utc_now(), "task_id": task_id,
                "approval_id": approval_id, "reason": "WECOM_USERID_ENCRYPTED",
            })
            logger.warning(
                "approval card denied encrypted userid approval=%s userid_len=%d",
                approval_id, len(action.user_id),
            )
            return {
                **base, "status": "approval_denied", "reason": "WECOM_USERID_ENCRYPTED",
                "state": "denied", "decided": False,
                "card": self.render_card_for_task(
                    task_id, state="denied", actor=action.user_id,
                    note="企微返回的是加密 userid（bot 非超管创建），无法映射审批人；"
                         "请改用 Console 审批或按部署 checklist 启用明文 userid。",
                ),
            }
        approved = action.event_key == CARD_ACTION_APPROVE
        action_label = "批准" if approved else "拒绝"
        message = InboundMessage(
            msg_id=action.msg_id,
            user_id=action.user_id,
            chat_type=action.chat_type or "single",
            chat_id=action.chat_id or action.user_id,
            text="",
            msg_type="event",
        )
        session_key = message.session_key(self.config.runtime_id)
        trace_id = f"wecom-card-{uuid.uuid4().hex[:12]}"
        try:
            handled = await self._handle_approval_command(
                message, session_key, trace_id, (approved, approval_id),
                source="wecom_card",
            )
        except BaseException as exc:  # noqa: BLE001 - 事件台账留 pending，失败不丢
            self.card_events.mark(
                action.msg_id, status="pending", approval_id=approval_id,
                outcome="DECISION_FAILED", error=f"{type(exc).__name__}",
            )
            self.log.append({
                "event": "approval_card_decision_failed", "msg_id": action.msg_id,
                "user_id": action.user_id, "at": utc_now(), "task_id": task_id,
                "approval_id": approval_id, "error": type(exc).__name__,
            })
            raise
        status_value = handled.status if handled is not None else "approval_unknown"
        reason = handled.reason if handled is not None else ""
        state = card_state_for_result(status_value)
        decided = handled is not None and state in {"approved", "rejected", "failed"}
        if state in {"approved", "rejected", "expired", "failed", "decided"}:
            # 展示状态落盘（不参与状态机）；拒绝/过期/已处理都让卡片同步到最终口径。
            if state != "decided" or approval_state(item) != "pending":
                self.approvals.set_card_state(approval_id, state)
        self.card_decisions += 1
        self.card_events.mark(
            action.msg_id, status="processed", approval_id=approval_id,
            outcome=status_value,
        )
        logger.info(
            "approval card action approval=%s action=%s actor=%s result=%s",
            approval_id, action_label, action.user_id, status_value,
        )
        return {
            **base, "status": status_value, "reason": reason,
            "state": state, "decided": decided,
            "card": self.render_card_for_task(
                task_id, state=state, actor=action.user_id,
            ),
        }

    def _log_approval_denial(
        self,
        approval_id: str,
        message: InboundMessage,
        trace_id: str,
        reason: str,
        *,
        approved: bool,
        state: str = "",
    ) -> None:
        """拒绝类分支的结构化事件（MINOR-2）：可检索「谁在企微试图越权/失效批准」。

        旧实现只 ``logger.warning`` + ``HandleResult.reason``，审批项与 ``self.log``
        都没有痕迹，运维无法在控制面/快照里检索拒绝历史（例如「谁反复尝试批准别人的单」）。
        这里与成功决策的 ``approval_command`` 事件同结构，多带 ``reason`` 与被拒时的状态。
        """
        self.log.append({
            "event": "approval_command_denied", "msg_id": message.msg_id,
            "user_id": message.user_id, "trace_id": trace_id, "at": utc_now(),
            "approval_id": approval_id, "approved": approved,
            "reason": reason, "state": state or None,
        })

    def _approval_command_reply(
        self,
        status: str,
        result: dict[str, Any],
        *,
        approved: bool,
        item: dict[str, Any],
    ) -> str:
        """把 ``self.approve()`` 的结构化结果翻译成发给人类的回执文本（无静默分支）。"""
        approval_id = str(item.get("id") or "")
        if status == "executed":
            body = str(result.get("reply") or "").strip() or "任务已执行完毕。"
            partial = "（部分完成）" if result.get("partial") else ""
            return f"已批准并真实执行{partial}：\n{body}"
        if status == "rejected":
            return str(result.get("reply") or rejection_notice(item))
        if status == "pending_more":
            return str(result.get("reply") or approval_notice(
                item, command_ttl_seconds=self.config.approval_ttl_seconds
            ))
        if status == "failed":
            notice = str(result.get("reply") or "").strip()
            tail = f"\n{notice}" if notice else ""
            return (
                f"审批已通过，但本次执行失败（未产生或未完成业务变更）。"
                f"可再次回复「批准 {approval_id}」重试。{tail}"
            )
        if status in {"already_decided", "already_executed", "in_progress"}:
            return (
                f"{APPROVAL_COMMAND_DENIED_PREFIX}：审批单 {approval_id} 已被处理"
                f"（{status}），不会重复执行。"
            )
        if status == "no_runner":
            return (
                f"审批已记录，但执行端未接入（runner_unavailable），本次未执行。"
                f"请稍后回复「批准 {approval_id}」重试。"
            )
        return (
            f"{APPROVAL_COMMAND_DENIED_PREFIX}：审批单 {approval_id} 处理失败"
            f"（{status or 'unknown'}），请到 Console 审批页核对。"
        )

    def _approval_command_result(
        self,
        status: str,
        reply: str,
        trace_id: str,
        session_key: str,
        approval_id: str,
        reason: str = "",
    ) -> HandleResult:
        """审批指令的统一回执结构（分段遵循 ``max_segment_chars``）。"""
        return HandleResult(
            status=status,
            trace_id=trace_id,
            session_key=session_key,
            segments=chunk_message(reply, max_chars=self.config.max_segment_chars),
            approval_id=approval_id or None,
            reply=reply,
            reason=reason,
        )

    async def approve(
        self,
        approval_id: str,
        *,
        approved: bool,
        decided_by: str,
        runner: RunnerCallback | None = None,
        decided_via: str = "console",
    ) -> dict[str, Any]:
        """批准/拒绝一条审批。

        ``decided_via``（v1.3.1 AUDIT-FIX P3-2）落库**决策来源**：Console 命令路径
        保持默认 ``console``；企微卡片/文本路径由 ``_decide_approval_command`` 传入
        ``wecom_card`` / ``wecom_command``（前端据此展示真实来源，不再推断）。
        """
        try:
            current = self.approvals.get(approval_id)
            if current is None:
                raise KeyError(approval_id)
        except KeyError:
            return {"status": "not_found", "approval_id": approval_id}
        if not approved:
            # DEF-015：拒绝只对 pending 生效；对已批准/已拒绝/已执行项再拒绝必须如实
            # 返回 already_decided，不能把未发生的状态变更报成 rejected。
            if approval_state(current) != "pending":
                return {"status": "already_decided", "approval_id": approval_id,
                        "item": approval_payload(
                            current, ttl_seconds=self.approvals.ttl_seconds),
                        "replayed": True}
            item = self.approvals.decide(
                approval_id, approved=False, decided_by=decided_by, decided_via=decided_via
            )
            # BUG-R4-002：拒绝必须与批准对称地投递回执。旧实现直接 return，用户被
            # 拒绝后收不到任何说明；这里给出「审批已拒绝 + 任务摘要」并按同一
            # ``max_segment_chars`` 规则分段（由 manager.approve 投递）。
            notice = rejection_notice(item)
            return {"status": "rejected", "approval_id": approval_id,
                    "item": approval_payload(item, ttl_seconds=self.approvals.ttl_seconds),
                    "reply": notice,
                    "segments": chunk_message(
                        notice, max_chars=self.config.max_segment_chars)}
        item = self.approvals.decide(
            approval_id, approved=True, decided_by=decided_by, decided_via=decided_via
        )
        # MINOR-03：执行权必须原子领取；领取失败说明另一个并发/先前调用已执行或正在执行。
        if not self.approvals.claim(approval_id):
            if item.get("status") != "approved":
                status = "already_decided"
            elif item.get("executed"):
                status = "already_executed"
            else:
                status = "in_progress"
            return {"status": status, "approval_id": approval_id,
                    "item": approval_payload(
                        item, ttl_seconds=self.approvals.ttl_seconds), "replayed": True}
        callback: RunnerCallback | None = runner or self.runner
        resume_context: ChannelRunContext | None = None
        if runner is None and self.approval_runner is not None:
            # AUD-001：批准后必须真的执行「人批准的那批调用」。把审批项里固化的
            # call_id/参数带回去重放（Runtime 会真实调用 MCP 并把结果回填给模型），
            # 而不是重跑一遍纯文本问答（旧实现：executed 但 0 工具调用）。
            approved_calls = [
                dict(tool) for tool in (item.get("pending_tool_calls") or [])
            ]
            # MINOR-1 / R2 MAJOR-N1：凭据绑定「审批单号 + 规范化调用指纹」。若调用无法
            # 规范化（类型可疑/别名冲突），签不出凭据 → 不放行：释放领取权并如实报失败，
            # 绝不退化成「无凭据重放」或「强转序列化后放行」。
            try:
                credential = issue_approval_credential(approval_id, approved_calls)
            except CallFingerprintError as exc:
                released = self.approvals.release(
                    approval_id, error="approval_unbindable"
                )
                logger.warning(
                    "approval credential issuance failed approval=%s error=%s",
                    approval_id,
                    exc,
                )
                return {
                    "status": "failed",
                    "approval_id": approval_id,
                    "error": "APPROVAL_UNBINDABLE",
                    "item": approval_payload(
                        released, ttl_seconds=self.approvals.ttl_seconds),
                }
            resume_context = ChannelRunContext(
                write_approval_required=self.config.write_approval_required,
                approval_id=approval_id,
                approved_tool_calls=approved_calls,
                # MINOR-1：审批凭据绑定审批单号 + 这批调用的指纹，Runtime 执行前校验。
                # 内网令牌持有者无法伪造（密钥只在进程内/显式配置）。
                approval_credential=credential,
                approved=True,
                channel=self.config.name or self.config.bot_id or self.config.runtime_id,
            )
        if callback is None and resume_context is None:
            # MAJOR-01：runner 不可用不是「执行中」。必须立即释放领取权并标 failed，
            # 否则重试永远命中 claim=False → in_progress（409），审批永久卡死。
            released = self.approvals.release(approval_id, error="runner_unavailable")
            return {"status": "no_runner", "approval_id": approval_id,
                    "item": approval_payload(
                        released, ttl_seconds=self.approvals.ttl_seconds)}
        try:
            if resume_context is not None:
                # AUD-001 重放：附件随重放上下文一起带回 Runtime
                # （带图写任务批准后图片不能凭空消失）。
                result = await self._invoke_runner(
                    item["session_key"], item["text"], resume_context,
                    item.get("attachments") or [],
                )
            elif callback is not None:
                attachments = item.get("attachments") or []
                if attachments and getattr(callback, "accepts_media", False):
                    # 旧三参契约（accepts_media）：附件作为第三参传入。
                    media_callback: Any = callback
                    result = media_callback(
                        item["session_key"], item["text"], attachments
                    )
                else:
                    result = callback(item["session_key"], item["text"])
                if asyncio.iscoroutine(result):
                    result = await result
            else:  # pragma: no cover - 上面的守卫已覆盖
                raise RuntimeError("runner_unavailable")
        except BaseException as exc:  # noqa: BLE001 - 含超时/取消（CancelledError）
            # MAJOR-01：执行失败同样释放领取权并如实标 failed（列表可见、可再次批准）。
            # 重新抛出以保留 Runtime NACK（Console 502 COMMAND_REJECTED）与调用栈。
            self.approvals.release(approval_id, error=f"runner_{type(exc).__name__}")
            raise
        run = normalize_runner_result(result)
        if run.approval_required:
            # 多工具任务（WC-006）+ MAJOR-1：审批范围严格等于审批单列出的调用。
            # 重放执行里出现了**新的**待审批调用（审批单未列出的工具 / 更高风险级）时，
            # 必须**挂起续审**：新一批并入同一审批单并重新挂起，等下一次人工确认从同一
            # 审批单继续 —— 绝不把已执行的部分报成 failed，也绝不免审执行新工具。
            extended = self.approvals.extend(
                approval_id,
                pending_tool_calls=run.pending_tool_calls,
                # MAJOR-3：上一批真实执行过的调用在审批单上标 executed / 记入
                # executed_tool_calls，回执不再把已执行调用报成「待执行」（R4：同时从
                # 待执行范围移除，已执行的调用不会被再次重放）。
                executed_call_ids=run.executed_call_ids,
                executed_tool_calls=run.executed_tool_calls,
            )
            notice = approval_notice(
                extended, command_ttl_seconds=self.config.approval_ttl_seconds
            )
            logger.info(
                "approval resumed but requires another confirmation approval=%s "
                "new_tools=%s pending_total=%d executed_before=%s",
                approval_id,
                [tool.get("name") for tool in run.pending_tool_calls],
                len(extended.get("pending_tool_calls") or []),
                [tool.get("name") for tool in extended.get("executed_tool_calls") or []],
            )
            return {
                "status": "pending_more",
                "approval_id": approval_id,
                "item": approval_payload(
                    extended, ttl_seconds=self.approvals.ttl_seconds),
                "reply": notice,
                "segments": chunk_message(notice, max_chars=self.config.max_segment_chars),
            }
        if run.failed_tool_calls:
            # P1-1（v1.1.1 F3）：**工具级执行失败不是「已执行」**。
            #
            # 旧实现只按 ``run.succeeded``（模型是否收尾）分流：工具返回 ``is_error=true``
            # （MCP 工具下线/未注册 → ``TOOL_NOT_FOUND``）时模型仍会给出收尾文本，
            # 于是落到下面的成功分支，``mark_executed()`` 无条件写 ``executed`` ——
            # 回执宣称「已批准并真实执行」、再批准被终态拒（already_executed），
            # privileged 写操作「假成功」且人类没有任何重试入口（F3-13）。
            #
            # 现在：终态判定纳入「本批 approved_tool_calls 全部 ok=true」，任一
            # ``is_error`` → 释放领取权 + 派生 ``failed``（可再次批准重试），回执如实
            # 给出失败工具 + 错误码。已成功的调用从待执行范围移出（``mark_failed``），
            # 重试只重放失败的那批 —— 不会重复执行已产生副作用的调用。
            notice = run.tool_failure_notice
            outcome = {
                "status": "failed",
                "error": run.tool_failure_code,
                "run_status": "failed",
                "executed_tools": run.executed_tools,
                "executed_tool_calls": [dict(tool) for tool in run.executed_tool_calls],
                "reply": notice,
            }
            released = self.approvals.mark_failed(
                approval_id,
                error=run.tool_failure_code,
                executed_tool_calls=run.executed_tool_calls,
                result=outcome,
            )
            logger.warning(
                "approval tool calls failed approval=%s code=%s failed_tools=%s "
                "executed_tools=%d",
                approval_id,
                run.tool_failure_code,
                [
                    (tool.get("name"), tool.get("error_code"))
                    for tool in run.failed_tool_calls
                ],
                run.executed_tools,
            )
            return {
                "status": "failed",
                "approval_id": approval_id,
                "item": approval_payload(
                    released, ttl_seconds=self.approvals.ttl_seconds),
                "reply": notice,
                "segments": chunk_message(notice, max_chars=self.config.max_segment_chars),
                "error": run.tool_failure_code,
                "executed_tools": run.executed_tools,
                "failed_tool_calls": [dict(tool) for tool in run.failed_tool_calls],
            }
        if not run.succeeded and run.executed:
            # MAJOR-3（回执与副作用一致）：本批「已批准的工具调用」**真的执行过**了
            # （tool_results 里全部成功、没有 is_error），只是后续轮次没走完（轮次/模型
            # 预算耗尽）。旧实现按 ``succeeded`` 判定，把这种情况报成 ``failed/executed=false``：
            # 审计说「没执行」而磁盘上已经改了，并且 ``failed`` 会诱导运维再批准重试 ——
            # 每次重试都是新 call_id，效果账本无法去重，非幂等命令会被重复执行。
            # 现在：如实 ``executed=true`` + ``partial=true`` + ``run_status``。
            #
            # P2-1（v1.1.1 F3）：回执称「工具调用成功 N 次」，outcome 就必须带
            # ``executed_tool_calls`` 明细 —— 否则 Console/审计无法核验「成功的是哪一条」。
            notice = run.notice
            summary = (
                f"已批准的操作已真实执行（工具调用成功 {run.executed_tools} 次），"
                "但任务后续步骤未完成。"
            )
            reply = f"{summary}\n{notice}" if notice and notice != summary else summary
            segments = chunk_message(reply, max_chars=self.config.max_segment_chars)
            outcome = {
                "status": "executed",
                "partial": True,
                "run_status": run.run_status or "incomplete",
                "executed_tools": run.executed_tools,
                "executed_tool_calls": [dict(tool) for tool in run.executed_tool_calls],
                "reply": reply,
                "segments": segments,
            }
            self.approvals.mark_executed(approval_id, outcome)
            logger.warning(
                "approval executed partially approval=%s run_status=%s tools=%d",
                approval_id, outcome["run_status"], run.executed_tools,
            )
            return {
                "status": "executed",
                "approval_id": approval_id,
                "item": approval_payload(
                    item, ttl_seconds=self.approvals.ttl_seconds),
                "partial": True,
                "run_status": outcome["run_status"],
                "executed_tools": run.executed_tools,
                "reply": reply,
                "segments": segments,
            }
        if not run.succeeded:
            # BUG-R3-001：Runtime 内部失败（Provider 500/超时/空回复…）旧实现只取
            # ``final_content`` → 空串 → 记 executed、投递 MESSAGE_TEXT_REQUIRED、
            # 再批准 already_executed，业务未完成却无重试入口。现在走 MAJOR-01 的
            # 失败路径：释放领取权 + 派生状态 failed（可再次批准），并把 Runtime 的
            # ``user_message`` 如实作为故障提示回给用户。
            notice = run.notice
            released = self.approvals.release(approval_id, error=run.failure_code)
            logger.warning(
                "approval runner failed approval=%s code=%s", approval_id, run.failure_code,
            )
            return {
                "status": "failed",
                "approval_id": approval_id,
                "item": approval_payload(
                    released, ttl_seconds=self.approvals.ttl_seconds),
                "reply": notice,
                "segments": chunk_message(notice, max_chars=self.config.max_segment_chars),
                "error": run.failure_code,
            }
        reply = run.reply
        # MAJOR-1（b）：执行回执明示「本次真实执行了哪些工具」，审批人可据此核验
        # 授权范围（旧回执只有一句自然语言，批准 A 后执行了 B 也看不出来）。
        executed_names = [
            str(tool.get("name") or "") for tool in run.executed_tool_calls
        ]
        if executed_names:
            reply = f"{reply}\n\n本次执行工具：{'、'.join(dict.fromkeys(executed_names))}"
        segments = chunk_message(reply, max_chars=self.config.max_segment_chars)
        outcome = {
            "status": "executed",
            "reply": reply,
            "segments": segments,
            "executed_tool_calls": [dict(tool) for tool in run.executed_tool_calls],
        }
        self.approvals.mark_executed(approval_id, outcome)
        return {"status": "executed", "approval_id": approval_id,
                "item": approval_payload(
                    item, ttl_seconds=self.approvals.ttl_seconds),
                "segments": segments, "reply": reply}


# ---------------------------------------------------------------------------
# 长连接（WC-001/002）：真实企微智能机器人协议（复审 MAJOR-01）
# ---------------------------------------------------------------------------
class LongConnectionTransport(Protocol):
    """真实协议传输接口（实现见 ``runtime.channels.transports.WeComBotTransport``）。

    语义：``connect`` 内完成 ws 连接 + ``aibot_subscribe`` 鉴权；``recv`` 返回已解析
    回调（消息体在 ``body``）；``heartbeat`` 发 ``cmd=ping`` 并由实现关联 ack；
    ``respond`` 必须带原回调 req_id；``send_message`` 是主动发送（``aibot_send_msg``）。
    """

    connected: bool
    kicked: bool

    async def connect(self) -> None: ...

    async def recv(self) -> Callback: ...

    async def heartbeat(self) -> None: ...

    async def respond(self, req_id: str, body: dict[str, Any]) -> dict[str, Any]: ...

    async def respond_update(self, req_id: str, body: dict[str, Any]) -> dict[str, Any]: ...

    async def send_message(self, chatid: str, body: dict[str, Any]) -> dict[str, Any]: ...

    async def close(self) -> None: ...


class WeComLongConnection:
    """长连接循环：订阅鉴权、心跳、指数退避重连、重复消息去重、按原 req_id 回包。"""

    def __init__(
        self,
        channel: WeComChannel,
        transport_factory: Callable[[], LongConnectionTransport],
        *,
        max_backoff_seconds: float | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        heartbeat_seconds: float | None = None,
    ) -> None:
        self.channel = channel
        self.transport_factory = transport_factory
        self.max_backoff_seconds = min(
            RECONNECT_MAX_CAP_SECONDS,
            float(max_backoff_seconds or channel.config.reconnect_max_seconds),
        )
        self.heartbeat_seconds = (
            heartbeat_seconds
            if heartbeat_seconds is not None
            else max(1.0, float(channel.config.heartbeat_seconds or 15.0))
        )
        self._sleep = sleep or asyncio.sleep
        self.connected = False
        self.kicked = False
        self.reconnects = 0
        self.processed = 0
        self.heartbeats = 0
        self.last_error: str | None = None
        #: 回包被网关拒收/超时的次数（DEF-014：不再因此断开长连接）
        self.respond_failures = 0
        self.last_respond_error: str | None = None
        self.last_result: HandleResult | None = None
        #: v1.3.1 F3 P1：原生卡片投递/回帧/刷新计数（Console 可观测）。
        self.cards_sent = 0
        self.card_send_failures = 0
        self.card_responses = 0
        self.card_response_failures = 0
        self.card_followups = 0
        self.card_refreshes = 0
        #: 超时后异步补发的最终状态卡任务（连接关闭时不强杀，失败只记日志）。
        self._followup_tasks: set[asyncio.Task[None]] = set()
        #: 当前存活传输（出站发送复用同一条长连接；断开时置空）
        self.transport: LongConnectionTransport | None = None

    async def run_once(self, *, max_frames: int | None = None) -> int:
        transport = self.transport_factory()
        self.kicked = False
        try:
            await transport.connect()
        except AuthenticationError as exc:
            # 鉴权失败不是网络抖动：上层退避重连也没用，last_error 要能一眼看出原因。
            self.last_error = f"{exc.code}: {str(exc)[:160]}"
            return 0
        except Exception as exc:  # 连接失败交由上层退避
            self.last_error = f"{type(exc).__name__}: {str(exc)[:160]}"
            return 0
        self.connected = True
        self.transport = transport
        # MINOR-07：连接（含订阅鉴权）成功即清除上一轮遗留错误，避免 /status 长期
        # 显示已经恢复的陈旧 last_error。
        self.last_error = None
        # v1.3.1 F3 P1 约束4：重连成功后按 approval_id 状态刷新卡片。
        # 离线期间点击会丢（真机取证：无任何补投），但卡片仍可点；因此重连后必须让
        # 「已过期 / 已在 Console 处理 / 已执行」的卡片显示最终状态，避免用户对着
        # 一张「看着还能点、其实已处理」的卡反复点击。
        try:
            await self._refresh_approval_cards(transport)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 刷新失败只影响展示，不影响链路
            logger.warning(
                "approval card refresh on reconnect failed error=%s",
                type(exc).__name__,
            )
        frames = 0
        try:
            while max_frames is None or frames < max_frames:
                try:
                    callback = await asyncio.wait_for(
                        transport.recv(), timeout=self.heartbeat_seconds
                    )
                except asyncio.TimeoutError:
                    # 心跳：空闲到间隔就发 cmd=ping；连续丢 ack 由传输层判死。
                    try:
                        await transport.heartbeat()
                        self.heartbeats += 1
                    except HeartbeatTimeout as exc:
                        self.last_error = f"{exc.code}: {exc}"
                        break
                    continue
                except ConnectionError as exc:
                    self.last_error = str(exc)
                    if getattr(transport, "kicked", False):
                        self.kicked = True
                    break
                if callback is None:
                    continue
                if callback.is_event:
                    if callback.event_type == "disconnected_event":
                        # 同 bot 新连接上线：绝不重连，否则两个实例会互踢成风暴。
                        self.kicked = True
                        self.last_error = "disconnected_by_new_connection"
                        break
                    if callback.event_type == "template_card_event":
                        # v1.3.1 F3 P1：卡片按钮点击 → 5 秒内回帧更新卡片 + 决策。
                        await self._handle_card_event(transport, callback)
                        frames += 1
                        continue
                    continue
                message = inbound_from_callback(callback)
                result = await self.channel.handle(message)
                self.last_result = result
                # DEF-014：回包被拒（40008 等 ack 层错误）只记错误 + 计数，**不断开**
                # 长连接；只有发送通道本身不可用（link_down）才结束本轮去重连。
                outcome = await self._respond(transport, callback.req_id, result.segments)
                if outcome == "link_down":
                    break
                # v1.3.1 F3 P1：审批挂起 → 向审批人发原生按钮卡片（flag/风险级门控）。
                # 卡片只是**额外的**审批入口；文本回执（P0）已经发出，卡片失败不影响审批。
                if result.status == "approval_required" and result.approval_id:
                    await self._send_approval_cards(transport, result.approval_id)
                # 文本指令决策后：同一审批单的卡片立即同步到最终状态（否则企微里
                # 留着一张「看着还能点」的卡；U4 实测重复点击会产生新事件）。
                if (
                    result.approval_id
                    and result.status in CARD_DECISION_RESULT_STATUSES
                ):
                    try:
                        await self.refresh_approval_card(result.approval_id)
                    except Exception as exc:  # noqa: BLE001 - 展示同步失败不影响审批
                        logger.warning(
                            "approval card sync after text decision failed approval=%s error=%s",
                            result.approval_id, type(exc).__name__,
                        )
                self.processed += 1
                frames += 1
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 单次链路异常不吞掉，交由上层退避
            self.last_error = f"{type(exc).__name__}: {str(exc)[:160]}"
        finally:
            self.connected = False
            self.transport = None
            await transport.close()
        return frames

    # ------------------------------------------------------------------
    # v1.3.1 F3 P1：原生审批卡片的出站 / 回帧 / 刷新
    # ------------------------------------------------------------------
    async def _send_approval_cards(
        self, transport: LongConnectionTransport, approval_id: str
    ) -> int:
        """审批挂起时向审批人各发一张 ``button_interaction`` 卡片。

        ``task_id`` 同 bot 不可重复：单审批人 = ``approval_id``（真机约束字面要求），
        多审批人逐个派生并落 ``card_tasks`` 台账。卡片失败只记日志/计数，不影响审批
        （P0 文本回执已发出，仍可在 Console 审批）。
        """
        channel = self.channel
        item = channel.approvals.get(approval_id)
        if item is None:
            return 0
        reason = card_ineligible_reason(item, channel.config)
        if reason is not None:
            # v1.3.5 FIX-SKILL-WORKDIR-UX：flag_off / risk_gated / no_pending_tool_calls
            # 不再静默早退 —— 落 channel.log + status.last_card_skip_reason。
            channel.note_card_skip(approval_id, reason)
            logger.info(
                "approval card skipped approval=%s reason=%s", approval_id, reason,
            )
            return 0
        # v1.3.5 FIX-CONVERSATION-APPROVAL：白名单皆空时卡片发给**本次会话发起者**
        # （审批项落盘的 ``user_id``），不再 no_approver 静默不弹。
        recipients = card_recipients(
            channel.config, session_user=str(item.get("user_id") or "")
        )
        if not recipients:
            channel.note_card_skip(approval_id, "no_approver")
            logger.warning(
                "approval card skipped approval=%s reason=no_approver "
                "(approvers/allowed_users 均空且审批项无发起者 user_id，无收件人)",
                approval_id,
            )
            return 0
        tasks: dict[str, dict[str, Any]] = {}
        for index, userid in enumerate(recipients):
            task_id = approval_card_task_id(approval_id, index)
            card = channel.render_approval_card(item, task_id=task_id, state="pending")
            try:
                await transport.send_message(userid, template_card_body(card))
            except Exception as exc:  # noqa: BLE001 - 卡片失败不影响审批
                self.card_send_failures += 1
                channel.card_send_failures += 1
                logger.warning(
                    "approval card send failed approval=%s target=%s error=%s",
                    approval_id, userid, type(exc).__name__,
                )
                channel.log.append({
                    "event": "approval_card_send_failed", "approval_id": approval_id,
                    "target": userid, "error": type(exc).__name__, "at": utc_now(),
                })
                continue
            tasks[task_id] = {
                "userid": userid, "chat_id": userid,
                "sent_at": utc_now(), "state": "pending",
            }
            self.cards_sent += 1
            channel.cards_sent += 1
        if tasks:
            channel.approvals.note_card(approval_id, tasks=tasks)
            channel.log.append({
                "event": "approval_card_sent", "approval_id": approval_id,
                "cards": len(tasks), "task_ids": sorted(tasks), "at": utc_now(),
            })
            logger.info(
                "approval card sent approval=%s cards=%d risk=%s",
                approval_id, len(tasks), item.get("risk_level") or "",
            )
        return len(tasks)

    async def _handle_card_event(
        self, transport: LongConnectionTransport, callback: Callback
    ) -> str:
        """``template_card_event``：5 秒内回帧更新卡片 + 走 P0 决策入口。

        5 秒窗口（约束1）与「决策要执行工具」天然冲突：审批执行可能远超 5 秒。这里
        先用 :data:`CARD_ACK_BUDGET_SECONDS` 等决策；**在预算内完成** → 回帧直接是
        最终状态卡；**超预算** → 立即回帧「处理中」保住 5 秒窗口，决策完成后用
        ``aibot_send_msg`` 补发最终状态卡（更新帧已用掉，不能二次回同一 req_id）。
        """
        action = parse_card_action(callback)
        if action is None:
            logger.warning("approval card event malformed req_id=%s", callback.req_id)
            return "ignored"
        started = time.monotonic()
        decision = asyncio.create_task(self.channel.handle_card_action(action))
        done, _pending = await asyncio.wait(
            {decision}, timeout=CARD_ACK_BUDGET_SECONDS
        )
        if done:
            try:
                outcome = decision.result()
            except Exception as exc:  # noqa: BLE001 - 回帧必须给出可读状态
                logger.warning(
                    "approval card decision failed task=%s error=%s",
                    action.task_id, type(exc).__name__,
                )
                outcome = {
                    "status": "error", "state": "failed", "approval_id": "",
                    "decided": False,
                    "card": self.channel.render_card_for_task(
                        action.task_id, state="failed", actor=action.user_id,
                        note="处理失败，请到 Console 审批页核对（事件已落盘未丢失）。",
                    ),
                }
        else:
            outcome = {
                "status": "processing", "state": "processing", "approval_id": "",
                "decided": False,
                "card": self.channel.render_card_for_task(
                    action.task_id, state="processing", actor=action.user_id,
                ),
            }
        try:
            await transport.respond_update(
                callback.req_id, update_template_card_body(outcome["card"])
            )
            self.card_responses += 1
        except Exception as exc:  # noqa: BLE001 - 回帧失败只影响展示
            self.card_response_failures += 1
            self.last_error = f"CARD_UPDATE_FAILED: {type(exc).__name__}"
            logger.warning(
                "approval card update rejected task=%s error=%s (审批结果不受影响)",
                action.task_id, type(exc).__name__,
            )
        if not done:
            task = asyncio.create_task(self._finish_card_followup(decision, action))
            self._followup_tasks.add(task)
            task.add_done_callback(self._followup_tasks.discard)
        elapsed = time.monotonic() - started
        self.channel.log.append({
            "event": "approval_card_event", "msg_id": action.msg_id,
            "task_id": action.task_id, "user_id": action.user_id,
            "status": outcome.get("status"), "state": outcome.get("state"),
            "ack_ms": int(elapsed * 1000),
            # 约束1 的可观测判定面：回帧是否落在官方 5 秒窗口内。
            "ack_within_5s": elapsed <= 5.0,
            "at": utc_now(),
        })
        return "card"

    async def _finish_card_followup(
        self, decision: "asyncio.Task[dict[str, Any]]", action: CardAction
    ) -> None:
        """超预算后补发最终状态卡（``aibot_send_msg``，新消息而不是更新帧）。"""
        try:
            outcome = await decision
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "approval card followup failed task=%s error=%s",
                action.task_id, type(exc).__name__,
            )
            outcome = {
                "state": "failed",
                "card": self.channel.render_card_for_task(
                    action.task_id, state="failed", actor=action.user_id,
                    note="处理失败，请到 Console 审批页核对（事件已落盘未丢失）。",
                ),
            }
        transport = self.transport
        if transport is None or not getattr(transport, "connected", False):
            return
        # MINOR-3：补发是**新消息**（``aibot_send_msg``，不是更新帧），不能复用原卡
        # 的 task_id（同 bot 不可重复，真机会拒绝）。按审批项派生新 id 并重新渲染，
        # 登记进 ``card_tasks`` 后事件按 task_id 反查仍命中同一审批单。
        state = str(outcome.get("state") or "decided")
        card = outcome.get("card") or {}
        item = self.channel.approvals.get_by_task_id(action.task_id) or {}
        approval_id = str(item.get("id") or "")
        if approval_id:
            new_task_id = self.channel.approvals.allocate_card_task(
                approval_id,
                base_task_id=str(card.get("task_id") or action.task_id),
                userid=action.user_id,
                chat_id=action.chat_id or action.user_id,
                state=state,
            )
            if new_task_id:
                card = self.channel.render_card_for_task(
                    new_task_id, state=state, actor=action.user_id,
                )
        target = action.chat_id or action.user_id
        try:
            await transport.send_message(target, template_card_body(card))
            self.card_followups += 1
        except Exception as exc:  # noqa: BLE001
            self.card_send_failures += 1
            logger.warning(
                "approval card followup send failed task=%s error=%s",
                action.task_id, type(exc).__name__,
            )

    async def _refresh_approval_cards(
        self, transport: LongConnectionTransport
    ) -> int:
        """重连后按 ``approval_id`` 状态刷新卡片（约束4：已过期/已处理）。

        只发**状态发生变化**的卡（``card_state`` 与派生状态不一致），避免每次重连都
        把历史卡片重发一遍。
        """
        channel = self.channel
        if not channel.config.approval_card_enabled:
            return 0
        refreshed = 0
        for item in channel.approvals.cards():
            refreshed += await self._refresh_one_approval_card(transport, item)
        if refreshed:
            logger.info("approval cards refreshed on reconnect count=%d", refreshed)
        return refreshed

    async def refresh_approval_card(self, approval_id: str) -> int:
        """把单条审批的卡片同步到当前状态（Console/文本指令决策后立即调用）。"""
        channel = self.channel
        if not channel.config.approval_card_enabled:
            return 0
        transport = self.transport
        if transport is None or not getattr(transport, "connected", False):
            return 0
        item = channel.approvals.get(str(approval_id or ""))
        if item is None:
            return 0
        return await self._refresh_one_approval_card(transport, item)

    async def _refresh_one_approval_card(
        self, transport: LongConnectionTransport, item: dict[str, Any]
    ) -> int:
        channel = self.channel
        approval_id = str(item.get("id") or "")
        desired = channel.card_display_state(item)
        current = str(item.get("card_state") or "")
        if desired == current or desired in {"pending", "processing"}:
            return 0
        tasks = item.get("card_tasks") or {}
        # 只对**根卡**（初始投递）派生新 task_id：刷新是 ``aibot_send_msg`` 新消息，
        # 同一 bot 复用 task_id 会被真机拒绝（MINOR-3）。派生卡登记为
        # ``derived_from``，不参与后续刷新的遍历（否则每刷一次卡片数翻倍）。
        roots = [
            (str(task_id), entry or {})
            for task_id, entry in tasks.items()
            if not (entry or {}).get("derived_from")
        ]
        if not roots:
            return 0
        sent = False
        for base_task_id, entry in roots:
            userid = str((entry or {}).get("userid") or "")
            if not userid:
                continue
            new_task_id = channel.approvals.allocate_card_task(
                approval_id,
                base_task_id=base_task_id,
                userid=userid,
                chat_id=str(entry.get("chat_id") or ""),
                state=desired,
            ) or base_task_id
            card = channel.render_approval_card(
                item, task_id=new_task_id, state=desired,
                note="连接恢复后按审批状态刷新（离线期间的点击可能已丢失）"
                if desired == "expired" else "",
            )
            try:
                await transport.send_message(userid, template_card_body(card))
                sent = True
            except Exception as exc:  # noqa: BLE001
                self.card_send_failures += 1
                channel.card_send_failures += 1
                logger.warning(
                    "approval card refresh send failed approval=%s target=%s error=%s",
                    approval_id, userid, type(exc).__name__,
                )
        if not sent:
            return 0
        channel.approvals.set_card_state(approval_id, desired)
        channel.card_refreshes += 1
        self.card_refreshes += 1
        channel.log.append({
            "event": "approval_card_refreshed", "approval_id": approval_id,
            "state": desired, "cards": len(tasks), "at": utc_now(),
        })
        return 1

    async def _respond(
        self, transport: LongConnectionTransport, req_id: str, segments: list[str]
    ) -> str:
        """按真实协议逐段回包：每段都是 ``aibot_respond_msg`` + 原回调 req_id。

        返回回包结果分类（DEF-014）：

        - ``"ok"``：所有段都被网关接受；
        - ``"rejected"``：网关拒收/ack 超时（如 errcode=40008 类型非法）。**这是这一条
          回复的失败，不是链路失败** —— 记录错误 + 计数后继续收发，绝不因此断开长连接
          （旧实现把 CONFIG/回复失败当断链，实测「人类发一条消息 → 通道断开」）；
        - ``"link_down"``：发送通道本身已不可用（非 ack 层的异常，如连接被关），
          交由调用方结束本轮 run_once 并重连。
        """
        for segment in segments:
            if not segment:
                continue
            try:
                body = stream_body(segment)
            except ProtocolError as exc:
                # 本地构造就非法（如单帧超 20480 字节）：同样是「这一条回复」的失败，
                # 不是链路失败，绝不断开长连接。
                self._record_respond_failure(exc)
                return "rejected"
            try:
                await transport.respond(req_id, body)
            except RespondError as exc:
                # ack 层失败：网关明确拒收或超时 → 本条回复放弃，连接保持。
                self._record_respond_failure(exc)
                return "rejected"
            except Exception as exc:  # noqa: BLE001 - 发送通道故障等价于链路不可用
                self.last_error = f"{type(exc).__name__}: {str(exc)[:160]}"
                return "link_down"
        return "ok"

    def _record_respond_failure(self, exc: BaseException) -> None:
        code = getattr(exc, "code", "RESPOND_FAILED")
        self.respond_failures += 1
        self.last_respond_error = f"{code}: {str(exc)[:160]}"
        self.last_error = self.last_respond_error
        logger.warning(
            "wecom respond rejected failures=%d error=%s (长连接保持，不断开)",
            self.respond_failures, self.last_respond_error,
        )

    async def run_forever(self) -> None:
        backoff = 1.0
        while True:
            processed = await self.run_once()
            if self.kicked:
                # 被新连接踢下线：不再重连（否则两个实例互踢 → 无限重连风暴）。
                return
            if processed:
                backoff = 1.0
            self.reconnects += 1
            await self._sleep(min(self.max_backoff_seconds, backoff))
            backoff = min(self.max_backoff_seconds, backoff * 2)
