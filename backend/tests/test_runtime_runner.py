"""EPIC A 验收测试：执行模式、预算、终止状态、ToolSelector、Trace、native 回退。"""

from __future__ import annotations

import json
from typing import Any

import pytest

from runtime.budget import BudgetExhausted, StrictModelBudget
from runtime.compat.nanobot_adapter import (
    NativeRunnerAdapter,
    RunnerUnavailable,
    nanobot_available,
)
from runtime.flash_runner import FlashRunner, MappingToolExecutor
from runtime.modes import ModePolicyError, resolve_policy
from runtime.provider import ProviderError, ScriptedProvider
from runtime.runner_factory import RunnerFactory
from runtime.tool_selector import ToolSelector
from runtime.trace import TraceRecorder
from runtime.types import (
    BudgetKind,
    ExecutionMode,
    ModelCallResponse,
    RunRequest,
    StopReason,
    TerminationState,
    ToolCall,
    ToolSpec,
    Usage,
)


def text_response(text: str, **kwargs: Any) -> ModelCallResponse:
    return ModelCallResponse(content=text, usage=Usage(prompt_tokens=10, completion_tokens=5),
                             **kwargs)


def tool_response(name: str = "search_docs", args: dict | None = None) -> ModelCallResponse:
    return ModelCallResponse(
        content=None,
        tool_calls=[ToolCall(id=f"call_{name}", name=name, arguments=args or {"q": "x"})],
        finish_reason="tool_calls",
    )


SEARCH = ToolSpec(
    name="search_docs",
    description="搜索文档（只读）",
    parameters={"type": "object", "properties": {"q": {"type": "string"}}},
    read_only=True,
)
WRITE = ToolSpec(
    name="create_ticket",
    description="创建工单（写）",
    parameters={"type": "object", "properties": {"title": {"type": "string"}}},
    read_only=False,
)


def make_executor(record: list[str] | None = None) -> MappingToolExecutor:
    def search(args: dict) -> str:
        if record is not None:
            record.append(f"search:{args.get('q')}")
        return json.dumps({"hits": 2, "query": args.get("q")})

    def create(args: dict) -> str:
        if record is not None:
            record.append(f"create:{args.get('title')}")
        return json.dumps({"ticket_id": "T-1"})

    return MappingToolExecutor({"search_docs": search, "create_ticket": create})


# --- FR-004 direct ---
async def test_direct_mode_is_exactly_one_call_without_tools() -> None:
    provider = ScriptedProvider([text_response("答案")])
    runner = FlashRunner(provider, tool_executor=make_executor())
    request = RunRequest(
        messages=[{"role": "user", "content": "你好"}],
        mode=ExecutionMode.DIRECT,
        tool_specs=[SEARCH],
    )
    result = await runner.run(request)

    assert result.state is TerminationState.COMPLETED
    assert result.stop_reason is StopReason.COMPLETED
    assert result.final_content == "答案"
    assert len(provider.requests) == 1
    assert result.trace.model_calls == 1
    assert result.trace.tool_rounds == 0
    # 不下发工具 Schema 且 tool_choice=none
    assert provider.requests[0].tools is None
    assert provider.requests[0].tool_choice == "none"


async def test_direct_mode_never_executes_tools_even_if_model_asks() -> None:
    executed: list[str] = []
    provider = ScriptedProvider([tool_response(), text_response("不该发生")])
    runner = FlashRunner(provider, tool_executor=make_executor(executed))
    result = await runner.run(
        RunRequest(messages=[{"role": "user", "content": "hi"}], mode=ExecutionMode.DIRECT,
                   tool_specs=[SEARCH])
    )
    assert executed == []
    assert result.state is TerminationState.INCOMPLETE
    assert result.trace.model_calls == 1


