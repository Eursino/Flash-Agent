"""nanobot 兼容隔离层（A-01）。

约束（见 upstream/UPSTREAM.md）：
- 上游目录只读，所有适配都在本文件内完成；
- nanobot **惰性导入**：flash 模式不依赖 nanobot，native 模式才需要；
- 未安装 nanobot 时抛出 `RunnerUnavailable`，由 RunnerFactory 回退到 flash。

真实 native 路径使用的上游 API（锁定 Commit 607de63f）：
`nanobot.agent.runner.AgentRunner.run(AgentRunSpec(...))` → `AgentRunResult`
"""

from __future__ import annotations

import asyncio
import importlib.util
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from runtime.modes import resolve_policy
from runtime.types import (
    ExecutionMode,
    RunRequest,
    RunResult,
    StopReason,
    TerminationState,
    TraceMetrics,
)

NANOBOT_PACKAGE = "nanobot"
NANOBOT_LOCKED_COMMIT = "607de63fb417fb6cb51f4fb010243356b50e3f50"


class RunnerUnavailable(RuntimeError):
    """请求的 Runner 实现不可用（例如未安装 nanobot）。"""


def nanobot_available() -> bool:
    return importlib.util.find_spec(NANOBOT_PACKAGE) is not None


def nanobot_version() -> str | None:
    try:
        from importlib.metadata import version

        return version("nanobot-ai")
    except Exception:  # pragma: no cover - 依赖安装状态
        return None


def attach_call_observer(provider: Any, callback: Callable[[Any], None]) -> bool:
    """把计数回调挂到上游 Provider 的 LLM 调用观察者（base.py:477）。

    这是 native 模式下唯一可信的物理请求计数点：上游会在每次真实请求后回调一次，
    包含内部重试与流重建。
    """
    setter = getattr(provider, "set_llm_call_observer", None)
    if callable(setter):
        setter(callback)
        return True
    return False


@dataclass(slots=True)
class NativeCounters:
    physical_calls: int = 0

    def observe(self, _record: Any) -> None:
        self.physical_calls += 1


def _map_stop_reason(raw: str | None) -> tuple[TerminationState, StopReason]:
    """上游 stop_reason 映射。

    上游没有 `budget_exhausted`（见 compat_matrix §9 R-7），
    `max_iterations` 表示「未完成」，必须映射为 incomplete。
    """
    value = (raw or "completed").lower()
    if value == "completed":
        return TerminationState.COMPLETED, StopReason.COMPLETED
    if value == "max_iterations":
        return TerminationState.INCOMPLETE, StopReason.BUDGET_EXHAUSTED
    if value == "cancelled":
        return TerminationState.CANCELLED, StopReason.CANCELLED
    if value == "error":
        return TerminationState.FAILED, StopReason.PROVIDER_ERROR
    return TerminationState.INCOMPLETE, StopReason.MAX_ITERATIONS


def _tool_schemas(request: RunRequest) -> list[dict[str, Any]] | None:
    policy = resolve_policy(request.mode)
    if not policy.allow_tools:
        return None
    return [spec.to_openai() for spec in request.tool_specs] or None


