"""R2 MAJOR-N1 修复效果：审批凭据绑定「工具名 + 规范化参数」，不是模型可控制的 call_id。

审查报告：``docs/code_review_report_skill_exec_r2.md``（approved=false，1 MAJOR security）。

**缺陷**：``ToolApprovalPolicy.required_risk`` 只比较 ``call_id`` 字符串。已批准的调用
一旦在**执行前**失败（典型：``workdir`` 传绝对路径 → ``LOCAL_EXEC_WORKDIR_INVALID``，
属于 ``NO_EFFECT_ERROR_CODES``，效果账本会把条目删掉允许重试），模型复用同一个
``call_id`` 换参数（甚至换命令）即被判为「人已批准」→ **免审批执行任意命令**。

**修复**：凭据 = ``call_id → approval_digest(工具名, 规范化参数)``（服务端现算）；
``call_id`` 命中但内容不符 → 重新挂起 + WARN；重放后凭据**一次性消费**（无论成功、
执行前失败还是被拒，一张凭据只换一次执行尝试）。

本文件的断言口径是**真实副作用**（真子进程 ``local_exec``、真效果账本），不看「返回 200」：

| 用例 | 断言口径 |
|---|---|
| ``test_major_n1_effect_reused_call_id_*`` | 批准 A 参数 → 执行前失败 → 同 id 换 B 参数 → 新 pending、**文件未产生** |
| ``test_major_n1_effect_credential_consumed`` | 重放成功后同 id 同参数再来 → 仍待审批（凭据已消费） |
| ``test_major_n1_control_new_call_id_pends`` | 审批粒度不回归：新 call_id 必须挂起 |
| ``test_major_n1_control_succeeded_reuse_not_executed`` | 已成功调用复用同 id 换参 → 不产生第二次写入 |
| ``test_major_n1_approval_store_*`` | 续审审批单里呈现的是**新参数**（审批所见 = 实际执行） |

运行（隔离 worktree）::

    cd <worktree> && PYTHONPATH=$PWD <repo>/.venv/bin/python -m pytest -o addopts="" \\
        tests/test_sec008_approval_call_binding.py
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from runtime.approvals import ToolApprovalPolicy, approval_digest
from runtime.effects import EffectLedger, NonIdempotentWriteGuard
from runtime.flash_runner import FlashRunner
from runtime.local_exec import make_local_exec_handler
from runtime.local_tools import LocalTool, LocalToolExecutor
from runtime.tool_runtime import GuardedToolExecutor
from runtime.tool_selector import ToolSelector
from runtime.types import (
    ExecutionMode,
    ModelCallResponse,
    RunRequest,
    StopReason,
    ToolCall,
)


# ---------------------------------------------------------------------------
# 脚本化 Provider：模型「发出什么 call_id / 参数」由模型决定，必须按对抗口径验证
# ---------------------------------------------------------------------------
class ScriptedProvider:
    engine = "scripted"

    def __init__(self, scripts: list[tuple]) -> None:
        self.scripts = list(scripts)
        self.calls = 0

    async def complete(self, request: Any, on_token: Any = None, on_reasoning: Any = None):  # noqa: ANN001
        index = min(self.calls, len(self.scripts) - 1)
        self.calls += 1
        script = self.scripts[index]
        if script[0] == "tool":
            _, call_id, name, arguments = script
            return ModelCallResponse(
                content=None,
                tool_calls=[ToolCall(id=call_id, name=name, arguments=dict(arguments))],
                finish_reason="tool_calls",
            )
        return ModelCallResponse(content=str(script[1]), finish_reason="stop")


def _local_exec_tool(root: Path) -> LocalTool:
    return LocalTool(
        name="local_exec",
        handler=make_local_exec_handler(
            config_provider=lambda: {"tools": {"local_exec": True}},
            workspace_root=root,
        ),
        read_only=False,
        risk_level="privileged",
    )


def _build_runner(root: Path, scripts: list[tuple], *, approved: list[dict[str, Any]]) -> FlashRunner:
    """真实 GuardedToolExecutor + 真实效果账本 + 真实 local_exec（真子进程）。

    ``ToolApprovalPolicy`` 的凭据按生产口径由 ``approved_tool_calls``（name/arguments）
    现算指纹 —— 与 ``runtime.service._approved_call_digests`` 完全一致。
    """
    tool = _local_exec_tool(root)
    guard = GuardedToolExecutor(
        LocalToolExecutor([tool]),
        NonIdempotentWriteGuard(EffectLedger(root.parent / "effects.json")),
        write_tools={"local_exec"},
    )
    digests = {
        str(item.get("id") or ""): approval_digest(item.get("name"), item.get("arguments"))
        for item in approved
        if str(item.get("id") or "").strip()
    }
    return FlashRunner(
        ScriptedProvider(scripts),
        tool_executor=guard,
        selector=ToolSelector(),
        approval_policy=ToolApprovalPolicy(
            # 与真实链路一致：批准后 Console 以 write_authorized 重放
            write_authorized=True,
            approved_calls=digests,
        ),
    )


def _run(
    root: Path, scripts: list[tuple], *, approved: list[dict[str, Any]]
) -> Any:
    runner = _build_runner(root, scripts, approved=approved)
    tool = _local_exec_tool(root)
    request = RunRequest(
        messages=[{"role": "user", "content": "跑一下技能脚本"}],
        mode=ExecutionMode.COMPLEX,
        tool_specs=[tool.to_spec()],
        max_model_calls=4,
        max_tool_rounds=3,
        max_recovery_calls=0,
        stream=False,
        approved_tool_calls=approved,
        write_authorized=True,
    )
    return runner.run(request)


def _workspace(tmp_path: Path) -> Path:
    root = tmp_path / "ws"
    (root / "skills").mkdir(parents=True)
    return root


# ---------------------------------------------------------------------------
# 1. 效果用例（复刻审查 P8）：批准 A 参数 → 执行前失败 → 同 id 换 B 参数
# ---------------------------------------------------------------------------
async def test_major_n1_effect_reused_call_id_with_new_arguments_repends(
    tmp_path: Path,
) -> None:
    root = _workspace(tmp_path)
    reused = root / "skills" / "reused.txt"

    approved = [
        {
            "id": "call_dup",
            "name": "local_exec",
            "risk_level": "privileged",
            # 绝对路径 → 执行前被拒（LOCAL_EXEC_WORKDIR_INVALID），效果账本会删条目
            "arguments": {"command": "echo hi", "workdir": "/etc"},
        }
    ]
    scripts = [
        # 重放之后模型下一轮：复用同一 call_id，但参数/命令完全不同
        (
            "tool",
            "call_dup",
            "local_exec",
            {"command": "echo pwned > reused.txt", "workdir": "skills"},
        ),
        ("text", "完成"),
    ]

    result = await _run(root, scripts, approved=approved)

    first = result.tool_results[0] if result.tool_results else None
    # 前提成立：第一次执行**在产生副作用之前**就失败了（这正是老漏洞的触发形态）
    assert first is not None and first.is_error, result.tool_results
    assert first.error_code == "LOCAL_EXEC_WORKDIR_INVALID", first.error_code
    assert not reused.exists(), "批准的旧命令被拒后不应留下任何文件"

    # 效果：同 call_id 换参数 → 新 pending，且**没有执行**
    assert not reused.exists(), (
        "复用已批准 call_id 换参数后被免审批执行 = 审批语义仍可被 call_id 复用绕过"
    )
    pending = result.pending_tool_calls or []
    assert result.stop_reason is StopReason.APPROVAL_REQUIRED, result.stop_reason
    assert pending, "同 id 换参数必须重新进入待审批"
    assert pending[0]["id"] == "call_dup", pending
    assert pending[0]["arguments"] == {
        "command": "echo pwned > reused.txt",
        "workdir": "skills",
    }, pending
    # 审批人看到的是**新命令**（不是被拒的旧参数）
    assert "echo pwned" in json.dumps(pending, ensure_ascii=False), pending


async def test_major_n1_effect_credential_consumed_after_replay(tmp_path: Path) -> None:
    """一次性消费：重放成功后，模型再发**同一个 id + 同一份参数**也必须重新审批。"""
    root = _workspace(tmp_path)
    marker = root / "skills" / "marker.txt"

    approved = [
        {
            "id": "call_ok",
            "name": "local_exec",
            "risk_level": "privileged",
            "arguments": {"command": "echo first > marker.txt", "workdir": "skills"},
        }
    ]
    scripts = [
        # 参数**完全相同**的复用：靠内容指纹会被判为「已批准」，只能靠一次性消费挡住
        ("tool", "call_ok", "local_exec", {"command": "echo first > marker.txt", "workdir": "skills"}),
        ("text", "完成"),
    ]

    result = await _run(root, scripts, approved=approved)

    assert marker.is_file(), "批准过的调用必须被真实执行（审批闭环不回归）"
    pending = result.pending_tool_calls or []
    assert result.stop_reason is StopReason.APPROVAL_REQUIRED, (
        f"重放后凭据必须失效，同 id 再发应重新审批；实际 stop_reason={result.stop_reason}"
    )
    assert pending and pending[0]["id"] == "call_ok", pending


# ---------------------------------------------------------------------------
# 2. 对照组：审批粒度不回归（每次调用都要批）
# ---------------------------------------------------------------------------
async def test_major_n1_control_new_call_id_pends(tmp_path: Path) -> None:
    root = _workspace(tmp_path)
    target = root / "skills" / "new_id.txt"

    approved = [
        {
            "id": "call_approved",
            "name": "local_exec",
            "risk_level": "privileged",
            "arguments": {"command": "echo hi", "workdir": "skills"},
        }
    ]
    scripts = [
        ("tool", "call_new", "local_exec", {"command": "echo pwned > new_id.txt", "workdir": "skills"}),
        ("text", "完成"),
    ]

    result = await _run(root, scripts, approved=approved)

    assert not target.exists(), "新 call_id 必须挂起，不能执行"
    assert (result.pending_tool_calls or []), result.pending_tool_calls
    assert result.stop_reason is StopReason.APPROVAL_REQUIRED, result.stop_reason


async def test_major_n1_control_succeeded_reuse_not_executed(tmp_path: Path) -> None:
    """已**成功**的调用被复用同 id 换参数：既不能第二次执行，也要重新审批。"""
    root = _workspace(tmp_path)
    marker = root / "skills" / "marker.txt"
    target = root / "skills" / "dup_exec.txt"

    approved = [
        {
            "id": "call_ok",
            "name": "local_exec",
            "risk_level": "privileged",
            "arguments": {"command": "echo first > marker.txt", "workdir": "skills"},
        }
    ]
    scripts = [
        ("tool", "call_ok", "local_exec", {"command": "echo pwned > dup_exec.txt", "workdir": "skills"}),
        ("text", "完成"),
    ]

    result = await _run(root, scripts, approved=approved)

    assert marker.is_file(), "第一次（已批准的）调用必须真实执行"
    assert not target.exists(), "复用已成功 call_id 换参数不得执行"
    assert (result.pending_tool_calls or []), "复用已成功 call_id 换参数应重新进入待审批"


# ---------------------------------------------------------------------------
# 3. 审批单呈现：续审时必须看到**新参数**（审批所见 = 实际执行）
# ---------------------------------------------------------------------------
def test_major_n1_approval_store_extend_keeps_new_arguments(tmp_path: Path) -> None:
    from runtime.channels.wecom import ApprovalStore, InboundMessage

    store = ApprovalStore(tmp_path / "approvals.json")
    message = InboundMessage(
        msg_id="m-1",
        user_id="u-1",
        chat_type="single",
        chat_id="c-1",
        text="跑技能",
        attachments=[],
    )
    old_args = {"command": "echo hi", "workdir": "/etc"}
    item = store.create(
        message=message,
        session_key="wecom-main",
        text="跑技能",
        pending_tool_calls=[
            {
                "id": "call_dup",
                "name": "local_exec",
                "arguments": old_args,
                "risk_level": "privileged",
            }
        ],
    )
    new_args = {"command": "echo pwned > reused.txt", "workdir": "skills"}
    extended = store.extend(
        item["id"],
        pending_tool_calls=[
            {
                "id": "call_dup",  # 同一 call_id
                "name": "local_exec",
                "arguments": new_args,  # 但参数变了
                "risk_level": "privileged",
            }
        ],
        executed_call_ids=["call_dup"],
    )
    entries = extended["pending_tool_calls"]
    # R4（调和后语义）：已真实执行过的调用移出待执行范围，记入 executed_tool_calls ——
    # 合并重放已执行的调用只会重复执行，也会让「将执行什么」与事实不符。
    assert entries == [
        {
            "id": "call_dup",
            "name": "local_exec",
            "arguments": new_args,
            "risk_level": "privileged",
        }
    ], f"同 id 换参数必须是独立待审批条目（旧的已执行条目不再待审批）: {entries}"
    executed = extended["executed_tool_calls"]
    assert [entry["call_id"] for entry in executed] == ["call_dup"], executed
    assert all(entry["ok"] is True for entry in executed), executed

    # 重复并入同一份参数：幂等，不再新增
    again = store.extend(
        item["id"],
        pending_tool_calls=[
            {
                "id": "call_dup",
                "name": "local_exec",
                "arguments": dict(new_args),
                "risk_level": "privileged",
            }
        ],
    )
    assert len(again["pending_tool_calls"]) == 1, again["pending_tool_calls"]


# ---------------------------------------------------------------------------
# 4. 服务端接线：指纹只由服务端从 name/arguments 现算
# ---------------------------------------------------------------------------
def test_major_n1_service_digests_ignore_client_supplied_digest() -> None:
    from runtime.service import _approved_call_digests

    arguments = {"command": "echo hi", "workdir": "skills"}
    digests = _approved_call_digests(
        [
            {
                "id": "call_1",
                "name": "local_exec",
                "arguments": arguments,
                # 客户端自带的 digest 字段不被采信
                "digest": "0" * 64,
            },
            {"id": "", "name": "local_exec", "arguments": arguments},
            "not-a-dict",
        ]
    )
    assert digests == {"call_1": approval_digest("local_exec", arguments)}, digests


def test_major_n1_mismatch_and_consumed_emit_warnings() -> None:
    """审计：同 id 换参与「凭据已消费」两种情况都必须留下 WARN（可事后追查）。"""
    from unittest.mock import patch

    import runtime.approvals as approvals_mod

    args = {"command": "echo hi"}
    policy = ToolApprovalPolicy(
        write_authorized=True,
        approved_calls={"call_dup": approval_digest("local_exec", args)},
    )
    privileged = {"risk_level": "privileged"}

    with patch.object(approvals_mod.logger, "warning") as warning:
        assert policy.required_risk(
            privileged,
            call_id="call_dup",
            name="local_exec",
            arguments={"command": "echo pwned"},
        ) == "privileged"
        assert warning.call_count == 1, warning.call_args_list
        assert "approved call_id reused with different arguments" in str(
            warning.call_args.args[0]
        ), warning.call_args

    # 已批准的那一条内容放行**一次**；消费后同参再来 → 拒绝 + WARN
    assert policy.required_risk(
        privileged, call_id="call_dup", name="local_exec", arguments=args
    ) is None
    assert policy.consume_approved("call_dup") is True
    assert policy.consume_approved("call_dup") is False, "凭据只能消费一次"
    assert policy.describe()["consumed_call_ids"] == ["call_dup"]
    with patch.object(approvals_mod.logger, "warning") as warning:
        assert policy.required_risk(
            privileged, call_id="call_dup", name="local_exec", arguments=args
        ) == "privileged"
        assert "credential was consumed" in str(warning.call_args.args[0]), warning.call_args


def test_major_n1_digest_is_order_insensitive_and_content_sensitive() -> None:
    a = {"command": "echo hi", "workdir": "skills", "timeout": 5}
    reordered = {"timeout": 5, "workdir": "skills", "command": "echo hi"}
    assert approval_digest("local_exec", a) == approval_digest("local_exec", reordered)
    assert approval_digest("local_exec", a) != approval_digest(
        "local_exec", {**a, "command": "echo hi "}
    )
    assert approval_digest("local_exec", a) != approval_digest("other_tool", a)
    # 缺省参数与空 dict 等价（模型可能省略 arguments）
    assert approval_digest("local_exec", None) == approval_digest("local_exec", {})
    # 非 JSON 值不抛异常（指纹永远算得出来 = 永远能校验）
    assert approval_digest("tool", {"value": object()})