# --- FR-005 fast_tool ---
async def test_fast_tool_single_batch_and_second_round_forbids_tools() -> None:
    executed: list[str] = []
    provider = ScriptedProvider([tool_response(), text_response("最终答案")])
    runner = FlashRunner(provider, tool_executor=make_executor(executed))

    result = await runner.run(
        RunRequest(
            messages=[{"role": "user", "content": "查一下"}],
            mode=ExecutionMode.FAST_TOOL,
            tool_specs=[SEARCH, WRITE],
        )
    )

    assert result.state is TerminationState.COMPLETED
    assert result.final_content == "最终答案"
    assert executed == ["search:x"]
    assert len(provider.requests) == 2
    assert result.trace.model_calls == 2
    assert result.trace.tool_rounds == 1

    first, second = provider.requests
    assert first.tools is not None and len(first.tools) == 2
    assert first.tool_choice == "auto"
    # 第二轮：禁止新工具
    assert second.tools is None
    assert second.tool_choice == "none"
    # 工具结果已回填
    assert any(m["role"] == "tool" and m["name"] == "search_docs" for m in second.messages)


async def test_fast_tool_plain_answer_uses_one_call() -> None:
    provider = ScriptedProvider([text_response("直接回答")])
    runner = FlashRunner(provider, tool_executor=make_executor())
    result = await runner.run(
        RunRequest(messages=[{"role": "user", "content": "hi"}], mode=ExecutionMode.FAST_TOOL,
                   tool_specs=[SEARCH])
    )
    assert result.state is TerminationState.COMPLETED
    assert len(provider.requests) == 1
    assert result.trace.model_calls == 1


async def test_fast_tool_model_requesting_tools_in_second_round_is_incomplete() -> None:
    provider = ScriptedProvider([tool_response(), tool_response("create_ticket")])
    executed: list[str] = []
    runner = FlashRunner(provider, tool_executor=make_executor(executed))
    result = await runner.run(
        RunRequest(messages=[{"role": "user", "content": "x"}], mode=ExecutionMode.FAST_TOOL,
                   tool_specs=[SEARCH, WRITE])
    )
    assert result.state is TerminationState.INCOMPLETE
    assert result.stop_reason is StopReason.MAX_ITERATIONS
    assert executed == ["search:x"]  # 第二轮没有执行任何工具
    assert len(provider.requests) == 2


# --- FR-006 预算耗尽 ---
async def test_model_call_budget_exhaustion_returns_incomplete() -> None:
    provider = ScriptedProvider([tool_response(), tool_response(), tool_response()])
    runner = FlashRunner(provider, tool_executor=make_executor())
    result = await runner.run(
        RunRequest(
            messages=[{"role": "user", "content": "loop"}],
            mode=ExecutionMode.COMPLEX,
            tool_specs=[SEARCH],
            max_model_calls=2,
            max_tool_rounds=4,
        )
    )
    assert result.state is TerminationState.INCOMPLETE
    assert result.stop_reason is StopReason.BUDGET_EXHAUSTED
    assert result.trace.model_calls == 2
    assert len(provider.requests) == 2
    assert result.succeeded is False
    assert "预算" in result.user_message
    assert result.budget.model_calls_used == 2


async def test_tool_round_budget_exhaustion_returns_incomplete() -> None:
    provider = ScriptedProvider([tool_response(), tool_response()])
    runner = FlashRunner(provider, tool_executor=make_executor())
    result = await runner.run(
        RunRequest(
            messages=[{"role": "user", "content": "tools"}],
            mode=ExecutionMode.COMPLEX,
            tool_specs=[SEARCH],
            max_tool_rounds=1,
        )
    )
    assert result.state is TerminationState.INCOMPLETE
    assert result.stop_reason is StopReason.TOOL_BUDGET_EXHAUSTED
    assert result.trace.tool_rounds == 1


