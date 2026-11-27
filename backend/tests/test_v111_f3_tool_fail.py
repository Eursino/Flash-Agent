"""v1.1.1 F3 P1-1 / P2-1 的证伪 + 回归用例（t_164d4d47）。

来源：v1.1.1 真实浏览器复测报告 ``docs/test_report_v111_journey.md`` §4

- **P1-1（阻断）**：批准后重放的工具调用返回 ``is_error=true``（实测配置
  ``tools.local_exec=false`` → ``TOOL_NOT_FOUND``），但模型仍给出收尾文本 →
  审批单派生成 ``executed``、回执宣称「已批准并真实执行」，再批准被终态拒 ——
  **privileged 写操作「假成功」且没有任何重试入口**。
  预期：终态判定必须纳入「本批 ``approved_tool_calls`` 全部 ``ok=true``」，任一
  ``is_error`` → 释放领取权 + 派生 ``failed``（可重试），回执如实给出失败工具 +
  错误码，且**不得**把模型的收尾文本当成执行结果回给人类。
- **P2-1**：「部分完成」分支（``partial=true``）回执称「工具调用成功 N 次」，但
  ``result.executed_tool_calls`` 为空 —— 明细不可核验。预期与成功分支同构。

**证伪口径（修复前必须红）**：在基线树 ``main@227ea8a`` 上运行本文件，

- ``test_tool_error_is_failed_and_retryable`` 得到 ``approval_executed``（应为
  ``approval_failed``）且 ``item["executed"] is True``；
- ``test_mixed_tool_results_are_failed_without_duplicate_execution`` 同样落
  ``executed``；
- ``test_partial_incomplete_outcome_carries_executed_tool_calls`` 的
  ``result["executed_tool_calls"]`` 为 ``[]``。

证据：``docs/evidence/v111_f3_tool_fail/``；运行（隔离 worktree）::

    cd <worktree> && PYTHONPATH=$PWD <main-repo>/.venv/bin/python -m pytest -o addopts="" \\
        tests/test_v111_f3_tool_fail.py
"""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any, Iterator

import pytest

from mocks import mock_llm
from runtime.channels.runner_result import ChannelRunResult
from runtime.channels.wecom import (
    InboundMessage,
    WeComChannel,
    WeComConfig,
    approval_state,
)
from runtime.config_store import RuntimeStateStore
from runtime.service import create_app as create_runtime_app
from tests.test_local_exec_skill_workspace import (  # noqa: F401 - fixtures 由 pytest 收集
    llm_requests,
    reset_state,
    run_runtime,
    runtime_config,
    send_inbound,
    services,
    set_llm_tool,
)
from tests.test_audit_tool_chain_approval import APPROVAL_ID_RE, joined

#: 真实副作用：每执行一次追加一行（用来数「到底跑了几次」）。
APPEND_CMD = "echo hit >> counter.txt"
#: mock LLM 在**看到工具结果后**给出的收尾文本（P1-1 里被误当成执行结果的那句）。
MODEL_CLOSING = "根据工具结果：共找到 2 条记录。"

LOCAL_EXEC_CALL = {
    "call_id": "call-local-exec-f3p1",
    "name": "local_exec",
    "risk_level": "privileged",
    "arguments": {"command": APPEND_CMD, "workdir": "skills"},
}
CREATE_TICKET_CALL = {
    "call_id": "call-create-ticket-f3p1",
    "name": "create_ticket",
    "risk_level": "high",
    "arguments": {"title": "周报缺失"},
}


def _tool_result(
    call: dict[str, Any], *, is_error: bool, error_code: str | None = None
) -> dict[str, Any]:
    """``/v1/execute`` 里 ``tool_results`` 的一条（与 Runtime ``RunResult.as_dict`` 同形）。"""
    return {
        "call_id": str(call["call_id"]),
        "name": str(call["name"]),
        "is_error": is_error,
        "error_code": error_code,
    }


