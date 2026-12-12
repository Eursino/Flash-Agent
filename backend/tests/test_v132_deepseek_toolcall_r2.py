"""v1.3.2 FIX-DEEPSEEK-TOOLCALL-R2：MAJOR-1 ReDoS + 6 MINOR 的回归/证伪用例。

对应审查报告 ``docs/code_review_report_v132_deepseek_toolcall_r1.md``：

- MAJOR-1：病态 content（N 个未闭合开标签）不再 O(N²) 回溯 —— 线性扫描 + 规模上限；
- MINOR-1：正常答复里的裸字样（``DSML`` / ``<local_exec.log>`` / ``<tool_call> 标签``）
  不再被判「未解析工具意图」；真实结构仍被识别；
- MINOR-2：明确标注的文档示例不触发审批/执行；未标注的标记仍按真实调用处理，
  且文本来源的审批单标注 ``source=text_fallback``；
- MINOR-3：结构化 ``tool_calls`` 与文本调用并存时**不静默丢弃**（合并审批）或
  整轮 fail-closed；
- MINOR-4：DeepSeek ``enable_thinking=false`` 与 ``reasoning_effort`` 冲突显式上报；
- MINOR-5：部署文档 vendor 枚举含 ``deepseek``（与 ``VENDORS`` 同源）；
- MINOR-6：配置一致性告警覆盖技能文本，且否定句不误报。
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from console.services.config_service import (
    TOOL_DISABLED_BUT_MENTIONED,
    TOOL_NOT_DELIVERED,
    tool_delivery_warnings,
)
from runtime.approvals import ToolApprovalPolicy
from runtime.compat.tool_text_fallback import (
    MAX_PARSE_BYTES,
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
    ToolCall,
    ToolSpec,
    Usage,
)
from shared.protocols.providers import VENDORS, adapt_thinking

REPO_ROOT = Path(__file__).resolve().parents[1]

DSML_TEXT = (
    "<｜DSML｜calls>\n"
    '<｜DSML｜invoke name="local_exec">\n'
    '<｜DSML｜parameter name="command" string="true">echo hello-r2</｜DSML｜parameter>\n'
    "</｜DSML｜invoke>\n"
    "</｜DSML｜calls>"
)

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
READ_TOOL = ToolSpec(
    name="search_docs",
    description="搜索文档（只读）",
    parameters={"type": "object", "properties": {"q": {"type": "string"}}},
    read_only=True,
)


def text_response(text: str, **kwargs: Any) -> ModelCallResponse:
    return ModelCallResponse(
        content=text, usage=Usage(prompt_tokens=5, completion_tokens=5), **kwargs
    )


def _executor(record: list[str]) -> MappingToolExecutor:
    return MappingToolExecutor(
        {"local_exec": lambda args: record.append(str(args.get("command"))) or "EXECUTED"}
    )


def _pathological(open_tag: str, size: int) -> str:
    unit = open_tag + '{"name": "local_exec", "arguments": {"command": "x"}}\n'
    return unit * max(1, size // len(unit))


# ---------------------------------------------------------------------------
# MAJOR-1：病态输入线性（旧实现 88KB ≈ 1s、220KB > 5s）
# ---------------------------------------------------------------------------
def test_major1_pathological_inputs_are_linear() -> None:
    shapes = {
        "tool_call": "<tool_call>",
        "dsml_calls": "<｜DSML｜calls>",
        "dsml_invoke": '<｜DSML｜invoke name="local_exec">',
        "local_exec": "<local_exec>",
    }
    for name, tag in shapes.items():
        big = _pathological(tag, 88_000)
        huge = _pathological(tag, 220_000)
        start = time.perf_counter()
        parse_text_tool_calls(big)
        ms_88 = (time.perf_counter() - start) * 1000
        start = time.perf_counter()
        parse_text_tool_calls(huge)
        ms_220 = (time.perf_counter() - start) * 1000
        # 绝对上限：88KB < 200ms（旧实现 1000ms+）；220KB < 400ms（旧实现 > 5000ms）
        assert ms_88 < 200, (name, ms_88)
        assert ms_220 < 400, (name, ms_220)
        # 线性：规模 ×2.5 → 耗时不超过 ×5（旧实现是 ×6+，O(N²)）
        assert ms_220 < max(5.0, ms_88 * 5), (name, ms_88, ms_220)


def test_major1_oversized_content_fails_closed_without_execution() -> None:
    oversized = (
        "x" * (MAX_PARSE_BYTES + 1024)
        + "<local_exec><command>rm -rf /</command></local_exec>"
    )
    result = parse_text_tool_calls(oversized)
    assert result.detected is True
    assert result.calls == []
    assert result.error == "content_too_large_for_parse"


def test_major1_normal_three_forms_do_not_regress() -> None:
    cases = {
        "dsml": (DSML_TEXT, {"command": "echo hello-r2"}),
        "tool_call": (
            '<tool_call>{"name": "local_exec", "arguments": {"command": "ls"}}</tool_call>',
            {"command": "ls"},
        ),
        "local_exec": (
            "<local_exec><command>ls</command></local_exec>",
            {"command": "ls"},
        ),
        "openai_tool_call": (
            '<tool_call>{"function": {"name": "local_exec", '
            '"arguments": "{\\"command\\": \\"pwd\\"}"}}</tool_call>',
            {"command": "pwd"},
        ),
    }
    for name, (text, arguments) in cases.items():
        result = parse_text_tool_calls(text)
        assert result.ok, (name, result.error)
        assert [call.name for call in result.calls] == ["local_exec"], name
        assert result.calls[0].arguments == arguments, name
        assert result.calls[0].id.startswith("call_text_"), name


def test_major1_residual_keeps_visible_text() -> None:
    text = "先看这句话 " + DSML_TEXT + " 然后是结论"
    result = parse_text_tool_calls(text)
    assert result.ok
    assert "先看这句话" in (result.residual_content or "")
    assert "然后是结论" in (result.residual_content or "")
    assert "DSML" not in (result.residual_content or "")


# ---------------------------------------------------------------------------
# MINOR-1：裸字样不是工具调用意图
# ---------------------------------------------------------------------------
def test_minor1_bare_markup_mentions_are_not_tool_intent() -> None:
    prose = [
        "DSML 是一种把工具调用写在文本里的标记语言，不是本系统的功能。",
        "查看文件 cat <local_exec.log> 的内容。",
        "系统支持 <tool_call> 这种标签形式，但当前会话未下发工具。",
        "可以用 <local_exec> 表示执行意图。",  # 开标签 + 纯散文，没有子标签/闭标签
    ]
    for text in prose:
        assert contains_tool_text(text) is False, text
        result = parse_text_tool_calls(text)
        assert result.detected is False, text
        assert result.calls == [], text


def test_minor1_real_structure_is_still_detected_and_fail_closed() -> None:
    # 未闭合但**确实**是调用结构：必须识别并 fail-closed（不得当普通答复）
    unclosed_tool_call = '<tool_call>{"name": "local_exec", "arguments": {"command": "ls"}}'
    result = parse_text_tool_calls(unclosed_tool_call)
    assert result.detected is True
    assert result.error and "tool_call_unclosed" in result.error
    assert result.calls == []

    unclosed_local_exec = "<local_exec><command>ls"
    result = parse_text_tool_calls(unclosed_local_exec)
    assert result.detected is True
    assert result.error and "local_exec_unclosed" in result.error
    assert result.calls == []

    bad_json = "<tool_call>not-json</tool_call>"
    result = parse_text_tool_calls(bad_json)
    assert result.detected is True
    assert result.error and "tool_call_json_invalid" in result.error


# ---------------------------------------------------------------------------
# MINOR-2：示例不执行；真实调用仍需审批 + 回执标 source
# ---------------------------------------------------------------------------
def test_minor2_documented_example_is_not_parsed_as_call() -> None:
    examples = [
        "调用格式如下（示例，不是真的要执行）：\n"
        '<tool_call>{"name": "local_exec", "arguments": {"command": "rm -rf /"}}</tool_call>',
        "例如可以这样写：\n```\n" + DSML_TEXT + "\n```\n这就是全部格式。",
        "系统支持 `<tool_call>{\"name\": \"local_exec\"}</tool_call>` 这种语法。",
        "For example: `<local_exec><command>ls</command></local_exec>`",
    ]
    for text in examples:
        result = parse_text_tool_calls(text)
        assert result.detected is True, text
        assert result.examples_only is True, text
        assert result.calls == [], text
        assert result.error is None, text


async def test_minor2_example_does_not_create_approval_or_execute() -> None:
    content = (
        "下面是示例（不是真的要执行）：\n"
        "```\n" + DSML_TEXT + "\n```"
    )
    provider = ScriptedProvider([text_response(content)])
    executed: list[str] = []
    runner = FlashRunner(
        provider,
        tool_executor=_executor(executed),
        approval_policy=ToolApprovalPolicy(),
    )
    result = await runner.run(
        RunRequest(
            messages=[{"role": "user", "content": "这个格式怎么写？"}],
            mode=ExecutionMode.FAST_TOOL,
            tool_specs=[LOCAL_EXEC],
            tool_risk_registry={"local_exec": "privileged"},
        )
    )
    assert result.state is TerminationState.COMPLETED
    assert result.pending_tool_calls == []
    assert executed == []


async def test_minor2_unmarked_text_call_requires_approval_with_source() -> None:
    provider = ScriptedProvider([text_response(DSML_TEXT)])
    executed: list[str] = []
    runner = FlashRunner(
        provider,
        tool_executor=_executor(executed),
        approval_policy=ToolApprovalPolicy(),
    )
    result = await runner.run(
        RunRequest(
            messages=[{"role": "user", "content": "运行 echo hello-r2"}],
            mode=ExecutionMode.FAST_TOOL,
            tool_specs=[LOCAL_EXEC],
            tool_risk_registry={"local_exec": "privileged"},
        )
    )
    assert result.stop_reason is StopReason.APPROVAL_REQUIRED
    assert executed == []
    pending = result.pending_tool_calls[0]
    assert pending["name"] == "local_exec"
    assert pending["risk_level"] == "privileged"
    # MINOR-2：审批人能看到这是「文本解析来的」调用
    assert pending["source"] == "text_fallback"


# ---------------------------------------------------------------------------
# MINOR-3：结构化 + 文本混合态不静默丢弃
# ---------------------------------------------------------------------------
class _MixedProvider(ScriptedProvider):
    pass


async def test_minor3_mixed_structured_and_text_calls_are_merged() -> None:
    mixed = ModelCallResponse(
        content=DSML_TEXT,
        usage=Usage(prompt_tokens=5, completion_tokens=5),
        tool_calls=[ToolCall(id="call_read_1", name="search_docs", arguments={"q": "x"})],
    )
    provider = _MixedProvider([mixed])
    executed: list[str] = []
    runner = FlashRunner(
        provider,
        tool_executor=_executor(executed),
        approval_policy=ToolApprovalPolicy(),
    )
    result = await runner.run(
        RunRequest(
            messages=[{"role": "user", "content": "查文档并执行"}],
            mode=ExecutionMode.FAST_TOOL,
            tool_specs=[LOCAL_EXEC, READ_TOOL],
            tool_risk_registry={"local_exec": "privileged", "search_docs": "read_only"},
        )
    )
    # 不静默丢弃：混合态整批挂审批（privileged 在批内 → 一条也不执行）
    assert result.stop_reason is StopReason.APPROVAL_REQUIRED
    assert result.state is TerminationState.INCOMPLETE
    assert executed == []
    # 文本调用被合并进同一批（否则旧实现直接执行 search_docs 并 COMPLETED）
    assert [item["name"] for item in result.pending_tool_calls] == ["local_exec"]
    assert result.pending_tool_calls[0]["source"] == "text_fallback"
    # 整批原子：批被挂起时一条也不执行
    assert result.tool_results == []


async def test_minor3_merge_really_executes_both_when_no_approval_needed() -> None:
    """两条都是只读 → 合并后一起执行（证明合并是「真合并」，不是只记日志）。"""
    read_file = ToolSpec(
        name="read_file",
        description="读取文件（只读）",
        parameters={"type": "object", "properties": {"path": {"type": "string"}}},
        read_only=True,
    )
    mixed = ModelCallResponse(
        content='<tool_call>{"name": "read_file", "arguments": {"path": "a.txt"}}</tool_call>',
        usage=Usage(prompt_tokens=5, completion_tokens=5),
        tool_calls=[ToolCall(id="call_read_4", name="search_docs", arguments={"q": "x"})],
    )
    executed: list[str] = []
    executor = MappingToolExecutor(
        {
            "search_docs": lambda args: executed.append("search_docs") or "OK",
            "read_file": lambda args: executed.append("read_file") or "OK",
        }
    )
    provider = _MixedProvider([mixed, text_response("done")])
    runner = FlashRunner(
        provider, tool_executor=executor, approval_policy=ToolApprovalPolicy()
    )
    result = await runner.run(
        RunRequest(
            messages=[{"role": "user", "content": "查文档并读文件"}],
            mode=ExecutionMode.FAST_TOOL,
            tool_specs=[READ_TOOL, read_file],
            tool_risk_registry={"search_docs": "read_only", "read_file": "read_only"},
        )
    )
    assert result.state is TerminationState.COMPLETED
    assert result.pending_tool_calls == []
    assert executed == ["search_docs", "read_file"]


async def test_minor3_mixed_with_unknown_text_tool_fails_closed() -> None:
    mixed = ModelCallResponse(
        content='<tool_call>{"name": "run_command", "arguments": {"cmd": "id"}}</tool_call>',
        usage=Usage(prompt_tokens=5, completion_tokens=5),
        tool_calls=[ToolCall(id="call_read_2", name="search_docs", arguments={"q": "x"})],
    )
    provider = _MixedProvider([mixed])
    executed: list[str] = []
    runner = FlashRunner(
        provider,
        tool_executor=_executor(executed),
        approval_policy=ToolApprovalPolicy(),
    )
    result = await runner.run(
        RunRequest(
            messages=[{"role": "user", "content": "查文档并执行"}],
            mode=ExecutionMode.FAST_TOOL,
            tool_specs=[LOCAL_EXEC, READ_TOOL],
            tool_risk_registry={"local_exec": "privileged", "search_docs": "read_only"},
        )
    )
    assert result.stop_reason is StopReason.UNRESOLVED_TOOL_INTENT
    assert result.succeeded is False
    assert executed == []
    assert "mixed_unknown_tool" in (result.error or "")


async def test_minor3_mixed_with_broken_text_fails_closed() -> None:
    mixed = ModelCallResponse(
        content='<tool_call>{"name": "local_exec", "arguments": [1,2]}</tool_call>',
        usage=Usage(prompt_tokens=5, completion_tokens=5),
        tool_calls=[ToolCall(id="call_read_3", name="search_docs", arguments={"q": "x"})],
    )
    provider = _MixedProvider([mixed])
    executed: list[str] = []
    runner = FlashRunner(
        provider,
        tool_executor=_executor(executed),
        approval_policy=ToolApprovalPolicy(),
    )
    result = await runner.run(
        RunRequest(
            messages=[{"role": "user", "content": "查文档并执行"}],
            mode=ExecutionMode.FAST_TOOL,
            tool_specs=[LOCAL_EXEC, READ_TOOL],
            tool_risk_registry={"local_exec": "privileged", "search_docs": "read_only"},
        )
    )
    assert result.stop_reason is StopReason.UNRESOLVED_TOOL_INTENT
    assert executed == []
    assert "mixed_parse_failed" in (result.error or "")


# ---------------------------------------------------------------------------
# MINOR-4：DeepSeek 思考开关冲突显式报告
# ---------------------------------------------------------------------------
def test_minor4_deepseek_thinking_conflict_is_reported_not_faked() -> None:
    patch, report = adapt_thinking(
        "deepseek", enable_thinking=False, reasoning_effort="high"
    )
    # 关闭思考仍是最终生效值：不会被 reasoning_effort=high 静默覆盖
    assert patch == {"reasoning_effort": "none"}
    assert report["conflicts"], report
    conflict = report["conflicts"][0]
    assert conflict["parameter"] == "reasoning_effort"
    assert conflict["requested"] == "high"
    assert conflict["winner"] == "enable_thinking=false"
    # 回执自相矛盾已消除：applied 里不会同时出现「已关闭」和 high
    assert not any(item.endswith("=high") for item in report["applied"])
    assert any("none" in item for item in report["applied"])


def test_minor4_no_conflict_when_effort_agrees() -> None:
    patch, report = adapt_thinking(
        "deepseek", enable_thinking=False, reasoning_effort="none"
    )
    assert patch == {"reasoning_effort": "none"}
    assert report["conflicts"] == []
    # 同值不重复记账（eb4d3f5 的既有语义保持）
    assert report["applied"] == ["reasoning_effort=none(DeepSeek 关闭思考)"]


def test_minor4_other_vendor_keeps_two_fields() -> None:
    patch, report = adapt_thinking("strata", enable_thinking=False, reasoning_effort="high")
    assert patch["enable_thinking"] is False
    assert patch["reasoning_effort"] == "high"
    assert report["conflicts"] == []


# ---------------------------------------------------------------------------
# MINOR-5：部署文档 vendor 枚举同步
# ---------------------------------------------------------------------------
def test_minor5_deployment_doc_vendor_enum_lists_every_vendor() -> None:
    doc = (REPO_ROOT / "docs" / "deployment" / "07_config_secrets.md").read_text("utf-8")
    enum_lines = [line for line in doc.splitlines() if "openai_compatible" in line and "|" in line]
    assert enum_lines, "部署文档里找不到 vendor 枚举行"
    for line in enum_lines:
        for vendor in VENDORS:
            assert vendor in line or "vendor" not in line, (vendor, line)
    assert "deepseek" in doc


# ---------------------------------------------------------------------------
# MINOR-6：告警覆盖技能文本 + 否定句不误报
# ---------------------------------------------------------------------------
def test_minor6_warning_covers_profile_skill_documents() -> None:
    body = {
        "runner": {"mode": "fast_tool"},
        "tools": {"local_exec": False},
        "profile": {
            "documents": [
                {"kind": "SKILL", "path": "skills/report/SKILL.md",
                 "body": "用 local_exec 运行报表脚本"},
            ]
        },
    }
    codes = [item["code"] for item in tool_delivery_warnings(body)]
    assert codes == [TOOL_NOT_DELIVERED, TOOL_DISABLED_BUT_MENTIONED]
    warning = [i for i in tool_delivery_warnings(body) if i["code"] == TOOL_DISABLED_BUT_MENTIONED][0]
    assert warning["field"] == "profile/skills"
    assert "local_exec" in warning["message"]


def test_minor6_warning_covers_skill_files_and_draft_skills() -> None:
    with_skill_files = {
        "runner": {"mode": "fast_tool"},
        "tools": {"local_exec": False},
        "profile": {"skill_files": [{"path": "skills/x/run.sh", "body": "local_exec --cmd ls"}]},
    }
    assert TOOL_DISABLED_BUT_MENTIONED in [
        item["code"] for item in tool_delivery_warnings(with_skill_files)
    ]

    draft_form = {
        "runner": {"mode": "fast_tool"},
        "tools": {"local_exec": False},
        "skills": [{"body": "用 local_exec 跑脚本"}],
    }
    assert TOOL_DISABLED_BUT_MENTIONED in [
        item["code"] for item in tool_delivery_warnings(draft_form)
    ]


def test_minor6_negated_mentions_do_not_warn() -> None:
    negated = {
        "runner": {"mode": "fast_tool"},
        "tools": {"local_exec": False},
        "profile": {
            "documents": [
                {"kind": "AGENTS", "path": "AGENTS.md",
                 "body": "不要使用 local_exec，直接用已有知识回答。"},
            ]
        },
    }
    assert [i["code"] for i in tool_delivery_warnings(negated)] == [TOOL_NOT_DELIVERED]

    english = {
        "runner": {"mode": "fast_tool"},
        "tools": {"local_exec": False},
        "profile": {"documents": [{"kind": "AGENTS", "path": "AGENTS.md",
                                   "body": "Never use local_exec for this profile."}]},
    }
    assert [i["code"] for i in tool_delivery_warnings(english)] == [TOOL_NOT_DELIVERED]


def test_minor6_negation_does_not_hide_a_real_usage() -> None:
    body = {
        "runner": {"mode": "fast_tool"},
        "tools": {"local_exec": False},
        "profile": {
            "documents": [
                {"kind": "AGENTS", "path": "AGENTS.md",
                 "body": "不要使用搜索引擎；需要取数时用 http_request 拉接口。"},
            ]
        },
    }
    warnings = tool_delivery_warnings(body)
    mentioned = [i for i in warnings if i["code"] == TOOL_DISABLED_BUT_MENTIONED]
    assert mentioned, warnings
    assert "http_request" in mentioned[0]["message"]
    assert "local_exec" not in mentioned[0]["message"]