async def test_fast_tool_cannot_exceed_two_calls_even_with_override() -> None:
    provider = ScriptedProvider([tool_response(), tool_response(), tool_response()])
    runner = FlashRunner(provider, tool_executor=make_executor())
    result = await runner.run(
        RunRequest(
            messages=[{"role": "user", "content": "x"}],
            mode=ExecutionMode.FAST_TOOL,
            tool_specs=[SEARCH],
            max_model_calls=10,  # 试图用配置绕过
            max_tool_rounds=10,
        )
    )
    assert result.trace.model_calls <= 2
    assert len(provider.requests) <= 2
    assert result.state is TerminationState.INCOMPLETE


# --- Provider 错误与恢复预算 ---
async def test_provider_error_in_direct_mode_fails_without_retry() -> None:
    provider = ScriptedProvider([ProviderError("boom", kind="timeout")])
    runner = FlashRunner(provider)
    result = await runner.run(
        RunRequest(messages=[{"role": "user", "content": "x"}], mode=ExecutionMode.DIRECT)
    )
    assert result.state is TerminationState.FAILED
    assert result.stop_reason is StopReason.PROVIDER_ERROR
    assert len(provider.requests) == 1
    assert result.trace.model_calls == 1


async def test_complex_mode_uses_recovery_budget_for_transient_error() -> None:
    provider = ScriptedProvider([ProviderError("timeout", kind="timeout"), text_response("恢复成功")])
    runner = FlashRunner(provider)
    result = await runner.run(
        RunRequest(messages=[{"role": "user", "content": "x"}], mode=ExecutionMode.COMPLEX)
    )
    assert result.state is TerminationState.COMPLETED
    assert result.final_content == "恢复成功"
    assert len(provider.requests) == 2
    assert result.trace.model_calls == 2
    assert result.trace.recovery_calls == 1


async def test_fast_tool_default_recovery_budget_is_zero() -> None:
    provider = ScriptedProvider([ProviderError("timeout", kind="timeout"), text_response("不该发生")])
    runner = FlashRunner(provider)
    result = await runner.run(
        RunRequest(messages=[{"role": "user", "content": "x"}], mode=ExecutionMode.FAST_TOOL)
    )
    assert result.state is TerminationState.FAILED
    assert len(provider.requests) == 1
    assert resolve_policy(ExecutionMode.FAST_TOOL).max_recovery_calls == 0


async def test_empty_response_uses_recovery_only_when_configured() -> None:
    # fast_tool 默认恢复预算 0 → 空响应直接 incomplete
    provider = ScriptedProvider([ModelCallResponse(content="")])
    runner = FlashRunner(provider)
    result = await runner.run(
        RunRequest(messages=[{"role": "user", "content": "x"}], mode=ExecutionMode.FAST_TOOL)
    )
    assert result.state is TerminationState.INCOMPLETE
    assert len(provider.requests) == 1

    # complex 允许 1 次恢复 → 第二次拿到内容
    provider2 = ScriptedProvider([ModelCallResponse(content=""), text_response("补答")])
    runner2 = FlashRunner(provider2)
    result2 = await runner2.run(
        RunRequest(messages=[{"role": "user", "content": "x"}], mode=ExecutionMode.COMPLEX)
    )
    assert result2.state is TerminationState.COMPLETED
    assert len(provider2.requests) == 2


# --- 预算对象单元测试 ---
def test_budget_never_exceeds_and_tracks_recovery_separately() -> None:
    budget = StrictModelBudget(max_model_calls=2, max_tool_rounds=1, max_recovery_calls=0)
    budget.reserve_model_call()
    budget.reserve_model_call()
    with pytest.raises(BudgetExhausted) as exc:
        budget.reserve_model_call()
    assert exc.value.kind is BudgetKind.MODEL_CALLS

    with pytest.raises(BudgetExhausted) as recovery_exc:
        StrictModelBudget(max_model_calls=5, max_tool_rounds=1,
                          max_recovery_calls=0).reserve_model_call(recovery=True)
    assert recovery_exc.value.kind is BudgetKind.RECOVERY_CALLS

    budget.start_tool_round()
    with pytest.raises(BudgetExhausted):
        budget.start_tool_round()


