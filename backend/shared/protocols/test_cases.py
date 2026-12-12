"""TEST-004 预置测试用例库（Console 与 Runtime 共用的**唯一事实源**）。

需求 TEST-004 [P1]：预置测试用例 —— 无工具问答、单 MCP、并行只读 MCP、工具超时、
错误 JSON、短上下文、断连恢复。

设计约束：

- **只写一份**：Console 用它做「列出用例 + 参数预填 + 按用例发起测试」，Runtime 用它
  做「按用例执行」。两边各自硬编码一份参数就会漂移，所以用例定义只放在这里。
- **确定性夹具**：``scenario`` 说明 Runtime 侧如何构造模型响应（本地 SSE 脚本 /
  故障注入），工具默认在本地 fixture 执行。用例因此不依赖外部 LLM/MCP 可用性，任何
  环境都能重跑，用来检测引擎回归（工具轮次/超时/恢复/上下文裁剪）是否还在。
- **行为断言而非状态断言**：``expectations`` 断言真实执行痕迹（state、model_calls、
  tool_rounds、tools_used、recovery_calls、context 统计、耗时上限）；「工具超时」
  必须真的把执行掐断，「错误 JSON」必须落到结构化失败而不是谎报成功。
"""

from __future__ import annotations

import json
from typing import Any

#: Runtime 侧模型响应脚本（见 ``runtime.case_runner``）。
SCENARIO_TEXT = "text_answer"
SCENARIO_TOOL_ONCE = "tool_once"
SCENARIO_PARALLEL_TOOLS = "parallel_readonly"
SCENARIO_SLOW_TOOL = "slow_tool_once"
SCENARIO_MALFORMED = "malformed_json"
SCENARIO_DISCONNECT_ONCE = "disconnect_once"

SCENARIOS: tuple[str, ...] = (
    SCENARIO_TEXT,
    SCENARIO_TOOL_ONCE,
    SCENARIO_PARALLEL_TOOLS,
    SCENARIO_SLOW_TOOL,
    SCENARIO_MALFORMED,
    SCENARIO_DISCONNECT_ONCE,
)

#: 只读工具夹具：既作为下发给模型的 ToolSpec，也作为本地执行器的确定性返回。
#: ``__delay_ms__`` 只给「工具超时」用例用（夹具故意慢，验证执行被掐断）。
FIXTURE_TOOLS: dict[str, dict[str, Any]] = {
    "search_docs": {
        "spec": {
            "name": "search_docs",
            "description": "只读检索知识库文档（夹具）",
            "parameters": {
                "type": "object",
                "properties": {"q": {"type": "string", "description": "检索词"}},
                "required": ["q"],
            },
            "read_only": True,
        },
        "arguments": {"q": "合同 模板"},
        "result": {"items": [{"doc": "合同模板规范 A"}, {"doc": "合同模板规范 B"}], "count": 2},
    },
    "get_weather": {
        "spec": {
            "name": "get_weather",
            "description": "只读查询天气（夹具）",
            "parameters": {
                "type": "object",
                "properties": {"city": {"type": "string", "description": "城市"}},
                "required": ["city"],
            },
            "read_only": True,
        },
        "arguments": {"city": "上海"},
        "result": {"city": "上海", "weather": "晴", "temperature_c": 26},
    },
    "slow_lookup": {
        "spec": {
            "name": "slow_lookup",
            "description": "只读查询（夹具，故意慢：用于触发执行超时）",
            "parameters": {
                "type": "object",
                "properties": {"q": {"type": "string"}},
                "required": ["q"],
            },
            "read_only": True,
        },
        "arguments": {"q": "全量对账"},
        "result": {"items": [], "count": 0},
        # 3000ms 远大于用例 timeout_seconds=2，必被掐断；断言里再校验实际耗时上限。
        "__delay_ms__": 3000,
    },
}

#: 用例期望里的比较运算（只允许这四种，避免表达式注入）。
COMPARISONS: tuple[str, ...] = ("==", ">=", "<=", ">")

