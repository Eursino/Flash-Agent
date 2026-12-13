"""FA-02 R1 regression probes for the two MAJOR and seven MINOR review findings."""
from __future__ import annotations

import asyncio
import json

from runtime.conversation_builder import ConversationBuildInput, build_conversation
from runtime.types import ToolSpec
from tests.baseline_v14.conftest import clean_harness, harness


def _build(**overrides):
    values = {
        "identity": {},
        "runtime": {},
        "session": {},
        "user_message": {"role": "user", "content": "x"},
        "entrypoint": "equivalent_l4",
        "tool_specs": [],
        "context_window": 32768,
    }
    values.update(overrides)
    return asyncio.run(build_conversation(ConversationBuildInput(**values)))


def test_nested_to_openai_tool_shape_is_selected():
    spec = ToolSpec(
        name="lookup",
        description="d",
        parameters={"type": "object", "properties": {}},
        read_only=True,
    )
    result = _build(tool_specs=[spec.to_openai()])
    assert [item.name for item in result.run_request.tool_specs] == ["lookup"]


def test_tool_spec_metadata_is_preserved():
    spec = ToolSpec(
        name="lookup",
        description="d",
        parameters={"type": "object", "properties": {}},
        read_only=True,
        server="mcp",
        risk_level="read_only",
        read_only_evidence=True,
        idempotency_fields=("id",),
        dedupe=False,
    )
    result = _build(tool_specs=[spec])
    fitted = result.run_request.tool_specs[0]
    assert fitted.name == "lookup"
    assert fitted.read_only is True
    assert fitted.server == "mcp"
    assert fitted.risk_level == "read_only"
    assert fitted.read_only_evidence is True
    assert fitted.idempotency_fields == ("id",)
    assert fitted.dedupe is False
    assert fitted.effective_risk_level == "read_only"


def test_wecom_entrypoint_exposes_redacted_conversation(clean_harness, tmp_path):
    from tests.baseline_v14.conftest import run_channel

    result = asyncio.run(run_channel(clean_harness, tmp_path, mode="fast_tool"))
    assert "conversation" in result
    conversation = result["conversation"]
    assert conversation["entrypoint"] == "wecom"
    assert conversation["config_snapshot_id"]
    assert len(conversation["request_rounds"]) == 2
    encoded = json.dumps(conversation, ensure_ascii=False)
    assert "请查松岚贸易" not in encoded
    assert "api_key" not in encoded
    real_call_id = next(
        call["id"]
        for message in clean_harness.requests[1]["messages"]
        for call in message.get("tool_calls") or []
    )
    assert real_call_id not in encoded


def test_channel_run_result_legacy_fields_are_byte_identical():
    from runtime.channels.runner_result import ChannelRunResult

    run = ChannelRunResult.from_execute_result({
        "final_content": "ok",
        "succeeded": True,
        "state": "completed",
        "stop_reason": "completed",
        "user_message": "",
        "error": None,
    })
    assert run.as_dict() == {
        "reply": "ok",
        "succeeded": True,
        "user_message": "",
        "error": None,
        "state": "completed",
        "stop_reason": "completed",
        "approval_required": False,
        "pending_tool_calls": [],
        "approval_reason": "",
        "executed": False,
        "executed_tools": 0,
        "executed_call_ids": [],
        "run_status": "completed",
        "executed_tool_calls": [],
    }


def test_channel_run_result_with_conversation_preserves_legacy_fields():
    from runtime.channels.runner_result import ChannelRunResult

    execute_result = {
        "final_content": "ok",
        "succeeded": True,
        "state": "completed",
        "stop_reason": "completed",
        "user_message": "",
        "error": None,
        "tool_results": [
            {"call_id": "call-1", "name": "lookup", "is_error": False},
        ],
    }
    conversation = {
        "entrypoint": "wecom",
        "config_snapshot": {"runner": {"mode": "fast_tool"}},
        "request_rounds": [],
    }
    legacy = ChannelRunResult.from_execute_result(execute_result).as_dict()
    with_conversation = ChannelRunResult.from_execute_result({
        **execute_result,
        "metadata": {"conversation": conversation},
    }).as_dict()

    assert set(with_conversation) == set(legacy) | {"conversation"}
    assert with_conversation["conversation"] == conversation
    assert {key: with_conversation[key] for key in legacy} == legacy


def test_trimmed_messages_with_system_is_zero():
    result = _build(system_prompt="profile")
    assert result.context_summary["trimmed_messages"] == 0


def test_trimmed_messages_matches_dropped_input_messages():
    history = [
        {"role": "user" if index % 2 == 0 else "assistant", "content": "old" * 200}
        for index in range(40)
    ]
    result = _build(session={"history": history}, system_prompt="profile", context_window=4096)
    dropped = result.context_summary["context"]["dropped_messages"]
    assert dropped > 0
    assert result.context_summary["trimmed_messages"] == dropped


def test_snapshot_records_configured_and_effective_runner(clean_harness, tmp_path):
    from tests.baseline_v14.conftest import run_direct

    result = asyncio.run(run_direct(clean_harness, tmp_path, mode="fast_tool"))
    conversation = result["metadata"]["conversation"]
    runner = conversation["config_snapshot"]["runner"]
    assert runner["configured"] == {
        "mode": "complex",
        "max_model_calls": 6,
        "max_tool_rounds": 4,
        "max_recovery_calls": 0,
    }
    assert runner["effective"] == {
        "mode": "fast_tool",
        "max_model_calls": 2,
        "max_tool_rounds": 1,
        "max_recovery_calls": 0,
    }
    effective_budget = {
        key: runner["effective"][key]
        for key in ("max_model_calls", "max_tool_rounds", "max_recovery_calls")
    }
    assert conversation["request_rounds"][0]["effective_budget"] == effective_budget


