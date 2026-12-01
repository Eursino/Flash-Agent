"""v1.3.2 FIX-DEEPSEEK-TOOLCALL-R3：MINOR-R1 静默成功回归 + MINOR-R2 示例吞掉真实调用。

对应审查报告 ``docs/code_review_report_v132_deepseek_toolcall_r2.md``：

- MINOR-R1（回归，优先）：R2 的识别收紧把**非规范 DSML 拼写**的真调用
  （``<dsml_tool_call>{json}`` / ``<dsml_call>{json}`` / ``DSML 调用：{json}`` /
  ``<tool-call>{json}`` / ``<local_exec.call>{json}``）从基线的
  ``incomplete/unresolved_tool_intent`` 退化成了静默 ``COMPLETED``。
  修法：多一档「弱结构」= 非规范标记 + 其后 512 字符内的调用负载（``"name"`` /
  ``name:`` / JSON 花括号）→ ``noncanonical_tool_markup`` → 未解析工具意图
  （保留原文、零执行）。**不回退 MINOR-1**：没有负载的裸字样仍是普通答复。
- MINOR-R2（残留）：示例启发式把「比如可以运行：\\n<local_exec>…」这类**真实调用**
  连同后 1~2 行整段抹掉 → 静默 ``COMPLETED``。修法：``比如``/``例如`` 只作为围栏
  代码块的语境标记，不再豁免整行；明确标注的示例（``示例``/``不是真的``/``example``）
  与行内反引号/围栏仍是示例。
"""

from __future__ import annotations

import time
from typing import Any

from runtime.approvals import ToolApprovalPolicy
from runtime.compat.tool_text_fallback import (
    contains_tool_text,
    parse_text_tool_calls,
)
from runtime.flash_runner import FlashRunner, MappingToolExecutor
from runtime.provider import ScriptedProvider
from runtime.types import (
    ExecutionMode,
    ModelCallResponse,
    RunRequest,
    StopReason,
    TerminationState,
    ToolSpec,
    Usage,
)

DSML_TEXT = (
    "<｜DSML｜calls>\n"
    '<｜DSML｜invoke name="local_exec">\n'
    '<｜DSML｜parameter name="command" string="true">echo hi-r3</｜DSML｜parameter>\n'
    "</｜DSML｜invoke>\n"
    "</｜DSML｜calls>"
)
JSON_CALL = '{"name": "local_exec", "arguments": {"command": "echo hi"}}'

LOCAL_EXEC = ToolSpec(
    name="local_exec",
    description="在工作区执行 shell 命令（高危，需审批）",
    parameters={
        "type": "object",
        "additionalProperties": False,
        "required": ["command"],
        "properties": {"command": {"type": "string"}},
    },
    read_only=False,
    risk_level="privileged",
    read_only_evidence=True,
)


def text_response(text: str, **kwargs: Any) -> ModelCallResponse:
    return ModelCallResponse(
        content=text, usage=Usage(prompt_tokens=5, completion_tokens=5), **kwargs
    )


def _executor(record: list[str]) -> MappingToolExecutor:
    return MappingToolExecutor(
        {"local_exec": lambda args: record.append(str(args.get("command"))) or "EXECUTED"}
    )


async def _run_text(content: str) -> tuple[Any, list[str]]:
    executed: list[str] = []
    runner = FlashRunner(
        ScriptedProvider([text_response(content)]),
        tool_executor=_executor(executed),
        approval_policy=ToolApprovalPolicy(),
    )
    result = await runner.run(
        RunRequest(
            messages=[{"role": "user", "content": "go"}],
            mode=ExecutionMode.FAST_TOOL,
            tool_specs=[LOCAL_EXEC],
            tool_risk_registry={"local_exec": "privileged"},
        )
    )
    return result, executed