#: 用例执行时工具的来源：
#:
#: - ``fixture``（默认）：Runtime 内置确定性夹具 —— **不依赖外部 MCP 可用性**；
#: - ``mcp``：真实 MCP 端点 —— 只有显式声明的用例才允许连外部工具面（会引入
#:   环境不确定性，所以必须是用例定义里的显式选择，而不是「部署里配了 MCP 就自动改道」）。
TOOL_BACKEND_FIXTURE = "fixture"
TOOL_BACKEND_MCP = "mcp"
TOOL_BACKENDS: tuple[str, ...] = (TOOL_BACKEND_FIXTURE, TOOL_BACKEND_MCP)

#: 用例快照必须固化的字段（Console 发起 Job 时写进 ``request_json.case``）。
#:
#: Runtime 的用例执行器会消费这里的每一个字段：少一个，真实下发路径上就会执行偏
#: （例如丢了 ``context`` → 短上下文用例永远判红；丢了 ``runner_overrides`` →
#: 断连恢复用例没有恢复预算）。新增用例字段必须同步这张表，并有回归断言固化
#: 「用例定义里的键 ⊆ 快照字段」。
CASE_SNAPSHOT_FIELDS: tuple[str, ...] = (
    "id",
    "name",
    "requirement",
    "description",
    "level",
    "mode",
    "scenario",
    "prompt",
    "tool_policy",
    "timeout_seconds",
    "tools",
    "expectations",
    "context",
    "runner_overrides",
    "tool_backend",
)


def case_snapshot(case: dict[str, Any]) -> dict[str, Any]:
    """用例 → 可固化进 Job 的快照（只拷语义字段，嵌套值深拷贝）。

    只拷贝 :data:`CASE_SNAPSHOT_FIELDS` 里的字段，避免把调用方塞进来的其它键
    一起落库；返回的副本与事实源完全解耦，用例库后续改版不影响历史 Job。
    """
    snapshot: dict[str, Any] = {}
    for field in CASE_SNAPSHOT_FIELDS:
        if field not in case:
            continue
        value = case[field]
        if field == "tools":
            snapshot[field] = [str(name) for name in value or []]
        elif isinstance(value, (dict, list)):
            snapshot[field] = json.loads(json.dumps(value, ensure_ascii=False))
        else:
            snapshot[field] = value
    return snapshot


def case_tool_backend(case: dict[str, Any]) -> str:
    """用例声明的工具来源（未声明 → 本地夹具；非法值直接报错，不静默降级）。"""
    backend = str(case.get("tool_backend") or TOOL_BACKEND_FIXTURE).strip()
    if backend not in TOOL_BACKENDS:
        raise ValueError(
            f"用例 {case.get('id')!r} 的 tool_backend 非法: {backend!r}（可选 {TOOL_BACKENDS}）"
        )
    return backend


