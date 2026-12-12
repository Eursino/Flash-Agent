"""v1.1.1 INTEGRATE：D9（空白名单=允许所有人）与 F3P0（企微文本指令审批）交叉回归。

两个分支各自绿，但**交集**没有任何用例覆盖：

* D9 把 ``allowed_users`` 留空从 fail-closed 改成「放行所有入站用户」；
  F3 P0 的 ``resolve_approver`` 在未配置 ``approvers`` 时**回落 allowed_users**。
  v1.3.5 FIX-CONVERSATION-APPROVAL 之后，两者皆空不再 fail-closed：进入**会话者模式**
  —— 入站会话用户可审批（人类裁决：「谁用企微会话谁就能审批」）。本文件用
  before/after 锁住这个口径切换，并保留「有 ``approvers`` 时名单外仍拒绝」的回归。
* failed 可重试（R1 MAJOR-1）在开放白名单下同样必须成立。

本文件断言的层：入口鉴权 → 审批指令路由 → 授权 → 落库 → 执行 → 审计留痕。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from runtime.channels.wecom import (
    InboundMessage,
    WeComChannel,
    WeComConfig,
)
from shared.protocols.channel_schema import (
    channel_settings_defaults,
    normalize_channel_settings,
)

PENDING_CALL = {
    "call_id": "call-local-exec-d9f3p0",
    "name": "local_exec",
    "risk_level": "privileged",
    "arguments": {"command": "echo hi > /tmp/d9-f3p0-probe"},
}

FAILURE_NOTICE = "模型服务暂时不可用，本次执行未完成。"


class ScriptedRuntime:
    """审批 runner：无凭据 → 挂起；带凭据 → 前 ``failures`` 次失败，之后执行一次。

    返回结构与 ``runtime/service.py::_channel_runner`` 同形（挂起 / 失败 / 执行三条支路）。
    """

    def __init__(self, failures: int = 0) -> None:
        self.failures = failures
        self.calls: list[tuple[str, bool]] = []
        self.executed: list[dict[str, Any]] = []

    def __call__(self, session_key: str, text: str, context: Any) -> dict[str, Any]:
        authorized = bool(getattr(context, "approved_tool_calls", None))
        self.calls.append((text, authorized))
        if not authorized:
            return {
                "succeeded": True,
                "final_content": "",
                "approval_required": True,
                "pending_tool_calls": [dict(PENDING_CALL)],
                "approval_reason": "risk_level",
            }
        if self.failures > 0:
            self.failures -= 1
            return {
                "succeeded": False,
                "final_content": "",
                "user_message": FAILURE_NOTICE,
                "state": "failed",
            }
        self.executed.append(dict(PENDING_CALL))
        return {
            "succeeded": True,
            "final_content": "命令已执行：hi",
            "tool_results": [
                {
                    "call_id": PENDING_CALL["call_id"],
                    "name": PENDING_CALL["name"],
                    "is_error": False,
                }
            ],
        }


def _config(**overrides: Any) -> WeComConfig:
    base: dict[str, Any] = dict(
        bot_id="bot-d9-f3p0",
        runtime_id="rt-d9-f3p0",
        name="wecom-d9-f3p0",
        # D9：留空 = 允许所有入站用户（本文件的核心前提）
        allowed_users=[],
        allowed_groups=[],
        require_mention=False,
        ack_message="",
        max_segment_chars=1200,
        write_approval_required=True,
        dedupe_ttl_seconds=300,
    )
    base.update(overrides)
    return WeComConfig(**base)


def _msg(text: str, *, user_id: str, msg_id: str) -> InboundMessage:
    return InboundMessage(msg_id=msg_id, user_id=user_id, chat_type="single", text=text)


def _channel(tmp_path: Path, runtime: ScriptedRuntime, **overrides: Any) -> WeComChannel:
    return WeComChannel(_config(**overrides), runner=None, approval_runner=runtime,
                        state_dir=tmp_path)


async def _suspend(channel: WeComChannel, *, user_id: str, msg_id: str) -> str:
    created = await channel.handle(
        _msg("帮我用 local_exec 同步合同模板", user_id=user_id, msg_id=msg_id)
    )
    assert created.status == "approval_required", created
    assert created.approval_id
    return str(created.approval_id)


# ---------------------------------------------------------------------------
# 1. D9 放行 + F3P0 路由共存：开放白名单下，配置了 approvers 就能在企微内审批
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_open_whitelist_and_text_approval_coexist(tmp_path: Path) -> None:
    runtime = ScriptedRuntime()
    channel = _channel(tmp_path, runtime, allowed_users=[], approvers=["boss=bob"])

    approval_id = await _suspend(channel, user_id="anyone", msg_id="d9f3p0-task")
    assert len(runtime.calls) == 1, "D9：空白名单必须放行入站任务并交给 runner"

    decided = await channel.handle(
        _msg(f"批准 {approval_id}", user_id="boss", msg_id="d9f3p0-approve")
    )
    assert decided.status == "approval_executed", decided
    # 审批指令不进 LLM：runner 只见到任务本身 + 一次带凭据的重放
    assert [call[0] for call in runtime.calls] == ["帮我用 local_exec 同步合同模板", "帮我用 local_exec 同步合同模板"]
    assert runtime.calls[1][1] is True, "重放必须带审批凭据"
    assert runtime.executed == [PENDING_CALL], "被批准的工具调用必须真实执行一次"

    item = channel.approvals.get(approval_id)
    assert item is not None
    assert item["status"] == "approved" and item["executed"] is True
    assert item["decided_via"] == "wecom_command"
    assert item["decided_actor"] == "boss"
    assert item["decided_by"] == "bob", "approvers 映射的 Console 用户名必须落库"


# ---------------------------------------------------------------------------
# 2. D9 语义仍在：开放白名单下不同 userid 的普通消息都能进 runner
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_open_whitelist_still_accepts_multiple_users(tmp_path: Path) -> None:
    runtime = ScriptedRuntime()
    channel = _channel(tmp_path, runtime, allowed_users=["  ", ""])

    first = await channel.handle(_msg("你好", user_id="alice", msg_id="d9-open-1"))
    second = await channel.handle(_msg("你好", user_id="bob", msg_id="d9-open-2"))
    assert first.status == "approval_required", first  # 写任务 → 挂起（F3P0 路由链）
    assert second.status == "approval_required", second
    # 两条都被放行（空白名单不再 fail-closed），没有任何 USER_NOT_ALLOWED 回执
    assert len(runtime.calls) == 2


# ---------------------------------------------------------------------------
# 3. 会话者模式（v1.3.5 FIX-CONVERSATION-APPROVAL）：两者皆空 → 入站用户可审批
#    before 用 v1.3.4 的 fail-closed 判定回放证伪；after 断言会话者本人可批并执行。
# ---------------------------------------------------------------------------
def _v134_resolve_approver(
    approvers: Any, allowed_users: Any, user_id: str
) -> tuple[str | None, str]:
    """v1.3.4 旧判定（仅用于证伪 before）：两者皆空 → NOT_APPROVER。"""
    mapping: dict[str, str] = {}
    for entry in approvers or []:
        value = str(entry).strip()
        if not value:
            continue
        userid, _, username = value.partition("=")
        if userid.strip():
            mapping[userid.strip()] = username.strip() or userid.strip()
    if mapping:
        decided = mapping.get(user_id)
        return (decided, "") if decided else (None, "NOT_APPROVER")
    allowed = {str(user).strip() for user in (allowed_users or []) if str(user).strip()}
    if user_id in allowed:
        return user_id, ""
    return None, "NOT_APPROVER"


@pytest.mark.asyncio
async def test_before_fix_open_whitelist_denies_session_user(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """证伪 before：v1.3.4 口径下会话者自批被拒、审批停在 pending。"""
    runtime = ScriptedRuntime()
    channel = _channel(tmp_path, runtime, allowed_users=[], approvers=[])
    approval_id = await _suspend(channel, user_id="anyone", msg_id="d9f3p0-open-task")
    monkeypatch.setattr(
        "runtime.channels.wecom.resolve_approver", _v134_resolve_approver
    )

    denied = await channel.handle(
        _msg(f"批准 {approval_id}", user_id="anyone", msg_id="d9f3p0-open-approve")
    )

    assert denied.status == "approval_denied", denied
    assert denied.reason == "NOT_APPROVER"
    item = channel.approvals.get(approval_id)
    assert item is not None
    assert item["status"] == "pending" and item["decided_via"] is None
    assert runtime.executed == []


@pytest.mark.asyncio
async def test_conversation_mode_session_user_can_approve(tmp_path: Path) -> None:
    """after：两者皆空 → 会话者本人批准即执行（不再要求配置白名单）。"""
    runtime = ScriptedRuntime()
    channel = _channel(tmp_path, runtime, allowed_users=[], approvers=[])
    approval_id = await _suspend(channel, user_id="anyone", msg_id="d9f3p0-conv-task")

    decided = await channel.handle(
        _msg(f"批准 {approval_id}", user_id="anyone", msg_id="d9f3p0-conv-approve")
    )

    assert decided.status == "approval_executed", decided
    assert runtime.executed == [PENDING_CALL]
    item = channel.approvals.get(approval_id)
    assert item is not None
    assert item["status"] == "approved" and item["executed"] is True
    assert item["decided_by"] == "anyone" and item["decided_actor"] == "anyone"


@pytest.mark.asyncio
async def test_open_whitelist_outsider_cannot_approve(tmp_path: Path) -> None:
    runtime = ScriptedRuntime()
    channel = _channel(tmp_path, runtime, allowed_users=[], approvers=["boss=bob"])

    approval_id = await _suspend(channel, user_id="intruder", msg_id="d9f3p0-out-task")
    denied = await channel.handle(
        _msg(f"批准 {approval_id}", user_id="intruder", msg_id="d9f3p0-out-approve")
    )

    assert denied.status == "approval_denied", denied
    assert denied.reason == "NOT_APPROVER"
    item = channel.approvals.get(approval_id)
    assert item is not None and item["status"] == "pending"

    # 审批人仍然能批：拒绝不污染审批项
    ok = await channel.handle(
        _msg(f"批准 {approval_id}", user_id="boss", msg_id="d9f3p0-out-approve-2")
    )
    assert ok.status == "approval_executed", ok
    assert len(runtime.executed) == 1


# ---------------------------------------------------------------------------
# 4. failed 可重试在开放白名单下同样成立（F3P0 R1 MAJOR-1 不被 D9 打回）
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_failed_retry_under_open_whitelist(tmp_path: Path) -> None:
    runtime = ScriptedRuntime(failures=1)
    channel = _channel(tmp_path, runtime, allowed_users=[], approvers=["boss=bob"])

    approval_id = await _suspend(channel, user_id="anyone", msg_id="d9f3p0-fail-task")
    first = await channel.handle(
        _msg(f"批准 {approval_id}", user_id="boss", msg_id="d9f3p0-fail-1")
    )
    assert first.status == "approval_failed", first
    stored = channel.approvals.get(approval_id)
    assert stored is not None and stored["failed"] is True and stored["claimed"] is False

    second = await channel.handle(
        _msg(f"批准 {approval_id}", user_id="boss", msg_id="d9f3p0-fail-2")
    )
    assert second.status == "approval_executed", second
    assert len(runtime.executed) == 1, "重试只允许执行一次"
    stored = channel.approvals.get(approval_id)
    assert stored is not None and stored["executed"] is True and stored["failed"] is False
    # 审计不串台：重试者不得把首次决策人/来源消息改成第二次指令
    assert stored["decided_actor"] == "boss"
    assert stored["decision_msg_id"] == "d9f3p0-fail-1"


# ---------------------------------------------------------------------------
# 5. 保存侧契约：两个字段共存，且「空白名单 + approvers」不被 ∩ 校验误杀
# ---------------------------------------------------------------------------
def test_settings_allow_open_whitelist_with_approvers() -> None:
    cleaned = normalize_channel_settings(
        "wecom", {"allowed_users": [], "approvers": ["  boss = bob  ", "   "]}
    )
    assert cleaned["allowed_users"] == []
    assert cleaned["approvers"] == ["boss=bob"], "空白条目丢弃、条目规范化"
    # 未显式给 TTL：契约默认仍是 900 秒（normalize 只回填传入键，默认值查 spec）
    assert channel_settings_defaults("wecom")["approval_ttl_seconds"] == 900


def test_settings_still_reject_approver_outside_restricted_whitelist() -> None:
    from shared.protocols.channel_schema import ChannelSettingError

    with pytest.raises(ChannelSettingError):
        normalize_channel_settings(
            "wecom", {"allowed_users": ["ZhuJun"], "approvers": ["boss=bob"]}
        )
