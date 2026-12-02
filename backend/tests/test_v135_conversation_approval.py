"""v1.3.5 FIX-CONVERSATION-APPROVAL：企微审批改为**会话者模式**（修「卡片不弹」）。

人类裁决（2026-12-02）：「不要白名单权限设置，**谁用企微会话谁就能审批**」。

v1.3.4 现网真因（``docs/diag_local_exec_issues_20261202.md``）：

* 卡片收件人 = ``approvers``（留空回落 ``allowed_users``），**两者皆空 → 无收件人**
  → ``_send_approval_cards`` 走 ``no_approver`` 静默跳过 → 企微里永远不弹卡，人类只看到
  文本回执；
* ``resolve_approver`` 两者皆空时 fail-closed → 会话者回复「批准 <id>」也被拒
  （``NOT_APPROVER``），挂起的写操作只能去 Console 批。

修复口径（本文件逐层取证）::

| 层 | before（v1.3.4） | after（会话者模式） |
|---|---|---|
| 卡片收件人 | 两者皆空 → ``[]`` → ``no_approver`` 不弹 | 回落**会话发起者** userid → 发 TA 一张卡 |
| 授权判定 | 两者皆空 → ``NOT_APPROVER`` | 入站会话用户可批（``decided_by``=其 userid） |
| 白名单态 | approvers / allowed_users 名单内才可批、才收卡 | **不变**（回归） |
| 四眼 | 审批人 ≠ 发起人 | **不变**；单用户开四眼 → 无人可批（口径见文末） |

四眼口径：``require_four_eyes=true`` 时审批人必须 ≠ 发起人。会话者模式下卡片发给发起者，
于是**单人部署开四眼 = 确实无人能批**（这是四眼语义，不是回归）；应由第二个企微账号审批，
或关闭四眼。用例 ``test_four_eyes_*`` 锁住「四眼仍生效 + 第二人可批」。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

import runtime.channels.wecom as wecom_module
from runtime.channels.wecom import (
    InboundMessage,
    WeComChannel,
    WeComConfig,
    WeComLongConnection,
    approver_mapping,
    card_recipients,
    resolve_approver,
)
from tests.test_v111_f3p0_wecom_text_approval import (  # noqa: F401 - 复用测试替身
    FakeToolRuntime,
    _msg,
    _suspend_task,
)
from tests.test_v131_f3_card import FakeTransport


def _config(**overrides: Any) -> WeComConfig:
    """会话者模式配置：``approvers`` 与 ``allowed_users`` 都留空（= 不设权限）。"""
    base: dict[str, Any] = dict(
        bot_id="bot-conv-approval",
        runtime_id="rt-conv-approval",
        name="wecom-conv-approval",
        allowed_users=[],
        allowed_groups=[],
        require_mention=False,
        ack_message="",
        max_segment_chars=1200,
        write_approval_required=True,
        approvers=[],
        approval_ttl_seconds=900,
        dedupe_ttl_seconds=300,
    )
    base.update(overrides)
    return WeComConfig(**base)


def _channel(
    tmp_path: Path,
    runtime: FakeToolRuntime | None = None,
    *,
    audit_sink: Any = None,
    **overrides: Any,
) -> WeComChannel:
    return WeComChannel(
        _config(**overrides),
        runner=None,
        approval_runner=runtime or FakeToolRuntime(),
        state_dir=tmp_path,
        audit_sink=audit_sink,
    )


async def _suspend_as(channel: WeComChannel, user_id: str, msg_id: str) -> str:
    created = await channel.handle(
        InboundMessage(msg_id=msg_id, user_id=user_id, chat_type="single",
                       text="帮我用 local_exec 同步合同模板")
    )
    assert created.status == "approval_required", created
    assert created.approval_id
    return str(created.approval_id)


def _v134_resolve_approver(
    approvers: Any, allowed_users: Any, user_id: str
) -> tuple[str | None, str]:
    """v1.3.4 旧判定（仅用于**证伪 before**）：两者皆空 → fail-closed。"""
    mapping = approver_mapping(approvers)
    if mapping:
        decided = mapping.get(user_id)
        return (decided, "") if decided else (None, "NOT_APPROVER")
    allowed = {str(user).strip() for user in (allowed_users or []) if str(user).strip()}
    if user_id in allowed:
        return user_id, ""
    return None, "NOT_APPROVER"


# ---------------------------------------------------------------------------
# 1. 证伪 before：白名单皆空时旧实现既不发卡、也不许会话者审批
# ---------------------------------------------------------------------------
def test_before_fix_old_recipient_rule_yields_no_recipient(tmp_path: Path) -> None:
    """旧实现口径（两者皆空 → ``[]``）：这是现网 ``no_approver`` 的直接来源。"""
    config = _config()
    mapping = approver_mapping(config.approvers)
    candidates = list(mapping) if mapping else [
        str(user).strip() for user in (config.allowed_users or []) if str(user).strip()
    ]
    assert candidates == [], "基线：v1.3.4 的收件人规则在两者皆空时没有任何收件人"


@pytest.mark.asyncio
async def test_before_fix_card_skipped_as_no_approver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """before：同一路径下卡片被 ``no_approver`` 静默跳过（不弹卡的机械复现）。"""
    channel = _channel(tmp_path)
    approval_id = await _suspend_as(channel, "alice", "conv-before-card")
    transport = FakeTransport()
    connection = WeComLongConnection(channel, lambda: transport)
    # 回放 v1.3.4 的收件人规则（两者皆空 → []），验证症状而不是验证我们的实现。
    monkeypatch.setattr(wecom_module, "card_recipients", lambda config, **_: [])

    sent = await connection._send_approval_cards(transport, approval_id)

    assert sent == 0
    assert transport.messages == [], "基线：没有收件人 → 一张卡都不发（人类只看到文本回执）"
    assert channel.last_card_skip_reason == "no_approver"


@pytest.mark.asyncio
async def test_before_fix_text_approval_denied_for_session_user(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """before：会话者回复「批准 <id>」被 fail-closed 拒掉，审批停在 pending。"""
    runtime = FakeToolRuntime()
    channel = _channel(tmp_path, runtime)
    approval_id = await _suspend_as(channel, "alice", "conv-before-text")
    monkeypatch.setattr(wecom_module, "resolve_approver", _v134_resolve_approver)

    denied = await channel.handle(
        InboundMessage(msg_id="conv-before-text-approve", user_id="alice",
                       chat_type="single", text=f"批准 {approval_id}")
    )

    assert denied.status == "approval_denied", denied
    assert denied.reason == "NOT_APPROVER"
    item = channel.approvals.get(approval_id)
    assert item is not None and item["status"] == "pending"
    assert runtime.executed == []


# ---------------------------------------------------------------------------
# 2. after：卡片发给会话发起者，会话者本人可批准并执行
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_after_fix_card_sent_to_session_initiator(tmp_path: Path) -> None:
    """after：两者皆空 → 收件人回落审批项落盘的 ``user_id``（会话发起者）。"""
    channel = _channel(tmp_path)
    approval_id = await _suspend_as(channel, "alice", "conv-after-card")
    transport = FakeTransport()
    connection = WeComLongConnection(channel, lambda: transport)

    sent = await connection._send_approval_cards(transport, approval_id)

    assert sent == 1, "会话者模式必须真的发卡（不再 no_approver）"
    assert [target for target, _body in transport.messages] == ["alice"]
    item = channel.approvals.get(approval_id)
    assert item is not None
    assert item["card_tasks"][approval_id]["userid"] == "alice"
    assert channel.last_card_skip_reason is None, "发卡成功不能留下 skip 原因"


@pytest.mark.asyncio
async def test_after_fix_session_initiator_can_approve_and_execute(tmp_path: Path) -> None:
    """after：无白名单 → 会话发起者文本批准 → 状态机落库 + 真实执行 + 审计记 userid。"""
    runtime = FakeToolRuntime()
    events: list[dict[str, Any]] = []
    channel = _channel(tmp_path, runtime, audit_sink=events.append)
    approval_id = await _suspend_as(channel, "alice", "conv-after-approve")

    decided = await channel.handle(
        InboundMessage(msg_id="conv-after-approve-cmd", user_id="alice",
                       chat_type="single", text=f"批准 {approval_id}")
    )

    assert decided.status == "approval_executed", decided
    assert len(runtime.executed) == 1, "批准后必须真实执行一次"
    item = channel.approvals.get(approval_id)
    assert item is not None
    assert item["status"] == "approved" and item["executed"] is True
    assert item["decided_by"] == "alice" and item["decided_actor"] == "alice"
    assert item["decided_via"] == "wecom_command"
    audit = [event for event in events if event.get("status") == "approval_executed"]
    assert audit and audit[-1]["decided_by"] == "alice"
    assert audit[-1]["decided_actor"] == "alice"


@pytest.mark.asyncio
async def test_after_fix_card_click_by_initiator_executes(tmp_path: Path) -> None:
    """after：卡片按钮点击也走同一授权口径（点卡的人就是发起者）。"""
    runtime = FakeToolRuntime()
    channel = _channel(tmp_path, runtime)
    approval_id = await _suspend_as(channel, "alice", "conv-after-click")
    transport = FakeTransport()
    connection = WeComLongConnection(channel, lambda: transport)
    assert await connection._send_approval_cards(transport, approval_id) == 1

    from runtime.channels.wecom import CardAction

    outcome = await channel.handle_card_action(CardAction(
        msg_id="conv-click-evt", req_id="conv-click-req", task_id=approval_id,
        event_key="approve", user_id="alice", card_type="button_interaction",
        chat_type="single", chat_id="alice",
    ))

    assert outcome["status"] == "approval_executed", outcome
    assert len(runtime.executed) == 1
    item = channel.approvals.get(approval_id)
    assert item is not None and item["decided_via"] == "wecom_card"
    assert item["decided_actor"] == "alice"


def test_card_recipients_without_initiator_stays_empty(tmp_path: Path) -> None:
    """脏数据兜底：审批项缺 ``user_id`` 时不得凭猜发卡（走可观测 no_approver）。"""
    config = _config()
    assert card_recipients(config) == []
    assert card_recipients(config, session_user="  ") == []
    assert card_recipients(config, session_user="alice") == ["alice"]


# ---------------------------------------------------------------------------
# 3. 白名单态回归：有 approvers / allowed_users 时口径不许松动
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_explicit_approvers_still_restrict_cards_and_decisions(tmp_path: Path) -> None:
    runtime = FakeToolRuntime()
    channel = _channel(tmp_path, runtime, approvers=["boss=bob"])
    approval_id = await _suspend_as(channel, "alice", "conv-wl-approvers")
    transport = FakeTransport()
    connection = WeComLongConnection(channel, lambda: transport)

    assert await connection._send_approval_cards(transport, approval_id) == 1
    assert [target for target, _ in transport.messages] == ["boss"], "有白名单时卡片只发名单"

    denied = await channel.handle(
        InboundMessage(msg_id="conv-wl-approvers-denied", user_id="alice",
                       chat_type="single", text=f"批准 {approval_id}")
    )
    assert denied.status == "approval_denied" and denied.reason == "NOT_APPROVER"
    item = channel.approvals.get(approval_id)
    assert item is not None and item["status"] == "pending"

    ok = await channel.handle(
        InboundMessage(msg_id="conv-wl-approvers-ok", user_id="boss",
                       chat_type="single", text=f"批准 {approval_id}")
    )
    assert ok.status == "approval_executed", ok
    item = channel.approvals.get(approval_id)
    assert item is not None and item["decided_by"] == "bob"


@pytest.mark.asyncio
async def test_allowed_users_fallback_still_restricts(tmp_path: Path) -> None:
    runtime = FakeToolRuntime()
    channel = _channel(tmp_path, runtime, allowed_users=["ZhuJun"])
    approval_id = await _suspend_as(channel, "ZhuJun", "conv-wl-allowed")
    transport = FakeTransport()
    connection = WeComLongConnection(channel, lambda: transport)

    assert await connection._send_approval_cards(transport, approval_id) == 1
    assert [target for target, _ in transport.messages] == ["ZhuJun"]

    denied = await channel.handle(
        InboundMessage(msg_id="conv-wl-outside", user_id="outsider",
                       chat_type="single", text=f"批准 {approval_id}")
    )
    # allowed_users 非空时名单外的入站消息在**入口**就被丢弃（不回执、不决策）——
    # 这是既有 D9 口径，会话者模式不改变它。
    assert denied.status == "ignored", denied
    item = channel.approvals.get(approval_id)
    assert item is not None and item["status"] == "pending"

    ok = await channel.handle(
        InboundMessage(msg_id="conv-wl-inside", user_id="ZhuJun",
                       chat_type="single", text=f"批准 {approval_id}")
    )
    assert ok.status == "approval_executed", ok
    item = channel.approvals.get(approval_id)
    assert item is not None and item["decided_by"] == "ZhuJun"


def test_resolve_approver_matrix() -> None:
    """判定矩阵：approvers > allowed_users > 会话者模式 > 空 userid fail-closed。"""
    assert resolve_approver(["boss=bob"], [], "boss") == ("bob", "")
    assert resolve_approver(["boss=bob"], ["alice"], "alice") == (None, "NOT_APPROVER")
    assert resolve_approver([], ["alice"], "alice") == ("alice", "")
    assert resolve_approver([], ["alice"], "bob") == (None, "NOT_APPROVER")
    assert resolve_approver([], [], "alice") == ("alice", ""), "会话者模式"
    assert resolve_approver([], [], "") == (None, "NOT_APPROVER"), "无身份不得泛化"


# ---------------------------------------------------------------------------
# 4. 四眼兼容：开启时审批人仍必须 ≠ 发起者（会话者模式不绕过）
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_four_eyes_still_requires_a_second_approver(tmp_path: Path) -> None:
    """四眼 + 会话者模式：发起者自批被拒，另一个入站会话用户可批并执行。

    单人部署（只有一个企微账号）开四眼 → 无人可批，这是四眼语义：部署侧须二选一
    （关四眼，或使用第二个企微账号）。卡片仍发给发起者（TA 能看见、点不动）。
    """
    runtime = FakeToolRuntime()
    channel = _channel(tmp_path, runtime, require_four_eyes=True)
    approval_id = await _suspend_as(channel, "alice", "conv-four-1")
    transport = FakeTransport()
    connection = WeComLongConnection(channel, lambda: transport)
    assert await connection._send_approval_cards(transport, approval_id) == 1
    assert [target for target, _ in transport.messages] == ["alice"]

    self_denied = await channel.handle(
        InboundMessage(msg_id="conv-four-self", user_id="alice",
                       chat_type="single", text=f"批准 {approval_id}")
    )
    assert self_denied.status == "approval_self_forbidden", self_denied
    assert self_denied.reason == "SELF_APPROVAL_FORBIDDEN"
    item = channel.approvals.get(approval_id)
    assert item is not None and item["status"] == "pending"
    assert runtime.executed == []

    second = await channel.handle(
        InboundMessage(msg_id="conv-four-second", user_id="bob",
                       chat_type="single", text=f"批准 {approval_id}")
    )
    assert second.status == "approval_executed", second
    assert len(runtime.executed) == 1
    item = channel.approvals.get(approval_id)
    assert item is not None and item["decided_actor"] == "bob"
