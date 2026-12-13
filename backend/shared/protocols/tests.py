"""测试分级 L1~L4（TEST-001~003）。

- L1 ``health``：Runtime 自检（配置已加载、provider 已配置、控制通道状态）；
- L2 ``provider``：向（Mock）OpenAI 兼容端点发一次最小 direct 请求；
- L3 ``mcp``：Mock MCP 的 initialize + tools/list（只读），不下发写工具；
- L4 ``agent_e2e``：真实 flash 内核跑一轮（fast_tool），统计实际 model_calls/tool_rounds。

所有等级都在**独立 test_session_id** 中执行，不读写生产 Session（TEST-001）。
"""

from __future__ import annotations

from enum import Enum
from typing import Any


class TestLevel(str, Enum):
    HEALTH = "health"          # L1
    PROVIDER = "provider"      # L2
    MCP = "mcp"                # L3
    AGENT_E2E = "agent_e2e"    # L4
    RELEASE_SMOKE = "release_smoke"  # L4 的发布冒烟（同 agent_e2e，多组断言）


TEST_LEVELS: tuple[str, ...] = tuple(level.value for level in TestLevel)

LEVEL_LABELS: dict[str, str] = {
    TestLevel.HEALTH.value: "L1 健康检查",
    TestLevel.PROVIDER.value: "L2 Provider 连通",
    TestLevel.MCP.value: "L3 MCP 工具发现",
    TestLevel.AGENT_E2E.value: "L4 Agent 端到端",
    TestLevel.RELEASE_SMOKE.value: "L4 发布冒烟",
}

#: 写工具策略：测试默认 mock，禁止真实副作用（TEST-002）
TOOL_POLICY_MOCK_WRITE = "mock_write_tools"
TOOL_POLICY_READ_ONLY = "read_only"
TOOL_POLICIES: tuple[str, ...] = (TOOL_POLICY_MOCK_WRITE, TOOL_POLICY_READ_ONLY)

#: FR-013：可对比的 Runner 引擎（与 ``runtime.runner_factory.VALID_ENGINES`` 同源语义）。
#: 这里是 Console↔Runtime 的请求契约，不要在两端各写一份字面量。
COMPARABLE_ENGINES: tuple[str, ...] = ("flash", "native")

#: FA-03：测试请求可选执行口径；``runtime_equivalent`` 必须使用 Runtime 已应用配置快照。
EXECUTION_PROFILES: tuple[str, ...] = ("runtime_equivalent", "explicit")
RUNTIME_EQUIVALENT_CAPABILITY = "test_execution_profile"
SYNTHETIC_HISTORY_MAX_MESSAGES = 20
SYNTHETIC_HISTORY_MAX_CONTENT = 4000


def normalize_synthetic_history(history: Any) -> list[dict[str, str]]:
    """Validate and canonicalize synthetic chat history from untrusted callers."""
    if not isinstance(history, list):
        raise ValueError("synthetic_history 必须是数组")
    if len(history) > SYNTHETIC_HISTORY_MAX_MESSAGES:
        raise ValueError(
            f"synthetic_history 最多 {SYNTHETIC_HISTORY_MAX_MESSAGES} 条"
        )
    normalized: list[dict[str, str]] = []
    for index, item in enumerate(history):
        if not isinstance(item, dict):
            raise ValueError(f"synthetic_history[{index}] 必须是对象")
        role = item.get("role")
        content = item.get("content")
        if not isinstance(role, str) or role not in ("user", "assistant"):
            raise ValueError(
                f"synthetic_history[{index}].role 只能是 user/assistant"
            )
        if not isinstance(content, str):
            raise ValueError(f"synthetic_history[{index}].content 必须是字符串")
        if len(content) > SYNTHETIC_HISTORY_MAX_CONTENT:
            raise ValueError(
                f"synthetic_history[{index}].content 最多 "
                f"{SYNTHETIC_HISTORY_MAX_CONTENT} 字符"
            )
        normalized.append({"role": role, "content": content})
    return normalized


def test_session_id(*, runtime_id: str, run_id: str) -> str:
    """隔离的测试会话标识；绝不与生产 session_key 相交。"""
    return f"test:{runtime_id}:{run_id}"
