"""审批结果回填会话历史（审计 AUD-007 / 需求 WC-006、ME-002）。

**问题**：写审批的最终回执走**主动发送**（``aibot_send_msg``），通道侧只把它投递给
用户，却不写回本地 Session —— 用户会话（``/data/sessions/*.json``，
``GET /v1/sessions/{key}``）里只剩「已收到，正在处理」与「需人工审批」两条，
批准后的执行结果 / 拒绝说明**不在会话里**。后果：

1. 会话历史与用户实际看到的回执序列不一致（WC-006「明确最终执行状态」不可核验）；
2. 下一轮对话的模型上下文看不到「上次那个写任务最后成功/失败/被拒了」，用户追问
   「刚才那个建好了吗」时模型只能重新猜；
3. 审批状态只活在 ``wecom_approvals.json`` 与投递日志里，会话侧没有任何痕迹。

**做法**：审批进入终态（``executed``/``failed``/``rejected``）时，把「用户指令 +
最终回执」补记进同一 ``session_key`` 的会话历史，内容就是**实际投递给用户的那段
文本**（执行结果 / 失败提示 / 拒绝说明），因此会话与出站天然一致。

幂等：批准执行成功时 Runtime ``/v1/execute`` 已经落过 ``[user, assistant(回复)]``，
这里检测「会话最后一条 assistant 就是本次回执」即跳过，不产生重复轮次；审批被重复
提交时调用方返回 ``already_*``，根本不会走到本模块。

**失败为什么只进 ``receipts``**：执行失败是可重试的（WC-006 允许再次批准），把
「用户指令 + 失败提示」写进 ``messages`` 会让重试时 ``history + messages[-1:]`` 把同一
指令注入两次（BUG-R3-001/MINOR-01 的既有约束）。因此失败回执写入会话记录的
``receipts`` 序列 —— 会话侧/``GET /v1/sessions/{key}`` 可核验，模型历史不被污染；
``/new`` 会连回执一起清空。
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Mapping, Protocol

logger = logging.getLogger("flashagent.runtime.session_journal")

#: 需要回填会话的审批终态。
JOURNALED_STATUSES = ("executed", "failed", "rejected")


class SessionStore(Protocol):
    """本模块需要的最小存储接口（``runtime.config_store.RuntimeStateStore``）。"""

    def get_session(self, session_key: str) -> dict[str, Any] | None: ...

    def append_session_turn(
        self, session_key: str, messages: list[dict[str, Any]]
    ) -> dict[str, Any]: ...

    def append_session_receipt(
        self, session_key: str, receipt: dict[str, Any]
    ) -> dict[str, Any]: ...


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _text(message: Mapping[str, Any]) -> str:
    return str(message.get("content") or "").strip()


def record_approval_outcome(
    store: SessionStore | None,
    item: Mapping[str, Any],
    *,
    status: str,
    reply: str,
) -> dict[str, Any]:
    """把审批终态回执补记进会话历史；返回补记摘要（供调用方/测试核验）。

    参数：

    - ``store``：Runtime 的会话存储（``ChannelManager.store``）；为空（纯通道单测）
      时静默跳过 —— 回填失败不能让审批投递失败；
    - ``item``：审批项（含 ``session_key`` / ``text``）；
    - ``status``：``executed`` | ``failed`` | ``rejected``；
    - ``reply``：**实际投递给用户**的最终回执文本。

    返回 ``{"recorded": bool, "session_key": str, "appended": int, "reason": str}``，
    便于日志与效果级测试断言（不回传任何会话内容）。
    """
    outcome = {"recorded": False, "session_key": "", "appended": 0, "reason": ""}
    session_key = str(item.get("session_key") or "")
    outcome["session_key"] = session_key
    if status not in JOURNALED_STATUSES:
        outcome["reason"] = "status_not_journaled"
        return outcome
    if store is None:
        outcome["reason"] = "no_session_store"
        return outcome
    if not session_key:
        outcome["reason"] = "no_session_key"
        return outcome
    reply_text = str(reply or "").strip()
    if not reply_text:
        # 空回执没有可核验的信息；不写空 assistant 轮（会话里不留噪声）。
        outcome["reason"] = "empty_reply"
        return outcome

    if status == "failed":
        # 失败是**可重试**状态：写进 ``messages`` 会让重试时 ``history + messages[-1:]``
        # 把同一指令注入两次（BUG-R3-001/MINOR-01 的既有约束）。因此失败回执只进
        # 会话记录的 ``receipts``（不进模型历史），会话侧仍可核验「这次审批失败了」。
        try:
            store.append_session_receipt(
                session_key,
                {
                    "kind": "approval_failed",
                    "approval_id": str(item.get("id") or ""),
                    "status": status,
                    "text": reply_text,
                    "at": utc_now(),
                },
            )
        except Exception:  # noqa: BLE001 - 会话回填失败不得影响审批投递
            logger.warning(
                "approval receipt journal failed approval=%s status=%s",
                item.get("id"), status, exc_info=True,
            )
            outcome["reason"] = "write_failed"
            return outcome
        outcome["recorded"] = True
        outcome["appended"] = 1
        outcome["kind"] = "receipt"
        outcome["reason"] = status
        logger.info(
            "approval receipt journaled approval=%s status=%s", item.get("id"), status
        )
        return outcome

    record = store.get_session(session_key) or {}
    existing = [
        dict(message) for message in (record.get("messages") or [])
        if isinstance(message, dict) and message.get("role") in {"user", "assistant", "system"}
    ]
    if existing and existing[-1].get("role") == "assistant" and _text(existing[-1]) == reply_text:
        # 批准执行成功：``/v1/execute`` 已落过同一段回复（AUD-001 之后由 Runtime 落盘）。
        outcome["reason"] = "already_recorded"
        return outcome

    instruction = str(item.get("text") or "").strip()
    messages: list[dict[str, Any]] = []
    last_user = next(
        (message for message in reversed(existing) if message.get("role") == "user"), None
    )
    if instruction and not (last_user is not None and _text(last_user) == instruction):
        # 用户指令还没进会话（挂起阶段不落盘）：先补 user 轮，回执才有上下文。
        messages.append({"role": "user", "content": instruction})
    messages.append({"role": "assistant", "content": reply_text})
    try:
        store.append_session_turn(session_key, messages)
    except Exception:  # noqa: BLE001 - 会话回填失败不得影响审批投递
        logger.warning(
            "approval outcome journal failed approval=%s status=%s",
            item.get("id"), status, exc_info=True,
        )
        outcome["reason"] = "write_failed"
        return outcome
    outcome["recorded"] = True
    outcome["appended"] = len(messages)
    outcome["reason"] = status
    logger.info(
        "approval outcome journaled approval=%s status=%s appended=%d",
        item.get("id"), status, len(messages),
    )
    return outcome
