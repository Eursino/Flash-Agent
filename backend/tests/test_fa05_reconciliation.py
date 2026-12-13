"""FA-05 R1: reconciliation must work through the production create_app() entry."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest
from fastapi import Request

from runtime.config_store import RuntimeStateStore
from runtime.service import create_app
from tests.baseline_v14.http_doubles import InProcessServer


@pytest.fixture(autouse=True)
def _internal_test_mode(monkeypatch):
    monkeypatch.setenv("FA_ALLOW_INSECURE_INTERNAL", "1")
    monkeypatch.setenv("FA_LOCAL_EXEC_ENABLED", "0")


def _write_records(root: Path) -> None:
    root.mkdir(parents=True)
    (root / "effects.json").write_text(
        json.dumps({"entries": {"effect-1": {"status": "unknown"}}}), encoding="utf-8"
    )
    approvals = root / "channels" / "wecom-main" / "wecom_approvals.json"
    approvals.parent.mkdir(parents=True)
    approvals.write_text(
        json.dumps({"items": {"approval-1": {"status": "pending"}}}), encoding="utf-8"
    )


async def _execute(app):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://fa05.local") as client:
        response = await client.post(
            "/v1/execute", json={"messages": [{"role": "user", "content": "hi"}]}
        )
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.asyncio
async def test_production_entry_reads_effect_ledger_from_runtime_store_root(tmp_path, monkeypatch):
    root = tmp_path / "runtime"
    _write_records(root)
    store = RuntimeStateStore(root)
    store.apply_config(
        version_id="v", version_no=1, sha256="s", change_class="component_restart",
        body={
            "schema_version": "1.0",
            "runner": {"engine": "flash", "mode": "fast_tool", "max_model_calls": 1,
                       "max_tool_rounds": 0, "max_recovery_calls": 0},
            "provider": {"base_url": "http://127.0.0.1:9/v1", "model": "dead",
                         "vendor": "openai_compatible"},
            "tools": {"allowed": [], "local_exec": {"enabled": False},
                      "http_request": {"enabled": False}},
            "profile": {"documents": []}, "channels": [],
        },
    )
    monkeypatch.setenv("FA_RUNTIME_STATE_DIR", str(root))
    app = create_app(store=store, state_dir=None, enable_channels=False)

    body = await _execute(app)

    assert body["task_reason"] == "execution_incomplete"
    assert body["reconciliation"]["effect_records_checked"] is True
    assert body["reconciliation"]["unknown_effects"] == 1
    assert body["reconciliation"]["automatic_write_retry"] is False


@pytest.mark.asyncio
async def test_production_entry_reads_approval_ledger_in_channel_directory(tmp_path, monkeypatch):
    root = tmp_path / "runtime"
    _write_records(root)
    store = RuntimeStateStore(root)
    store.apply_config(
        version_id="v", version_no=1, sha256="s", change_class="component_restart",
        body={
            "schema_version": "1.0",
            "runner": {"engine": "flash", "mode": "fast_tool", "max_model_calls": 1,
                       "max_tool_rounds": 0, "max_recovery_calls": 0},
            "provider": {"base_url": "http://127.0.0.1:9/v1", "model": "dead",
                         "vendor": "openai_compatible"},
            "tools": {"allowed": [], "local_exec": {"enabled": False},
                      "http_request": {"enabled": False}},
            "profile": {"documents": []}, "channels": [],
        },
    )
    monkeypatch.setenv("FA_RUNTIME_STATE_DIR", str(root))
    app = create_app(store=store, state_dir=None, enable_channels=False)

    body = await _execute(app)

    assert body["task_reason"] == "execution_incomplete"
    assert body["reconciliation"]["approval_records_checked"] is True
    assert body["reconciliation"]["pending_approvals"] == 1
    assert body["reconciliation"]["automatic_write_retry"] is False


@pytest.mark.asyncio
async def test_cancelled_production_execution_checks_records_without_retry(tmp_path, monkeypatch):
    from fastapi import FastAPI
    slow = FastAPI()

    @slow.post("/v1/chat/completions")
    async def wait_forever(request: Request):
        await asyncio.sleep(30)
        return {"unreachable": True}

    server = InProcessServer(slow).start()
    try:
        root = tmp_path / "runtime"
        _write_records(root)
        store = RuntimeStateStore(root)
        store.apply_config(
            version_id="v", version_no=1, sha256="s", change_class="component_restart",
            body={
                "schema_version": "1.0",
                "runner": {"engine": "flash", "mode": "fast_tool", "max_model_calls": 1,
                           "max_tool_rounds": 0, "max_recovery_calls": 0},
                "provider": {"base_url": server.url + "/v1", "model": "slow",
                             "vendor": "openai_compatible"},
                "tools": {"allowed": [], "local_exec": {"enabled": False},
                          "http_request": {"enabled": False}},
                "profile": {"documents": []}, "channels": [],
            },
        )
        monkeypatch.setenv("FA_RUNTIME_STATE_DIR", str(root))
        monkeypatch.setenv("FA_ALLOW_INSECURE_INTERNAL", "1")
        monkeypatch.setenv("FA_LOCAL_EXEC_ENABLED", "0")
        app = create_app(store=store, state_dir=None, enable_channels=False)
        before = {path: path.read_bytes() for path in root.rglob("*.json")}
        task = asyncio.create_task(_execute(app))
        await asyncio.sleep(0.5)
        task.cancel()
        body = await task
    finally:
        server.stop()

    assert body["state"] == "cancelled"
    assert body["task_reason"] == "execution_outcome_unknown"
    assert body["reconciliation"]["effect_records_checked"] is True
    assert body["reconciliation"]["approval_records_checked"] is True
    assert body["reconciliation"]["automatic_write_retry"] is False
    assert "rollback" not in json.dumps(body).lower()
    for path, content in before.items():
        assert path.read_bytes() == content