class ScriptedApprovalRuntime:
    """审批 runner 脚本：不传 ``approved_tool_calls`` 时挂起，带审批凭据时按脚本「执行」。

    返回值与 ``runtime/service.py::_channel_runner`` 的结构同形（``succeeded`` /
    ``final_content`` / ``state`` / ``tool_results``），因此它检验的是**通道侧终态判定**，
    不依赖 MCP/模型。
    """

    def __init__(self, batches: list[dict[str, Any]]) -> None:
        self.batches = [dict(batch) for batch in batches]
        self.replays: list[list[dict[str, Any]]] = []
        self.credentials: list[str] = []
        self.suspends = 0

    def __call__(self, session_key: str, text: str, context: Any) -> dict[str, Any]:
        approved = [dict(item) for item in (getattr(context, "approved_tool_calls", None) or [])]
        if not approved:
            self.suspends += 1
            pending = [dict(LOCAL_EXEC_CALL)]
            if len(self.batches) and self.batches[0].get("pending"):
                pending = [dict(item) for item in self.batches[0]["pending"]]
            return {
                "succeeded": True,
                "final_content": "",
                "approval_required": True,
                "pending_tool_calls": pending,
                "approval_reason": "risk_level",
            }
        self.replays.append(approved)
        self.credentials.append(str(getattr(context, "approval_credential", "") or ""))
        return dict(self.batches.pop(0))


def _config(**overrides: Any) -> WeComConfig:
    base: dict[str, Any] = dict(
        bot_id="bot-f3p1",
        runtime_id="rt-f3p1",
        name="wecom-f3p1",
        allowed_users=["ZhuJun"],
        allowed_groups=[],
        require_mention=False,
        ack_message="",
        max_segment_chars=1200,
        write_approval_required=True,
        dedupe_ttl_seconds=300,
        approval_ttl_seconds=900,
    )
    base.update(overrides)
    return WeComConfig(**base)


def _msg(text: str, *, user_id: str = "ZhuJun", msg_id: str = "f3p1-1") -> InboundMessage:
    return InboundMessage(msg_id=msg_id, user_id=user_id, chat_type="single", text=text)


def _channel(tmp_path: Path, runtime: ScriptedApprovalRuntime, **overrides: Any) -> WeComChannel:
    return WeComChannel(
        _config(**overrides), runner=None, approval_runner=runtime, state_dir=tmp_path
    )


async def _suspend_task(
    channel: WeComChannel, *, msg_id: str = "f3p1-task", text: str = "帮我用 local_exec 同步合同模板"
) -> str:
    created = await channel.handle(_msg(text, msg_id=msg_id))
    assert created.status == "approval_required", created
    assert created.approval_id
    return str(created.approval_id)


# ---------------------------------------------------------------------------
# P1-1：工具级失败 → failed（可重试），回执如实说失败工具 + 错误码
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_tool_error_is_failed_and_retryable(tmp_path: Path) -> None:
    """**证伪点**：基线树（227ea8a）第一次批准落 ``approval_executed``／``executed=True``。"""
    runtime = ScriptedApprovalRuntime(
        [
            # 第 1 次重放：工具未注册（MCP 下线 / tools.local_exec=false）→ is_error；
            # 模型仍给出收尾文本（state=completed），正是 F3-13 的真实形状。
            {
                "succeeded": True,
                "final_content": MODEL_CLOSING,
                "state": "completed",
                "tool_results": [
                    _tool_result(LOCAL_EXEC_CALL, is_error=True, error_code="TOOL_NOT_FOUND")
                ],
            },
            # 第 2 次（重试）：工具恢复 → 真实执行成功。
            {
                "succeeded": True,
                "final_content": MODEL_CLOSING,
                "state": "completed",
                "tool_results": [_tool_result(LOCAL_EXEC_CALL, is_error=False)],
            },
        ]
    )
    channel = _channel(tmp_path, runtime)
    approval_id = await _suspend_task(channel)

    first = await channel.handle(_msg(f"批准 {approval_id}", msg_id="f3p1-approve-1"))
    assert first.status == "approval_failed", first
    # 回执必须如实：失败工具 + 错误码 + 重试入口；绝不能出现「已真实执行」。
    assert "失败" in first.reply, first.reply
    assert "local_exec" in first.reply, first.reply
    assert "TOOL_NOT_FOUND" in first.reply, first.reply
    assert f"批准 {approval_id}" in first.reply and "重试" in first.reply, first.reply
    assert "已批准并真实执行" not in first.reply, first.reply
    # 模型的收尾文本不是执行结果，失败回执不得把它当成结果回给人类。
    assert MODEL_CLOSING not in first.reply, first.reply

    item = channel.approvals.get(approval_id)
    assert item is not None
    assert approval_state(item) == "failed"
    assert item["executed"] is False
    assert item["failed"] is True and item["claimed"] is False, "必须释放领取权（可重试）"
    assert item["executed_tool_calls"] == [
        {
            "call_id": LOCAL_EXEC_CALL["call_id"],
            "name": "local_exec",
            "ok": False,
            "error_code": "TOOL_NOT_FOUND",
        }
    ], item["executed_tool_calls"]
    # 审批单可事后核验：result 记录本次失败尝试（不是 null）。
    assert item["result"] is not None and item["result"]["status"] == "failed", item["result"]
    # 失败不产生任何副作用（脚本 runtime 的「执行」只在成功批次里）。
    assert len(runtime.replays) == 1

    # 照回执说的做：同一单号重试 → 真的执行一次，且落 executed + 全 ok=true。
    retry = await channel.handle(_msg(f"批准 {approval_id}", msg_id="f3p1-approve-2"))
    assert retry.status == "approval_executed", retry
    assert "已批准并真实执行" in retry.reply, retry.reply
    item = channel.approvals.get(approval_id)
    assert item is not None
    assert approval_state(item) == "executed"
    assert item["executed"] is True and item["failed"] is False
    # 重试重放的是**同一个 call_id**：回执以最新一次为准（替换，不重复累积），
    # 否则「已执行」状态下还会显示上一次的失败。
    assert item["executed_tool_calls"] == [
        {
            "call_id": LOCAL_EXEC_CALL["call_id"],
            "name": "local_exec",
            "ok": True,
            "error_code": None,
        }
    ], item["executed_tool_calls"]
    assert runtime.replays == [[LOCAL_EXEC_CALL], [LOCAL_EXEC_CALL]], (
        "失败一次 + 重试一次，各重放一次"
    )
    assert len(runtime.credentials) == 2, "重试重新签发了审批凭据"

    # 终态不可翻转：再批准不重复执行。
    third = await channel.handle(_msg(f"批准 {approval_id}", msg_id="f3p1-approve-3"))
    assert third.status == "approval_already_decided", third
    assert len(runtime.replays) == 2