class NativeRunnerAdapter:
    """把 nanobot 的 AgentRunner 适配为 FlashAgent 的 Runner 协议。"""

    engine = "native"

    def __init__(
        self,
        *,
        provider: Any = None,
        model: str = "native-model",
        context_window_tokens: int = 32768,
        agent_runner: Any = None,
        spec_builder: Callable[[RunRequest, Any], Any] | None = None,
        tool_registry: Any = None,
        tools_protected: bool = False,
        hooks: list[Any] | None = None,
        max_tool_result_chars: int = 8192,
    ) -> None:
        self.provider = provider
        self.model = model
        self.context_window_tokens = context_window_tokens
        self._agent_runner = agent_runner
        self._spec_builder = spec_builder
        self.tool_registry = tool_registry
        #: MAJOR-1：native 的工具面只有在**接入同一份 tool_executor**（Guarded +
        #: DryRun 包装）时才允许执行。裸 registry 一旦被执行，就绕开了 DryRun mock
        #: 与效果账本 —— 因此 ``tools_protected=False`` 时一律拒绝执行。
        self.tools_protected = bool(tools_protected)
        self.hooks = hooks or []
        self.max_tool_result_chars = max_tool_result_chars

    # --- 工具面可用性（MAJOR-1） ---
    def tools_supported(self) -> bool:
        """native 是否能以「受保护的工具面」参与执行（当前实现恒为 False）。"""
        return self.tool_registry is not None and self.tools_protected

    def _require_protected_tools(self, request: RunRequest) -> None:
        """执行前闸门：请求带工具面时，没有受保护执行器就如实降级（不进入上游）。

        上游 ``AgentRunSpec`` 要求 ``tools`` 是 ToolRegistry（无工具也要非空注册表），
        所以「native 适配器未接 tool_executor」时它不是「无工具可跑」，而是结构不可用。

        判据是**请求是否真的要执行工具**（``request.tool_specs``）：

        - 不带工具（纯文本任务）→ 没有可被绕开的工具面，照常执行（native 仍应能给出
          自己的成绩，而不是被结构性禁用）；
        - 带工具 → 必须走与 ``/v1/execute`` 同一份 ``tool_executor``（``tools_protected``），
          否则抛 ``RunnerUnavailable``：``/v1/compare`` 如实报 ``available=false`` + 原因，
          ``/v1/execute`` 按既有策略回退 flash —— 两条路都不绕保护执行。
        """
        if self.tool_registry is None:
            # 上游要求非空注册表：没有就不是"无工具可跑"，而是结构不可用。
            raise RunnerUnavailable(
                "native 适配器未接入工具执行器（DryRun/效果账本保护），"
                f"native 结构不可用（tools={len(request.tool_specs)}）"
            )
        if request.tool_specs and not self.tools_protected:
            raise RunnerUnavailable(
                "native 工具注册表未经 DryRun/效果账本包装，拒绝执行"
                "（不得绕开写保护：必须与 /v1/execute 共用同一份 tool_executor）"
            )

    # --- 构造上游对象 ---
    def _build(self) -> tuple[Any, Any]:
        if self._agent_runner is not None:
            return self._agent_runner, self._spec_builder

        if not nanobot_available():
            raise RunnerUnavailable(
                f"nanobot 未安装（锁定 Commit {NANOBOT_LOCKED_COMMIT}），native 模式不可用"
            )
        # 惰性导入：只有 native 模式才会走到这里
        from nanobot.agent.runner import AgentRunner, AgentRunSpec  # type: ignore[import-not-found]
        from nanobot.utils.llm_runtime import LLMRuntime  # type: ignore[import-not-found]

        runtime = LLMRuntime.capture(
            self.provider,
            self.model,
            context_window_tokens=self.context_window_tokens,
        )
        runner = AgentRunner()

        class _NoOpConsolidator:
            """上游要求 consolidate_history 必填（compat_matrix R-3）。"""

            async def __call__(self, *_args: Any, **_kwargs: Any) -> Any:  # pragma: no cover
                return None

        def build_spec(request: RunRequest, captured_runtime: Any) -> Any:
            return AgentRunSpec(
                initial_messages=request.messages,
                tools=self.tool_registry,
                runtime=captured_runtime,
                max_iterations=resolve_policy(request.mode).max_model_calls,
                max_tool_result_chars=self.max_tool_result_chars,
                hook=self.hooks[0] if self.hooks else None,
                # 上游默认 True 会多发一次收尾请求，破坏严格计数（R-2）
                finalize_on_max_iterations=False,
                provider_retry_mode="standard",
                consolidate_history=_NoOpConsolidator(),
            )

        self._runtime = runtime
        return runner, (lambda request, _rt=None: build_spec(request, runtime))

    async def run(self, request: RunRequest) -> RunResult:
        # MAJOR-1：先过保护闸门。注入的假 runner（测试替身）不在此列 —— 它不承担
        # 工具执行，真实上游路径才需要「受保护工具面」。
        if self._agent_runner is None:
            self._require_protected_tools(request)
        runner, spec_builder = self._build()

        if spec_builder is None:
            raise RunnerUnavailable("native 模式缺少 AgentRunSpec 构造器")

        counters = NativeCounters()
        observed = attach_call_observer(self.provider, counters.observe) if self.provider else False
        spec = spec_builder(request)

        policy = resolve_policy(request.mode)
        started = asyncio.get_running_loop().time()
        raw_result = await runner.run(spec)
        total_ms = int((asyncio.get_running_loop().time() - started) * 1000)

        raw_stop = getattr(raw_result, "stop_reason", "completed")
        state, stop_reason = _map_stop_reason(raw_stop)
        final_content = getattr(raw_result, "final_content", None)
        if state is TerminationState.COMPLETED and not (final_content or "").strip():
            state, stop_reason = TerminationState.INCOMPLETE, StopReason.MAX_ITERATIONS

        usage = getattr(raw_result, "usage", None)
        usage_count = len(getattr(raw_result, "round_usages", []) or [])
        model_calls = counters.physical_calls if observed and counters.physical_calls else usage_count
        if model_calls == 0:
            model_calls = 1
        if model_calls > policy.max_model_calls:
            # 上游内部恢复请求导致越界：如实报告 incomplete，不伪装成功
            state, stop_reason = (
                TerminationState.INCOMPLETE,
                StopReason.BUDGET_EXHAUSTED,
            )

        trace = TraceMetrics(
            ttft_ms=getattr(usage, "ttft_ms", None),
            total_ms=total_ms,
            model_calls=model_calls,
            tool_rounds=len(getattr(raw_result, "tool_events", []) or []),
            prompt_tokens=getattr(usage, "prompt_tokens", 0) or 0,
            completion_tokens=getattr(usage, "completion_tokens", 0) or 0,
        )
        return RunResult(
            state=state,
            stop_reason=stop_reason,
            final_content=final_content,
            messages=list(getattr(raw_result, "messages", request.messages)),
            mode=request.mode,
            trace=trace,
            budget=_budget_snapshot(policy, model_calls),
            tools_used=list(getattr(raw_result, "tools_used", []) or []),
            error=getattr(raw_result, "error", None),
            user_message="" if state is TerminationState.COMPLETED else "原生 Runner 未完成任务。",
            engine=self.engine,
            metadata={
                "native_commit": NANOBOT_LOCKED_COMMIT,
                "raw_stop_reason": raw_stop,
                "physical_calls_observed": counters.physical_calls,
                "observer_attached": observed,
            },
        )


def _budget_snapshot(policy, model_calls: int):  # noqa: ANN001
    from runtime.types import BudgetSnapshot

    return BudgetSnapshot(
        model_calls_used=model_calls,
        model_calls_limit=policy.max_model_calls,
        tool_rounds_used=0,
        tool_rounds_limit=policy.max_tool_rounds,
        recovery_calls_used=0,
        recovery_calls_limit=policy.max_recovery_calls,
    )