def test_budget_release_only_when_request_not_sent() -> None:
    budget = StrictModelBudget(max_model_calls=1, max_tool_rounds=0, max_recovery_calls=0)
    reservation = budget.reserve_model_call()
    budget.release(reservation)
    assert budget.model_calls_used == 0
    second = budget.reserve_model_call()
    budget.commit(second)
    with pytest.raises(RuntimeError):
        budget.release(second)


def test_mode_policy_clamps_overrides() -> None:
    policy = resolve_policy(ExecutionMode.FAST_TOOL, max_model_calls=99, max_tool_rounds=99)
    assert policy.max_model_calls == 2
    assert policy.max_tool_rounds == 1
    with pytest.raises(ModePolicyError):
        resolve_policy("turbo")


# --- FR-010 ToolSelector ---
def test_tool_selector_excludes_unauthorized_from_schema() -> None:
    selector = ToolSelector(authorized={"search_docs"}, max_tools=8)
    selected = selector.select([SEARCH, WRITE])
    assert [spec.name for spec in selected] == ["search_docs"]
    assert selector.is_allowed("search_docs") is True
    assert selector.is_allowed("create_ticket") is False
    with pytest.raises(PermissionError):
        selector.guard("create_ticket")


def test_tool_selector_respects_denied_task_scope_and_limit() -> None:
    extra = ToolSpec(name="list_files", read_only=True)
    selector = ToolSelector(task_allowed={"search_docs", "list_files"}, denied={"list_files"},
                            max_tools=1)
    result = selector.explain([SEARCH, extra, WRITE])
    assert [spec.name for spec in result.specs] == ["search_docs"]
    assert result.excluded["list_files"] == "denied"
    assert result.excluded["create_ticket"] == "not_in_task_scope"


async def test_unauthorized_tool_is_not_in_request_and_not_executed() -> None:
    executed: list[str] = []
    # 模型幻觉调用未授权工具
    provider = ScriptedProvider([tool_response("create_ticket"), text_response("ok")])
    runner = FlashRunner(
        provider,
        tool_executor=make_executor(executed),
        selector=ToolSelector(authorized={"search_docs"}),
    )
    result = await runner.run(
        RunRequest(messages=[{"role": "user", "content": "x"}], mode=ExecutionMode.FAST_TOOL,
                   tool_specs=[SEARCH, WRITE])
    )
    first = provider.requests[0]
    assert [t["function"]["name"] for t in first.tools] == ["search_docs"]
    assert executed == []
    assert any(r.error_code == "TOOL_NOT_AUTHORIZED" for r in result.tool_results)


# --- FR-008 Trace ---
class FakeClock:
    def __init__(self, step: float = 0.01) -> None:
        self.now = 1000.0
        self.step = step

    def __call__(self) -> float:
        self.now += self.step
        return self.now


def test_trace_separates_first_token_and_first_visible_token() -> None:
    clock = FakeClock(step=0.05)
    trace = TraceRecorder(clock)
    trace.start()
    trace.begin_request()
    trace.on_token("思考", visible=False)   # 推理 token
    trace.on_token("答案", visible=True)
    trace.finish()
    metrics = trace.finish()
    assert metrics.ttft_ms is not None
    assert metrics.ttfv_ms is not None
    assert metrics.ttfv_ms >= metrics.ttft_ms
    assert metrics.first_visible_answer_ms is not None
    assert metrics.model_calls == 1


async def test_trace_counts_match_actual_calls_and_rounds() -> None:
    provider = ScriptedProvider([tool_response(), text_response("完成")], token_chunk=2)
    runner = FlashRunner(provider, tool_executor=make_executor(), clock=FakeClock())
    result = await runner.run(
        RunRequest(messages=[{"role": "user", "content": "x"}], mode=ExecutionMode.FAST_TOOL,
                   tool_specs=[SEARCH])
    )
    assert result.trace.model_calls == len(provider.requests) == 2
    assert result.trace.tool_rounds == 1
    assert result.trace.ttft_ms is not None
    assert result.trace.ttfv_ms is not None
    assert result.trace.total_ms >= 0
    # 只有最终作答响应带 usage（10/5），验证跨请求聚合
    assert result.trace.prompt_tokens == 10
    assert result.trace.completion_tokens == 5