@pytest.mark.asyncio
async def test_mixed_tool_results_are_failed_without_duplicate_execution(tmp_path: Path) -> None:
    """任一调用失败 → failed；已成功的调用从待执行范围移出，重试**不得**重复执行。"""
    runtime = ScriptedApprovalRuntime(
        [
            {
                "pending": [dict(LOCAL_EXEC_CALL), dict(CREATE_TICKET_CALL)],
                "succeeded": True,
                "final_content": MODEL_CLOSING,
                "state": "completed",
                "tool_results": [
                    _tool_result(LOCAL_EXEC_CALL, is_error=False),
                    _tool_result(
                        CREATE_TICKET_CALL, is_error=True, error_code="MCP_TIMEOUT"
                    ),
                ],
            },
            {
                "succeeded": True,
                "final_content": "工单已创建。",
                "state": "completed",
                "tool_results": [_tool_result(CREATE_TICKET_CALL, is_error=False)],
            },
        ]
    )
    channel = _channel(tmp_path, runtime)
    approval_id = await _suspend_task(channel)

    first = await channel.handle(_msg(f"批准 {approval_id}", msg_id="f3p1-mixed-1"))
    assert first.status == "approval_failed", first
    # 如实说明：哪条失败、错误码是什么、哪些已经真的执行过（重试不会重复）。
    assert "create_ticket" in first.reply and "MCP_TIMEOUT" in first.reply, first.reply
    assert "已成功执行 1 次" in first.reply and "local_exec" in first.reply, first.reply
    assert "已批准并真实执行" not in first.reply, first.reply

    item = channel.approvals.get(approval_id)
    assert item is not None
    assert approval_state(item) == "failed" and item["executed"] is False
    assert sorted(tool["ok"] for tool in item["executed_tool_calls"]) == [False, True], (
        item["executed_tool_calls"]
    )
    # 重试安全性：已成功的调用不再出现在待执行范围（否则非幂等命令会被重复执行）。
    assert [tool["name"] for tool in item["pending_tool_calls"]] == ["create_ticket"], (
        item["pending_tool_calls"]
    )

    retry = await channel.handle(_msg(f"批准 {approval_id}", msg_id="f3p1-mixed-2"))
    assert retry.status == "approval_executed", retry
    assert runtime.replays[-1] == [CREATE_TICKET_CALL], runtime.replays
    item = channel.approvals.get(approval_id)
    assert item is not None
    assert all(tool["ok"] for tool in item["executed_tool_calls"]), item["executed_tool_calls"]


