"""v1.1.1 FIX-F3P0 **R1 复审修复**的证伪 + 回归用例（t_2730a8e3）。

复审报告：``docs/code_review_report_v111_fix_f3p0_r1.md``。本文件守住两件事：

1. **MAJOR-1**：执行失败（``failed`` 派生状态）后「企微内重试」必须真的能重试。
   修复前：失败回执明示「可再次回复『批准 <id>』重试」，入站前置闸门却把 ``failed``
   当终态 → ``approval_already_decided``，企微内**没有任何恢复路径**（Console 同一 id
   却可重试并执行 1 次）。修复后：``failed`` 走 ``self.approve()`` 重新领取执行权，
   恰 1 次重放；真终态（executed / rejected）依然不可翻转。
2. **MINOR-1/2/3/4/5**：有效期文案用真实剩余时间、``extend()`` 重新计时、控制面派生
   ``expires_at``、拒绝分支落结构化事件、``decided_by`` 可核验性标记、approvers
   保存侧格式与「∩ allowed_users」校验、业务数字话术回落 agent。

**证伪口径**：本文件在基线树 ``v1.1.1/fix-f3p0@057ff5a``（修复前）上必须红 ——
``test_retry_after_failure_executes_once`` 得到 ``approval_already_decided`` 而不是
``approval_executed``；证据见 ``docs/evidence/v111_f3p0_fix_r1/``。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from runtime.channels.wecom import (
    ApprovalStore,
    InboundMessage,
    WeComChannel,
    WeComConfig,
    approval_notice,
    approval_payload,
    approval_state,
)
from shared.protocols.channel_schema import (
    CODE_INVALID_SETTING,
    ChannelSettingError,
    normalize_channel_settings,
)

PENDING_CALL = {
    "call_id": "call-local-exec-1",
    "name": "local_exec",
    "risk_level": "privileged",
    "arguments": {"command": "echo hi > /tmp/f3p0-r1-probe"},
}

FAILURE_NOTICE = "模型服务暂时不可用，本次执行未完成。"


class FlakyToolRuntime:
    """审批 runner：前 ``failures`` 次授权重放**失败**，之后成功执行一次。

    与 ``runtime/service.py::_channel_runner`` 的返回结构同形：无 ``approved_tool_calls``
    时挂起并固化待执行调用；带审批凭据重放时真实「执行」（或按脚本失败）。
    """

    def __init__(self, failures: int = 1) -> None:
        self.failures = failures
        self.calls: list[tuple[str, bool]] = []
        self.executed: list[dict[str, Any]] = []
        self.credentials: list[str] = []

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
        self.credentials.append(str(getattr(context, "approval_credential", "") or ""))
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
                {"call_id": PENDING_CALL["call_id"], "name": PENDING_CALL["name"], "is_error": False}
            ],
        }


class AlwaysSuspendRuntime(FlakyToolRuntime):
    """永远挂起（用于「业务话术必须进 agent」的观测）。"""

    def __call__(self, session_key: str, text: str, context: Any) -> dict[str, Any]:
        self.calls.append((text, bool(getattr(context, "approved_tool_calls", None))))
        return {
            "succeeded": True,
            "final_content": "",
            "approval_required": True,
            "pending_tool_calls": [dict(PENDING_CALL)],
            "approval_reason": "risk_level",
        }


def _config(**overrides: Any) -> WeComConfig:
    base: dict[str, Any] = dict(
        bot_id="bot-f3p0-r1",
        runtime_id="rt-f3p0-r1",
        name="wecom-f3p0-r1",
        allowed_users=["ZhuJun"],
        allowed_groups=[],
        require_mention=False,
        ack_message="",
        max_segment_chars=1200,
        write_approval_required=True,
        dedupe_ttl_seconds=300,
    )
    base.update(overrides)
    return WeComConfig(**base)


def _msg(text: str, *, user_id: str = "ZhuJun", msg_id: str = "r1-1") -> InboundMessage:
    return InboundMessage(msg_id=msg_id, user_id=user_id, chat_type="single", text=text)


def _channel(tmp_path: Path, runtime: Any = None, **overrides: Any) -> WeComChannel:
    return WeComChannel(
        _config(**overrides),
        runner=None,
        approval_runner=runtime if runtime is not None else FlakyToolRuntime(),
        state_dir=tmp_path,
    )


async def _suspend_task(
    channel: WeComChannel, *, msg_id: str = "r1-task", user_id: str = "ZhuJun"
) -> str:
    created = await channel.handle(
        _msg("帮我用 local_exec 同步合同模板", msg_id=msg_id, user_id=user_id)
    )
    assert created.status == "approval_required", created
    assert created.approval_id
    return str(created.approval_id)


# ---------------------------------------------------------------------------
# MAJOR-1：failed 是可重试态（恰 1 次重放），真终态不可翻转
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_retry_after_failure_executes_once(tmp_path: Path) -> None:
    """**证伪点**：基线树（057ff5a）此用例在第二次「批准」处得到 already_decided。"""
    runtime = FlakyToolRuntime(failures=1)
    channel = _channel(tmp_path, runtime)
    approval_id = await _suspend_task(channel)

    first = await channel.handle(_msg(f"批准 {approval_id}", msg_id="r1-approve-1"))
    assert first.status == "approval_failed", first
    # 回执承诺「可重试」——修复前这条承诺必然被自己的前置闸门拒掉。
    assert f"批准 {approval_id}" in first.reply
    assert "重试" in first.reply
    item = channel.approvals.get(approval_id)
    assert item is not None
    assert item["status"] == "approved" and item["failed"] is True
    assert item["executed"] is False
    assert runtime.executed == [], "第一次执行失败，绝不产生业务变更"
    assert len(runtime.credentials) == 1, "失败路径已释放 claim（不是永久占用）"

    # 照回执说的做：企微内再次「批准 <id>」→ 真的重试并执行**一次**。
    retry = await channel.handle(_msg(f"批准 {approval_id}", msg_id="r1-approve-2"))
    assert retry.status == "approval_executed", retry
    assert "已批准并真实执行" in retry.reply
    assert runtime.executed == [PENDING_CALL], "重试恰好执行 1 次"
    assert len(runtime.credentials) == 2, "重试重新签发了审批凭据"
    item = channel.approvals.get(approval_id)
    assert item is not None
    assert item["executed"] is True and item["failed"] is False
    # 审计不串台：重试者不得覆盖首次决策人与触发消息（R1 MAJOR-1 修复建议）。
    assert item["decided_actor"] == "ZhuJun"
    assert item["decision_msg_id"] == "r1-approve-1"
    retry_events = [
        event for event in channel.log
        if event.get("event") == "approval_command" and event.get("retry") is True
    ]
    assert len(retry_events) == 1, "重试在事件流里单独可见（失败 → 重试 → 成功可核对）"

    # 执行成功后是**真终态**：再批不重复执行。
    third = await channel.handle(_msg(f"批准 {approval_id}", msg_id="r1-approve-3"))
    assert third.status == "approval_already_decided", third
    assert runtime.executed == [PENDING_CALL], "终态不可翻转，重复指令绝不重复执行"


@pytest.mark.asyncio
async def test_no_runner_failure_allows_retry(tmp_path: Path) -> None:
    """MAJOR-1 第二处：``no_runner`` 回执也写「请稍后回复『批准 <id>』重试」，必须真能重试。"""
    channel = WeComChannel(_config(), runner=None, approval_runner=None, state_dir=tmp_path)
    item = channel.approvals.create(
        message=_msg("帮我用 local_exec 同步合同模板"),
        session_key="rt-f3p0-r1|wecom|ZhuJun|dm:ZhuJun",
        text="帮我用 local_exec 同步合同模板",
        pending_tool_calls=[dict(PENDING_CALL)],
    )
    approval_id = str(item["id"])

    first = await channel.handle(_msg(f"批准 {approval_id}", msg_id="r1-norunner-1"))
    assert first.status == "approval_no_runner", first
    assert "重试" in first.reply
    stored = channel.approvals.get(approval_id)
    assert stored is not None and stored["failed"] is True and stored["claimed"] is False

    # 执行端接上后，同一单号在企微内即可重试成功。
    replayed: list[str] = []

    def _plain_runner(session_key: str, text: str) -> dict[str, Any]:
        replayed.append(text)
        return {
            "succeeded": True,
            "final_content": "命令已执行：hi",
            "tool_results": [
                {"call_id": PENDING_CALL["call_id"], "name": PENDING_CALL["name"], "is_error": False}
            ],
        }

    channel.runner = _plain_runner
    retry = await channel.handle(_msg(f"批准 {approval_id}", msg_id="r1-norunner-2"))
    assert retry.status == "approval_executed", retry
    assert replayed == ["帮我用 local_exec 同步合同模板"], "重试恰好重放 1 次"
    stored = channel.approvals.get(approval_id)
    assert stored is not None and stored["executed"] is True and stored["failed"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", ["executed", "rejected"])
async def test_terminal_states_stay_frozen(tmp_path: Path, terminal: str) -> None:
    """真终态（executed / rejected）不可被后续「批准/拒绝」翻转。"""
    runtime = FlakyToolRuntime(failures=0)
    channel = _channel(tmp_path, runtime)
    approval_id = await _suspend_task(channel)

    if terminal == "executed":
        done = await channel.handle(_msg(f"批准 {approval_id}", msg_id="r1-term-1"))
        assert done.status == "approval_executed", done
        flip = await channel.handle(_msg(f"拒绝 {approval_id}", msg_id="r1-term-2"))
    else:
        done = await channel.handle(_msg(f"拒绝 {approval_id}", msg_id="r1-term-1"))
        assert done.status == "approval_rejected", done
        flip = await channel.handle(_msg(f"批准 {approval_id}", msg_id="r1-term-2"))

    assert flip.status == "approval_already_decided", flip
    assert flip.reason == "ALREADY_DECIDED"
    item = channel.approvals.get(approval_id)
    assert item is not None
    # 存储里已执行/已拒绝的项对外派生状态不变（executed 项存储仍是 approved + executed=True）。
    assert approval_state(item) == terminal
    assert runtime.executed == ([PENDING_CALL] if terminal == "executed" else [])


# ---------------------------------------------------------------------------
# MINOR-1：有效期文案用真实剩余时间 / extend 重新计时 / payload 派生 expires_at
# ---------------------------------------------------------------------------
def test_notice_reports_remaining_time_not_configured_ttl() -> None:
    """已过 800s / TTL 900 的项只剩约 100s，回执不能再写「15 分钟内有效」。"""
    item = {
        "id": "apac-12345678",
        "created_at": _iso_ago(800),
        "expires_at": _iso_ago(-100),
        "pending_tool_calls": [dict(PENDING_CALL)],
        "executed_tool_calls": [],
    }
    notice = approval_notice(item, command_ttl_seconds=900)
    assert "2 分钟内有效" in notice
    assert "15 分钟内有效" not in notice


def test_notice_marks_expired_item() -> None:
    item = {"id": "apac-12345678", "expires_at": _iso_ago(30)}
    notice = approval_notice(item, command_ttl_seconds=900)
    assert "已过期" in notice
    assert "分钟内有效" not in notice


def test_extend_restarts_the_ttl_window(tmp_path: Path) -> None:
    """MINOR-1：重新挂起（extend）必须刷新 expires_at，否则第二批「刚挂起就可能已过期」。"""
    store = ApprovalStore(tmp_path / "approvals.json", ttl_seconds=900)
    item = store.create(message=_msg("创建工单"), session_key="rt|wecom|ZhuJun|dm", text="创建工单")
    stale = _iso_ago(60 * 60)  # 首批挂了 1 小时
    store._items[item["id"]]["expires_at"] = stale  # noqa: SLF001 - 直接构造陈旧状态
    extended = store.extend(
        item["id"],
        pending_tool_calls=[dict(PENDING_CALL)],
        executed_call_ids=[],
    )
    assert extended["status"] == "pending"
    assert extended["expires_at"] != stale
    assert extended["expires_at"] > stale
    assert isinstance(approval_payload(extended)["expires_at"], str)


def test_payload_derives_expires_at_for_legacy_items() -> None:
    legacy = {"id": "a-1", "status": "pending", "executed": False, "created_at": _iso_ago(60)}
    payload = approval_payload(legacy, ttl_seconds=900)
    assert payload["expires_at"], "历史审批项（无 expires_at）不能再对外报 null"
    assert payload["expires_at"] > _iso_ago(0) or payload["expires_at"] > _iso_ago(120)


# ---------------------------------------------------------------------------
# MINOR-2：拒绝分支落结构化事件（可检索「谁试图越权/失效批准」）
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_denial_branches_append_structured_events(tmp_path: Path) -> None:
    runtime = FlakyToolRuntime(failures=0)
    channel = _channel(
        tmp_path, runtime, allowed_users=["ZhuJun", "boss"], approvers=["boss=bob"]
    )
    approval_id = await _suspend_task(channel)

    denied = await channel.handle(_msg(f"批准 {approval_id}", msg_id="r1-deny-1"))
    assert denied.status == "approval_denied"
    events = [event for event in channel.log if event.get("event") == "approval_command_denied"]
    assert [event["reason"] for event in events] == ["NOT_APPROVER"]
    assert events[0]["approval_id"] == approval_id
    assert events[0]["user_id"] == "ZhuJun"

    item = channel.approvals.get(approval_id)
    assert item is not None
    item["expires_at"] = _iso_ago(5)
    channel.approvals._persist()  # noqa: SLF001 - 用例直接篡改落盘状态
    expired = await channel.handle(
        _msg(f"批准 {approval_id}", user_id="boss", msg_id="r1-deny-2")
    )
    assert expired.status == "approval_expired"
    reasons = [
        event["reason"] for event in channel.log
        if event.get("event") == "approval_command_denied"
    ]
    assert reasons == ["NOT_APPROVER", "APPROVAL_EXPIRED"]


# ---------------------------------------------------------------------------
# MINOR-3（security）：decided_by 可核验性标记
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_decided_by_verified_marker_reflects_explicit_mapping(tmp_path: Path) -> None:
    runtime = FlakyToolRuntime(failures=0)
    # 显式 userid=username 映射 → 可核验（decided_by=bob，actor=boss）。
    mapped = _channel(
        tmp_path / "mapped", runtime, allowed_users=["boss"], approvers=["boss=bob"]
    )
    approval_id = await _suspend_task(mapped, msg_id="r1-map-task", user_id="boss")
    result = await mapped.handle(
        _msg(f"批准 {approval_id}", user_id="boss", msg_id="r1-map")
    )
    assert result.status == "approval_executed", result
    item = mapped.approvals.get(approval_id)
    assert item is not None
    assert item["decided_by"] == "bob" and item["decided_by_verified"] is True
    assert approval_payload(item)["decided_by_verified"] is True

    # 回落 allowed_users（没有身份映射）→ 用户名只是企微 userid，标记为未核验。
    runtime2 = FlakyToolRuntime(failures=0)
    fallback = _channel(tmp_path / "fallback", runtime2, allowed_users=["ZhuJun"], approvers=[])
    approval_id2 = await _suspend_task(fallback, msg_id="r1-fb-task")
    result2 = await fallback.handle(_msg(f"批准 {approval_id2}", msg_id="r1-fb"))
    assert result2.status == "approval_executed", result2
    item2 = fallback.approvals.get(approval_id2)
    assert item2 is not None
    assert item2["decided_by"] == "ZhuJun"
    assert item2["decided_by_verified"] is False
    assert approval_payload(item2)["decided_by_verified"] is False


# ---------------------------------------------------------------------------
# MINOR-3/4：approvers 保存侧校验（格式 + ∩ allowed_users）
# ---------------------------------------------------------------------------
def test_approvers_entries_are_normalized_and_blank_dropped() -> None:
    cleaned = normalize_channel_settings(
        "wecom",
        {"allowed_users": ["boss"], "approvers": ["  boss = bob  ", "   "]},
    )
    assert cleaned["approvers"] == ["boss=bob"]


@pytest.mark.parametrize(
    "entry",
    ["boss=", "=bob", "boss=bob=extra", "boss bob", " boss bob=bob"],
)
def test_malformed_approvers_entry_is_rejected(entry: str) -> None:
    with pytest.raises(ChannelSettingError) as excinfo:
        normalize_channel_settings(
            "wecom", {"allowed_users": ["boss"], "approvers": [entry]}
        )
    assert excinfo.value.code == CODE_INVALID_SETTING


def test_approver_outside_allowed_users_is_rejected() -> None:
    """MINOR-4：approvers ∩ allowed_users 为真的「静默忽略」现改为保存时报错。"""
    with pytest.raises(ChannelSettingError) as excinfo:
        normalize_channel_settings(
            "wecom",
            {"allowed_users": ["ZhuJun"], "approvers": ["boss=bob"]},
        )
    assert excinfo.value.code == CODE_INVALID_SETTING
    assert "allowed_users" in excinfo.value.message


def test_approvers_all_without_allowed_users_is_allowed() -> None:
    """``allowed_users`` 留空 = 放行所有入站用户（FIX-D9），此时无需交叉校验。"""
    cleaned = normalize_channel_settings("wecom", {"approvers": ["boss=bob"], "allowed_users": []})
    assert cleaned["approvers"] == ["boss=bob"]


# ---------------------------------------------------------------------------
# MINOR-5：业务数字话术不被审批路由吞掉（回落 agent）
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_business_number_id_falls_back_to_agent(tmp_path: Path) -> None:
    runtime = AlwaysSuspendRuntime()
    channel = _channel(tmp_path, runtime)

    result = await channel.handle(_msg("同意 20241127", msg_id="r1-business"))

    # 纯数字单号不可能是审批单号（uuid4）→ 消息必须进 agent，而不是「未找到审批单」。
    assert result.status != "approval_not_found", result
    assert runtime.calls == [("同意 20241127", False)]


@pytest.mark.asyncio
async def test_unknown_uuid_like_id_still_reports_not_found(tmp_path: Path) -> None:
    channel = _channel(tmp_path / "uuid", AlwaysSuspendRuntime())
    result = await channel.handle(_msg("批准 0123456789abcdef", msg_id="r1-unknown"))
    assert result.status == "approval_not_found"
    assert result.reason == "APPROVAL_NOT_FOUND"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _iso_ago(seconds: float) -> str:
    """``seconds`` 秒之前（负数 = 之后）的 ISO 时间串。"""
    from datetime import datetime, timedelta, timezone

    moment = datetime.now(timezone.utc) + timedelta(seconds=-seconds)
    return moment.isoformat().replace("+00:00", "Z")