# ---------------------------------------------------------------------------
# MINOR-R1：非规范 DSML 拼写 + 调用负载 → fail-closed（不再静默 COMPLETED）
# ---------------------------------------------------------------------------
NONCANONICAL_CALLS = {
    "dsml_tool_call": f"<dsml_tool_call>\n{JSON_CALL}\n</dsml_tool_call>",
    "dsml_call": f"<dsml_call>{JSON_CALL}</dsml_call>",
    "bare_dsml_token": f"DSML 调用：{JSON_CALL}",
    "tool_dash_call": f"<tool-call>{JSON_CALL}</tool-call>",
    "local_exec_dot_call": f"<local_exec.call>{JSON_CALL}",
}


def test_minor_r1_noncanonical_dsml_variants_are_detected_fail_closed() -> None:
    for name, text in NONCANONICAL_CALLS.items():
        assert contains_tool_text(text) is True, name
        result = parse_text_tool_calls(text)
        assert result.detected is True, name
        assert result.forms == ["dsml_loose"], name
        assert result.calls == [], name
        assert result.error == "noncanonical_tool_markup", name
        # 保留原文（原文既不给模型当答复，也不能丢证据）
        assert (result.residual_content or "").strip() == text.strip(), name


async def test_minor_r1_noncanonical_dsml_variants_do_not_silently_complete() -> None:
    for name, text in NONCANONICAL_CALLS.items():
        result, executed = await _run_text(text)
        assert result.state is TerminationState.INCOMPLETE, name
        assert result.stop_reason is StopReason.UNRESOLVED_TOOL_INTENT, name
        assert executed == [], name
        assert result.pending_tool_calls == [], name
        assert "noncanonical_tool_markup" in (result.error or ""), name
        assert result.final_content == text, name


def test_minor_r1_bare_markup_without_payload_is_still_a_plain_answer() -> None:
    prose = [
        "DSML 是一种把工具调用写在文本里的标记语言，不是本系统的功能。",
        "查看文件 cat <local_exec.log> 的内容。",
        "系统支持 <tool_call> 这种标签形式，但当前会话未下发工具。",
        "可以用 <local_exec> 表示执行意图，也可以用 <dsml_call> 说明格式。",
    ]
    for text in prose:
        assert contains_tool_text(text) is False, text
        result = parse_text_tool_calls(text)
        assert result.detected is False, text
        assert result.calls == [], text


async def test_minor_r1_bare_markup_without_payload_stays_completed() -> None:
    for text in (
        "DSML 是一种把工具调用写在文本里的标记语言，不是本系统的功能。",
        "系统支持 <tool_call> 这种标签形式，但当前会话未下发工具。",
    ):
        result, executed = await _run_text(text)
        assert result.state is TerminationState.COMPLETED, text
        assert executed == [], text


def test_minor_r1_payload_window_is_bounded_512_chars() -> None:
    # 负载在窗口内 → 弱结构（fail-closed）
    near = "<dsml_tool_call>\n" + "x" * 100 + "\n" + JSON_CALL
    assert parse_text_tool_calls(near).error == "noncanonical_tool_markup"
    # 负载远在 512 字符之外 → 不算（不把普通长文误判成调用意图）
    far = "<dsml_tool_call>\n" + "x" * 700 + "\n" + JSON_CALL
    assert parse_text_tool_calls(far).error is None
    assert parse_text_tool_calls(far).detected is False


def test_minor_r1_weak_structure_inside_documented_example_is_exempt() -> None:
    text = "示例：\n" + f"<dsml_tool_call>{JSON_CALL}</dsml_tool_call>"
    result = parse_text_tool_calls(text)
    assert result.detected is True
    assert result.examples_only is True
    assert result.error is None


async def test_minor_r1_weak_structure_in_example_does_not_execute() -> None:
    text = "示例：\n" + f"<dsml_tool_call>{JSON_CALL}</dsml_tool_call>"
    result, executed = await _run_text(text)
    assert result.state is TerminationState.COMPLETED
    assert result.pending_tool_calls == []
    assert executed == []


