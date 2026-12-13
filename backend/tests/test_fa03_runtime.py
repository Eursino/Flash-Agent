"""FA-03 Runtime execution-profile tests (strict TDD tracer bullets)."""
from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from runtime import channel_tools
from runtime.config_store import RuntimeStateStore
from runtime.conversation_builder import ConversationBuildInput, build_conversation
from runtime.equivalent_l4 import ReplayToolExecutor, _normalize_history
from runtime.runner_factory import RunnerFactory, RunnerUnavailable
from runtime.service import create_app
from runtime.test_executor import RuntimeTestExecutor
from runtime.tool_selector import ToolSelector
from runtime.types import ModelCallResponse, ToolCall, ToolSpec
from shared.protocols import tests as tests_protocol
from shared.protocols.config_merge import body_sha256
from shared.protocols.test_cases import case_snapshot, get_case
from tests.baseline_v14.conftest import PROFILE_MARKER, clean_harness, config as baseline_config, harness


def _executor(harness, tmp_path, *, mode: str = "complex") -> RuntimeTestExecutor:
    store = RuntimeStateStore(tmp_path / "runtime")
    body = baseline_config(harness, mode)
    body["profile"]["profile_id"] = "profile-fa03"
    store.apply_config(
        version_id="fa03-runtime",
        version_no=1,
        sha256=body_sha256(body),
        change_class="component_restart",
        body=body,
    )
    return RuntimeTestExecutor(store, mcp_url=harness.erp.url + "/mcp")


def _store_with_body(tmp_path, body: dict[str, Any]) -> RuntimeStateStore:
    store = RuntimeStateStore(tmp_path)
    store.apply_config(
        version_id="fa03-runtime",
        version_no=1,
        sha256=body_sha256(body),
        change_class="component_restart",
        body=body,
    )
    return store


def _equivalent_request(body: dict[str, Any]) -> dict[str, Any]:
    return {
        "level": "agent_e2e",
        "execution_profile": "runtime_equivalent",
        "mode": "complex",
        "prompt": "请查松岚贸易最近一份合同编号",
        "tools": [],
        "timeout_seconds": 20,
        "test_session_id": "test:fa03:tool-parity",
        "profile_id": body["profile"]["profile_id"],
        "profile_version": 1,
        "profile_digest": body_sha256(body["profile"]),
        "config_version_id": "fa03-runtime",
        "config_sha256": body_sha256(body),
        "test_options": {
            "tool_replay": {
                "company_query_list": {"customers": [{"id": "C42"}]},
                "purchase_contract_list": {
                    "contracts": [{"contract_no": "PO-FA03-REPLAY"}]
                },
            }
        },
    }


async def _wecom_tool_names(harness, root, body, *, approval_required: bool) -> list[str]:
    from runtime.channels.runner_result import ChannelRunContext

    store = _store_with_body(root, body)
    app = create_app(store=store, state_dir=str(root), enable_channels=True)
    await app.state.channel_manager._approval_runner(
        "wecom-main|fa03|chat-1",
        "请查松岚贸易最近一份合同编号",
        ChannelRunContext(write_approval_required=approval_required),
    )
    return [
        str((tool.get("function") or tool).get("name") or "")
        for tool in (harness.requests[0].get("tools") or [])
    ]


@pytest.mark.asyncio
async def test_unknown_execution_profile_is_a_structured_failure(tmp_path) -> None:
    result = await RuntimeTestExecutor(RuntimeStateStore(tmp_path)).run(
        {"execution_profile": "unknown"}
    )

    assert result["status"] == "failed"
    assert result["passed"] is False
    assert result["error_code"] == "EXECUTION_PROFILE_INVALID"
    assert any("EXECUTION_PROFILE_INVALID" in str(error) for error in result["errors"])
    assert result["model_calls"] == 0


@pytest.mark.asyncio
async def test_legacy_result_shape_omits_execution_profile_fields(
    clean_harness, tmp_path
) -> None:
    result = await _executor(clean_harness, tmp_path, mode="direct").run(
        {
            "level": "agent_e2e",
            "mode": "direct",
            "prompt": "legacy shape",
            "tools": [],
            "timeout_seconds": 20,
            "test_session_id": "test:fa03:legacy-shape",
        }
    )

    assert result["passed"] is True, result
    for key in (
        "execution_profile",
        "visible_tools",
        "effective_budget",
        "differences",
        "model_source",
        "zero_tool_reason",
        "display_note",
    ):
        assert key not in result


