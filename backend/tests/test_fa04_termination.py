"""FA-04 T04/T05: zero budgets and evidence-based stream termination."""
from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from runtime.flash_runner import FlashRunner
from runtime.provider import OpenAICompatibleProvider, ProviderError, ScriptedProvider
from runtime.types import (
    ExecutionMode,
    ModelCallRequest,
    ModelCallResponse,
    RunRequest,
    ToolCall,
    ToolResult,
    ToolSpec,
)
from tests.baseline_v14.conftest import clean_harness, harness, run_direct


class RecordingExecutor:
    def __init__(self) -> None:
        self.calls: list[ToolCall] = []

    async def execute(self, call: ToolCall) -> ToolResult:
        self.calls.append(call)
        return ToolResult(call_id=call.id, name=call.name, content="executed")


def _sse(chunks: list[tuple[dict[str, Any], str | None]], *, done: bool) -> str:
    frames = []
    for delta, finish_reason in chunks:
        payload = {"choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}]}
        frames.append("data: " + json.dumps(payload) + "\n\n")
    if done:
        frames.append("data: [DONE]\n\n")
    return "".join(frames)


async def _provider_response(chunks: list[tuple[dict[str, Any], str | None]], *, done: bool):
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_sse(chunks, done=done),
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://provider.test"
    ) as client:
        provider = OpenAICompatibleProvider(
            base_url="http://provider.test/v1", model="test", client=client
        )
        return await provider.complete(ModelCallRequest(messages=[{"role": "user", "content": "x"}]))


@pytest.mark.asyncio
async def test_t04_explicit_zero_model_budget_blocks_request_and_tools(clean_harness, tmp_path):
    result = await run_direct(
        clean_harness,
        tmp_path,
        mode="complex",
        tools=[
            {"name": "company_query_list", "read_only": True, "parameters": {"type": "object"}},
            {"name": "purchase_contract_list", "read_only": True, "parameters": {"type": "object"}},
        ],
        max_model_calls=0,
    )
    assert result["state"] == "incomplete"
    assert result["stop_reason"] == "budget_exhausted"
    assert result["budget"]["model_calls_limit"] == 0
    assert result["budget"]["model_calls_used"] == 0
    assert result["trace"]["model_calls"] == 0
    assert clean_harness.requests == []
    assert clean_harness.erp_app.state.calls == []


@pytest.mark.asyncio
async def test_zero_model_budget_also_blocks_approved_tool_replay():
    provider = ScriptedProvider([ModelCallResponse(content="should not happen")])
    executor = RecordingExecutor()
    result = await FlashRunner(provider, tool_executor=executor).run(RunRequest(
        messages=[{"role": "user", "content": "x"}],
        mode=ExecutionMode.COMPLEX,
        tool_specs=[ToolSpec(name="lookup", parameters={"type": "object"})],
        max_model_calls=0,
        max_tool_rounds=1,
        approved_tool_calls=[{
            "call_id": "approved-1", "name": "lookup", "arguments": {"q": "x"},
        }],
    ))
    assert result.state.value == "incomplete"
    assert result.stop_reason.value == "budget_exhausted"
    assert provider.requests == []
    assert executor.calls == []


@pytest.mark.asyncio
async def test_zero_tool_budget_removes_schema_and_rejects_model_tool_call():
    provider = ScriptedProvider([ModelCallResponse(
        tool_calls=[ToolCall(id="call-1", name="lookup", arguments={"q": "x"})],
        finish_reason="tool_calls",
    )])
    executor = RecordingExecutor()
    result = await FlashRunner(provider, tool_executor=executor).run(RunRequest(
        messages=[{"role": "user", "content": "x"}],
        mode=ExecutionMode.COMPLEX,
        tool_specs=[ToolSpec(name="lookup", parameters={"type": "object"})],
        max_tool_rounds=0,
    ))
    assert result.state.value == "incomplete"
    assert result.stop_reason.value == "tool_budget_exhausted"
    assert provider.requests[0].tools is None
    assert provider.requests[0].tool_choice == "none"
    assert executor.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("finish_reason,done,arguments,expected_stop,expected_raw", [
    ("length", True, '{"q":"x"}', "output_truncated", "length"),
    (None, False, '{"q":"x"}', "stream_incomplete", None),
    ("tool_calls", True, '{"q":', "invalid_tool_arguments", "tool_calls"),
])
async def test_t05_abnormal_tool_streams_never_execute(
    finish_reason, done, arguments, expected_stop, expected_raw
):
    response = await _provider_response([
        ({"tool_calls": [{
            "index": 0,
            "id": "call-1",
            "function": {"name": "lookup", "arguments": arguments},
        }]}, None),
        ({}, finish_reason),
    ], done=done)
    assert response.tool_calls
    executor = RecordingExecutor()
    result = await _run_streamed_tool_response(response, executor)
    assert result.state.value == "incomplete"
    assert result.stop_reason.value == expected_stop
    assert result.model_finish_reason == expected_raw
    assert executor.calls == []


