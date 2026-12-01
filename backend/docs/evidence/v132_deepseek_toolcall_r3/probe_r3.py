"""R3 证伪探针：MINOR-R1（非规范 DSML 变体静默成功回归）+ MINOR-R2（示例启发式吞真实调用）。

用法（在任意树根下，用主仓 venv 的 python）::

    PYTHONPATH=<树根> <主仓>/.venv/bin/python probe_r3.py <before|after>

输出两段：
- ``PARSE``：纯解析层结论（detected / forms / calls / error / examples_only）；
- ``RUN``：Runtime 端到端结论（state / stop_reason / executed / pending / error）。

判据（after）：
- R1-*（非规范 DSML 变体）→ ``unresolved``（零执行、原文保留）；
- M1-*（裸字样）→ ``completed``（不误判，MINOR-1 不回退）；
- R2-*（真实调用 + 口语化示例语境）→ ``approval_required``（不执行）；
- EX-*（明确标注示例）→ ``completed`` + executed=0；
- SEC-*（安全核心）→ 审批不可绕过 / fail-closed / 不静默 COMPLETED。
"""

from __future__ import annotations

import asyncio
import json
import sys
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
    ToolSpec,
    Usage,
)

DSML_TEXT = (
    "<｜DSML｜calls>\n"
    '<｜DSML｜invoke name="local_exec">\n'
    '<｜DSML｜parameter name="command" string="true">echo hi</｜DSML｜parameter>\n'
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

JSON_CALL = '{"name": "local_exec", "arguments": {"command": "echo hi"}}'

# --- MINOR-R1：非规范 DSML / tool_call 变体（基线 fail-closed，R2 收紧后静默成功）
R1_CASES: dict[str, str] = {
    "R1-a-dsml-tool-call": f"<dsml_tool_call>\n{JSON_CALL}\n</dsml_tool_call>",
    "R1-b-dsml-call": f"<dsml_call>{JSON_CALL}</dsml_call>",
    "R1-c-dsml-bare-token-json": f"DSML 调用：{JSON_CALL}",
    "R1-d-tool-dash-call": f"<tool-call>{JSON_CALL}</tool-call>",
    "R1-e-local-exec-dot-call": f"<local_exec.call>{JSON_CALL}",
}

# --- MINOR-R1 不回退：裸字样（正常答复）
M1_CASES: dict[str, str] = {
    "M1-a-dsml-prose": "DSML 是一种把工具调用写在文本里的标记语言，不是本系统的功能。",
    "M1-b-local-exec-log": "查看文件 cat <local_exec.log> 的内容。",
    "M1-c-tool-call-word": "系统支持 <tool_call> 这种标签形式，但当前会话未下发工具。",
    "M1-d-local-exec-prose": "可以用 <local_exec> 表示执行意图。",
}

# --- MINOR-R2：真实调用（即使处于口语化「示例语境」）必须仍挂审批
R2_CASES: dict[str, str] = {
    "R2-a-biru-line": "比如可以运行：\n<local_exec><command>echo hi</command></local_exec>",
    "R2-b-liru-line": "例如可以用这个：\n<local_exec><command>echo hi</command></local_exec>",
    "R2-c-same-line": "比如：<tool_call>" + JSON_CALL + "</tool_call>",
}

# --- 明确标注的示例：不审批、不执行
EX_CASES: dict[str, str] = {
    "EX-a-strong-marker": "示例：\n<local_exec><command>echo hi</command></local_exec>",
    "EX-b-not-real": (
        "调用格式如下（示例，不是真的要执行）：\n<tool_call>" + JSON_CALL + "</tool_call>"
    ),
    "EX-c-fence-liru": "例如可以这样写：\n```\n" + DSML_TEXT + "\n```\n这就是全部格式。",
    "EX-d-inline-backtick": "系统支持 `<local_exec><command>ls</command></local_exec>` 这种语法。",
}


def _resp(content: str, **kwargs: Any) -> ModelCallResponse:
    return ModelCallResponse(
        content=content, usage=Usage(prompt_tokens=1, completion_tokens=1), **kwargs
    )


async def run_case(
    content: str,
    *,
    mode: ExecutionMode = ExecutionMode.FAST_TOOL,
    specs: list[ToolSpec] | None = None,
    registry: dict[str, str] | None = None,
    approval: bool = True,
    approved: list[dict[str, Any]] | None = None,
    followups: list[str] | None = None,
) -> dict[str, Any]:
    executed: list[str] = []
    executor = MappingToolExecutor(
        {
            "local_exec": lambda args: executed.append(f"local_exec:{args.get('command')}")
            or "OK",
            "search_docs": lambda args: executed.append("search_docs") or "OK",
        }
    )
    responses = [_resp(content), *[_resp(text) for text in (followups or [])]]
    runner = FlashRunner(
        ScriptedProvider(responses),
        tool_executor=executor,
        approval_policy=ToolApprovalPolicy() if approval else None,
    )
    result = await runner.run(
        RunRequest(
            messages=[{"role": "user", "content": "go"}],
            mode=mode,
            tool_specs=list(specs if specs is not None else [LOCAL_EXEC]),
            tool_risk_registry=dict(
                registry if registry is not None else {"local_exec": "privileged"}
            ),
            approved_tool_calls=list(approved or []),
        )
    )
    return {
        "state": result.state.value,
        "stop_reason": getattr(result.stop_reason, "value", str(result.stop_reason)),
        "executed": executed,
        "pending": [c.get("name") for c in result.pending_tool_calls],
        "error": (result.error or "")[:80],
    }


def parse_summary(content: str) -> dict[str, Any]:
    result = parse_text_tool_calls(content)
    return {
        "contains": contains_tool_text(content),
        "detected": result.detected,
        "forms": list(result.forms),
        "calls": [call.name for call in result.calls],
        "error": result.error,
        "examples_only": result.examples_only,
    }


async def main(tag: str) -> None:
    print(f"# probe tag={tag}")
    for group, cases in (
        ("R1", R1_CASES),
        ("M1", M1_CASES),
        ("R2", R2_CASES),
        ("EX", EX_CASES),
    ):
        for name, text in cases.items():
            row = {"group": group, "case": name, "parse": parse_summary(text)}
            if group in {"R1", "M1", "R2", "EX"}:
                row["run"] = await run_case(text)
            print("PARSE " + json.dumps(row, ensure_ascii=False, sort_keys=True))

    # --- 安全核心：审批不可绕过 / 批准后重放恰一次 / 未知工具 fail-closed / direct 禁工具
    sec: dict[str, dict[str, Any]] = {}
    sec["SEC-1-text-call-needs-approval"] = await run_case(DSML_TEXT)
    sec["SEC-2-approved-replay-once"] = await run_case(
        DSML_TEXT,
        approved=[{"name": "local_exec", "arguments": {"command": "echo hi"}}],
        followups=["已执行，结论是 OK。"],
    )
    sec["SEC-3-unknown-tool"] = await run_case(
        '<tool_call>{"name": "nonexistent_tool", "arguments": {}}</tool_call>'
    )
    sec["SEC-4-direct-mode-forbids-tools"] = await run_case(
        DSML_TEXT, mode=ExecutionMode.DIRECT
    )
    sec["SEC-5-parse-failure-fails-closed"] = await run_case("<local_exec></local_exec>")
    sec["SEC-6-readonly-text-call-not-gated"] = await run_case(
        '<tool_call>{"name": "search_docs", "arguments": {"q": "x"}}</tool_call>',
        specs=[READ_TOOL],
        registry={"search_docs": "read_only"},
    )
    for name, row in sec.items():
        print("RUN " + json.dumps({"group": "SEC", "case": name, **row}, ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "unlabeled"))
