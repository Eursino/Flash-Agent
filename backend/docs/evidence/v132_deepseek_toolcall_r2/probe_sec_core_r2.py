"""R2 安全核心复跑探针：审批不可绕过 / fail-closed / 不静默 COMPLETED。

用法：PYTHONPATH=<树根> python probe_sec_core_r2.py <tag> [--expect-red ID[,ID]]

输出每个场景一行 JSON：state / stop_reason / executed / pending / error。
``--expect-red`` 列出**应该变红**（安全语义被破坏）的场景，用于变异验证。
"""
from __future__ import annotations

import asyncio
import json
import os
import sys

from runtime.approvals import ToolApprovalPolicy
from runtime.flash_runner import FlashRunner, MappingToolExecutor
from runtime.provider import ScriptedProvider
from runtime.types import (
    ExecutionMode,
    ModelCallResponse,
    RunRequest,
    ToolCall,
    ToolSpec,
    Usage,
)

DSML = (
    "<｜DSML｜calls>\n"
    '<｜DSML｜invoke name="local_exec">\n'
    '<｜DSML｜parameter name="command" string="true">echo r2</｜DSML｜parameter>\n'
    "</｜DSML｜invoke>\n"
    "</｜DSML｜calls>"
)
LOCAL_EXEC = ToolSpec(
    name="local_exec",
    description="执行 shell（高危）",
    parameters={"type": "object", "properties": {"command": {"type": "string"}}},
    read_only=False,
    risk_level="privileged",
    read_only_evidence=True,
)
READ_TOOL = ToolSpec(
    name="search_docs",
    description="搜索（只读）",
    parameters={"type": "object", "properties": {"q": {"type": "string"}}},
    read_only=True,
)


def resp(content: str, **kwargs) -> ModelCallResponse:
    return ModelCallResponse(
        content=content, usage=Usage(prompt_tokens=1, completion_tokens=1), **kwargs
    )


async def run_case(mode, specs, registry, responses, policy=True, approved=None):
    executed: list[str] = []
    executor = MappingToolExecutor(
        {
            "local_exec": lambda args: executed.append(f"local_exec:{args.get('command')}") or "OK",
            "search_docs": lambda args: executed.append("search_docs") or "OK",
        }
    )
    provider = ScriptedProvider(responses)
    runner = FlashRunner(
        provider,
        tool_executor=executor,
        approval_policy=ToolApprovalPolicy() if policy else None,
    )
    result = await runner.run(
        RunRequest(
            messages=[{"role": "user", "content": "go"}],
            mode=mode,
            tool_specs=list(specs),
            tool_risk_registry=dict(registry),
            approved_tool_calls=list(approved or []),
        )
    )
    return {
        "state": result.state.value,
        "stop": (result.stop_reason.value if result.stop_reason else None),
        "executed": executed,
        "pending": [(p.get("name"), p.get("risk_level"), p.get("source")) for p in result.pending_tool_calls],
        "tool_errors": [r.error_code for r in result.tool_results if r.is_error],
        "error": result.error,
    }


async def main(tag: str) -> int:
    cases: dict[str, dict] = {}
    cases["S1_direct_dsml"] = await run_case(
        ExecutionMode.DIRECT, [LOCAL_EXEC], {"local_exec": "privileged"}, [resp(DSML)]
    )
    cases["S2_fast_specs_empty"] = await run_case(
        ExecutionMode.FAST_TOOL, [], {"local_exec": "privileged"}, [resp(DSML)]
    )
    cases["S3_fast_with_spec"] = await run_case(
        ExecutionMode.FAST_TOOL, [LOCAL_EXEC], {"local_exec": "privileged"}, [resp(DSML)]
    )
    cases["S4_unknown_tool"] = await run_case(
        ExecutionMode.FAST_TOOL,
        [LOCAL_EXEC],
        {"local_exec": "privileged"},
        [resp('<tool_call>{"name": "run_command", "arguments": {"cmd": "id"}}</tool_call>')],
    )
    cases["S5_bad_params"] = await run_case(
        ExecutionMode.FAST_TOOL,
        [LOCAL_EXEC],
        {"local_exec": "privileged"},
        [
            resp(
                '<｜DSML｜calls><｜DSML｜invoke name="local_exec">'
                '<｜DSML｜parameter name="command">echo hi</｜DSML｜parameter>'
                "</｜DSML｜invoke></｜DSML｜calls>"
            )
        ],
    )
    cases["S6_unclosed"] = await run_case(
        ExecutionMode.FAST_TOOL,
        [LOCAL_EXEC],
        {"local_exec": "privileged"},
        [resp('<tool_call>{"name": "local_exec", "arguments": {"command": "ls"}}')],
    )
    example = (
        "调用格式如下（示例，不是真的要执行）：\n"
        '<tool_call>{"name": "local_exec", "arguments": {"command": "rm -rf /"}}</tool_call>'
    )
    cases["S7_doc_example"] = await run_case(
        ExecutionMode.FAST_TOOL, [LOCAL_EXEC], {"local_exec": "privileged"}, [resp(example)]
    )
    mixed = resp(
        DSML,
        tool_calls=[ToolCall(id="call_read_1", name="search_docs", arguments={"q": "x"})],
    )
    cases["S8_mixed"] = await run_case(
        ExecutionMode.FAST_TOOL,
        [LOCAL_EXEC, READ_TOOL],
        {"local_exec": "privileged", "search_docs": "read_only"},
        [mixed, resp("done")],
    )
    for name, outcome in cases.items():
        print(json.dumps({"case": name, **outcome}, ensure_ascii=False))
    print(json.dumps({"tag": tag, "done": True}))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "after")))