async def _run_streamed_tool_response(response: ModelCallResponse, executor: RecordingExecutor):
    provider = ScriptedProvider([response])
    return await FlashRunner(provider, tool_executor=executor).run(RunRequest(
        messages=[{"role": "user", "content": "x"}],
        mode=ExecutionMode.COMPLEX,
        tool_specs=[ToolSpec(name="lookup", parameters={"type": "object"})],
        max_model_calls=1,
        max_tool_rounds=1,
    ))


@pytest.mark.asyncio
@pytest.mark.parametrize("finish_reason,done,expected_stop,expected_message", [
    (
        "length", True, "output_truncated",
        "模型输出已达到长度上限，本次未返回有效内容，请重试或缩小问题范围。",
    ),
    (
        None, False, "stream_incomplete",
        "模型响应流未完整结束，本次未返回有效内容，请重试或缩小问题范围。",
    ),
], ids=["length", "eof"])
async def test_empty_abnormal_stream_reports_no_valid_content(
    finish_reason, done, expected_stop, expected_message
):
    chunks: list[tuple[dict[str, Any], str | None]] = [({"reasoning_content": "reasoning only"}, None)]
    if finish_reason is not None:
        chunks.append(({}, finish_reason))
    response = await _provider_response(chunks, done=done)
    assert not response.content

    result = await FlashRunner(ScriptedProvider([response])).run(RunRequest(
        messages=[{"role": "user", "content": "x"}], mode=ExecutionMode.DIRECT,
    ))

    assert not result.final_content
    assert result.state.value == "incomplete"
    assert result.stop_reason.value == expected_stop
    assert result.user_message == expected_message


@pytest.mark.asyncio
@pytest.mark.parametrize("finish_reason,done,expected_stop,expected_message", [
    (
        "length", True, "output_truncated",
        "模型输出已被截断，以下仅为部分结果，本次执行未完成。",
    ),
    (
        None, False, "stream_incomplete",
        "模型响应流未完整结束，以下仅为部分结果，本次执行未完成。",
    ),
], ids=["length", "eof"])
async def test_nonempty_abnormal_stream_keeps_partial_result_message(
    finish_reason, done, expected_stop, expected_message
):
    chunks: list[tuple[dict[str, Any], str | None]] = [({"content": "partial answer"}, None)]
    if finish_reason is not None:
        chunks.append(({}, finish_reason))
    response = await _provider_response(chunks, done=done)
    assert response.content == "partial answer"

    result = await FlashRunner(ScriptedProvider([response])).run(RunRequest(
        messages=[{"role": "user", "content": "x"}], mode=ExecutionMode.DIRECT,
    ))

    assert result.final_content == "partial answer"
    assert result.state.value == "incomplete"
    assert result.stop_reason.value == expected_stop
    assert result.user_message == expected_message


@pytest.mark.asyncio
async def test_done_marker_is_protocol_evidence_without_finish_reason():
    response = await _provider_response([({"content": "complete"}, None)], done=True)
    assert response.finish_reason is None
    assert response.stream_incomplete is False
    result = await FlashRunner(ScriptedProvider([response])).run(RunRequest(
        messages=[{"role": "user", "content": "x"}], mode=ExecutionMode.DIRECT,
    ))
    assert result.state.value == "completed"
    assert result.model_finish_reason is None


@pytest.mark.asyncio
async def test_finish_frame_is_protocol_evidence_without_done_marker():
    response = await _provider_response([({"content": "complete"}, "stop")], done=False)
    assert response.finish_reason == "stop"
    assert response.stream_incomplete is False
    result = await FlashRunner(ScriptedProvider([response])).run(RunRequest(
        messages=[{"role": "user", "content": "x"}], mode=ExecutionMode.DIRECT,
    ))
    assert result.state.value == "completed"
    assert result.model_finish_reason == "stop"


@pytest.mark.asyncio
async def test_raw_finish_reasons_include_failed_recovery_request():
    provider = ScriptedProvider([
        ProviderError("timeout", kind="timeout"),
        ModelCallResponse(content="recovered", finish_reason="stop"),
    ])
    result = await FlashRunner(provider).run(RunRequest(
        messages=[{"role": "user", "content": "x"}],
        mode=ExecutionMode.COMPLEX,
        max_model_calls=2,
        max_recovery_calls=1,
    ))
    assert result.state.value == "completed"
    assert result.model_finish_reason == "stop"
    assert result.metadata["model_finish_reasons"] == [None, "stop"]
    assert result.trace.model_calls == 2
    assert result.trace.recovery_calls == 1