@pytest.mark.asyncio
async def test_runner_failure_without_tool_results_stays_retryable_failed(tmp_path: Path) -> None:
    """回归护栏：Runner 级失败（无工具结果）仍走 failed + 重试提示（BUG-R3-001）。"""
    runtime = ScriptedApprovalRuntime(
        [
            {
                "succeeded": False,
                "final_content": "",
                "state": "failed",
                "user_message": "模型服务暂时不可用，本次执行未完成。",
            },
            {
                "succeeded": True,
                "final_content": MODEL_CLOSING,
                "state": "completed",
                "tool_results": [_tool_result(LOCAL_EXEC_CALL, is_error=False)],
            },
        ]
    )
    channel = _channel(tmp_path, runtime)
    approval_id = await _suspend_task(channel)

    first = await channel.handle(_msg(f"批准 {approval_id}", msg_id="f3p1-runner-1"))
    assert first.status == "approval_failed", first
    assert "模型服务暂时不可用" in first.reply and "重试" in first.reply, first.reply
    item = channel.approvals.get(approval_id)
    assert item is not None and item["executed"] is False and item["failed"] is True

    retry = await channel.handle(_msg(f"批准 {approval_id}", msg_id="f3p1-runner-2"))
    assert retry.status == "approval_executed", retry


# ---------------------------------------------------------------------------
# 续审分支（approval_required）：失败过的调用必须仍在待执行范围
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_failed_call_stays_pending_when_new_approval_is_required(tmp_path: Path) -> None:
    """工具失败后又出现**新的**高危调用：失败的那条不能被标成「已执行」或从待执行范围删掉。"""
    runtime = ScriptedApprovalRuntime(
        [
            # 第 1 次批准：local_exec 失败，同时模型请求了新的高危调用 create_ticket。
            {
                "succeeded": True,
                "final_content": "",
                "state": "incomplete",
                "approval_required": True,
                "pending_tool_calls": [dict(CREATE_TICKET_CALL)],
                "tool_results": [
                    _tool_result(LOCAL_EXEC_CALL, is_error=True, error_code="TOOL_NOT_FOUND")
                ],
            },
            # 第 2 次批准（续审）：两条都成功。
            {
                "succeeded": True,
                "final_content": MODEL_CLOSING,
                "state": "completed",
                "tool_results": [
                    _tool_result(LOCAL_EXEC_CALL, is_error=False),
                    _tool_result(CREATE_TICKET_CALL, is_error=False),
                ],
            },
        ]
    )
    channel = _channel(tmp_path, runtime)
    approval_id = await _suspend_task(channel)

    first = await channel.handle(_msg(f"批准 {approval_id}", msg_id="f3p1-resume-1"))
    assert first.status == "approval_pending_more", first
    assert "上次尝试失败的调用" in first.reply and "TOOL_NOT_FOUND" in first.reply, first.reply
    assert "本次审批单已执行" not in first.reply, first.reply
    item = channel.approvals.get(approval_id)
    assert item is not None
    # 失败调用既如实记录，又**仍待执行**（下次批准会重试它）——不能「假成功」地移出范围。
    assert [tool["ok"] for tool in item["executed_tool_calls"]] == [False], item
    assert sorted(tool["name"] for tool in item["pending_tool_calls"]) == [
        "create_ticket",
        "local_exec",
    ], item["pending_tool_calls"]

    second = await channel.handle(_msg(f"批准 {approval_id}", msg_id="f3p1-resume-2"))
    assert second.status == "approval_executed", second
    item = channel.approvals.get(approval_id)
    assert item is not None
    assert all(tool["ok"] for tool in item["executed_tool_calls"]), item["executed_tool_calls"]


# ---------------------------------------------------------------------------
# P2-1：partial 分支的 outcome 必须带 executed_tool_calls 明细
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_partial_incomplete_outcome_carries_executed_tool_calls(tmp_path: Path) -> None:
    """已真实执行但任务未收尾 → executed + partial，且明细可核验（P2-1 证伪点）。"""
    runtime = ScriptedApprovalRuntime(
        [
            {
                "succeeded": False,
                "final_content": "",
                "state": "incomplete",
                "user_message": "任务未完成：轮次预算耗尽。",
                "tool_results": [_tool_result(LOCAL_EXEC_CALL, is_error=False)],
            }
        ]
    )
    channel = _channel(tmp_path, runtime)
    approval_id = await _suspend_task(channel)

    result = await channel.handle(_msg(f"批准 {approval_id}", msg_id="f3p1-partial-1"))
    assert result.status == "approval_executed", result
    assert "已批准并真实执行（部分完成）" in result.reply, result.reply

    item = channel.approvals.get(approval_id)
    assert item is not None
    assert item["executed"] is True and item["failed"] is False
    outcome = item["result"]
    assert outcome is not None
    # 回执称「成功 1 次」→ outcome 必须能核验是哪一条（P2-1）。
    assert outcome["executed_tools"] == 1, outcome
    assert outcome["executed_tool_calls"] == [
        {
            "call_id": LOCAL_EXEC_CALL["call_id"],
            "name": "local_exec",
            "ok": True,
            "error_code": None,
        }
    ], outcome
    assert item["executed_tool_calls"] == outcome["executed_tool_calls"], (
        item["executed_tool_calls"]
    )


