"""FA-03 integration checks: capability advertisement and T02 entry-point equivalence."""
from __future__ import annotations

import asyncio
import json
from typing import Any

from fastapi.testclient import TestClient

from console.control.plane import ControlPlane
from runtime.config_store import RuntimeStateStore
from runtime.service import create_app
from runtime.test_executor import RuntimeTestExecutor
from shared.protocols.config_merge import body_sha256
from shared.protocols.tests import RUNTIME_EQUIVALENT_CAPABILITY
from tests.baseline_v14.conftest import clean_harness, config as baseline_config, harness
from tests.test_fa03_console import _OnlineHub, _make_runtime, _make_version, _post_test


def test_runtime_advertises_execution_profile_capability(clean_harness, tmp_path) -> None:
    store = RuntimeStateStore(tmp_path / "runtime")
    body = baseline_config(clean_harness, "complex")
    store.apply_config(
        version_id="fa03-capability",
        version_no=1,
        sha256=body_sha256(body),
        change_class="component_restart",
        body=body,
    )
    app = create_app(store=store, state_dir=str(tmp_path / "runtime"), enable_channels=False)
    with TestClient(app) as client:
        response = client.get("/ready")
    assert response.status_code == 200, response.text
    assert RUNTIME_EQUIVALENT_CAPABILITY in response.json()["capabilities"]


def test_console_legacy_level_defaults_remain_direct() -> None:
    from console.api import schemas
    from console.services import test_service

    for level in ("health", "provider", "mcp"):
        payload = schemas.TestCreate(level=level)
        assert payload.mode is None
        assert test_service.level_defaults(level)["mode"] == "direct"


def test_fa03_probe_compare_ignores_only_prompt_hashes() -> None:
    from scripts.probes.fa03_compare_probe import canonical_bytes

    before = {
        "t02": {
            "profile": {
                "wecom": {"sha256": "before"},
                "equivalent": {"prompt_hash": "before"},
            },
            "visible_tools": ["company_query_list"],
        }
    }
    after = {
        "t02": {
            "profile": {
                "wecom": {"sha256": "after"},
                "equivalent": {"prompt_hash": "after"},
            },
            "visible_tools": ["company_query_list"],
        }
    }
    assert canonical_bytes(before) == canonical_bytes(after)
    after["t02"]["visible_tools"].append("local_exec")
    assert canonical_bytes(before) != canonical_bytes(after)


def test_console_default_profile_reaches_runtime_equivalent_successfully(
    app, client, admin_headers, clean_harness, tmp_path
) -> None:
    body = baseline_config(clean_harness, "direct")
    body["profile"]["profile_id"] = "profile-rev"
    runtime_id = _make_runtime(
        app, capabilities=[RUNTIME_EQUIVALENT_CAPABILITY]
    )
    version_id, version_no = _make_version(app, runtime_id, body)
    created = _post_test(
        client,
        admin_headers,
        runtime_id,
        "fa03-default-profile-e2e",
        execution_profile="runtime_equivalent",
    )
    assert created.status_code == 202, created.text
    run_id = created.json()["data"]["id"]

    plane = ControlPlane(app.state.session_factory, app.state.settings, hub=_OnlineHub())
    with app.state.session_factory() as db:
        specs = plane._collect_tests(db)
        db.commit()
    payload = next(spec.payload for spec in specs if spec.test_run_id == run_id)
    assert payload["profile_id"] == "profile-rev"

    store = RuntimeStateStore(tmp_path / "runtime")
    store.apply_config(
        version_id=version_id,
        version_no=version_no,
        sha256=body_sha256(body),
        change_class="component_restart",
        body=body,
    )
    result = asyncio.run(
        RuntimeTestExecutor(store, mcp_url=clean_harness.erp.url + "/mcp").run(payload)
    )
    assert result["passed"] is True, result
    assert result["profile"]["profile_id"] == "profile-rev"
