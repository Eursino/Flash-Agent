"""FR-011/FR-012 / RT-007：非幂等写操作不重复、取消/超时不重复写入、complex 有界循环。"""

from __future__ import annotations

import asyncio

import pytest

from runtime.effects import EffectLedger, NonIdempotentWriteGuard, business_intent_key
from runtime.flash_runner import FlashRunner, MappingToolExecutor
from runtime.modes import DEFAULT_POLICIES, resolve_policy
from runtime.provider import ProviderError, ScriptedProvider
from runtime.types import (
    ExecutionMode,
    ModelCallRequest,
    ModelCallResponse,
    RunRequest,
    TerminationState,
    ToolCall,
    ToolResult,
    ToolSpec,
)


def _tool_call(call_id: str = "call-1") -> ToolCall:
    return ToolCall(id=call_id, name="create_ticket", arguments={"title": "x"})


def _ok(content: str = "created") -> ModelCallResponse:
    return ModelCallResponse(content=content, finish_reason="stop")


# ---------------------------------------------------------------------------
# Effect ledger
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_write_effect_executes_once(tmp_path):
    ledger = EffectLedger(tmp_path / "effects.json")
    guard = NonIdempotentWriteGuard(ledger)
    calls: list[str] = []

    async def handler(call: ToolCall) -> ToolResult:
        calls.append(call.id)
        return ToolResult(call_id=call.id, name=call.name, content="ticket-1")

    first = await guard.execute_guarded(_tool_call(), handler)
    second = await guard.execute_guarded(_tool_call(), handler)
    assert first.content == "ticket-1"
    assert second.content == "ticket-1"
    assert calls == ["call-1"]  # 只执行一次


@pytest.mark.asyncio
async def test_started_but_unknown_effect_is_not_retried(tmp_path):
    ledger = EffectLedger(tmp_path / "effects.json")
    guard = NonIdempotentWriteGuard(ledger)
    ledger.begin(guard.key_for(_tool_call()), "create_ticket")
    executed = False

    async def handler(call: ToolCall) -> ToolResult:
        nonlocal executed
        executed = True
        return ToolResult(call_id=call.id, name=call.name, content="should-not-run")

    result = await guard.execute_guarded(_tool_call(), handler)
    assert executed is False
    assert result.is_error is True
    assert result.error_code == "EFFECT_OUTCOME_UNKNOWN"


@pytest.mark.asyncio
async def test_timeout_marks_unknown_and_blocks_retry(tmp_path):
    ledger = EffectLedger(tmp_path / "effects.json")
    guard = NonIdempotentWriteGuard(ledger, default_timeout_seconds=0.05)
    calls = 0

    async def slow(call: ToolCall) -> ToolResult:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.2)
        return ToolResult(call_id=call.id, name=call.name, content="too-late")

    timed_out = await guard.execute_guarded(_tool_call(), slow)
    assert timed_out.is_error and timed_out.error_code == "EFFECT_OUTCOME_UNKNOWN"

    replay = await guard.execute_guarded(_tool_call(), slow)
    assert replay.error_code == "EFFECT_OUTCOME_UNKNOWN"
    assert calls == 1


@pytest.mark.asyncio
async def test_effect_ledger_survives_restart(tmp_path):
    path = tmp_path / "effects.json"
    ledger = EffectLedger(path)
    guard = NonIdempotentWriteGuard(ledger)

    async def handler(call: ToolCall) -> ToolResult:
        return ToolResult(call_id=call.id, name=call.name, content="persisted")

    await guard.execute_guarded(_tool_call("call-x"), handler)
    reloaded = EffectLedger(path)
    # MAJOR-2：账本键是业务意图基（工具 + 规范化参数哈希 + 会话），不含 call id。
    assert reloaded.get(business_intent_key("create_ticket", {"title": "x"})).status == "succeeded"
    calls = 0

    async def should_not_run(call: ToolCall) -> ToolResult:
        nonlocal calls
        calls += 1
        return ToolResult(call_id=call.id, name=call.name, content="rerun")

    guard2 = NonIdempotentWriteGuard(reloaded)
    result = await guard2.execute_guarded(_tool_call("call-x"), should_not_run)
    assert result.content == "persisted"
    assert calls == 0


