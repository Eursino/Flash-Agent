"""Runtime 领域类型：执行模式、终止状态、请求/结果。

终止状态与需求 FR-006 对齐：预算耗尽必须返回 `incomplete/budget_exhausted`，
禁止把「没有完成」报告成 `completed`。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from runtime.task_result import evaluate_task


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
    OUTPUT_TRUNCATED = "output_truncated"
    STREAM_INCOMPLETE = "stream_incomplete"
    INVALID_TOOL_ARGUMENTS = "invalid_tool_arguments"
    #: 模型请求了「业务写/高危」工具：本次执行在调用 MCP **之前**挂起，等待人工审批
    #: （AUD-001/003：审批必须挡在真实副作用之前，而不是事后再补一个状态）。
    APPROVAL_REQUIRED = "approval_required"
    #: 模型把工具调用写成 ``content`` 文本（DSML / ``<tool_call>`` / ``<local_exec>``）
    #: 但无法安全解析、工具未声明/未授权，或当前阶段禁止工具 —— 本次执行**未完成**。
    #: 绝不能把这种文本当最终答复报 ``COMPLETED``（诊断 §9.2：无回执也无卡片的帮凶）。
    UNRESOLVED_TOOL_INTENT = "unresolved_tool_intent"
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
    #: MCP ``_meta.risk_level``（read_only/business_write/privileged）。空串表示
    #: 服务端未声明，由 :attr:`effective_risk_level` 按 ``read_only`` fail-closed 推导。
    risk_level: str = ""
    #: 只读**证据**（三态，审查 BLOCKER-R2-1）：
    #:
    #: - ``True`` / ``False``：该来源**明确表态**（MCP 给了 ``readOnlyHint``
    #:   / ``_meta.read_only``，或这是本仓自己的内置工具注册表）；
    #: - ``None``（默认）：该来源**没表态** —— 不参与写/只读投票。
    #:
    #: 缺省 ``read_only=True`` 只是「Schema 渲染用的兜底值」，**不是证据**：
    #: 旧实现让缺省值参与投票，于是 MCP 不返回注解时整个工具目录被当成只读，
    #: Dry Run 变成「全真实执行」。判定口径见
    #: :func:`runtime.tool_runtime.classify_tool_semantics`。
    read_only_evidence: bool | None = None
    #: FR-012 去重口径：参与「业务意图键」的参数子集（``None`` = 全部参数的规范化
    #: 摘要，即现状）。工具参数里有易变字段（时间戳/请求 id）时可只取业务主键，
    #: 让「同一业务意图」换参数外壳也能命中同一条账本记录。
    idempotency_fields: tuple[str, ...] | None = None
    #: FR-012 去重开关：``False`` 表示该工具的重复调用**不合并**（账本键带上
    #: ``call id``）。用于「同一会话同一参数确实是两次合法写」的工具；崩溃/超时
    #: 的未知效果保护仍然生效（账本照记，只是不做意图回放）。
    dedupe: bool = True

    @property
    def effective_risk_level(self) -> str:
        """归一后的风险级（需求 §2.4 工具分级；缺失字段按写工具处理）。"""
        from runtime.approvals import normalize_risk_level

        return normalize_risk_level(self.risk_level, read_only=self.read_only)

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
    finish_reason: str | None = "stop"
    stream_incomplete: bool = False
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
    #: 已获人工批准的待审批工具调用（审批通过后的重放；Runtime 内部按原 call_id 执行
    #: 并把结果回填给模型，AUD-001 闭环）。结构见 ``runtime.approvals.pending_tool_payload``。
    approved_tool_calls: list[dict[str, Any]] = field(default_factory=list)
    #: 本次执行是否已拿到写授权（批准后重放 / 通道关闭审批）：为 True 时不再挂起。
    write_authorized: bool = False
    #: **服务端权威风险注册表**（工具名 → 风险级），由 Runtime 在裁剪上下文预算**之前**
    #: 构造（内置工具表 + MCP 存储 ``risk_level`` + 调用方声明），供审批门控使用。
    #: MAJOR-N2：``tool_specs`` 只决定模型可见 Schema（可能被预算裁掉），风险判定
    #: 只看这份注册表；两者都没有的工具按 ``privileged`` fail-closed。
    tool_risk_registry: dict[str, str] = field(default_factory=dict)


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
    #: 因风险级而挂起、等待人工审批的工具调用（空 = 本次没有待审批动作）。
    pending_tool_calls: list[dict[str, Any]] = field(default_factory=list)
    #: 最后一次模型请求的原始结束原因；未收到结束帧时为 None。
    model_finish_reason: str | None = None

    @property
    def succeeded(self) -> bool:
        return self.state is TerminationState.COMPLETED

    @property
    def approval_required(self) -> bool:
        return bool(self.pending_tool_calls) or self.stop_reason is StopReason.APPROVAL_REQUIRED

    def as_dict(self) -> dict[str, Any]:
        """结构化结果（写入 fa_test_runs.metrics_json / result_json）。"""
        return {
            "state": self.state.value,
            "stop_reason": self.stop_reason.value,
            "model_finish_reason": self.model_finish_reason,
            # FA-05: direct conversations without a bound assertion remain unverified.
            **evaluate_task(self, assertion=(self.metadata or {}).get("business_assertion")),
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
            "approval_required": self.approval_required,
            "pending_tool_calls": [dict(item) for item in self.pending_tool_calls],
        }