def test_minor_r1_weak_detection_stays_linear_on_pathological_input() -> None:
    # 254KB 的病态复读：有负载特征（花括号在尾部）→ 逐标记窗口检查也必须是毫秒级
    pathological = ("dsml " * 40000) + "{"
    started = time.perf_counter()
    result = parse_text_tool_calls(pathological)
    elapsed = time.perf_counter() - started
    assert elapsed < 1.0, elapsed
    assert result.calls == []
    # 无负载特征 → 一次线性扫描即返回
    started = time.perf_counter()
    assert parse_text_tool_calls("dsml " * 40000).detected is False
    assert time.perf_counter() - started < 1.0


# ---------------------------------------------------------------------------
# MINOR-R2：真实调用不被「比如/例如」示例启发式吞掉
# ---------------------------------------------------------------------------
REAL_CALLS_WITH_COLLOQUIAL_CONTEXT = {
    "biru_next_line": "比如可以运行：\n<local_exec><command>echo hi</command></local_exec>",
    "liru_next_line": "例如可以用这个：\n<local_exec><command>echo hi</command></local_exec>",
    "biru_same_line": "比如：<tool_call>" + JSON_CALL + "</tool_call>",
}


def test_minor_r2_colloquial_marker_does_not_swallow_real_call() -> None:
    for name, text in REAL_CALLS_WITH_COLLOQUIAL_CONTEXT.items():
        result = parse_text_tool_calls(text)
        assert result.detected is True, name
        assert result.examples_only is False, name
        assert [call.name for call in result.calls] == ["local_exec"], name
        assert result.error is None, name


async def test_minor_r2_real_call_with_colloquial_context_requires_approval() -> None:
    for name, text in REAL_CALLS_WITH_COLLOQUIAL_CONTEXT.items():
        result, executed = await _run_text(text)
        assert result.stop_reason is StopReason.APPROVAL_REQUIRED, name
        assert executed == [], name
        assert [c["name"] for c in result.pending_tool_calls] == ["local_exec"], name
        assert result.pending_tool_calls[0]["source"] == "text_fallback", name


def test_minor_r2_explicit_example_is_still_exempt() -> None:
    examples = [
        "示例：\n<local_exec><command>echo hi</command></local_exec>",
        "示例格式如下：\n<tool_call>" + JSON_CALL + "</tool_call>",
        "下面是示例（不是真的要执行）：\n" + f"<local_exec><command>rm -rf /</command></local_exec>",
        "例如可以这样写：\n```\n" + DSML_TEXT + "\n```\n这就是全部格式。",
    ]
    for text in examples:
        result = parse_text_tool_calls(text)
        assert result.examples_only is True, text
        assert result.calls == [], text
        assert result.error is None, text


async def test_minor_r2_explicit_example_does_not_execute() -> None:
    for text in (
        "示例：\n<local_exec><command>echo hi</command></local_exec>",
        "例如可以这样写：\n```\n" + DSML_TEXT + "\n```\n这就是全部格式。",
    ):
        result, executed = await _run_text(text)
        assert result.state is TerminationState.COMPLETED, text
        assert result.pending_tool_calls == [], text
        assert executed == [], text


async def test_minor_r2_real_call_outside_example_region_is_still_gated() -> None:
    content = (
        "示例：`<local_exec><command>ls</command></local_exec>`\n"
        "现在真的执行：<local_exec><command>echo hi</command></local_exec>"
    )
    result, executed = await _run_text(content)
    assert result.stop_reason is StopReason.APPROVAL_REQUIRED
    assert executed == []
    assert [c["arguments"].get("command") for c in result.pending_tool_calls] == ["echo hi"]


# ---------------------------------------------------------------------------
# 安全核心不回归（R1/R2 已闭环项的最小回归哨兵）
# ---------------------------------------------------------------------------
async def test_security_core_unapproved_text_call_never_executes() -> None:
    result, executed = await _run_text(DSML_TEXT)
    assert result.stop_reason is StopReason.APPROVAL_REQUIRED
    assert executed == []
    assert len(result.pending_tool_calls) == 1


def test_security_core_loose_detection_cannot_be_turned_into_execution() -> None:
    # 弱结构永远只是「未解析」：既不给 calls，也不给可执行路径
    for text in NONCANONICAL_CALLS.values():
        result = parse_text_tool_calls(text)
        assert result.calls == []
        assert result.ok is False
