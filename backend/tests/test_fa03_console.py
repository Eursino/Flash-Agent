"""FA-03 Console/control-plane contract tests (strict TDD)."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import Any

import pytest
from pydantic import ValidationError

import console.api.schemas as console_schemas
from console.api.errors import ApiError
from console.control.plane import ControlPlane
from console.db.models import Runtime, TestRun
from console.services import config_service, test_case_service, test_service
from shared.protocols import tests as tests_protocol
from shared.protocols.config_schema import default_runtime_config


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _make_runtime(app, *, capabilities: list[str] | None = None) -> str:
    runtime_id = str(uuid.uuid4())
    with app.state.session_factory() as db:
        db.add(
            Runtime(
                id=runtime_id,
                node_id=None,
                name=f"rt-fa03-{runtime_id[:8]}",
                status="online",
                runtime_version="0.1.0",
                protocol_version="1.0",
                capabilities_json=json.dumps(capabilities or []),
                created_at=_now(),
                updated_at=_now(),
            )
        )
        db.commit()
    return runtime_id


def _profile_body(*, profile_id: str = "profile-fa03", mode: str = "complex") -> dict[str, Any]:
    body = default_runtime_config()
    body["runner"]["mode"] = mode
    if mode == "complex":
        body["runner"].update({"max_model_calls": 6, "max_tool_rounds": 4})
    elif mode == "direct":
        body["runner"].update({"max_model_calls": 1, "max_tool_rounds": 0})
    body["profile"] = {
        "profile_id": profile_id,
        "profile_slug": f"slug-{profile_id}",
        "profile_name": "FA03 profile",
        "assembled_sha256": "a" * 64,
        "prompt_chars": 3,
        "prompt_limit": 65536,
        "manifest": [],
        "documents": [],
    }
    return body


def _make_version(
    app,
    runtime_id: str,
    body: dict[str, Any],
    *,
    status: str = "published",
    applied: bool = True,
    applied_body: dict[str, Any] | None = None,
) -> tuple[str, int]:
    with app.state.session_factory() as db:
        template = config_service.create_template(
            db,
            name=f"fa03-tpl-{uuid.uuid4().hex[:8]}",
            scope_type="runtime",
            scope_id=runtime_id,
            body=body,
            created_by=None,
        )
        version = config_service.create_version(
            db,
            template_id=template.id,
            body=body,
            change_summary="FA03 test version",
            created_by=None,
        )
        version.status = status
        if status == "published":
            version.published_at = _now()
        runtime = db.get(Runtime, runtime_id)
        assert runtime is not None
        if applied:
            runtime.applied_version_id = version.id
        if applied_body is not None:
            runtime.applied_config_json = config_service.canonical_json(applied_body)
        db.add(version)
        db.add(runtime)
        db.commit()
        return version.id, version.version_no


def _post_test(client, headers: dict[str, str], runtime_id: str, key: str, **body: Any):
    return client.post(
        f"/api/v1/runtimes/{runtime_id}/tests",
        json={"level": "agent_e2e", **body},
        headers={**headers, "Idempotency-Key": key},
    )


def _request_json(app, run_id: str) -> dict[str, Any]:
    with app.state.session_factory() as db:
        run = db.get(TestRun, run_id)
        assert run is not None
        return json.loads(run.request_json)


def _result_json(app, run_id: str) -> dict[str, Any]:
    with app.state.session_factory() as db:
        run = db.get(TestRun, run_id)
        assert run is not None
        return json.loads(run.result_json)


def _make_service_run(
    app,
    runtime_id: str,
    *,
    key: str,
    execution_profile: str | None = None,
    synthetic_history: list[dict[str, Any]] | None = None,
    profile_id: str | None = None,
    profile_snapshot: dict[str, Any] | None = None,
) -> str:
    with app.state.session_factory() as db:
        run, _ = test_service.create_test_run(
            db,
            runtime_id=runtime_id,
            level="agent_e2e",
            mode="fast_tool",
            prompt="FA03",
            tool_policy="mock_write_tools",
            timeout_seconds=20,
            save_transcript=False,
            idempotency_key=key,
            created_by=None,
            execution_profile=execution_profile,
            synthetic_history=synthetic_history,
            profile_id=profile_id,
            profile_snapshot=profile_snapshot,
        )
        db.commit()
        return run.id


class _OnlineHub:
    def is_online(self, kind: str, device_id: str) -> bool:
        return True


# ---------------------------------------------------------------------------
# Schema / shared protocol
# ---------------------------------------------------------------------------


def test_protocol_constants_and_test_create_defaults() -> None:
    assert tests_protocol.EXECUTION_PROFILES == ("runtime_equivalent", "explicit")
    assert tests_protocol.RUNTIME_EQUIVALENT_CAPABILITY == "test_execution_profile"

    payload = console_schemas.TestCreate(level="agent_e2e")
    assert payload.execution_profile is None
    assert payload.mode is None
    assert payload.synthetic_history == []


def test_synthetic_history_is_normalized_to_role_and_content() -> None:
    payload = console_schemas.TestCreate(
        level="agent_e2e",
        execution_profile="explicit",
        synthetic_history=[{"role": "user", "content": "hello", "ignored": "drop"}],
    )
    assert payload.synthetic_history == [{"role": "user", "content": "hello"}]


@pytest.mark.parametrize(
    "history",
    [
        [{"role": "system", "content": "not allowed"}],
        [{"role": ["user"], "content": "not a string role"}],
        [{"role": "user", "content": "x" * 4001}],
        [{"role": "user", "content": "x"}] * 21,
        ["not-a-message"],
        [{"role": "user", "content": 123}],
    ],
)
def test_synthetic_history_rejects_invalid_messages(history: list[Any]) -> None:
    with pytest.raises(ValidationError):
        console_schemas.TestCreate(level="agent_e2e", synthetic_history=history)


# ---------------------------------------------------------------------------
# Service persistence / idempotency
# ---------------------------------------------------------------------------


def test_execution_profile_requires_l4(app) -> None:
    runtime_id = _make_runtime(app)
    with app.state.session_factory() as db:
        with pytest.raises(ApiError) as caught:
            test_service.create_test_run(
                db,
                runtime_id=runtime_id,
                level="health",
                mode="direct",
                prompt="FA03",
                tool_policy="mock_write_tools",
                timeout_seconds=10,
                save_transcript=False,
                idempotency_key="fa03-profile-non-l4",
                created_by=None,
                execution_profile="explicit",
            )
    assert caught.value.status_code == 400
    assert caught.value.code == "EXECUTION_PROFILE_REQUIRES_L4"


def test_service_persists_equivalent_snapshot_and_synthetic_history(app) -> None:
    runtime_id = _make_runtime(app)
    snapshot = {
        "profile_version": 3,
        "profile_digest": "b" * 64,
        "config_version_id": "config-v1",
        "config_sha256": "c" * 64,
    }
    history = [{"role": "user", "content": "prior turn"}]
    run_id = _make_service_run(
        app,
        runtime_id,
        key="fa03-service-equivalent",
        execution_profile="runtime_equivalent",
        profile_id="profile-fa03",
        synthetic_history=history,
        profile_snapshot=snapshot,
    )
    request = _request_json(app, run_id)
    assert request["execution_profile"] == "runtime_equivalent"
    assert request["profile_id"] == "profile-fa03"
    assert request["synthetic_history"] == history
    for key, value in snapshot.items():
        assert request[key] == value


def test_service_persists_explicit_history_without_snapshot_fields(app) -> None:
    runtime_id = _make_runtime(app)
    history = [{"role": "assistant", "content": "prior answer"}]
    run_id = _make_service_run(
        app,
        runtime_id,
        key="fa03-service-explicit",
        execution_profile="explicit",
        synthetic_history=history,
    )
    request = _request_json(app, run_id)
    assert request["execution_profile"] == "explicit"
    assert request["synthetic_history"] == history
    assert "profile_version" not in request
    assert "profile_digest" not in request
    assert "config_version_id" not in request
    assert "config_sha256" not in request


def test_service_legacy_request_shape_ignores_new_profile_inputs(app) -> None:
    runtime_id = _make_runtime(app)
    run_id = _make_service_run(
        app,
        runtime_id,
        key="fa03-service-legacy",
        profile_id="legacy-ignored",
        synthetic_history=[{"role": "user", "content": "not persisted"}],
        profile_snapshot={"profile_version": 9, "config_version_id": "ignored"},
    )
    request = _request_json(app, run_id)
    assert request["profile_id"] == "legacy-ignored"
    assert "execution_profile" not in request
    assert "synthetic_history" not in request
    assert "profile_version" not in request
    assert "profile_digest" not in request
    assert "config_version_id" not in request
    assert "config_sha256" not in request


@pytest.mark.parametrize(
    "changes",
    [
        {"execution_profile": "explicit", "profile_id": None},
        {"profile_id": None},
        {"synthetic_history": [{"role": "user", "content": "changed"}]},
    ],
)
def test_service_idempotency_conflicts_on_new_fields(app, changes: dict[str, Any]) -> None:
    runtime_id = _make_runtime(app)
    base = {
        "key": "fa03-service-idempotency",
        "execution_profile": "runtime_equivalent",
        "profile_id": "profile-fa03",
        "synthetic_history": [{"role": "user", "content": "original"}],
        "profile_snapshot": {"profile_version": 1, "config_version_id": "v1"},
    }
    first_id = _make_service_run(app, runtime_id, **base)
    with pytest.raises(ApiError) as excinfo:
        _make_service_run(app, runtime_id, **{**base, **changes})
    assert excinfo.value.status_code == 409
    assert excinfo.value.code == "IDEMPOTENCY_CONFLICT"
    with app.state.session_factory() as db:
        assert db.query(TestRun).count() == 1
        assert db.get(TestRun, first_id) is not None


def test_service_replays_identical_new_profile_request(app) -> None:
    runtime_id = _make_runtime(app)
    kwargs = {
        "key": "fa03-service-replay",
        "execution_profile": "explicit",
        "synthetic_history": [{"role": "user", "content": "same"}],
    }
    first_id = _make_service_run(app, runtime_id, **kwargs)
    second_id = _make_service_run(app, runtime_id, **kwargs)
    assert second_id == first_id


def test_service_rejects_invalid_synthetic_history(app) -> None:
    runtime_id = _make_runtime(app)
    with pytest.raises(ApiError) as excinfo:
        _make_service_run(
            app,
            runtime_id,
            key="fa03-service-invalid-history",
            execution_profile="explicit",
            synthetic_history=[{"role": "system", "content": "invalid"}],
        )
    assert excinfo.value.status_code == 400
    assert excinfo.value.code == "INVALID_SYNTHETIC_HISTORY"


# ---------------------------------------------------------------------------
# Console creation route
# ---------------------------------------------------------------------------


def test_legacy_route_keeps_fast_tool_default_and_old_request_shape(
    client, admin_headers, app
) -> None:
    runtime_id = _make_runtime(app)
    response = _post_test(
        client,
        admin_headers,
        runtime_id,
        "fa03-route-legacy",
        profile_id="legacy-ignored",
        synthetic_history=[{"role": "user", "content": "ignored"}],
    )
    assert response.status_code == 202, response.text
    data = response.json()["data"]
    assert data["mode"] == "fast_tool"
    request = _request_json(app, data["id"])
    assert request["profile_id"] == "legacy-ignored"
    assert "execution_profile" not in request
    assert "synthetic_history" not in request
    assert "profile_version" not in request
    assert "profile_digest" not in request
    assert "config_version_id" not in request
    assert "config_sha256" not in request


def test_legacy_health_route_still_defaults_direct(client, admin_headers, app) -> None:
    runtime_id = _make_runtime(app)
    response = client.post(
        f"/api/v1/runtimes/{runtime_id}/tests",
        json={"level": "health"},
        headers={**admin_headers, "Idempotency-Key": "fa03-legacy-health-mode"},
    )
    assert response.status_code == 202, response.text
    assert response.json()["data"]["mode"] == "direct"


@pytest.mark.parametrize("execution_profile", ["runtime_equivalent", "explicit"])
def test_route_rejects_new_profile_without_runtime_capability(
    client, admin_headers, app, execution_profile: str
) -> None:
    runtime_id = _make_runtime(app)
    response = _post_test(
        client,
        admin_headers,
        runtime_id,
        f"fa03-capability-{execution_profile}",
        execution_profile=execution_profile,
    )
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "RUNTIME_CAPABILITY_UNSUPPORTED"
    with app.state.session_factory() as db:
        assert db.query(TestRun).count() == 0


def test_route_rejects_explicit_profile_id(client, admin_headers, app) -> None:
    runtime_id = _make_runtime(
        app, capabilities=[tests_protocol.RUNTIME_EQUIVALENT_CAPABILITY]
    )
    response = _post_test(
        client,
        admin_headers,
        runtime_id,
        "fa03-explicit-profile",
        execution_profile="explicit",
        profile_id="profile-fa03",
    )
    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "PROFILE_REQUIRES_RUNTIME_EQUIVALENT"


@pytest.mark.parametrize("applied", [False, True])
def test_equivalent_requires_applied_published_version(
    client, admin_headers, app, applied: bool
) -> None:
    runtime_id = _make_runtime(
        app, capabilities=[tests_protocol.RUNTIME_EQUIVALENT_CAPABILITY]
    )
    if applied:
        _make_version(app, runtime_id, _profile_body(), status="draft", applied=True)
    response = _post_test(
        client,
        admin_headers,
        runtime_id,
        f"fa03-published-{applied}",
        execution_profile="runtime_equivalent",
    )
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "PROFILE_NOT_AVAILABLE_FOR_RUNTIME"


def test_equivalent_rejects_mismatched_selected_profile(client, admin_headers, app) -> None:
    runtime_id = _make_runtime(
        app, capabilities=[tests_protocol.RUNTIME_EQUIVALENT_CAPABILITY]
    )
    _make_version(app, runtime_id, _profile_body(profile_id="profile-applied"))
    response = _post_test(
        client,
        admin_headers,
        runtime_id,
        "fa03-profile-mismatch",
        execution_profile="runtime_equivalent",
        profile_id="profile-other",
    )
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "PROFILE_NOT_AVAILABLE_FOR_RUNTIME"


def test_route_idempotency_conflict_precedes_profile_availability_validation(
    client, admin_headers, app
) -> None:
    runtime_id = _make_runtime(
        app, capabilities=[tests_protocol.RUNTIME_EQUIVALENT_CAPABILITY]
    )
    _make_version(app, runtime_id, _profile_body(profile_id="profile-fa03"))
    headers = {**admin_headers, "Idempotency-Key": "fa03-route-idem-profile"}
    first = client.post(
        f"/api/v1/runtimes/{runtime_id}/tests",
        json={
            "level": "agent_e2e",
            "execution_profile": "runtime_equivalent",
            "profile_id": "profile-fa03",
        },
        headers=headers,
    )
    assert first.status_code == 202, first.text
    conflict = client.post(
        f"/api/v1/runtimes/{runtime_id}/tests",
        json={
            "level": "agent_e2e",
            "execution_profile": "runtime_equivalent",
            "profile_id": "profile-other",
        },
        headers=headers,
    )
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"


def test_equivalent_snapshots_applied_body_and_inherits_mode(
    client, admin_headers, app
) -> None:
    runtime_id = _make_runtime(
        app, capabilities=[tests_protocol.RUNTIME_EQUIVALENT_CAPABILITY]
    )
    applied_body = _profile_body(mode="complex")
    version_id, version_no = _make_version(
        app,
        runtime_id,
        default_runtime_config(),
        applied_body=applied_body,
    )
    history = [{"role": "user", "content": "prior turn"}]
    response = _post_test(
        client,
        admin_headers,
        runtime_id,
        "fa03-route-snapshot",
        execution_profile="runtime_equivalent",
        profile_id="profile-fa03",
        synthetic_history=history,
    )
    assert response.status_code == 202, response.text
    data = response.json()["data"]
    assert data["mode"] == "complex"
    request = _request_json(app, data["id"])
    assert request["profile_id"] == "profile-fa03"
    assert request["profile_version"] == version_no
    assert request["profile_digest"] == config_service.body_sha256(applied_body["profile"])
    assert request["config_version_id"] == version_id
    assert request["config_sha256"] == config_service.body_sha256(applied_body)
    assert request["synthetic_history"] == history


def test_equivalent_without_selected_profile_uses_applied_profile(
    client, admin_headers, app
) -> None:
    runtime_id = _make_runtime(
        app, capabilities=[tests_protocol.RUNTIME_EQUIVALENT_CAPABILITY]
    )
    applied_body = _profile_body(profile_id="profile-applied", mode="complex")
    version_id, version_no = _make_version(app, runtime_id, applied_body)
    response = _post_test(
        client,
        admin_headers,
        runtime_id,
        "fa03-route-default-profile",
        execution_profile="runtime_equivalent",
    )
    assert response.status_code == 202, response.text
    request = _request_json(app, response.json()["data"]["id"])
    assert request["profile_id"] == "profile-applied"
    assert request["profile_version"] == version_no
    assert request["profile_digest"] == config_service.body_sha256(applied_body["profile"])
    assert request["config_version_id"] == version_id


def test_equivalent_explicit_mode_wins_over_applied_mode(client, admin_headers, app) -> None:
    runtime_id = _make_runtime(
        app, capabilities=[tests_protocol.RUNTIME_EQUIVALENT_CAPABILITY]
    )
    _make_version(app, runtime_id, _profile_body(mode="complex"))
    response = _post_test(
        client,
        admin_headers,
        runtime_id,
        "fa03-route-explicit-mode",
        execution_profile="runtime_equivalent",
        mode="direct",
    )
    assert response.status_code == 202, response.text
    assert response.json()["data"]["mode"] == "direct"


def test_equivalent_without_profile_has_null_digest(client, admin_headers, app) -> None:
    runtime_id = _make_runtime(
        app, capabilities=[tests_protocol.RUNTIME_EQUIVALENT_CAPABILITY]
    )
    version_id, version_no = _make_version(app, runtime_id, default_runtime_config())
    response = _post_test(
        client,
        admin_headers,
        runtime_id,
        "fa03-route-no-profile",
        execution_profile="runtime_equivalent",
    )
    assert response.status_code == 202, response.text
    request = _request_json(app, response.json()["data"]["id"])
    assert request["profile_digest"] is None
    assert request["profile_version"] == version_no
    assert request["config_version_id"] == version_id


def test_route_explicit_profile_persists_history(client, admin_headers, app) -> None:
    runtime_id = _make_runtime(
        app, capabilities=[tests_protocol.RUNTIME_EQUIVALENT_CAPABILITY]
    )
    history = [{"role": "assistant", "content": "prior answer"}]
    response = _post_test(
        client,
        admin_headers,
        runtime_id,
        "fa03-route-explicit-history",
        execution_profile="explicit",
        synthetic_history=history,
    )
    assert response.status_code == 202, response.text
    request = _request_json(app, response.json()["data"]["id"])
    assert request["execution_profile"] == "explicit"
    assert request["synthetic_history"] == history
    assert "config_version_id" not in request


# ---------------------------------------------------------------------------
# Control-plane forwarding / dispatch-time capability
# ---------------------------------------------------------------------------


def test_plane_forwards_equivalent_snapshot_not_live_applied_pointer(
    client, admin_headers, app
) -> None:
    runtime_id = _make_runtime(
        app, capabilities=[tests_protocol.RUNTIME_EQUIVALENT_CAPABILITY]
    )
    applied_body = _profile_body(mode="complex")
    version_id, version_no = _make_version(
        app, runtime_id, default_runtime_config(), applied_body=applied_body
    )
    history = [{"role": "user", "content": "prior turn"}]
    created = _post_test(
        client,
        admin_headers,
        runtime_id,
        "fa03-plane-forward",
        execution_profile="runtime_equivalent",
        profile_id="profile-fa03",
        synthetic_history=history,
    )
    assert created.status_code == 202, created.text
    run_id = created.json()["data"]["id"]
    stored = _request_json(app, run_id)

    live_version_id, _ = _make_version(app, runtime_id, default_runtime_config())
    assert live_version_id != version_id

    plane = ControlPlane(app.state.session_factory, app.state.settings, hub=_OnlineHub())
    with app.state.session_factory() as db:
        specs = plane._collect_tests(db)
        db.commit()
    spec = next(item for item in specs if item.test_run_id == run_id)
    payload = spec.payload
    assert payload["execution_profile"] == "runtime_equivalent"
    assert payload["profile_id"] == "profile-fa03"
    assert payload["profile_version"] == version_no
    assert payload["profile_digest"] == stored["profile_digest"]
    assert payload["config_version_id"] == version_id
    assert payload["config_sha256"] == stored["config_sha256"]
    assert payload["synthetic_history"] == history
    assert payload["applied_version_id"] == version_id
    assert payload["applied_version_id"] != live_version_id


def test_plane_forwards_explicit_profile_and_history(app) -> None:
    runtime_id = _make_runtime(
        app, capabilities=[tests_protocol.RUNTIME_EQUIVALENT_CAPABILITY]
    )
    history = [{"role": "assistant", "content": "prior answer"}]
    run_id = _make_service_run(
        app,
        runtime_id,
        key="fa03-plane-explicit",
        execution_profile="explicit",
        synthetic_history=history,
    )
    plane = ControlPlane(app.state.session_factory, app.state.settings, hub=_OnlineHub())
    with app.state.session_factory() as db:
        specs = plane._collect_tests(db)
        db.commit()
    payload = next(item.payload for item in specs if item.test_run_id == run_id)
    assert payload["execution_profile"] == "explicit"
    assert payload["synthetic_history"] == history
    assert "profile_version" not in payload
    assert "profile_digest" not in payload
    assert "config_version_id" not in payload
    assert "config_sha256" not in payload


@pytest.mark.parametrize("execution_profile", ["runtime_equivalent", "explicit"])
def test_plane_fails_without_command_when_capability_is_lost(
    app, execution_profile: str
) -> None:
    runtime_id = _make_runtime(
        app, capabilities=[tests_protocol.RUNTIME_EQUIVALENT_CAPABILITY]
    )
    run_id = _make_service_run(
        app,
        runtime_id,
        key=f"fa03-plane-lost-{execution_profile}",
        execution_profile=execution_profile,
        synthetic_history=[{"role": "user", "content": "prior"}],
        profile_snapshot={"profile_version": 1, "config_version_id": "v1"},
    )
    with app.state.session_factory() as db:
        runtime = db.get(Runtime, runtime_id)
        runtime.capabilities_json = "[]"
        db.add(runtime)
        db.commit()

    plane = ControlPlane(app.state.session_factory, app.state.settings, hub=_OnlineHub())
    with app.state.session_factory() as db:
        specs = plane._collect_tests(db)
        db.commit()
        run = db.get(TestRun, run_id)
        assert run.status == "failed"
        metrics = json.loads(run.metrics_json)
        result = json.loads(run.result_json)
    assert specs == []
    assert metrics["error_code"] == "RUNTIME_CAPABILITY_UNSUPPORTED"
    assert result["passed"] is False
    assert result["execution_profile"] == execution_profile


def test_plane_legacy_payload_keeps_old_shape(app) -> None:
    runtime_id = _make_runtime(app)
    version_id, _ = _make_version(app, runtime_id, default_runtime_config())
    run_id = _make_service_run(
        app,
        runtime_id,
        key="fa03-plane-legacy",
        profile_id="legacy-ignored",
        synthetic_history=[{"role": "user", "content": "ignored"}],
    )
    plane = ControlPlane(app.state.session_factory, app.state.settings, hub=_OnlineHub())
    with app.state.session_factory() as db:
        specs = plane._collect_tests(db)
        db.commit()
    payload = next(item.payload for item in specs if item.test_run_id == run_id)
    assert payload["applied_version_id"] == version_id
    for key in (
        "execution_profile",
        "synthetic_history",
        "profile_version",
        "profile_digest",
        "config_version_id",
        "config_sha256",
    ):
        assert key not in payload


# ---------------------------------------------------------------------------
# Result persistence / execution-profile echo
# ---------------------------------------------------------------------------


def _apply_service_result(app, run_id: str, payload: dict[str, Any]) -> None:
    with app.state.session_factory() as db:
        run = db.get(TestRun, run_id)
        assert run is not None
        test_service.mark_running(db, run)
        test_service.apply_result(db, run, payload)
        db.commit()


def test_apply_result_persists_additive_fields_and_runtime_source(app) -> None:
    runtime_id = _make_runtime(app)
    run_id = _make_service_run(
        app,
        runtime_id,
        key="fa03-result-additive",
        execution_profile="explicit",
    )
    additive = {
        "profile": {"profile_id": "profile-fa03", "profile_slug": "fa03"},
        "config_snapshot": {"config_version_id": "v1", "config_sha256": "a" * 64},
        "tool_catalog": [{"name": "search_docs"}],
        "visible_tools": ["search_docs"],
        "effective_budget": {"max_model_calls": 2, "max_tool_rounds": 1},
        "differences": {"legacy": {"model_calls": 1}},
        "zero_tool_reason": "no_tools_visible",
        "display_note": "runtime equivalent note",
        "conversation": [{"role": "user", "content": "hello"}],
    }
    _apply_service_result(
        app,
        run_id,
        {
            "status": "succeeded",
            "passed": True,
            "execution_profile": "explicit",
            **additive,
        },
    )
    with app.state.session_factory() as db:
        run = db.get(TestRun, run_id)
        assert run.status == "succeeded"
    result = _result_json(app, run_id)
    assert result["execution_profile"] == "explicit"
    assert result["model_source"] == "runtime"
    for key, value in additive.items():
        assert result[key] == value


@pytest.mark.parametrize(
    "case_id, payload_source, expected",
    [
        (None, None, "runtime"),
        ("no_tool_qa", None, "fixture"),
        ("no_tool_qa", "runtime", "fixture"),
        (None, "fixture", "fixture"),
        (None, ["fixture"], "runtime"),
    ],
)
def test_apply_result_records_model_source(
    app, case_id: str | None, payload_source: Any, expected: str
) -> None:
    from shared.protocols.test_cases import get_case

    runtime_id = _make_runtime(app)
    run_id = _make_service_run(app, runtime_id, key=f"fa03-source-{case_id}-{payload_source}")
    if case_id is not None:
        with app.state.session_factory() as db:
            run = db.get(TestRun, run_id)
            test_case_service.attach_case_request(db, run, get_case(case_id))
            db.commit()
    payload: dict[str, Any] = {"status": "succeeded", "passed": True}
    if payload_source is not None:
        payload["model_source"] = payload_source
    _apply_service_result(app, run_id, payload)
    assert _result_json(app, run_id)["model_source"] == expected


@pytest.mark.parametrize("echo", [None, "explicit"])
def test_apply_result_fails_on_missing_or_mismatched_execution_profile_echo(
    app, echo: str | None
) -> None:
    runtime_id = _make_runtime(app)
    run_id = _make_service_run(
        app,
        runtime_id,
        key=f"fa03-result-mismatch-{echo}",
        execution_profile="runtime_equivalent",
    )
    payload: dict[str, Any] = {"status": "succeeded", "passed": True}
    if echo is not None:
        payload["execution_profile"] = echo
    _apply_service_result(app, run_id, payload)
    with app.state.session_factory() as db:
        run = db.get(TestRun, run_id)
        assert run.status == "failed"
        metrics = json.loads(run.metrics_json)
    result = _result_json(app, run_id)
    assert result["passed"] is False
    assert result["execution_profile"] == echo
    assert metrics["error_code"] == "EXECUTION_PROFILE_MISMATCH"
    assert any("EXECUTION_PROFILE_MISMATCH" in str(error) for error in result["errors"])