PRESET_CASES: tuple[dict[str, Any], ...] = (
    {
        "id": "no_tool_qa",
        "name": "无工具问答",
        "requirement": "TEST-004",
        "description": "不下发任何工具 Schema：验证一次模型调用即给出可见答案，且不产生工具轮次。",
        "level": "agent_e2e",
        "mode": "direct",
        "prompt": "用一句话说明「配置基线」是什么。",
        "tool_policy": "read_only",
        "timeout_seconds": 20,
        "tools": [],
        "scenario": SCENARIO_TEXT,
        "expectations": [
            {"name": "state_equals", "value": "completed"},
            {"name": "answer_present"},
            {"name": "model_calls", "op": "==", "value": 1},
            {"name": "tool_rounds", "op": "==", "value": 0},
        ],
    },
    {
        "id": "single_mcp_read",
        "name": "单 MCP 只读工具",
        "requirement": "TEST-004",
        "description": "一个只读 MCP 工具：验证工具 Schema 下发、真实调用、结果回填与二轮作答。",
        "level": "agent_e2e",
        "mode": "fast_tool",
        "prompt": "检索合同模板相关政策，并给出一句话结论。",
        "tool_policy": "read_only",
        "timeout_seconds": 20,
        "tools": ["search_docs"],
        # 夹具用例：工具在 Runtime 内置只读夹具上执行（不依赖外部 MCP 可用性）。
        "tool_backend": TOOL_BACKEND_FIXTURE,
        "scenario": SCENARIO_TOOL_ONCE,
        "expectations": [
            {"name": "state_equals", "value": "completed"},
            {"name": "answer_present"},
            {"name": "model_calls", "op": "==", "value": 2},
            {"name": "tool_rounds", "op": "==", "value": 1},
            {"name": "tools_used_contains_all", "value": ["search_docs"]},
        ],
    },
    {
        "id": "parallel_read_mcp",
        "name": "并行只读 MCP",
        "requirement": "TEST-004",
        "description": "同一轮请求两个只读工具：验证并行批次执行（1 轮 2 个工具）而不是串行两轮。",
        "level": "agent_e2e",
        "mode": "fast_tool",
        "prompt": "同时检索合同模板并查询上海天气，然后综合给出一句话结论。",
        "tool_policy": "read_only",
        "timeout_seconds": 20,
        "tools": ["search_docs", "get_weather"],
        "tool_backend": TOOL_BACKEND_FIXTURE,
        "scenario": SCENARIO_PARALLEL_TOOLS,
        "expectations": [
            {"name": "state_equals", "value": "completed"},
            {"name": "answer_present"},
            {"name": "model_calls", "op": "==", "value": 2},
            # 关键断言：两个工具在**同一轮**内执行完（1 个工具轮次），不是两轮。
            {"name": "tool_rounds", "op": "==", "value": 1},
            {"name": "tools_used_contains_all", "value": ["search_docs", "get_weather"]},
            {"name": "tool_results_count", "op": ">=", "value": 2},
        ],
    },
    {
        "id": "tool_timeout",
        "name": "工具超时",
        "requirement": "TEST-004",
        "description": "慢工具（3000ms 夹具）配 2s 超时：验证执行被真正掐断、如实报超时、不谎报成功。",
        "level": "agent_e2e",
        "mode": "fast_tool",
        "prompt": "对全量单据做一次对账。",
        "tool_policy": "read_only",
        "timeout_seconds": 2,
        "tools": ["slow_lookup"],
        "tool_backend": TOOL_BACKEND_FIXTURE,
        "scenario": SCENARIO_SLOW_TOOL,
        "expectations": [
            {"name": "state_equals", "value": "timeout"},
            {"name": "user_message_contains", "value": "超时"},
            # 超时必须真的生效：整体耗时不得接近慢工具的 3000ms（留 1.5s 抖动余量）。
            {"name": "elapsed_within_ms", "value": 2500},
            {"name": "answer_absent"},
            {"name": "tools_used_count", "op": "==", "value": 0},
        ],
    },
    {
        "id": "bad_json",
        "name": "错误 JSON",
        "requirement": "TEST-004",
        "description": "模型流式响应不是合法 JSON：验证 Provider 解析错误被结构化上报，不崩溃也不谎报成功。",
        "level": "agent_e2e",
        "mode": "fast_tool",
        "prompt": "把这段配置整理成 JSON。",
        "tool_policy": "read_only",
        "timeout_seconds": 20,
        "tools": [],
        "scenario": SCENARIO_MALFORMED,
        "expectations": [
            {"name": "state_equals", "value": "failed"},
            {"name": "stop_reason_equals", "value": "provider_error"},
            {"name": "error_contains", "value": "JSON"},
            {"name": "answer_absent"},
            {"name": "model_calls", "op": "==", "value": 1},
        ],
    },
    {
        "id": "short_context",
        "name": "短上下文",
        "requirement": "TEST-004",
        "description": "4K 小窗口 + 超长历史：验证 Context Budget 裁剪真实生效（丢弃/截断有统计），最新问题仍被保留并作答。",
        "level": "agent_e2e",
        "mode": "direct",
        "prompt": "上面那些内容里，哪一条是当前窗口保留的？",
        "tool_policy": "read_only",
        "timeout_seconds": 20,
        "tools": [],
        "scenario": SCENARIO_TEXT,
        # 裁剪参数由 Runtime 用例执行器消费（不写进 TestCreate 的通用字段）。
        "context": {
            "window_tokens": 4096,
            "history_messages": 8,
            "pad_chars": 1200,
            "system_prompt_chars": 4000,
        },
        "expectations": [
            {"name": "state_equals", "value": "completed"},
            {"name": "answer_present"},
            {"name": "context_fitted"},
            {"name": "latest_message_kept"},
        ],
    },
    {
        "id": "disconnect_recovery",
        "name": "断连恢复",
        "requirement": "TEST-004",
        "description": "Provider 首次连接断开（httpx 连接错误）后恢复预算内重试：验证 recovery_calls 计数与最终可见答案。",
        "level": "agent_e2e",
        "mode": "fast_tool",
        "prompt": "在链路抖动后回答：系统是否恢复了？",
        "tool_policy": "read_only",
        "timeout_seconds": 20,
        "tools": [],
        "scenario": SCENARIO_DISCONNECT_ONCE,
        # fast_tool 的恢复预算本来默认 0；用例显式申请 1（MODE_LIMITS 上限内）。
        "runner_overrides": {"max_recovery_calls": 1},
        "expectations": [
            {"name": "state_equals", "value": "completed"},
            {"name": "answer_present"},
            {"name": "recovery_calls", "op": ">=", "value": 1},
            {"name": "stop_reason_equals", "value": "completed"},
        ],
    },
)