@pytest.mark.asyncio
async def test_explicit_zero_tools_marks_model_only(clean_harness, tmp_path) -> None:
    result = await _executor(clean_harness, tmp_path, mode="direct").run(
        {
            "level": "agent_e2e",
            "execution_profile": "explicit",
            "mode": "direct",
            "prompt": "只测模型回复",
            "tools": [],
            "timeout_seconds": 20,
            "test_session_id": "test:fa03:explicit-zero",
        }
    )

    assert result["passed"] is True, result
    assert result["execution_profile"] == "explicit"
    assert result["model_source"] == "runtime"
    assert result["visible_tools"] == []
    assert result["zero_tool_reason"] == "model_only"
    assert result["display_note"] == "本次仅测模型回复"
    assert "zero_tools_model_only" in result["differences"]["flags"]
    assert result["differences"]["mode"]["effective"] == "direct"
    assert result["differences"]["tools"] == {"requested": [], "visible": [], "differs": False}
    assert result["differences"]["profile"]["effective"] is None
    assert result["effective_budget"] == {
        "max_model_calls": 1,
        "max_tool_rounds": 0,
        "max_recovery_calls": 0,
    }


def test_runtime_equivalent_local_tool_catalog_matches_wecom(
    clean_harness, tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("FA_LOCAL_EXEC_ENABLED", "1")
    body = baseline_config(clean_harness, "complex")
    body["profile"]["profile_id"] = "profile-rev"
    body["tools"]["local_exec"] = {"enabled": True}
    body["tools"]["allowed"] = [
        "company_query_list",
        "purchase_contract_list",
        "local_exec",
    ]

    wecom_tools = asyncio.run(
        _wecom_tool_names(
            clean_harness, tmp_path / "wecom", body, approval_required=True
        )
    )
    clean_harness.reset()
    result = asyncio.run(
        RuntimeTestExecutor(
            _store_with_body(tmp_path / "equivalent", body),
            mcp_url=clean_harness.erp.url + "/mcp",
        ).run(_equivalent_request(body))
    )

    assert "company_query_list" in wecom_tools
    assert "local_exec" in wecom_tools
    assert "company_query_list" in result["visible_tools"]
    assert result["visible_tools"] == wecom_tools


def test_runtime_equivalent_pins_privileged_local_tool_under_schema_budget(
    clean_harness, tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("FA_LOCAL_EXEC_ENABLED", "1")
    large_read = ToolSpec(
        name="large_read",
        description="x" * 2200,
        parameters={"type": "object", "properties": {}},
        read_only=True,
        risk_level="read_only",
        read_only_evidence=True,
    )

    class FakeMcpClient:
        def __init__(self, url, *, timeout_seconds):
            self.url = url

        async def list_tools(self):
            return [large_read]

        async def aclose(self):
            return None

    monkeypatch.setattr(channel_tools, "McpHttpClient", FakeMcpClient)
    body = baseline_config(clean_harness, "complex")
    body["profile"]["profile_id"] = "profile-rev"
    body["provider"]["context_window"] = 4096
    body["tools"]["local_exec"] = {"enabled": True}
    body["tools"]["allowed"] = ["large_read", "local_exec"]
    result = asyncio.run(
        RuntimeTestExecutor(
            _store_with_body(tmp_path / "equivalent", body),
            mcp_url=clean_harness.erp.url + "/mcp",
        ).run(_equivalent_request(body))
    )

    assert result["visible_tools"] == ["large_read", "local_exec"]
    context = result["conversation"]["context"]
    assert context["pinned_tools_kept"] == ["local_exec"]
    assert context["tool_schema_budget_exceeded"] is True


def test_runtime_equivalent_write_tool_gate_matches_wecom(
    clean_harness, tmp_path, monkeypatch
) -> None:
    discovered = [
        ToolSpec(
            name="company_query_list",
            description="lookup",
            parameters={"type": "object", "properties": {}},
            read_only=True,
            risk_level="read_only",
            read_only_evidence=True,
        ),
        ToolSpec(
            name="purchase_contract_list",
            description="lookup",
            parameters={"type": "object", "properties": {}},
            read_only=True,
            risk_level="read_only",
            read_only_evidence=True,
        ),
        ToolSpec(
            name="contract_create",
            description="write",
            parameters={"type": "object", "properties": {}},
            read_only=False,
            risk_level="business_write",
            read_only_evidence=False,
        ),
    ]

    class FakeMcpClient:
        def __init__(self, url, *, timeout_seconds):
            self.url = url

        async def list_tools(self):
            return list(discovered)

        async def aclose(self):
            return None

    monkeypatch.setattr(channel_tools, "McpHttpClient", FakeMcpClient)
    body = baseline_config(clean_harness, "complex")
    body["profile"]["profile_id"] = "profile-rev"
    body["tools"]["allowed"] = [
        "company_query_list",
        "purchase_contract_list",
        "contract_create",
    ]

    approval_tools = asyncio.run(
        _wecom_tool_names(
            clean_harness, tmp_path / "wecom-approval", body, approval_required=True
        )
    )
    clean_harness.reset()
    no_approval_tools = asyncio.run(
        _wecom_tool_names(
            clean_harness, tmp_path / "wecom-no-approval", body, approval_required=False
        )
    )
    clean_harness.reset()
    request = _equivalent_request(body)
    request["test_options"]["write_approval_required"] = False
    result = asyncio.run(
        RuntimeTestExecutor(
            _store_with_body(tmp_path / "equivalent", body),
            mcp_url=clean_harness.erp.url + "/mcp",
        ).run(request)
    )

    assert "contract_create" in approval_tools
    assert "company_query_list" in no_approval_tools
    assert "contract_create" not in no_approval_tools
    assert "company_query_list" in result["visible_tools"]
    assert result["visible_tools"] == no_approval_tools


def test_runtime_equivalent_write_tool_gate_uses_effective_channel_config(
    clean_harness, tmp_path, monkeypatch
) -> None:
    discovered = [
        ToolSpec(
            name="company_query_list",
            description="lookup",
            parameters={"type": "object", "properties": {}},
            read_only=True,
            risk_level="read_only",
            read_only_evidence=True,
        ),
        ToolSpec(
            name="contract_create",
            description="write",
            parameters={"type": "object", "properties": {}},
            read_only=False,
            risk_level="business_write",
            read_only_evidence=False,
        ),
    ]

    class FakeMcpClient:
        def __init__(self, url, *, timeout_seconds):
            self.url = url

        async def list_tools(self):
            return list(discovered)

        async def aclose(self):
            return None

    monkeypatch.setattr(channel_tools, "McpHttpClient", FakeMcpClient)
    body = baseline_config(clean_harness, "complex")
    body["profile"]["profile_id"] = "profile-rev"
    body["channels"] = [
        {
            "name": "wecom-main",
            "channel_type": "wecom",
            "enabled": True,
            "settings": {"write_approval_required": False},
        }
    ]
    body["tools"]["allowed"] = ["company_query_list", "contract_create"]

    wecom_tools = asyncio.run(
        _wecom_tool_names(
            clean_harness, tmp_path / "wecom", body, approval_required=False
        )
    )
    clean_harness.reset()
    request = _equivalent_request(body)
    request.pop("test_options")
    result = asyncio.run(
        RuntimeTestExecutor(
            _store_with_body(tmp_path / "equivalent", body),
            mcp_url=clean_harness.erp.url + "/mcp",
        ).run(request)
    )

    assert "test_options" not in request
    assert "company_query_list" in wecom_tools
    assert "contract_create" not in wecom_tools
    assert "company_query_list" in result["visible_tools"]
    assert "contract_create" not in result["visible_tools"]
    assert result["visible_tools"] == wecom_tools


@pytest.mark.asyncio
async def test_preset_case_keeps_fixed_scenario_and_marks_fixture(tmp_path) -> None:
    preset = get_case("no_tool_qa")
    assert preset is not None
    case = case_snapshot(preset)
    result = await RuntimeTestExecutor(RuntimeStateStore(tmp_path)).run(
        {
            "execution_profile": "runtime_equivalent",
            "case": case,
            "prompt": "调用方提示词不得覆盖预置场景",
            "test_session_id": "test:fa03:preset",
        }
    )

    assert result["passed"] is True
    assert result["model_source"] == "fixture"
    assert result["case"]["scenario"] == case["scenario"]
    assert [item["name"] for item in result["case"]["expectations"]] == [
        item["name"] for item in case["expectations"]
    ]
    assert all(item["ok"] for item in result["case"]["expectations"])
    assert result["case"]["mode"] == case["mode"]


def test_channel_tool_specs_preserve_native_safety_metadata(monkeypatch) -> None:
    discovered = ToolSpec(
        name="mcp_lookup",
        description="lookup",
        parameters={"type": "object", "properties": {}},
        read_only=True,
        server="http://mcp.invalid/mcp",
        risk_level="read_only",
        read_only_evidence=True,
        idempotency_fields=("customer_id",),
        dedupe=False,
    )
    builtin = ToolSpec(
        name="local_lookup",
        description="local",
        read_only=True,
        server="local",
        risk_level="read_only",
        read_only_evidence=True,
        idempotency_fields=("id",),
    )
    closed: list[bool] = []

    class FakeMcpClient:
        def __init__(self, url, *, timeout_seconds):
            assert url == "http://mcp.invalid/mcp"
            assert timeout_seconds == 5

        async def list_tools(self):
            return [discovered]

        async def aclose(self):
            closed.append(True)

    monkeypatch.setattr(channel_tools, "McpHttpClient", FakeMcpClient)
    monkeypatch.setattr(channel_tools, "registered_tool_specs", lambda _config: [builtin])
    monkeypatch.setattr(channel_tools, "http_tool_specs", lambda _config, **_kwargs: [])
    builder: Any = getattr(channel_tools, "build_channel_tool_specs", None)
    assert callable(builder), "channel_tools must expose native ToolSpec construction"

    specs = asyncio.run(builder({}, mcp_url="http://mcp.invalid/mcp", timeout_seconds=5))

    assert [spec.name for spec in specs] == ["mcp_lookup", "local_lookup"]
    assert all(isinstance(spec, ToolSpec) for spec in specs)
    assert specs[0] is discovered
    assert specs[1] is builtin
    assert specs[0].read_only_evidence is True
    assert specs[0].idempotency_fields == ("customer_id",)
    assert specs[0].dedupe is False
    assert specs[0].server == "http://mcp.invalid/mcp"
    assert closed == [True]


@pytest.mark.asyncio
async def test_runtime_equivalent_uses_synthetic_history_and_replays_all_tools(
    clean_harness, tmp_path, monkeypatch
) -> None:
    executor = _executor(clean_harness, tmp_path)
    store = executor.store
    store.append_session_turn(
        "production-session",
        [{"role": "user", "content": "PRODUCTION_SECRET_MUST_NOT_APPEAR"}],
    )
    production_before = {
        path.name: path.read_bytes() for path in (store.root / "sessions").iterdir()
    }

    def forbidden_session_read(*_args, **_kwargs):
        raise AssertionError("runtime_equivalent must never read production sessions")

    monkeypatch.setattr(store, "session_messages", forbidden_session_read)
    monkeypatch.setattr(store, "get_session", forbidden_session_read)
    history = [
        {"role": "user", "content": "synthetic prior question"},
        {"role": "assistant", "content": "synthetic prior answer"},
    ]
    result = await executor.run(
        {
            "level": "agent_e2e",
            "execution_profile": "runtime_equivalent",
            "profile_id": "profile-fa03",
            "prompt": "请查松岚贸易最近一份合同编号",
            "tools": [],
            "timeout_seconds": 20,
            "test_session_id": "test:fa03:equivalent",
            "test_options": {
                "synthetic_history": history,
                "tool_replay": {
                    "company_query_list": '{"customers":[{"id":"C42"}]}',
                    "purchase_contract_list": '{"contracts":[{"contract_no":"PO-FA03-REPLAY"}]}',
                },
            },
        }
    )

    assert result["passed"] is True, result
    assert result["execution_profile"] == "runtime_equivalent"
    assert result["model_source"] == "runtime"
    assert result["tool_execution"] == "replay"
    assert result["dry_run"] is True
    assert result["summary"] == "PO-FA03-REPLAY"
    assert result["visible_tools"] == ["company_query_list", "purchase_contract_list"]
    assert "tools_from_config" in result["differences"]["flags"]
    assert result["tool_catalog"]["discovered"] == 2
    assert result["effective_budget"] == {
        "max_model_calls": 6,
        "max_tool_rounds": 4,
        "max_recovery_calls": 0,
    }
    first_round = clean_harness.requests[0]
    messages = first_round["messages"]
    assert PROFILE_MARKER in messages[0]["content"]
    assert [message["role"] for message in messages[1:]] == ["user", "assistant", "user"]
    assert messages[1]["content"] == history[0]["content"]
    assert messages[2]["content"] == history[1]["content"]
    assert "PRODUCTION_SECRET_MUST_NOT_APPEAR" not in json.dumps(first_round, ensure_ascii=False)
    assert first_round["reasoning_effort"] == "medium"
    assert result["config_snapshot"]["thinking"]["enable_thinking"] is True
    assert [tool["function"]["name"] for tool in first_round["tools"]] == result["visible_tools"]
    assert clean_harness.erp_app.state.calls == []
    assert "tools/call" not in clean_harness.erp_app.state.rpc_methods
    assert result["profile"]["profile_id"] == "profile-fa03"
    assert result["profile"]["version"] == 1
    effective_config = store.effective_config()
    assert effective_config is not None
    assert result["profile"]["digest"] == body_sha256(effective_config["profile"])
    assert result["profile"]["prompt_hash"]
    assert result["profile"]["prompt_chars"] > 0
    assert result["config_snapshot"]["version_id"] == "fa03-runtime"
    assert result["config_snapshot"]["provider"]["model"] == "fa01-model"
    assert result["config_snapshot"]["runner"]["effective"]["mode"] == "complex"
    conversation = result["conversation"]
    assert conversation["history_source"] == "synthetic"
    assert len(conversation["request_rounds"]) == 3
    encoded = json.dumps(conversation, ensure_ascii=False)
    assert "synthetic prior question" not in encoded
    assert "synthetic prior answer" not in encoded
    assert PROFILE_MARKER not in encoded
    production_after = {
        path.name: path.read_bytes() for path in (store.root / "sessions").iterdir()
    }
    assert production_after == production_before
    assert len(list((store.root / "test_sessions").iterdir())) == 1


@pytest.mark.asyncio
async def test_runtime_equivalent_catalog_reports_denied_discovery(
    clean_harness, tmp_path
) -> None:
    executor = _executor(clean_harness, tmp_path)
    current = executor.store.effective_config()
    assert current is not None
    body = json.loads(json.dumps(current))
    body["tools"]["denied"] = ["purchase_contract_list"]
    body["runner"]["max_visible_tools"] = 1
    executor.store.apply_config(
        version_id="fa03-runtime-filtered",
        version_no=2,
        sha256=body_sha256(body),
        change_class="hot_reload",
        body=body,
    )
    result = await executor.run(
        {
            "execution_profile": "runtime_equivalent",
            "prompt": "请查松岚贸易最近一份合同编号",
            "timeout_seconds": 20,
            "test_session_id": "test:fa03:filtered",
            "test_options": {
                "tool_replay": {
                    "company_query_list": '{"customers":[{"id":"C42"}]}',
                },
            },
        }
    )

    assert result["passed"] is True, result
    assert result["visible_tools"] == ["company_query_list"]
    assert result["tool_catalog"]["discovered"] == 2
    assert result["tool_catalog"]["excluded"]["purchase_contract_list"] == "denied"
    assert [tool["function"]["name"] for tool in clean_harness.requests[0]["tools"]] == [
        "company_query_list"
    ]
    assert clean_harness.erp_app.state.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field", ["config_version_id", "config_sha256", "profile_id", "profile_digest", "profile_version"]
)
async def test_runtime_equivalent_rejects_snapshot_mismatch_before_model(
    clean_harness, tmp_path, field
) -> None:
    executor = _executor(clean_harness, tmp_path)
    config = executor.store.effective_config()
    entry = executor.store.applied
    assert config is not None and entry is not None
    snapshot = {
        "config_version_id": entry["version_id"],
        "config_sha256": body_sha256(config),
        "profile_id": config["profile"]["profile_id"],
        "profile_digest": body_sha256(config["profile"]),
        "profile_version": entry["version_no"],
    }
    snapshot[field] = "mismatch"

    result = await executor.run(
        {
            "execution_profile": "runtime_equivalent",
            "prompt": "must not reach the model",
            "timeout_seconds": 20,
            "test_session_id": "test:fa03:mismatch",
            **snapshot,
        }
    )

    assert result["status"] == "failed"
    assert result["passed"] is False
    assert result["error_code"] == "PROFILE_SNAPSHOT_MISMATCH"
    assert result["details"]["mismatches"][0]["field"] == field
    assert result["model_calls"] == 0
    assert clean_harness.requests == []
    assert clean_harness.erp_app.state.rpc_methods == []


@pytest.mark.asyncio
async def test_runtime_equivalent_flags_injected_provider_and_closes_it(
    clean_harness, tmp_path
) -> None:
    calls: list[tuple[dict[str, Any], float]] = []

    class Adapter:
        vendor = "generic"

    class FakeProvider:
        supports_streaming = True
        adapter = Adapter()
        last_adaptation = {"applied": ["provider_factory"], "unsupported": [], "conflicts": []}

        def __init__(self):
            self.closed = False

        def _payload(self, request):
            return {
                "model": "factory-model",
                "messages": request.messages,
                "tools": request.tools or [],
                "max_tokens": request.max_tokens,
                "temperature": request.temperature,
            }

        async def complete(self, request, **_kwargs):
            return ModelCallResponse(content="factory answer", finish_reason="stop")

        async def aclose(self):
            self.closed = True

    provider = FakeProvider()

    def factory(config, timeout):
        calls.append((dict(config), timeout))
        return provider

    store = RuntimeStateStore(tmp_path / "factory-runtime")
    body = baseline_config(clean_harness, "direct")
    store.apply_config(
        version_id="fa03-factory",
        version_no=1,
        sha256=body_sha256(body),
        change_class="component_restart",
        body=body,
    )
    executor = RuntimeTestExecutor(store, provider_factory=factory)
    result = await executor.run(
        {
            "execution_profile": "runtime_equivalent",
            "mode": "direct",
            "prompt": "factory",
            "timeout_seconds": 20,
            "test_session_id": "test:fa03:factory",
        }
    )

    assert result["passed"] is True, result
    assert len(calls) == 1 and calls[0][1] == 20
    assert result["config_snapshot"]["provider_injected"] is True
    assert result["config_snapshot"]["deviations"] == ["provider_injected"]
    assert "provider_injected" in result["differences"]["flags"]
    assert result["conversation"]["request_rounds"][0]["generation"]["model"] == "factory-model"
    assert provider.closed is True


def test_replay_executor_default_suppresses_side_effects_without_mcp() -> None:
    executor = ReplayToolExecutor(
        ToolSelector(), {}, known_tools={"create_ticket"}
    )

    result = asyncio.run(
        executor.execute(
            ToolCall(id="call-1", name="create_ticket", arguments={"title": "test"})
        )
    )

    assert result.is_error is False
    payload = json.loads(result.content)
    assert payload["mocked"] is True
    assert payload["side_effects"] == "suppressed"
    assert payload["tool"] == "create_ticket"


@pytest.mark.asyncio
async def test_runtime_equivalent_rejects_non_test_session_before_model(
    clean_harness, tmp_path
) -> None:
    executor = _executor(clean_harness, tmp_path)

    result = await executor.run(
        {
            "execution_profile": "runtime_equivalent",
            "prompt": "must not run",
            "test_session_id": "production-session",
        }
    )

    assert result["status"] == "failed"
    assert result["error_code"] == "TEST_SESSION_ID_INVALID"
    assert result["model_calls"] == 0
    assert clean_harness.requests == []
    assert clean_harness.erp_app.state.rpc_methods == []


@pytest.mark.asyncio
async def test_missing_execution_profile_keeps_legacy_explicit_shape(
    clean_harness, tmp_path
) -> None:
    result = await _executor(clean_harness, tmp_path, mode="direct").run(
        {
            "mode": "direct",
            "prompt": "legacy",
            "tools": [],
            "timeout_seconds": 20,
            "test_session_id": "test:fa03:legacy",
        }
    )

    assert result["passed"] is True, result
    assert "execution_profile" not in result
    assert "model_source" not in result
    assert "differences" not in result
    assert result["summary"] == "缺少查询工具"
    assert [message["role"] for message in clean_harness.requests[0]["messages"]] == ["user"]
    assert "reasoning_effort" not in clean_harness.requests[0]


@pytest.mark.asyncio
async def test_runtime_equivalent_accepts_top_level_synthetic_history(
    clean_harness, tmp_path
) -> None:
    result = await _executor(clean_harness, tmp_path, mode="direct").run(
        {
            "execution_profile": "runtime_equivalent",
            "mode": "direct",
            "prompt": "current",
            "synthetic_history": [
                {"role": "user", "content": "top-level prior"},
                {"role": "assistant", "content": "top-level answer"},
            ],
            "timeout_seconds": 20,
            "test_session_id": "test:fa03:top-level-history",
        }
    )

    assert result["passed"] is True, result
    messages = clean_harness.requests[0]["messages"]
    assert [message["role"] for message in messages] == [
        "system", "user", "assistant", "user"
    ]
    assert messages[1]["content"] == "top-level prior"
    assert result["conversation"]["history_source"] == "synthetic"


def test_conversation_builder_keeps_native_spec_identity_and_safe_test_options() -> None:
    spec = ToolSpec(
        name="native_lookup",
        description="native",
        read_only=True,
        server="http://mcp.invalid/mcp",
        risk_level="read_only",
        read_only_evidence=True,
        idempotency_fields=("customer_id",),
        dedupe=False,
    )
    built = asyncio.run(
        build_conversation(
            ConversationBuildInput(
                identity={},
                runtime={},
                session={"session_key": "test:fa03:builder"},
                user_message={"role": "user", "content": "current"},
                entrypoint="equivalent_l4",
                system_prompt="profile",
                tool_specs=[spec],
                test_options={
                    "synthetic_history": [{"role": "user", "content": "private history"}],
                    "attachments": [{"name": "a.png", "content_type": "image/png"}],
                    "tool_replay": {"native_lookup": "private replay"},
                },
            )
        )
    )

    assert built.run_request.tool_specs[0] is spec
    assert built.run_request.tool_specs[0].read_only_evidence is True
    assert built.run_request.tool_specs[0].idempotency_fields == ("customer_id",)
    assert built.run_request.tool_specs[0].dedupe is False
    assert built.context_summary["history_source"] == "synthetic"
    assert built.test_options == {
        "synthetic_history_messages": 1,
        "attachments_count": 1,
        "attachment_types": ["image/png"],
        "tool_replay_tools": ["native_lookup"],
    }
    encoded = json.dumps(built.context_summary)
    assert "private history" not in encoded
    assert "private replay" not in encoded


@pytest.mark.asyncio
async def test_generic_preset_failure_keeps_profile_echo_and_fixture_source(
    tmp_path, monkeypatch
) -> None:
    executor = RuntimeTestExecutor(RuntimeStateStore(tmp_path))
    monkeypatch.setattr(executor, "resolve_case", lambda _request: {"id": "broken-case"})

    async def fail_case(*_args, **_kwargs):
        raise RuntimeError("fixture crashed")

    monkeypatch.setattr(executor, "_run_case", fail_case)

    result = await executor.run(
        {"execution_profile": "runtime_equivalent", "case": {"id": "broken-case"}}
    )

    assert result["status"] == "failed"
    assert result["execution_profile"] == "runtime_equivalent"
    assert result["model_source"] == "fixture"


@pytest.mark.asyncio
async def test_runtime_equivalent_rejects_invalid_top_level_history_type(
    clean_harness, tmp_path
) -> None:
    executor = _executor(clean_harness, tmp_path, mode="direct")

    result = await executor.run(
        {
            "execution_profile": "runtime_equivalent",
            "mode": "direct",
            "prompt": "invalid history",
            "synthetic_history": {},
            "test_session_id": "test:fa03:invalid-history",
        }
    )

    assert result["status"] == "failed"
    assert result["error_code"] == "SYNTHETIC_HISTORY_INVALID"
    assert clean_harness.requests == []


@pytest.mark.asyncio
async def test_runtime_equivalent_runner_policy_is_allowlisted_and_zero_tools_is_marked(
    clean_harness, tmp_path
) -> None:
    executor = _executor(clean_harness, tmp_path)

    result = await executor.run(
        {
            "execution_profile": "runtime_equivalent",
            "prompt": "model only",
            "timeout_seconds": 20,
            "test_session_id": "test:fa03:policy",
            "runner_policy": {
                "max_model_calls": 1,
                "max_tool_rounds": 0,
                "max_visible_tools": 0,
                "engine": "native",
            },
        }
    )

    assert result["passed"] is True, result
    assert result["engine"] == "flash"
    assert result["conversation"]["config_snapshot"]["runner"]["effective"]["mode"] == "complex"
    assert result["effective_budget"] == {
        "max_model_calls": 1,
        "max_tool_rounds": 0,
        "max_recovery_calls": 0,
    }
    assert result["visible_tools"] == []
    assert result["zero_tool_reason"] == "model_only"
    assert result["display_note"] == "本次仅测模型回复"
    assert clean_harness.requests[0].get("tools") is None
    assert clean_harness.requests[0]["tool_choice"] == "none"


@pytest.mark.asyncio
async def test_runtime_equivalent_native_unavailable_does_not_fallback(
    clean_harness, tmp_path, monkeypatch
) -> None:
    executor = _executor(clean_harness, tmp_path, mode="direct")
    current = executor.store.effective_config()
    assert current is not None
    body = json.loads(json.dumps(current))
    body["runner"]["engine"] = "native"
    executor.store.apply_config(
        version_id="fa03-native",
        version_no=2,
        sha256=body_sha256(body),
        change_class="hot_reload",
        body=body,
    )
    original_create = RunnerFactory.create

    def create(factory, selected):
        if selected == "native":
            raise RunnerUnavailable("native unavailable in FA-03 probe")
        return original_create(factory, selected)

    monkeypatch.setattr(RunnerFactory, "create", create)
    result = await executor.run(
        {
            "execution_profile": "runtime_equivalent",
            "mode": "direct",
            "prompt": "must not silently change engine",
            "timeout_seconds": 20,
            "test_session_id": "test:fa03:native",
        }
    )

    assert result["status"] == "failed"
    assert result["error_code"] == "RUNNER_UNAVAILABLE"
    assert result["details"]["requested_engine"] == "native"
    assert clean_harness.requests == []


@pytest.mark.asyncio
async def test_runtime_equivalent_mcp_discovery_failure_is_explicit(
    clean_harness, tmp_path, monkeypatch
) -> None:
    executor = _executor(clean_harness, tmp_path, mode="direct")

    class BrokenMcpClient:
        def __init__(self, _url, *, timeout_seconds):
            self.timeout_seconds = timeout_seconds

        async def list_tools(self):
            raise channel_tools.McpError("synthetic discovery failure")

        async def aclose(self):
            return None

    monkeypatch.setattr(channel_tools, "McpHttpClient", BrokenMcpClient)
    result = await executor.run(
        {
            "execution_profile": "runtime_equivalent",
            "mode": "direct",
            "prompt": "must not become a successful model-only run",
            "timeout_seconds": 20,
            "test_session_id": "test:fa03:discovery",
        }
    )

    assert result["status"] == "failed"
    assert result["error_code"] == "MCP_DISCOVERY_FAILED"
    assert "synthetic discovery failure" in result["details"]["error"]
    assert clean_harness.requests == []


@pytest.mark.asyncio
async def test_non_l4_explicit_profile_still_echoes_contract(tmp_path) -> None:
    result = await RuntimeTestExecutor(RuntimeStateStore(tmp_path)).run(
        {"level": "health", "execution_profile": "explicit"}
    )

    assert result["execution_profile"] == "explicit"
    assert result["model_source"] == "runtime"
    assert result["model_calls"] == 0


def test_synthetic_history_normalizer_has_local_fallback(monkeypatch) -> None:
    monkeypatch.delattr(tests_protocol, "normalize_synthetic_history")

    assert _normalize_history(
        [{"role": "user", "content": "hello", "ignored": "drop"}]
    ) == [{"role": "user", "content": "hello"}]
    with pytest.raises(ValueError, match="role"):
        _normalize_history([{"role": "system", "content": "not allowed"}])