def test_catalog_stages_follow_schema_then_policy_order():
    result = _build(catalog={
        "discovered": 5,
        "builtin": 2,
        "pre_policy": 7,
        "policy_excluded": {"p1": "write_policy", "p2": "denied"},
        "schema_dropped": {
            "s1": "schema_budget",
            "s2": "schema_budget",
            "s3": "schema_budget",
        },
    }, authorized=["a", "b"], denied=["p2"], max_visible_tools=2)
    catalog = result.tool_catalog_summary
    assert catalog["stages"] == [7, 4, 2]
    assert catalog["stage_details"]["after_schema"] == 4
    assert catalog["stage_details"]["after_write_policy"] == 3
    assert catalog["stage_details"]["after_denied"] == 2
    assert catalog["stage_details"]["after_visible_limit"] == 2


def test_profile_overflow_warning_is_preserved(monkeypatch):
    import runtime.conversation_builder as builder
    from runtime.context_budget import ContextBudget

    warnings = []

    class FakeLogger:
        def warning(self, message, *args):
            warnings.append(message % args)

    monkeypatch.setattr(builder, "logger", FakeLogger(), raising=False)
    budget = ContextBudget.for_window(4096)
    result = builder.context_budget_with_prompt(budget, "x" * 20000)
    assert result is budget
    assert warnings
    assert "context_window" in warnings[0]


def test_nested_secrets_are_removed_from_snapshot_without_mutating_input():
    secret = "nested-secret-value"
    snapshot = {
        "provider": {
            "api_key": secret,
            "nested": [{"api_key_ref": secret}, {"safe": "kept"}],
        },
        "api_key_ref": secret,
    }
    result = _build(config_snapshot=snapshot)
    encoded = json.dumps(result.config_snapshot, ensure_ascii=False)
    assert secret not in encoded
    assert "api_key" not in encoded
    assert result.config_snapshot["provider"]["nested"] == [{}, {"safe": "kept"}]
    assert snapshot["provider"]["api_key"] == secret
    assert snapshot["provider"]["nested"][0]["api_key_ref"] == secret


def test_builder_documents_fa03_boundary():
    import runtime.conversation_builder as builder

    text = f"{builder.__doc__}\n{builder.build_conversation.__doc__}"
    assert "FA-03" in text
    assert "pure" in text.lower()
    assert "attachments" in text


def test_fa02_evidence_hygiene_assets_and_scanner(tmp_path):
    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    probe = root / "scripts/probes/fa02_equivalence_probe.py"
    compare = root / "scripts/probes/fa02_compare_equivalence.py"
    scanner = root / "scripts/probes/fa02_scan_credentials.py"
    assert probe.is_file()
    assert compare.is_file()
    assert scanner.is_file()

    secret = "scanner-test-secret"
    secret_env = tmp_path / "pg.env"
    secret_env.write_text(f"PG_OWNER_PASSWORD={secret}\n", encoding="utf-8")
    scan_root = tmp_path / "repo"
    (scan_root / "tests").mkdir(parents=True)
    (scan_root / "docs/evidence").mkdir(parents=True)
    (scan_root / "code.py").write_text(f"VALUE = {secret!r}\n", encoding="utf-8")
    (scan_root / "tests/test_clean.py").write_text("VALUE = 1\n", encoding="utf-8")
    (scan_root / "docs/evidence/clean.log").write_text("clean\n", encoding="utf-8")
    completed = subprocess.run(
        [
            sys.executable,
            str(scanner),
            "--root",
            str(scan_root),
            "--secret-env",
            str(secret_env),
            "--scan",
            "code.py",
            "tests",
            "docs/evidence",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 1, completed.stdout + completed.stderr
    report = json.loads(completed.stdout)
    assert report["files_scanned"] == 3
    assert report["match_count"] == 1
    assert report["matches"][0]["file"] == "code.py"


def test_engine_fallback_snapshot_records_requested_actual_and_reason(
    clean_harness, tmp_path, monkeypatch
):
    import httpx

    import runtime.runner_factory as runner_factory
    from runtime.config_store import RuntimeStateStore
    from runtime.service import create_app
    from tests.baseline_v14.conftest import config

    monkeypatch.setattr(runner_factory, "nanobot_available", lambda: False)
    body = config(clean_harness, "complex")
    body["runner"]["engine"] = "native"
    root = tmp_path / "runtime"
    store = RuntimeStateStore(root)
    store.apply_config(
        version_id="fa01",
        version_no=1,
        sha256="fa01",
        change_class="component_restart",
        body=body,
    )
    app = create_app(store=store, state_dir=str(root), enable_channels=False)

    async def scenario():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://fa02.local") as client:
            return await client.post(
                "/v1/execute",
                json={"messages": [{"role": "user", "content": "hi"}], "mode": "complex"},
            )

    response = asyncio.run(scenario())
    assert response.status_code == 200
    payload = response.json()
    assert payload["engine"] == "flash"
    assert payload["metadata"]["fallback_from"] == "native"
    snapshot = payload["metadata"]["conversation"]["config_snapshot"]
    assert snapshot["engine_requested"] == "native"
    assert snapshot["engine_actual"] == "flash"
    assert snapshot["fallback_reason"]