# --- FR-001 native 回退 ---
class FakeNativeResult:
    def __init__(self, *, final_content: str | None, stop_reason: str = "completed") -> None:
        self.final_content = final_content
        self.messages: list[dict] = [{"role": "assistant", "content": final_content or ""}]
        self.tools_used: list[str] = []
        self.stop_reason = stop_reason
        self.error = None
        self.usage = None
        self.round_usages: list = [object()]
        self.tool_events: list = []


class FakeNativeRunner:
    def __init__(self, result: FakeNativeResult | Exception) -> None:
        self.result = result
        self.specs: list[Any] = []

    async def run(self, spec: Any) -> Any:
        self.specs.append(spec)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


async def test_native_adapter_maps_completed_result() -> None:
    fake = FakeNativeRunner(FakeNativeResult(final_content="原生答案"))
    adapter = NativeRunnerAdapter(
        agent_runner=fake, spec_builder=lambda request, _ctx=None: {"spec": request.mode.value}
    )
    result = await adapter.run(
        RunRequest(messages=[{"role": "user", "content": "x"}], mode=ExecutionMode.FAST_TOOL)
    )
    assert result.engine == "native"
    assert result.state is TerminationState.COMPLETED
    assert result.final_content == "原生答案"
    assert result.metadata["native_commit"].startswith("607de63f")


async def test_native_adapter_maps_max_iterations_to_budget_exhausted() -> None:
    fake = FakeNativeRunner(FakeNativeResult(final_content="半截", stop_reason="max_iterations"))
    adapter = NativeRunnerAdapter(agent_runner=fake, spec_builder=lambda request, _c=None: object())
    result = await adapter.run(
        RunRequest(messages=[{"role": "user", "content": "x"}], mode=ExecutionMode.FAST_TOOL)
    )
    assert result.state is TerminationState.INCOMPLETE
    assert result.stop_reason is StopReason.BUDGET_EXHAUSTED
    assert result.succeeded is False


async def test_native_adapter_marks_empty_content_incomplete() -> None:
    fake = FakeNativeRunner(FakeNativeResult(final_content="   "))
    adapter = NativeRunnerAdapter(agent_runner=fake, spec_builder=lambda r, _c=None: object())
    result = await adapter.run(
        RunRequest(messages=[{"role": "user", "content": "x"}], mode=ExecutionMode.FAST_TOOL)
    )
    assert result.state is TerminationState.INCOMPLETE


async def test_factory_falls_back_to_flash_when_native_unavailable(monkeypatch) -> None:
    """nanobot 不可用时 native 必须回退 flash（FR-001）。

    这里显式模拟「未安装」，不依赖运行环境是否装了 nanobot——
    否则一旦在 CI/开发机装了 nanobot，这条回退契约就永远不会被测到。
    """
    import runtime.compat.nanobot_adapter as adapter_module
    import runtime.runner_factory as factory_module

    monkeypatch.setattr(adapter_module, "nanobot_available", lambda: False)
    monkeypatch.setattr(factory_module, "nanobot_available", lambda: False)

    provider = ScriptedProvider([text_response("flash 回退答案")])
    factory = RunnerFactory(provider=provider, tool_executor=make_executor(), engine="native")
    result = await factory.run(
        RunRequest(messages=[{"role": "user", "content": "x"}], mode=ExecutionMode.FAST_TOOL),
        engine="native",
    )
    assert result.engine == "flash"
    assert result.metadata["fallback_from"] == "native"
    assert "nanobot 未安装" in result.metadata["fallback_reason"]
    assert result.state is TerminationState.COMPLETED