# ---------------------------------------------------------------------------
# runner_result 契约：失败工具的显式投影（唯一字段映射点）
# ---------------------------------------------------------------------------
def test_channel_run_result_projects_failed_tool_calls() -> None:
    run = ChannelRunResult.from_execute_result(
        {
            "succeeded": True,
            "final_content": MODEL_CLOSING,
            "state": "completed",
            "tool_results": [
                {"call_id": "c1", "name": "local_exec", "is_error": True,
                 "error_code": "TOOL_NOT_FOUND"},
                {"call_id": "c2", "name": "create_ticket", "is_error": False},
            ],
        }
    )
    assert [tool["name"] for tool in run.failed_tool_calls] == ["local_exec"]
    assert [tool["name"] for tool in run.successful_tool_calls] == ["create_ticket"]
    assert run.all_tool_calls_ok is False
    assert run.executed is True
    notice = run.tool_failure_notice
    assert "local_exec" in notice and "TOOL_NOT_FOUND" in notice
    assert "已成功执行 1 次" in notice and "create_ticket" in notice
    # 全部成功时没有失败投影（成功分支文案不受影响）
    ok_run = ChannelRunResult.from_execute_result(
        {"succeeded": True, "final_content": "done",
         "tool_results": [{"call_id": "c1", "name": "local_exec", "is_error": False}]}
    )
    assert ok_run.all_tool_calls_ok is True and ok_run.failed_tool_calls == []
    assert ok_run.tool_failure_notice == ""


# ---------------------------------------------------------------------------
# 真实 Runtime 端到端：与 tester 的 F3-13 复现步骤一致
# （tools.local_exec=false → TOOL_NOT_FOUND → failed/可重试 → 恢复后 executed）
# ---------------------------------------------------------------------------
class _RealRt:
    def __init__(self, tmp_path: Path, services) -> None:  # noqa: ANN001
        self.tmp_path = tmp_path
        self.services = services
        self.store = RuntimeStateStore(tmp_path / "rt")
        self.workspace = tmp_path / "workspace"
        self.server = services["wecom"]
        self._version = 0

    def build(self, *, local_exec: bool = True):  # noqa: ANN201
        body = self._body(local_exec=local_exec)
        self._version += 1
        self.store.apply_config(
            version_id=f"v-f3p1-{self._version}",
            version_no=self._version,
            sha256=uuid.uuid4().hex,
            body=body,
            change_class="hot_reload",
        )
        return create_runtime_app(store=self.store, state_dir=str(self.store.root))

    def apply(self, *, local_exec: bool) -> None:
        """热更新发布配置（等价 tester 的「发布 tools.local_exec=false 并 apply」）。"""
        self._version += 1
        self.store.apply_config(
            version_id=f"v-f3p1-{self._version}",
            version_no=self._version,
            sha256=uuid.uuid4().hex,
            body=self._body(local_exec=local_exec),
            change_class="hot_reload",
        )

    def _body(self, *, local_exec: bool) -> dict[str, Any]:
        body = runtime_config(
            wecom_ws=self.services["wecom"].ws_url,
            llm_url=self.services["llm"].url,
            local_exec=local_exec,
        )
        body["runner"].update({"mode": "complex", "max_model_calls": 4, "max_tool_rounds": 3})
        return body


@pytest.fixture()
def real_rt(reset_state, monkeypatch: pytest.MonkeyPatch, tmp_path) -> Iterator[_RealRt]:
    monkeypatch.setenv("FA_RUNTIME_INTERNAL_TOKEN", "test-token")
    yield _RealRt(tmp_path, reset_state)
    # ``mocks.mock_llm`` 是模块级全局：不在拆卸时复位会污染后续用例。
    mock_llm.app.state.scenario_override = None
    mock_llm.app.state.tool_override = None
    mock_llm.app.state.tool_arguments = None


