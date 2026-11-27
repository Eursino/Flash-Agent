"""v1.1.1 FIX-F3P0：企微文本指令审批（解当前审批阻断）的证伪 + 回归用例。

**根因**（取证见 ``docs/evidence/v111_f3p0/README.md``）：企微入站**没有审批命令路由**
—— 「批准 <id>」/「/approve <id>」等文本被 channel runner 逐字喂给 agent LLM 当普通
消息；真实审批链路是 ``WeComChannel.approve()`` → ``ApprovalStore.decide`` 落库 →
（批准时）带审批凭据重放固化的 ``local_exec`` 调用。企微文本不经过这条链路，人类的
批复从未落库，于是 agent 执行到 ``local_exec`` 永远被拦。

本文件按五层取证：

1. **解析层**：哪些文本是审批指令、哪些必须继续进 agent（不误吞业务话术）；
2. **证伪（baseline）**：摘掉命令路由（``parse_approval_command`` 恒返回 ``None``）后，
   同一段「批准 <id>」被喂给 runner 且审批项仍是 ``pending`` —— 即修复前的行为；
3. **路由 + 落库 + 执行**：批准 → 审批项 ``executed``、被批准的工具调用真实重放一次，
   且 runner **没有**收到审批指令文本；重复指令 → ``already_decided`` 不重复执行；
4. **授权 / 防重放 / TTL**：非审批人拒绝并明示、终态不可翻转、超过有效期拒绝；
5. **回执文案**：``approval_notice`` 给出真正可用的指令（不再只打印 approval_id）。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

import runtime.channels.wecom as wecom_module
from runtime.channels.wecom import (
    ApprovalStore,
    InboundMessage,
    WeComChannel,
    WeComConfig,
    approval_notice,
    parse_approval_command,
)

PENDING_CALL = {
    "call_id": "call-local-exec-1",
    "name": "local_exec",
    "risk_level": "privileged",
    "arguments": {"command": "echo hi > /tmp/f3p0-probe"},
}


class FakeToolRuntime:
    """模拟 Runtime 的审批 runner（工具链 + 风险级挂起 + 批准后重放）。

    - 没有 ``approved_tool_calls`` → 如实挂起（``approval_required``）并固化待执行调用，
      与 ``runtime/service.py::_channel_runner`` 的返回结构同形；
    - 带 ``approved_tool_calls`` → 校验审批凭据后「真实执行」一次并把工具结果回填。
    """

    def __init__(self) -> None:
        #: 每次被调用时的 (text, 是否授权重放)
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
        # 批准后的重放必须带审批凭据（否则 Runtime 会拒绝免审执行）。
        self.credentials.append(str(getattr(context, "approval_credential", "") or ""))
        self.executed.append(dict(PENDING_CALL))
        return {
            "succeeded": True,
            "final_content": "命令已执行：hi",
            "tool_results": [
                {"call_id": PENDING_CALL["call_id"], "name": PENDING_CALL["name"], "is_error": False}
            ],
        }


def _config(**overrides: Any) -> WeComConfig:
    base: dict[str, Any] = dict(
        bot_id="bot-f3p0",
        runtime_id="rt-f3p0",
        name="wecom-f3p0",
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


def _msg(text: str, *, user_id: str = "ZhuJun", msg_id: str = "f3p0-1") -> InboundMessage:
    return InboundMessage(msg_id=msg_id, user_id=user_id, chat_type="single", text=text)


def _channel(tmp_path: Path, runtime: FakeToolRuntime | None = None, **overrides: Any) -> WeComChannel:
    runtime = runtime or FakeToolRuntime()
    return WeComChannel(
        _config(**overrides),
        runner=None,
        approval_runner=runtime,
        state_dir=tmp_path,
    )


async def _suspend_task(channel: WeComChannel, *, msg_id: str = "f3p0-task") -> str:
    """发一条写任务 → 拿到挂起的 approval_id（与真实企微入站链路同一条 handle()）。"""
    created = await channel.handle(_msg("帮我用 local_exec 同步合同模板", msg_id=msg_id))
    assert created.status == "approval_required", created
    assert created.approval_id
    return str(created.approval_id)


# ---------------------------------------------------------------------------
# 1. 解析层：指令识别从严（不误吞业务话术）
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("批准 1234abcd-5678-90ab-cdef-1234567890ab", (True, "1234abcd-5678-90ab-cdef-1234567890ab")),
        ("批准 <1234abcd-5678-90ab-cdef-1234567890ab>", (True, "1234abcd-5678-90ab-cdef-1234567890ab")),
        ("  同意　12345678  ", (True, "12345678")),
        ("通过：12345678", (True, "12345678")),
        ("/approve 12345678", (True, "12345678")),
        ("APPROVE 12345678", (True, "12345678")),
        ("拒绝 12345678", (False, "12345678")),
        ("驳回 12345678", (False, "12345678")),
        ("/reject 12345678", (False, "12345678")),
        ("deny 12345678", (False, "12345678")),
    ],
)
def test_approval_command_parsing(text: str, expected: tuple[bool, str]) -> None:
    assert parse_approval_command(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "批准这个方案",
        "帮我拒绝供应商",
        "approve all",
        "approve",
        "/approve",
        "批准 创建合同",
        "hello",
        "",
    ],
)
def test_non_command_text_is_not_hijacked(text: str) -> None:
    """普通业务话术不得被误判成审批指令（误吞 = 任务凭空消失）。"""
    assert parse_approval_command(text) is None


# ---------------------------------------------------------------------------
# 2. 证伪：没有命令路由时（= 修复前的行为）文本进 LLM、审批不落库
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_baseline_command_text_goes_to_llm_and_never_lands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = FakeToolRuntime()
    channel = _channel(tmp_path, runtime)
    approval_id = await _suspend_task(channel)
    before_calls = len(runtime.calls)

    # 摘掉命令路由 —— 精确复刻修复前的代码路径。
    monkeypatch.setattr(wecom_module, "parse_approval_command", lambda text: None)

    result = await channel.handle(_msg(f"批准 {approval_id}", msg_id="f3p0-baseline"))

    # 基线：审批指令被当成普通消息交给 runner → runner 又把它当成「新的写任务」挂起。
    assert result.status == "approval_required", "基线：审批指令被当成普通消息交给 runner"
    assert runtime.calls[before_calls:] == [(f"批准 {approval_id}", False)]
    item = channel.approvals.get(approval_id)
    assert item is not None and item["status"] == "pending", "基线：人类批复从未落库"
    assert item["decided_by"] is None
    assert len(channel.approvals.pending()) == 2, "基线：指令文本反而新挂起了一条审批"


# ---------------------------------------------------------------------------
# 3. 修复：命令路由 → 落库 → 真实执行（且不喂 LLM）
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_approve_command_lands_decision_and_executes_once(tmp_path: Path) -> None:
    runtime = FakeToolRuntime()
    channel = _channel(tmp_path, runtime)
    approval_id = await _suspend_task(channel)
    calls_before = list(runtime.calls)

    result = await channel.handle(_msg(f"批准 {approval_id}", msg_id="f3p0-approve"))

    assert result.status == "approval_executed", result
    # 审批指令本身绝不进 LLM：runner 只多了一次「授权重放」调用。
    assert runtime.calls[len(calls_before):] == [("帮我用 local_exec 同步合同模板", True)]
    assert f"批准 {approval_id}" not in [text for text, _ in runtime.calls]
    # 落库：审批项进入终态，决策来源/操作者留痕。
    item = channel.approvals.get(approval_id)
    assert item is not None
    assert item["status"] == "approved"
    assert item["executed"] is True
    assert item["decided_by"] == "ZhuJun"
    assert item["decided_via"] == "wecom_command"
    assert item["decided_actor"] == "ZhuJun"
    # 只执行一次，且真的带了审批凭据。
    assert runtime.executed == [PENDING_CALL]
    assert runtime.credentials and runtime.credentials[0]
    assert "命令已执行：hi" in result.reply


@pytest.mark.asyncio
async def test_replayed_approve_command_does_not_execute_twice(tmp_path: Path) -> None:
    runtime = FakeToolRuntime()
    channel = _channel(tmp_path, runtime)
    approval_id = await _suspend_task(channel)
    first = await channel.handle(_msg(f"批准 {approval_id}", msg_id="f3p0-r1"))
    assert first.status == "approval_executed"

    replay = await channel.handle(_msg(f"批准 {approval_id}", msg_id="f3p0-r2"))
    assert replay.status == "approval_already_decided", replay
    assert replay.reason == "ALREADY_DECIDED"
    assert len(runtime.executed) == 1, "终态不可翻转，重复指令绝不重复执行"
    assert "已处理" in replay.reply


@pytest.mark.asyncio
async def test_reject_command_closes_without_execution(tmp_path: Path) -> None:
    runtime = FakeToolRuntime()
    channel = _channel(tmp_path, runtime)
    approval_id = await _suspend_task(channel)

    result = await channel.handle(_msg(f"拒绝 {approval_id}", msg_id="f3p0-reject"))

    assert result.status == "approval_rejected", result
    assert runtime.executed == [], "拒绝路径绝不执行工具"
    item = channel.approvals.get(approval_id)
    assert item is not None and item["status"] == "rejected" and item["executed"] is False
    assert "审批已拒绝" in result.reply


@pytest.mark.asyncio
@pytest.mark.parametrize("template", ["/approve {id}", "approve {id}", "同意 {id}", "/reject {id}"])
async def test_english_and_alias_commands_route_the_same_way(tmp_path: Path, template: str) -> None:
    runtime = FakeToolRuntime()
    channel = _channel(tmp_path, runtime)
    approval_id = await _suspend_task(channel)

    result = await channel.handle(_msg(template.format(id=approval_id), msg_id="f3p0-alias"))

    expected = "approval_rejected" if "reject" in template else "approval_executed"
    assert result.status == expected, (template, result)


# ---------------------------------------------------------------------------
# 4. 授权 / 防重放 / TTL
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_non_approver_is_denied_and_approval_stays_pending(tmp_path: Path) -> None:
    runtime = FakeToolRuntime()
    # 两个用户都能触发通道，但 approvers 只登记了 boss。
    channel = _channel(
        tmp_path, runtime, allowed_users=["ZhuJun", "boss"], approvers=["boss=bob"]
    )
    approval_id = await _suspend_task(channel)

    denied = await channel.handle(_msg(f"批准 {approval_id}", msg_id="f3p0-denied"))

    assert denied.status == "approval_denied", denied
    assert denied.reason == "NOT_APPROVER"
    assert "审批人名单" in denied.reply
    item = channel.approvals.get(approval_id)
    assert item is not None and item["status"] == "pending", "非审批人不得改变审批状态"
    assert runtime.executed == []

    # 名单内的审批人（映射到 Console 用户名 bob）可以批。
    allowed = await channel.handle(
        _msg(f"批准 {approval_id}", user_id="boss", msg_id="f3p0-boss")
    )
    assert allowed.status == "approval_executed", allowed
    item = channel.approvals.get(approval_id)
    assert item is not None and item["decided_by"] == "bob"
    assert item["decided_actor"] == "boss"


@pytest.mark.asyncio
async def test_unconfigured_approvers_falls_back_to_allowed_users(tmp_path: Path) -> None:
    """升级后开箱可用：未配 approvers 时沿用通道既有 allowed_users 口径。"""
    runtime = FakeToolRuntime()
    channel = _channel(tmp_path, runtime, allowed_users=["ZhuJun"], approvers=[])
    approval_id = await _suspend_task(channel)

    result = await channel.handle(_msg(f"批准 {approval_id}", msg_id="f3p0-fallback"))

    assert result.status == "approval_executed", result
    item = channel.approvals.get(approval_id)
    assert item is not None and item["decided_by"] == "ZhuJun"


@pytest.mark.asyncio
async def test_expired_approval_command_is_refused(tmp_path: Path) -> None:
    runtime = FakeToolRuntime()
    channel = _channel(tmp_path, runtime, approval_ttl_seconds=60)
    approval_id = await _suspend_task(channel)
    item = channel.approvals.get(approval_id)
    assert item is not None and item.get("expires_at"), "审批项必须写入有效期"
    item["expires_at"] = "2020-01-01T00:00:00Z"  # 手工推到过去（模拟超时）
    channel.approvals._persist()  # noqa: SLF001 - 用例直接篡改落盘状态

    result = await channel.handle(_msg(f"批准 {approval_id}", msg_id="f3p0-expired"))

    assert result.status == "approval_expired", result
    assert result.reason == "APPROVAL_EXPIRED"
    assert runtime.executed == []
    item = channel.approvals.get(approval_id)
    assert item is not None and item["status"] == "pending"


@pytest.mark.asyncio
async def test_unknown_approval_id_is_reported_not_silent(tmp_path: Path) -> None:
    channel = _channel(tmp_path)
    result = await channel.handle(_msg("批准 0123456789abcdef", msg_id="f3p0-missing"))
    assert result.status == "approval_not_found"
    assert result.reason == "APPROVAL_NOT_FOUND"
    assert "0123456789abcdef" in result.reply


# ---------------------------------------------------------------------------
# 5. 回执文案：告诉人类真正可用的批准入口
# ---------------------------------------------------------------------------
def test_approval_notice_prints_a_working_command_and_ttl() -> None:
    item = {
        "id": "apac-12345678",
        "text": "同步合同模板",
        "pending_tool_calls": [dict(PENDING_CALL)],
        "executed_tool_calls": [],
        "risk_level": "privileged",
    }
    notice = approval_notice(item, command_ttl_seconds=900)

    assert "回复「批准 apac-12345678」" in notice
    assert "回复「拒绝 apac-12345678」" in notice
    assert "15 分钟内有效" in notice
    # 提示里的命令必须真的能被解析（文案与路由同源，不再误导）。
    assert parse_approval_command(f"批准 apac-12345678") == (True, "apac-12345678")


def test_approval_store_writes_expiry_for_new_items(tmp_path: Path) -> None:
    store = ApprovalStore(tmp_path / "approvals.json", ttl_seconds=120)
    message = _msg("创建工单")
    item = store.create(message=message, session_key="rt|wecom|ZhuJun|dm:ZhuJun", text="创建工单")
    assert item["expires_at"]
    reloaded = ApprovalStore(tmp_path / "approvals.json", ttl_seconds=120).get(item["id"])
    assert reloaded is not None and reloaded["expires_at"] == item["expires_at"]