async def test_factory_can_run_native_when_adapter_injected() -> None:
    fake = FakeNativeRunner(FakeNativeResult(final_content="原生"))
    native = NativeRunnerAdapter(agent_runner=fake, spec_builder=lambda r, _c=None: object())
    factory = RunnerFactory(
        provider=ScriptedProvider([text_response("unused")]),
        engine="flash",
        native_adapter=native,
    )
    result = await factory.run(
        RunRequest(messages=[{"role": "user", "content": "x"}], mode=ExecutionMode.FAST_TOOL),
        engine="native",
    )
    assert result.engine == "native"
    assert "native" in factory.available_engines()


@pytest.mark.skipif(not nanobot_available(), reason="需要安装锁定 Commit 的 nanobot")
async def test_real_nanobot_chain_runs_through_compat_layer() -> None:
    """真实链路：本仓库兼容层调用上游 AgentRunner/AgentRunSpec（不 mock 上游）。

    这条用例是 FR-001「native 可真实回退」的正面证据：
    - 上游 nanobot 解析到 site-packages（表示来自锁定 Commit 的安装，而非本仓库补丁）；
    - `_build()` 产出的 runner/spec 是上游真实类型；
    - 用脚本化 Provider 跑完一轮真实 AgentRunner.run()，回到 FlashAgent RunResult。
    """
    from nanobot.agent.runner import AgentRunSpec, AgentRunner
    from nanobot.agent.tools.registry import ToolRegistry
    from nanobot.llm_usage.types import LLMUsage
    from nanobot.providers.base import LLMProvider, LLMResponse

    from runtime.compat.nanobot_adapter import NANOBOT_LOCKED_COMMIT, nanobot_version

    assert nanobot_version() == "0.4.1"  # 锁定 Commit 607de63f 的发布版本
    import nanobot

    assert "site-packages" in nanobot.__file__, nanobot.__file__

    class ScriptedNanobotProvider(LLMProvider):
        """实现上游 LLMProvider 抽象：一次脚本化回复，供真实 AgentRunner 消费。"""

        def __init__(self) -> None:
            super().__init__(provider_name="flashagent-test")
            self.calls: list[dict[str, Any]] = []

        async def chat(  # type: ignore[override]
            self,
            messages: list[dict[str, Any]],
            tools: list[dict[str, Any]] | None = None,
            model: str | None = None,
            max_tokens: int = 4096,
            temperature: float = 0.7,
            reasoning_effort: str | None = None,
            tool_choice: str | dict[str, Any] | None = None,
        ) -> LLMResponse:
            self.calls.append({"messages": messages, "model": model, "tools": tools})
            return LLMResponse(
                content="真实 nanobot 链路回答",
                finish_reason="stop",
                usage=LLMUsage(
                    input_tokens=7,
                    output_tokens=5,
                    total_tokens=12,
                    reported_tokens=12,
                    measured_output_tokens=5,
                    timed_requests=1,
                ),
                ttft_ms=12,
            )

        def get_default_model(self) -> str:
            return "native-test"

    provider = ScriptedNanobotProvider()
    adapter = NativeRunnerAdapter(
        provider=provider, model="native-test", tool_registry=ToolRegistry()
    )
    runner, _spec_builder = adapter._build()
    assert isinstance(runner, AgentRunner)

    result = await adapter.run(
        RunRequest(messages=[{"role": "user", "content": "你好"}], mode=ExecutionMode.DIRECT)
    )
    assert result.engine == "native"
    assert result.state is TerminationState.COMPLETED, (result.error, result.metadata)
    assert result.final_content == "真实 nanobot 链路回答"
    assert result.metadata["native_commit"] == NANOBOT_LOCKED_COMMIT
    assert result.metadata["observer_attached"] is True
    assert result.metadata["physical_calls_observed"] == 1
    assert result.trace.model_calls == 1
    assert provider.calls, "上游 AgentRunner 未调用 Provider"
    # 上游真实类型可用：AgentRunSpec 的构造契约仍然满足本仓库兼容层
    assert AgentRunSpec is not None