@pytest.mark.asyncio
async def test_real_runtime_tool_disabled_marks_failed_then_retry_executes(
    real_rt: _RealRt,
) -> None:
    """端到端复刻 F3-13：工具下线 → 批准 → failed；工具恢复 → 重试 → executed。"""
    app = real_rt.build(local_exec=True)
    counter = real_rt.workspace / "skills/counter.txt"
    set_llm_tool("local_exec", {"command": APPEND_CMD, "workdir": "skills"})

    async def body(manager):  # noqa: ANN001
        replies = await send_inbound(real_rt.server, "请运行今日日报脚本", msg_id="f3p1-real-1")
        approval_id = APPROVAL_ID_RE.search(joined(replies)).group(1)
        assert not counter.exists(), "审批前不得执行"

        # 1) 注入工具不可用（等价 MCP 工具下线 / 未注册）——pending 审批不受影响。
        real_rt.apply(local_exec=False)
        assert real_rt.store.effective_config()["tools"]["local_exec"] is False

        failed = await manager.approve(
            "wecom-main", approval_id=approval_id, approved=True, decided_by="qa",
        )
        result = failed["result"]
        assert failed["ok"] is False and failed.get("error_code") == "APPROVAL_EXECUTION_FAILED"
        assert result["status"] == "failed", result
        assert "TOOL_NOT_FOUND" in result["reply"] and "local_exec" in result["reply"], (
            result["reply"]
        )
        assert "已真实执行" not in result["reply"], result["reply"]
        assert "可再次批准重试" in failed.get("message", ""), failed.get("message")
        item = [i for i in manager.approvals("wecom-main")["items"] if i["id"] == approval_id][0]
        assert item["status"] == "failed" and item["executed"] is False, item
        assert [t["ok"] for t in item["executed_tool_calls"]] == [False], item
        assert not counter.exists(), "工具失败不得产生任何副作用"

        # 2) 工具恢复后同一审批单重试 → 真实执行一次。
        real_rt.apply(local_exec=True)
        retried = await manager.approve(
            "wecom-main", approval_id=approval_id, approved=True, decided_by="qa",
        )
        assert retried["result"]["status"] == "executed", retried
        assert counter.read_text(encoding="utf-8").split() == ["hit"], "重试恰好执行一次"
        item = [i for i in manager.approvals("wecom-main")["items"] if i["id"] == approval_id][0]
        assert item["status"] == "executed" and item["executed"] is True, item
        assert all(t["ok"] for t in item["executed_tool_calls"]), item["executed_tool_calls"]

        # 3) 终态幂等：再批准不重复执行。
        again = await manager.approve(
            "wecom-main", approval_id=approval_id, approved=True, decided_by="qa",
        )
        assert again["result"]["status"] == "already_executed", again
        assert counter.read_text(encoding="utf-8").split() == ["hit"]

    await run_runtime(app, body)


@pytest.mark.asyncio
async def test_real_runtime_partial_outcome_carries_tool_calls(real_rt: _RealRt) -> None:
    """P2-1 端到端：真实执行成功但后续模型轮次失败 → partial 且明细可核验。"""
    app = real_rt.build(local_exec=True)
    counter = real_rt.workspace / "skills/counter.txt"
    set_llm_tool("local_exec", {"command": APPEND_CMD, "workdir": "skills"})

    async def body(manager):  # noqa: ANN001
        replies = await send_inbound(real_rt.server, "请运行今日日报脚本", msg_id="f3p1-real-2")
        approval_id = APPROVAL_ID_RE.search(joined(replies)).group(1)
        # 批准之后、重放的模型调用之前把 Provider 打挂（真实链路：5xx）。
        mock_llm.app.state.scenario_override = "error_500"
        result = (
            await manager.approve(
                "wecom-main", approval_id=approval_id, approved=True, decided_by="qa",
            )
        )["result"]
        assert result["status"] == "executed" and result.get("partial") is True, result
        assert counter.read_text(encoding="utf-8").split() == ["hit"], "工具真实执行过"
        item = [i for i in manager.approvals("wecom-main")["items"] if i["id"] == approval_id][0]
        outcome = item["result"]
        assert outcome["executed_tools"] == 1, outcome
        assert [t["ok"] for t in outcome["executed_tool_calls"]] == [True], outcome
        assert outcome["executed_tool_calls"] == item["executed_tool_calls"], (
            outcome["executed_tool_calls"],
            item["executed_tool_calls"],
        )

    await run_runtime(app, body)