CASES_BY_ID: dict[str, dict[str, Any]] = {case["id"]: case for case in PRESET_CASES}


def list_cases() -> list[dict[str, Any]]:
    """全部预置用例（副本，调用方可随意修改，不影响事实源）。"""
    return [case_public(case) for case in PRESET_CASES]


def get_case(case_id: str) -> dict[str, Any] | None:
    case = CASES_BY_ID.get(str(case_id or "").strip())
    return dict(case) if case is not None else None


def case_tool_specs(case: dict[str, Any]) -> list[dict[str, Any]]:
    """用例引用的工具名 → 可下发/可预填的 ToolSpec 字典列表。"""
    specs: list[dict[str, Any]] = []
    for name in case.get("tools") or []:
        fixture = FIXTURE_TOOLS.get(str(name))
        if fixture is None:
            continue
        specs.append(dict(fixture["spec"]))
    return specs


def prefilled_request(case: dict[str, Any]) -> dict[str, Any]:
    """按用例预填 ``POST /runtimes/{id}/tests`` 的请求字段。

    只包含用户可覆盖的通用字段；``scenario`` / ``context`` / ``expectations`` 属于
    用例语义，由 Runtime 侧消费，不放进通用请求体（避免客户端改掉断言）。
    """
    return {
        "level": case["level"],
        "mode": case["mode"],
        "prompt": case["prompt"],
        "tool_policy": case["tool_policy"],
        "timeout_seconds": case["timeout_seconds"],
        "tools": case_tool_specs(case),
        "save_transcript": False,
    }


def case_public(case: dict[str, Any]) -> dict[str, Any]:
    """对外视图：预填参数 + 断言清单（前端据此展示「这条用例在验什么」）。"""
    return {
        "id": case["id"],
        "name": case["name"],
        "requirement": case.get("requirement", "TEST-004"),
        "description": case.get("description", ""),
        "level": case["level"],
        "scenario": case.get("scenario", SCENARIO_TEXT),
        # 工具来源由用例定义决定（fixture / mcp），不由部署环境决定 —— 前端据此展示
        # 「这条用例是否依赖真实 MCP」，执行结果里也会如实标 tool_source。
        "tool_backend": case_tool_backend(case),
        "request": prefilled_request(case),
        "expectations": [dict(item) for item in case.get("expectations") or []],
    }


__all__ = [
    "CASES_BY_ID",
    "CASE_SNAPSHOT_FIELDS",
    "COMPARISONS",
    "FIXTURE_TOOLS",
    "PRESET_CASES",
    "SCENARIOS",
    "TOOL_BACKENDS",
    "TOOL_BACKEND_FIXTURE",
    "TOOL_BACKEND_MCP",
    "case_public",
    "case_snapshot",
    "case_tool_backend",
    "case_tool_specs",
    "get_case",
    "list_cases",
    "prefilled_request",
]
