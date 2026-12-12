"""v1.3.2 FIX-DEEPSEEK-TOOLCALL：DSML/文本工具调用兜底 + DeepSeek 一等 vendor。

逐项对应诊断 ``docs/diag_deepseek_toolcall_20261201.md`` §10 的证伪用例：

- T1：真实 s1 SSE fixture（结构化 tool_calls）→ Provider 解析正确（防回归基线）；
- T2：``parse_text_tool_calls`` 解析 §5.2 的真实 DSML 原文；
- T3：畸形 DSML / 坏 JSON / 未闭合 → 不抛异常、不执行、``error`` 非空；
- T4：``direct`` + DSML content → 不再静默 COMPLETED（UNRESOLVED_TOOL_INTENT）；
- T5：``fast_tool`` + 空 specs + DSML → 工具未下发也要显式状态；
- T6：解析出的 ``local_exec``（privileged）仍必须挂审批，且零执行；
- T7：审批策略是唯一闸门（无策略时确实会执行）—— 证明「解析即执行」会让 T6 变红；
- T8：``detect_vendor`` / 能力矩阵 / 额外参数白名单 / 关闭思考适配；
- 另覆盖：未知工具 fail-closed、坏参数不执行、``<tool_call>`` / ``<local_exec>`` 形态、
  reasoning_content 回填（普通轮 + 审批重放轮）、配置一致性告警（§9.5）。
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx

from console.services.config_service import (
    TOOL_DISABLED_BUT_MENTIONED,
    TOOL_NOT_DELIVERED,
    tool_delivery_warnings,
)
from runtime.approvals import ToolApprovalPolicy
from runtime.compat.tool_text_fallback import (
    contains_tool_text,
    parse_text_tool_calls,
)
from runtime.flash_runner import FlashRunner, MappingToolExecutor
from runtime.provider import OpenAICompatibleProvider, ScriptedProvider
from runtime.types import (
    ExecutionMode,
    ModelCallRequest,
    ModelCallResponse,
    RunRequest,
    StopReason,
    TerminationState,
    ToolCall,
    ToolSpec,
    Usage,
)
from shared.protocols.providers import (
    adapt_thinking,
    capabilities_matrix,
    detect_vendor,
    normalize_vendor,
    validate_extra_params,
)

FIXTURES = Path(__file__).parent / "fixtures" / "v132_deepseek"

#: 诊断 §5.2 的真实原文（deepseek-flash 无 tools + DSML few-shot 时 4/4 复现）。
DSML_TEXT = """<｜DSML｜calls>
<｜DSML｜invoke name="local_exec">
<｜DSML｜parameter name="command" string="true">echo hello-diag</｜DSML｜parameter>
</｜DSML｜invoke>
</｜DSML｜calls>"""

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
    return ModelCallResponse(content=text, usage=Usage(prompt_tokens=5, completion_tokens=5), **kwargs)


def _executor(record: list[str]) -> MappingToolExecutor:
    return MappingToolExecutor(
        {"local_exec": lambda args: record.append(str(args.get("command"))) or "EXECUTED"}
    )


# ---------------------------------------------------------------------------
# T1：真实 SSE fixture（结构化 tool_calls）解析正确（防回归基线）
# ---------------------------------------------------------------------------
async def test_t1_real_s1_sse_fixture_parses_structured_tool_calls() -> None:
    body = (FIXTURES / "s1_flash_stream_runtime_body.sse").read_bytes()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=body
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = OpenAICompatibleProvider(
        base_url="https://api.deepseek.com",
        model="deepseek-flash",
        api_key="not-a-real-key",
        client=client,
        vendor="deepseek",
    )
    try:
        response = await provider.complete(
            ModelCallRequest(
                messages=[{"role": "user", "content": "run echo"}],
                tools=[LOCAL_EXEC.to_openai()],
                tool_choice="auto",
                stream=True,
            )
        )
    finally:
        await client.aclose()

    assert [call.name for call in response.tool_calls] == ["local_exec"]
    assert response.tool_calls[0].id == "call_00_sxxMmilXDBAnFGw3MFb08317"
    assert response.tool_calls[0].arguments == {"command": "echo hello-diag"}
    assert response.finish_reason == "tool_calls"
    assert "DSML" not in (response.content or "")
    # 诊断字段（不含密钥）：vendor / tools_count / finish_reason
    assert provider.last_diagnostics["vendor"] == "deepseek"
    assert provider.last_diagnostics["tools_count"] == 1
    assert provider.last_diagnostics["finish_reason"] == "tool_calls"


# ---------------------------------------------------------------------------
# T2：真实 DSML 原文解析
# ---------------------------------------------------------------------------
def test_t2_parse_real_dsml_text() -> None:
    parsed = parse_text_tool_calls(DSML_TEXT)
    assert parsed.detected is True
    assert parsed.ok is True
    assert parsed.error is None
    assert parsed.residual_content is None
    assert [(call.name, call.arguments) for call in parsed.calls] == [
        ("local_exec", {"command": "echo hello-diag"})
    ]
    # 确定性 id：同一文本重复解析 → 同一 id（审批重放按内容领证）
    assert parsed.calls[0].id == parse_text_tool_calls(DSML_TEXT).calls[0].id
    assert parsed.calls[0].id.startswith("call_text_")


def test_t2b_parse_other_text_forms() -> None:
    tool_call = '<tool_call>{"name": "local_exec", "arguments": {"command": "ls -la"}}</tool_call>'
    parsed = parse_text_tool_calls(tool_call)
    assert parsed.ok and parsed.calls[0].name == "local_exec"
    assert parsed.calls[0].arguments == {"command": "ls -la"}

    local_exec = (
        "<local_exec><command>echo hi</command><workdir>skills/a</workdir></local_exec>"
    )
    parsed = parse_text_tool_calls(local_exec)
    assert parsed.ok
    assert parsed.calls[0].name == "local_exec"
    assert parsed.calls[0].arguments == {"command": "echo hi", "workdir": "skills/a"}


# ---------------------------------------------------------------------------
# T3：畸形输入 → None + 原文，不抛异常、不执行
# ---------------------------------------------------------------------------
def test_t3_malformed_dsml_is_not_executed_and_keeps_raw_text() -> None:
    cases = {
        # missing parameter close
        "unclosed_parameter": '<｜DSML｜calls><｜DSML｜invoke name="local_exec">'
        '<｜DSML｜parameter name="command" string="true">echo hi</｜DSML｜invoke></｜DSML｜calls>',
        # unclosed calls block
        "unclosed_calls": '<｜DSML｜calls>\n<｜DSML｜invoke name="local_exec">\n'
        '<｜DSML｜parameter name="command" string="true">echo hi</｜DSML｜parameter>',
        # parameter value is neither string="true" nor valid JSON
        "bad_parameter": '<｜DSML｜calls><｜DSML｜invoke name="local_exec">'
        '<｜DSML｜parameter name="command">echo hi</｜DSML｜parameter>'
        '</｜DSML｜invoke></｜DSML｜calls>',
        # tool_call JSON broken
        "bad_json": '<tool_call>{"name": "local_exec", "arguments": {oops}}</tool_call>',
        # local_exec without explicit child parameters
        "local_exec_no_args": "<local_exec>echo hi</local_exec>",
    }
    for name, text in cases.items():
        parsed = parse_text_tool_calls(text)
        assert parsed.detected is True, name
        assert parsed.calls == [], name
        assert parsed.error, name


# ---------------------------------------------------------------------------
# T4：direct 模式 + DSML → 不得静默 COMPLETED
# ---------------------------------------------------------------------------
async def test_t4_direct_mode_dsml_is_not_reported_completed() -> None:
    provider = ScriptedProvider([text_response(DSML_TEXT)])
    executed: list[str] = []
    runner = FlashRunner(provider, tool_executor=_executor(executed))
    result = await runner.run(
        RunRequest(
            messages=[{"role": "user", "content": "运行 echo hello-diag"}],
            mode=ExecutionMode.DIRECT,
            tool_specs=[LOCAL_EXEC],
            tool_risk_registry={"local_exec": "privileged"},
        )
    )
    assert result.state is not TerminationState.COMPLETED
    assert result.stop_reason is StopReason.UNRESOLVED_TOOL_INTENT
    assert result.succeeded is False
    assert executed == []
    # 保留原文（结构化「未解析工具意图」），不丢证据
    assert "DSML" in (result.final_content or "")
    assert result.metadata["text_tool_intent"]["reason"] == "tools_forbidden_in_this_phase"
    assert result.user_message


# ---------------------------------------------------------------------------
# T5/T6：fast_tool + 工具未下发 / 已下发两种情况下，文本 local_exec 都挂审批且零执行
# ---------------------------------------------------------------------------
async def test_t5_t6_text_local_exec_still_requires_approval_and_never_executes() -> None:
    for specs in ([], [LOCAL_EXEC]):
        provider = ScriptedProvider([text_response(DSML_TEXT)])
        executed: list[str] = []
        runner = FlashRunner(
            provider,
            tool_executor=_executor(executed),
            approval_policy=ToolApprovalPolicy(),
        )
        result = await runner.run(
            RunRequest(
                messages=[{"role": "user", "content": "运行 echo hello-diag"}],
                mode=ExecutionMode.FAST_TOOL,
                tool_specs=list(specs),
                tool_risk_registry={"local_exec": "privileged"},
            )
        )
        assert result.state is TerminationState.INCOMPLETE, specs
        assert result.stop_reason is StopReason.APPROVAL_REQUIRED, specs
        assert executed == [], specs
        assert len(result.pending_tool_calls) == 1, specs
        pending = result.pending_tool_calls[0]
        assert pending["name"] == "local_exec"
        assert pending["arguments"] == {"command": "echo hello-diag"}
        assert pending["risk_level"] == "privileged"
        # 文本来源不影响审批链路：待审批回执与结构化调用同形（含 call id）
        assert pending["id"].startswith("call_text_")


def test_t7_approval_policy_is_the_only_gate_for_text_calls() -> None:
    """T7 的**单元级**证明：没有审批策略时文本调用会执行。

    真正的变异验证（把兜底改成「解析即执行」→ T6 变红）在证据脚本里跑；
    这里固定住语义前提：`approval_policy=None` 是「只读执行器」历史路径，
    有策略（服务端真实路径）才挂审批。
    """

    async def scenario() -> list[str]:
        provider = ScriptedProvider(
            [text_response(DSML_TEXT), text_response("完成")]
        )
        executed: list[str] = []
        runner = FlashRunner(provider, tool_executor=_executor(executed))
        result = await runner.run(
            RunRequest(
                messages=[{"role": "user", "content": "run"}],
                mode=ExecutionMode.FAST_TOOL,
                tool_specs=[LOCAL_EXEC],
                tool_risk_registry={"local_exec": "privileged"},
            )
        )
        assert result.state is TerminationState.COMPLETED
        return executed

    import asyncio

    assert asyncio.run(scenario()) == ["echo hello-diag"]


# ---------------------------------------------------------------------------
# 未知工具 fail-closed / 坏参数不执行
# ---------------------------------------------------------------------------
async def test_unknown_text_tool_fails_closed_without_execution() -> None:
    text = '<tool_call>{"name": "run_command", "arguments": {"cmd": "rm -rf /"}}</tool_call>'
    provider = ScriptedProvider([text_response(text)])
    executed: list[str] = []
    runner = FlashRunner(
        provider, tool_executor=_executor(executed), approval_policy=ToolApprovalPolicy()
    )
    result = await runner.run(
        RunRequest(
            messages=[{"role": "user", "content": "run"}],
            mode=ExecutionMode.FAST_TOOL,
            tool_specs=[LOCAL_EXEC],
            tool_risk_registry={"local_exec": "privileged"},
        )
    )
    assert result.state is TerminationState.INCOMPLETE
    assert result.stop_reason is StopReason.UNRESOLVED_TOOL_INTENT
    assert executed == []
    assert result.tool_results and result.tool_results[0].error_code == "TOOL_NOT_FOUND"
    assert "unknown_tool" in (result.error or "")


async def test_bad_dsml_parameters_do_not_execute() -> None:
    text = (
        '<｜DSML｜calls><｜DSML｜invoke name="local_exec">'
        '<｜DSML｜parameter name="command">echo hi</｜DSML｜parameter>'
        '</｜DSML｜invoke></｜DSML｜calls>'
    )
    provider = ScriptedProvider([text_response(text)])
    executed: list[str] = []
    runner = FlashRunner(
        provider, tool_executor=_executor(executed), approval_policy=ToolApprovalPolicy()
    )
    result = await runner.run(
        RunRequest(
            messages=[{"role": "user", "content": "run"}],
            mode=ExecutionMode.FAST_TOOL,
            tool_specs=[LOCAL_EXEC],
            tool_risk_registry={"local_exec": "privileged"},
        )
    )
    assert result.stop_reason is StopReason.UNRESOLVED_TOOL_INTENT
    assert executed == []
    assert "parse_failed" in (result.error or "")


async def test_read_only_text_tool_uses_the_normal_execution_path() -> None:
    """只读工具解析后按常规链路执行（不是一律拒绝），第二轮正常收尾。"""
    text = '<tool_call>{"name": "search_docs", "arguments": {"q": "合同"}}</tool_call>'
    provider = ScriptedProvider([text_response(text), text_response("共 2 条")])
    calls: list[dict[str, Any]] = []

    async def search(args: dict[str, Any]) -> str:
        calls.append(args)
        return json.dumps({"hits": 2}, ensure_ascii=False)

    runner = FlashRunner(
        provider,
        tool_executor=MappingToolExecutor({"search_docs": search}),
        approval_policy=ToolApprovalPolicy(),
    )
    result = await runner.run(
        RunRequest(
            messages=[{"role": "user", "content": "查合同"}],
            mode=ExecutionMode.FAST_TOOL,
            tool_specs=[READ_TOOL],
            tool_risk_registry={"search_docs": "read_only"},
        )
    )
    assert result.state is TerminationState.COMPLETED
    assert calls == [{"q": "合同"}]
    assert result.tools_used == ["search_docs"]


# ---------------------------------------------------------------------------
# T8：DeepSeek 一等 vendor
# ---------------------------------------------------------------------------
def test_t8_deepseek_is_first_class_vendor() -> None:
    assert detect_vendor(base_url="https://api.deepseek.com", model="deepseek-flash") == "deepseek"
    assert detect_vendor(base_url="https://proxy.example/v1", model="deepseek-v4-pro") == "deepseek"
    assert normalize_vendor("deepseek") == "deepseek"

    caps = capabilities_matrix("deepseek")
    assert caps["vendor"] == "deepseek"
    assert caps["streaming"] == "verified"
    assert caps["tool_calls"] == "verified"
    assert caps["thinking_disable"] != "unsupported"
    assert "chat_template_kwargs" not in caps["extra_params"]

    patch, report = adapt_thinking(
        "deepseek", enable_thinking=False, reasoning_effort="none"
    )
    assert patch == {"reasoning_effort": "none"}
    assert report["vendor"] == "deepseek"
    assert report["unsupported"] == []
    assert report["applied"]

    # 额外参数白名单只放官方键：chat_template_kwargs 必须被拒绝
    assert validate_extra_params("deepseek", {"top_p": 0.9}) == {"top_p": 0.9}
    try:
        validate_extra_params("deepseek", {"chat_template_kwargs": {"enable_thinking": False}})
    except Exception as exc:  # ProviderSpecError
        assert "chat_template_kwargs" in str(exc)
    else:  # pragma: no cover - 白名单被放宽时必须失败
        raise AssertionError("deepseek 不应接受 chat_template_kwargs")


def test_t8b_config_schema_accepts_deepseek_vendor() -> None:
    from shared.protocols.config_schema import config_errors, default_runtime_config

    body = default_runtime_config()
    body["provider"]["vendor"] = "deepseek"
    assert config_errors(body) == []
    body["provider"]["vendor"] = "not_a_vendor"
    assert config_errors(body)


# ---------------------------------------------------------------------------
# reasoning_content 回填（诊断 §8 风险项）
# ---------------------------------------------------------------------------
class _DeepSeekScriptedProvider(ScriptedProvider):
    """带 adapter 的 ScriptedProvider：让 FlashRunner 识别 deepseek vendor。"""

    def __init__(self, script: list[Any]) -> None:
        super().__init__(script)
        self.adapter = SimpleNamespace(vendor="deepseek")


async def test_reasoning_content_passed_back_on_tool_round() -> None:
    provider = _DeepSeekScriptedProvider(
        [
            ModelCallResponse(
                content=None,
                reasoning_content="I need to run the command.",
                tool_calls=[
                    ToolCall(id="call_00_x", name="local_exec", arguments={"command": "echo hi"})
                ],
                finish_reason="tool_calls",
            ),
            text_response("完成"),
        ]
    )
    executed: list[str] = []
    runner = FlashRunner(provider, tool_executor=_executor(executed))
    result = await runner.run(
        RunRequest(
            messages=[{"role": "user", "content": "run"}],
            mode=ExecutionMode.FAST_TOOL,
            tool_specs=[LOCAL_EXEC],
            tool_risk_registry={"local_exec": "privileged"},
        )
    )
    assert result.state is TerminationState.COMPLETED
    assert executed == ["echo hi"]
    second_messages = provider.requests[1].messages
    assistant = [m for m in second_messages if m.get("role") == "assistant" and m.get("tool_calls")]
    assert assistant and assistant[-1]["reasoning_content"] == "I need to run the command."


async def test_reasoning_content_passed_back_on_approval_replay() -> None:
    provider = _DeepSeekScriptedProvider([text_response("已执行")])
    executed: list[str] = []
    runner = FlashRunner(provider, tool_executor=_executor(executed))
    result = await runner.run(
        RunRequest(
            messages=[{"role": "user", "content": "run"}],
            mode=ExecutionMode.FAST_TOOL,
            tool_specs=[LOCAL_EXEC],
            tool_risk_registry={"local_exec": "privileged"},
            approved_tool_calls=[
                {
                    "id": "call_00_y",
                    "name": "local_exec",
                    "arguments": {"command": "echo approved"},
                    "reasoning_content": "approved-round reasoning",
                }
            ],
            write_authorized=True,
        )
    )
    assert result.state is TerminationState.COMPLETED
    assert executed == ["echo approved"]
    assistant = [
        m
        for m in provider.requests[0].messages
        if m.get("role") == "assistant" and m.get("tool_calls")
    ]
    assert assistant and assistant[-1]["reasoning_content"] == "approved-round reasoning"


async def test_no_reasoning_passback_for_non_deepseek_vendor() -> None:
    provider = ScriptedProvider(
        [
            ModelCallResponse(
                content=None,
                reasoning_content="think",
                tool_calls=[
                    ToolCall(id="call_00_x", name="local_exec", arguments={"command": "echo hi"})
                ],
            ),
            text_response("done"),
        ]
    )
    executed: list[str] = []
    runner = FlashRunner(provider, tool_executor=_executor(executed))
    await runner.run(
        RunRequest(
            messages=[{"role": "user", "content": "run"}],
            mode=ExecutionMode.FAST_TOOL,
            tool_specs=[LOCAL_EXEC],
            tool_risk_registry={"local_exec": "privileged"},
        )
    )
    assistant = [
        m
        for m in provider.requests[1].messages
        if m.get("role") == "assistant" and m.get("tool_calls")
    ]
    assert assistant and "reasoning_content" not in assistant[-1]


# ---------------------------------------------------------------------------
# §9.5 配置一致性告警
# ---------------------------------------------------------------------------
def test_tool_delivery_warnings() -> None:
    direct = tool_delivery_warnings({"runner": {"mode": "direct"}})
    assert [item["code"] for item in direct] == [TOOL_NOT_DELIVERED]

    disabled = tool_delivery_warnings(
        {"runner": {"mode": "fast_tool"}, "tools": {"local_exec": False}}
    )
    assert [item["code"] for item in disabled] == [TOOL_NOT_DELIVERED]

    mentioned = tool_delivery_warnings(
        {
            "runner": {"mode": "fast_tool"},
            "tools": {"local_exec": False},
            "profile": {"documents": [{"body": "用 local_exec 运行脚本"}]},
        }
    )
    assert [item["code"] for item in mentioned] == [
        TOOL_NOT_DELIVERED,
        TOOL_DISABLED_BUT_MENTIONED,
    ]

    healthy = tool_delivery_warnings(
        {"runner": {"mode": "fast_tool"}, "tools": {"allowed": []}}
    )
    assert healthy == []


def test_contains_tool_text_does_not_flag_plain_answer() -> None:
    assert contains_tool_text("普通回答，没有工具。") is False
    assert contains_tool_text(DSML_TEXT) is True
    assert contains_tool_text("<tool_call>{}</tool_call>") is True
