"""FA-05 Console contract: persist business conclusions and project stable views."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

from console.api.schemas import TestOut as ApiTestOut
from console.services import test_report_service, test_service

FA05_RESULT = {
    "task_status": "success",
    "task_reason": "required_evidence_matched",
    "evaluation_basis": "assertion",
    "missing_steps": ["confirm_side_effect"],
    "technical_passed": False,
}
FA05_DEFAULTS = {
    "task_status": "unknown",
    "task_reason": "not_evaluated",
    "evaluation_basis": "unverified",
    "missing_steps": [],
}


class RecordingSession:
    def __init__(self) -> None:
        self.added: list[Any] = []
        self.flushes = 0

    def add(self, value: Any) -> None:
        self.added.append(value)

    def flush(self) -> None:
        self.flushes += 1


def make_run(result: dict[str, Any] | None = None) -> Any:
    return SimpleNamespace(
        id="run-fa05",
        runtime_id="runtime-fa05",
        level="agent_e2e",
        mode="fast_tool",
        status="running",
        request_json=json.dumps(
            {
                "level": "agent_e2e",
                "mode": "fast_tool",
                "timeout_seconds": 40,
                "save_transcript": False,
                "test_session_id": "test:runtime-fa05:run-fa05",
            }
        ),
        metrics_json="{}",
        result_json=json.dumps(result or {}),
        created_by=None,
        created_at="2026-12-13T00:00:00Z",
        finished_at=None,
    )


def test_apply_result_persists_fa05_fields_and_model_finish_reason() -> None:
    db = RecordingSession()
    run = make_run()
    payload = {
        "status": "succeeded",
        "passed": True,
        **FA05_RESULT,
        "model_finish_reason": "length",
    }

    returned = test_service.apply_result(db, run, payload)

    stored = json.loads(run.result_json)
    assert returned is run
    assert db.added == [run]
    assert db.flushes == 1
    for key, value in {**FA05_RESULT, "model_finish_reason": "length"}.items():
        assert stored[key] == value


def test_apply_result_keeps_legacy_payload_fields_absent_in_storage() -> None:
    run = make_run()

    test_service.apply_result(
        RecordingSession(), run, {"status": "succeeded", "passed": True}
    )

    stored = json.loads(run.result_json)
    for key in (*FA05_RESULT, "model_finish_reason"):
        assert key not in stored


def test_serialize_projects_fa05_defaults_for_legacy_payload() -> None:
    run = make_run()
    test_service.apply_result(
        RecordingSession(), run, {"status": "succeeded", "passed": True}
    )

    result = test_service.serialize(run)["result"]

    for key, value in FA05_DEFAULTS.items():
        assert result[key] == value
    assert "technical_passed" not in result
    assert "model_finish_reason" not in result


def test_serialize_projects_fa05_defaults_without_rewriting_legacy_record() -> None:
    run = make_run({"passed": True, "finish_reason": "stop"})
    stored_before = run.result_json

    result = test_service.serialize(run)["result"]

    for key, value in FA05_DEFAULTS.items():
        assert result[key] == value
    assert "technical_passed" not in result
    assert "model_finish_reason" not in result
    assert run.result_json == stored_before


def test_serialize_preserves_explicit_false_and_model_finish_reason() -> None:
    run = make_run({**FA05_RESULT, "model_finish_reason": "tool_calls"})

    result = ApiTestOut(**test_service.serialize(run)).model_dump()["result"]

    for key, value in {**FA05_RESULT, "model_finish_reason": "tool_calls"}.items():
        assert result[key] == value


def test_unknown_business_enums_pass_through_without_reclassification() -> None:
    payload = {"task_status": "future_status", "task_reason": "future_reason",
               "evaluation_basis": "future_basis", "missing_steps": ["future_step"]}
    run = make_run(payload)

    serialized = ApiTestOut(**test_service.serialize(run)).model_dump()["result"]
    view = test_report_service.run_view(run)

    for key, value in payload.items():
        assert serialized[key] == value
        assert view[key] == value


def test_run_view_uses_same_fa05_defaults_as_api() -> None:
    view = test_report_service.run_view(make_run({"passed": True}))

    for key, value in FA05_DEFAULTS.items():
        assert view[key] == value
    assert "technical_passed" not in view
    assert "model_finish_reason" not in view


def test_run_view_preserves_fa05_fields_and_model_finish_reason() -> None:
    view = test_report_service.run_view(
        make_run({**FA05_RESULT, "model_finish_reason": "tool_calls"})
    )

    for key, value in {**FA05_RESULT, "model_finish_reason": "tool_calls"}.items():
        assert view[key] == value


def test_report_exports_fa05_mapping(monkeypatch: Any) -> None:
    monkeypatch.setattr(
        test_report_service,
        "baseline",
        lambda *args, **kwargs: {"source": "none", "available": False, "samples": 0},
    )
    run = make_run({**FA05_RESULT, "model_finish_reason": "length"})

    report = test_report_service.build_report(
        RecordingSession(), runtime=None, runs=[run], generated_by=None
    )
    view = report["runs"][0]
    for key, value in {**FA05_RESULT, "model_finish_reason": "length"}.items():
        assert view[key] == value

    body, media_type, _filename = test_report_service.serialize_report(report, format="json")
    exported = json.loads(body.decode("utf-8"))["runs"][0]
    for key, value in {**FA05_RESULT, "model_finish_reason": "length"}.items():
        assert exported[key] == value
    assert media_type == "application/json; charset=utf-8"

    markdown = test_report_service.render_markdown(report)
    assert "## 业务结论" in markdown
    assert "required_evidence_matched" in markdown
    assert "assertion" in markdown
    assert "confirm_side_effect" in markdown
    assert "length" in markdown
