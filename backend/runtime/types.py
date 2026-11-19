"""Runtime 领域类型：执行模式、终止状态、请求/结果。

终止状态与需求 FR-006 对齐：预算耗尽必须返回 `incomplete/budget_exhausted`，
禁止把「没有完成」报告成 `completed`。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class ExecutionMode(str, Enum):
    DIRECT = "direct"
    FAST_TOOL = "fast_tool"
    COMPLEX = "complex"


class TerminationState(str, Enum):
    COMPLETED = "completed"
    INCOMPLETE = "incomplete"  # 未完成（预算/轮次耗尽）
    FAILED = "failed"          # Provider/工具/内部错误
    CANCELLED = "cancelled"
    TIMEOUT = "timeout"


class StopReason(str, Enum):
    COMPLETED = "completed"
    BUDGET_EXHAUSTED = "budget_exhausted"        # 模型调用预算
    TOOL_BUDGET_EXHAUSTED = "tool_budget_exhausted"
    RECOVERY_EXHAUSTED = "recovery_exhausted"
    MAX_ITERATIONS = "max_iterations"
    PROVIDER_ERROR = "provider_error"
    TOOL_ERROR = "tool_error"
    CANCELLED = "cancelled"
    TIMEOUT = "timeout"
    INTERNAL_ERROR = "internal_error"


class BudgetKind(str, Enum):
    MODEL_CALLS = "model_calls"
    TOOL_ROUNDS = "tool_rounds"
    RECOVERY_CALLS = "recovery_calls"


@dataclass(slots=True)
class ToolSpec:
    """下发给模型的工具定义（OpenAI function 格式）+ 元数据。"""

    name: str
    description: str = ""
    parameters: dict[str, Any] = field(default_factory=dict)
    read_only: bool = True
    server: str = "local"

    def to_openai(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters or {"type": "object", "properties": {}},
            },
        }


@dataclass(slots=True)
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)
    raw_arguments: str | None = None


@dataclass(slots=True)
class ToolResult:
    call_id: str
    name: str
    content: str
    is_error: bool = False
    error_code: str | None = None
    elapsed_ms: int = 0


@dataclass(slots=True)
class Usage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    estimated: bool = False


@dataclass(slots=True)
class ModelCallRequest:
    messages: list[dict[str, Any]]
    tools: list[dict[str, Any]] | None = None
    tool_choice: str | dict[str, Any] | None = None
    model: str | None = None
    temperature: float = 0.2
    max_tokens: int = 1024
    stream: bool = True


@dataclass(slots=True)
class ModelCallResponse:
    content: str | None = None
    reasoning_content: str | None = None
    tool_calls: list[ToolCall] = field(default_factory=list)
    finish_reason: str = "stop"
    usage: Usage = field(default_factory=Usage)
    ttft_ms: int | None = None
    model: str = ""


@dataclass(slots=True)
class TraceMetrics:
    """需求 §10.1 指标口径。"""

    ttft_ms: int | None = None            # 请求 → 首个流 token（可能为 Thinking）
    ttfv_ms: int | None = None            # 请求 → 首个「用户可见答案」token
    first_visible_answer_ms: int | None = None  # run 开始 → 首个可见答案（§10.1）
    total_ms: int = 0
    model_calls: int = 0
    tool_rounds: int = 0
    tool_exec_ms: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    usage_estimated: bool = False
    # 恢复类调用（重试、流重建、空响应恢复），独立于主预算
    recovery_calls: int = 0
    stream_segments: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "ttft_ms": self.ttft_ms,
            "ttfv_ms": self.ttfv_ms,
            "first_visible_answer_ms": self.first_visible_answer_ms,
            "total_ms": self.total_ms,
            "model_calls": self.model_calls,
            "tool_rounds": self.tool_rounds,
            "tool_exec_ms": self.tool_exec_ms,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "usage_estimated": self.usage_estimated,
            "recovery_calls": self.recovery_calls,
            "stream_segments": self.stream_segments,
        }


@dataclass(slots=True)
class BudgetSnapshot:
    model_calls_used: int = 0
    model_calls_limit: int = 0
    tool_rounds_used: int = 0
    tool_rounds_limit: int = 0
    recovery_calls_used: int = 0
    recovery_calls_limit: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "model_calls_used": self.model_calls_used,
            "model_calls_limit": self.model_calls_limit,
            "tool_rounds_used": self.tool_rounds_used,
            "tool_rounds_limit": self.tool_rounds_limit,
            "recovery_calls_used": self.recovery_calls_used,
            "recovery_calls_limit": self.recovery_calls_limit,
        }


@dataclass(slots=True)
class RunRequest:
    messages: list[dict[str, Any]]
    mode: ExecutionMode = ExecutionMode.FAST_TOOL
    tool_specs: list[ToolSpec] = field(default_factory=list)
    max_model_calls: int | None = None
    max_tool_rounds: int | None = None
    max_recovery_calls: int | None = None
    temperature: float = 0.2
    max_tokens: int = 1024
    stream: bool = True
    timeout_seconds: float = 60.0
    session_key: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class RunResult:
    state: TerminationState
    stop_reason: StopReason
    final_content: str | None
    messages: list[dict[str, Any]]
    mode: ExecutionMode
    trace: TraceMetrics
    budget: BudgetSnapshot
    tools_used: list[str] = field(default_factory=list)
    tool_results: list[ToolResult] = field(default_factory=list)
    error: str | None = None
    user_message: str = ""
    engine: str = "flash"
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def succeeded(self) -> bool:
        return self.state is TerminationState.COMPLETED

    def as_dict(self) -> dict[str, Any]:
        """结构化结果（写入 fa_test_runs.metrics_json / result_json）。"""
        return {
            "state": self.state.value,
            "stop_reason": self.stop_reason.value,
            "final_content": self.final_content,
            "mode": self.mode.value,
            "engine": self.engine,
            "succeeded": self.succeeded,
            "trace": self.trace.as_dict(),
            "budget": self.budget.as_dict(),
            "tools_used": list(self.tools_used),
            "tool_results": [
                {
                    "call_id": r.call_id,
                    "name": r.name,
                    "is_error": r.is_error,
                    "error_code": r.error_code,
                    "elapsed_ms": r.elapsed_ms,
                }
                for r in self.tool_results
            ],
            "error": self.error,
            "user_message": self.user_message,
            "metadata": self.metadata,
        }
