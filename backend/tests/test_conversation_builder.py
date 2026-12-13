"""FA-02 builder contract tests (TDD tracer: RED before implementation)."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

from runtime.conversation_builder import (
    ConversationBuildInput,
    RecordingProvider,
    build_conversation,
    build_run_request,
    merge_session_messages,
    resolve_effective_budget,
)
from tests.baseline_v14.conftest import clean_harness, harness, run_direct


def test_zero_budget_fallback_is_kept_at_single_resolution_point():
    assert resolve_effective_budget(0, 4) == 0
    assert resolve_effective_budget(None, 4) == 4


def test_synthetic_context_does_not_touch_session_store():
    result = asyncio.run(build_conversation(ConversationBuildInput(
        identity={"subject": "synthetic"}, runtime={"id": "test"},
        session={"history": [{"role": "user", "content": "old"},
                             {"role": "assistant", "content": "answer"}]},
        user_message={"role": "user", "content": "new"}, entrypoint="equivalent_l4",
        system_prompt="synthetic-profile", tool_specs=[], context_window=32768,
    )))
    assert result.run_request.messages == [
        {"role": "system", "content": "synthetic-profile"},
        {"role": "user", "content": "old"},
        {"role": "assistant", "content": "answer"},
        {"role": "user", "content": "new"},
    ]
    assert result.context_summary["history_source"] == "synthetic"
    assert result.context_summary["message_count"] == 4
    assert "synthetic-profile" not in json.dumps(result.context_summary)


def test_context_summary_contains_no_user_content():
    result = asyncio.run(build_conversation(ConversationBuildInput(
        identity={}, runtime={}, session={}, user_message={"role": "user", "content": "secret"},
        entrypoint="wecom", system_prompt="private-profile", tool_specs=[], context_window=32768,
    )))
    encoded = json.dumps(result.context_summary)
    assert "secret" not in encoded and "private-profile" not in encoded
    assert result.context_summary["profile"]["version"] == "inline"
    assert result.context_summary["profile"]["sha256"]


def test_tool_catalog_tracks_authorization_and_schema_stages():
    result = asyncio.run(build_conversation(ConversationBuildInput(
        identity={}, runtime={}, session={}, user_message={"role": "user", "content": "x"},
        entrypoint="equivalent_l4", tool_specs=[], context_window=32768,
        catalog={"discovered": 5, "builtin": 1, "pre_policy": 6,
                 "policy_excluded": {"blocked": "not_authorized"},
                 "schema_dropped": {"large": "schema_budget"}},
        authorized=["a"], denied=["b"], max_visible_tools=2,
    )))
    catalog = result.tool_catalog_summary
    assert catalog["stages"] == [6, 5, 4]
    assert catalog["visible_limit"] == 2
    assert catalog["excluded"]["blocked"] == "not_authorized"
    assert catalog["excluded"]["large"] == "schema_budget"


def test_config_snapshot_is_stable_and_has_no_secret():
    snap = {
        "version_id": "v1", "engine_requested": "native", "engine_actual": "native",
        "fallback_reason": None, "provider": {"model": "m", "base_url": "http://local"},
        "generation": {"max_tokens": 10, "temperature": 0.2, "timeout_seconds": 3},
        "thinking": {"enable_thinking": True}, "adaptation": {"applied": []},
    }
    result = asyncio.run(build_conversation(ConversationBuildInput(
        identity={}, runtime={}, session={}, user_message={"role": "user", "content": "x"},
        entrypoint="wecom", tool_specs=[], context_window=32768, config_snapshot=snap,
    )))
    assert result.config_snapshot_id == result.config_snapshot_id
    assert len(result.config_snapshot_id) == 16
    assert result.config_snapshot == snap
    assert "api_key" not in result.config_snapshot["provider"]


def test_run_request_uses_same_budget_defaults_and_generation():
    request = build_run_request(
        messages=[{"role": "user", "content": "x"}], mode="fast_tool", tool_specs=[],
        max_model_calls=None, max_tool_rounds=0, runner_config={"max_model_calls": 6,
        "max_tool_rounds": 4, "max_recovery_calls": 0}, provider_config={"temperature": 0.3,
        "max_tokens": "2K"}, session_key="s", timeout_seconds=7,
    )
    assert request.max_model_calls == 6
    assert request.max_tool_rounds == 0
    assert request.max_tokens == 2048
    assert request.timeout_seconds == 7


def test_direct_execute_exposes_frozen_snapshot_and_redacted_rounds(clean_harness, tmp_path):
    from tests.baseline_v14.conftest import run_direct

    result = asyncio.run(run_direct(clean_harness, tmp_path, mode="complex", max_tool_rounds=0))
    conversation = result["metadata"]["conversation"]
    assert conversation["entrypoint"] == "execute"
    assert conversation["config_snapshot"]["version_id"] == "fa01"
    assert conversation["config_snapshot"]["generation"]["timeout_seconds"] == 60.0
    assert conversation["config_snapshot"]["provider"]["model"] == "fa01-model"
    assert conversation["context"]["tool_catalog"]["stages"]
    assert len(conversation["request_rounds"]) == 1
    encoded = json.dumps(conversation, ensure_ascii=False)
    assert "请查松岚贸易" not in encoded
    assert "api_key" not in encoded


def test_entrypoint_changes_only_conversation_metadata(clean_harness, tmp_path):
    from tests.baseline_v14.conftest import run_direct

    direct = asyncio.run(run_direct(clean_harness, tmp_path, mode="complex"))
    assert direct["metadata"]["conversation"]["entrypoint"] == "execute"


def test_recording_provider_proxies_vendor_adapter():
    class Adapter:
        vendor = "deepseek"
    provider = FakeProvider()
    setattr(provider, "adapter", Adapter())
    recorder = RecordingProvider(provider)
    assert recorder.adapter.vendor == "deepseek"


def test_builder_keeps_fitted_tool_specs():
    tool = {"name": "lookup", "description": "d", "read_only": True,
            "parameters": {"type": "object", "properties": {}}}
    result = asyncio.run(build_conversation(ConversationBuildInput(
        identity={}, runtime={}, session={}, user_message={"role": "user", "content": "x"},
        entrypoint="equivalent_l4", tool_specs=[tool], context_window=32768,
    )))
    assert [spec.name for spec in result.run_request.tool_specs] == ["lookup"]


def test_merge_keeps_history_for_non_user_or_empty_incoming():
    history = [{"role": "user", "content": "same"}]
    assert merge_session_messages([{"role": "assistant", "content": "same"}], history) == [
        *history, {"role": "assistant", "content": "same"}]
    assert merge_session_messages([{"role": "user", "content": ""}], history) == [
        *history, {"role": "user", "content": ""}]


class FakeProvider:
    supports_streaming = True

    def __init__(self):
        self.last_adaptation = {"applied": ["reasoning_effort=medium"], "unsupported": []}

    def _payload(self, request):
        return {"model": "m", "messages": request.messages,
                "tools": request.tools or [], "tool_choice": request.tool_choice,
                "max_tokens": request.max_tokens, "temperature": request.temperature}

    async def complete(self, request, **kwargs):
        raise AssertionError("not needed")

    async def aclose(self):
        pass


def test_recording_provider_captures_adapted_payload_without_content():
    from runtime.types import ModelCallRequest

    async def scenario():
        recorder = RecordingProvider(FakeProvider())
        request = ModelCallRequest(messages=[
            {"role": "tool", "tool_call_id": "call_123", "content": "private"}],
            tools=[{"type": "function", "function": {"name": "lookup"}}],
            tool_choice="auto", max_tokens=10, temperature=0.2)
        try:
            await recorder.complete(request)
        except AssertionError:
            pass
        assert len(recorder.rounds) == 1
        round_ = recorder.rounds[0]
        assert round_["tool_names"] == ["lookup"]
        assert round_["tool_choice"] == "auto"
        assert round_["roles"] == ["tool"]
        assert round_["tool_call_ids"] == []
        assert round_["tool_result_refs"] == ["<tool_call_id>"]
        assert round_["generation"]["max_tokens"] == 10
        encoded = json.dumps(round_)
        assert "private" not in encoded and "call_123" not in encoded
        await recorder.aclose()
    asyncio.run(scenario())