@pytest.mark.asyncio
async def test_read_only_tool_not_guarded(tmp_path):
    ledger = EffectLedger(tmp_path / "effects.json")
    guard = NonIdempotentWriteGuard(ledger, is_write=lambda name: name != "search_docs")
    calls = 0

    async def handler(call: ToolCall) -> ToolResult:
        nonlocal calls
        calls += 1
        return ToolResult(call_id=call.id, name=call.name, content="result")

    read_call = ToolCall(id="r1", name="search_docs", arguments={})
    await guard.execute_guarded(read_call, handler)
    await guard.execute_guarded(read_call, handler)
    assert calls == 2
    assert ledger.get(guard.key_for(read_call)) is None


# ---------------------------------------------------------------------------
# complex 模式有界循环 + 错误注入
# ---------------------------------------------------------------------------
def test_complex_mode_defaults_and_configurability():
    policy = DEFAULT_POLICIES[ExecutionMode.COMPLEX]
    assert policy.max_model_calls == 6
    assert policy.max_tool_rounds == 4
    custom = resolve_policy("complex", max_model_calls=3, max_tool_rounds=2)
    assert custom.max_model_calls == 3 and custom.max_tool_rounds == 2
    # 硬上限不能被配置突破
    clamped = resolve_policy("complex", max_model_calls=99, max_tool_rounds=99)
    assert clamped.max_model_calls == 16 and clamped.max_tool_rounds == 8


@pytest.mark.asyncio
async def test_complex_loop_stops_at_tool_round_budget():
    """模型反复请求工具：严格遵守 max_tool_rounds 并报告未完成。"""
    tool_round = ModelCallResponse(
        content=None,
        tool_calls=[ToolCall(id="c1", name="search", arguments={"q": "a"})],
        finish_reason="tool_calls",
    )
    provider = ScriptedProvider([tool_round])
    runner = FlashRunner(
        provider,
        tool_executor=MappingToolExecutor({"search": lambda args: {"ok": True}}),
        selector=__import__("runtime.tool_selector", fromlist=["ToolSelector"]).ToolSelector(),
    )
    result = await runner.run(RunRequest(
        messages=[{"role": "user", "content": "loop"}],
        mode=ExecutionMode.COMPLEX,
        tool_specs=[ToolSpec(name="search", parameters={"type": "object"})],
        max_tool_rounds=2,
        max_model_calls=6,
        timeout_seconds=5,
    ))
    assert result.state is TerminationState.INCOMPLETE
    assert result.stop_reason.value in {"tool_budget_exhausted", "budget_exhausted"}
    assert result.budget.tool_rounds_used <= 2


@pytest.mark.asyncio
async def test_provider_error_is_structured_and_counted():
    provider = ScriptedProvider([ProviderError("boom", kind="connection")])
    runner = FlashRunner(provider)
    result = await runner.run(RunRequest(
        messages=[{"role": "user", "content": "x"}],
        mode=ExecutionMode.DIRECT,
        max_model_calls=1,
    ))
    assert result.state is TerminationState.FAILED
    assert result.stop_reason.value == "provider_error"
    assert result.budget.model_calls_used == 1


@pytest.mark.asyncio
async def test_runner_timeout_returns_timeout_state():
    class SlowProvider:
        supports_streaming = False

        async def complete(self, request: ModelCallRequest, **_kwargs):  # noqa: ANN001
            await asyncio.sleep(1.0)
            return _ok()

        async def aclose(self) -> None:
            return None

    runner = FlashRunner(SlowProvider())
    result = await runner.run(RunRequest(
        messages=[{"role": "user", "content": "slow"}],
        mode=ExecutionMode.DIRECT,
        timeout_seconds=0.05,
    ))
    assert result.state is TerminationState.TIMEOUT
    assert result.stop_reason.value == "timeout"
