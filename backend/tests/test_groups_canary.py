"""CM-006 / CFG-008：分组、批量发布、灰度（试点 → 扩大，失败停止）。"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone

from console.db.base import begin_immediate
from console.db.models import ConfigVersion, Runtime
from console.services import config_service
from shared.protocols.config_schema import default_runtime_config


def now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def make_runtime(app, name: str, *, capabilities: list[str] | None = None,
                 status: str = "online") -> str:
    runtime_id = str(uuid.uuid4())
    with app.state.session_factory() as db:
        # 写路径纪律（C-02）：先取写闸 + BEGIN IMMEDIATE，再读再写。
        # 否则 DEFERRED 事务在 flush 时中途升级写锁，与后台控制面 tick 并发时
        # 会直接 `database is locked`（本文件曾偶发此 flake）。
        begin_immediate(db)
        db.add(Runtime(
            id=runtime_id, node_id=None, name=name, status=status,
            runtime_version="0.1.0", protocol_version="1.0",
            capabilities_json=__import__("json").dumps(capabilities or ["fast_runner"]),
            created_at=now(), updated_at=now(),
        ))
        db.commit()
    return runtime_id


def publish_version(app, name: str = "canary-template", max_model_calls: int = 2) -> str:
    body = default_runtime_config()
    body["runner"]["max_model_calls"] = max_model_calls
    with app.state.session_factory() as db:
        begin_immediate(db)
        template = config_service.create_template(
            db, name=name, scope_type="global", scope_id="", body=body, created_by=None
        )
        version = config_service.create_version(
            db, template_id=template.id, body=body, change_summary="test", created_by=None
        )
        config_service.validate_version(db, version.id)
        config_service.publish_version(db, version_id=version.id, publisher_id="system")
        db.commit()
        return version.id


def clear_desired(app, runtime_ids: list[str]) -> None:
    """模拟「发布后、灰度前」的初始状态：这些成员尚未被下发目标版本。"""
    with app.state.session_factory() as db:
        begin_immediate(db)
        for runtime_id in runtime_ids:
            runtime = db.get(Runtime, runtime_id)
            runtime.desired_version_id = None
            db.add(runtime)
            assignment = config_service.ensure_assignment(db, runtime_id)
            assignment.desired_version_id = None
            assignment.reconcile_status = "in_sync"
            db.add(assignment)
        db.commit()


def set_applied(app, runtime_id: str, version_id: str) -> None:
    with app.state.session_factory() as db:
        begin_immediate(db)
        runtime = db.get(Runtime, runtime_id)
        runtime.applied_version_id = version_id
        runtime.last_good_version_id = version_id
        runtime.effective_config_sha256 = config_service.body_sha256(
            config_service.effective_config(db, runtime_id)
        )
        db.add(runtime)
        assignment = config_service.ensure_assignment(db, runtime_id)
        assignment.applied_version_id = version_id
        assignment.reconcile_status = "in_sync"
        db.add(assignment)
        db.commit()


def test_group_members_and_batch_publish(client, admin_headers):
    app = client.app
    ids = [make_runtime(app, f"rt-{i}") for i in range(3)]
    revoked = make_runtime(app, "rt-revoked", status="revoked")

    created = client.post("/api/v1/runtime-groups",
                          json={"name": "batch-group", "description": "test"},
                          headers=admin_headers)
    assert created.status_code == 201, created.text
    group_id = created.json()["data"]["id"]
    members = client.post(f"/api/v1/runtime-groups/{group_id}/members",
                          json={"runtime_ids": ids + [revoked]}, headers=admin_headers)
    assert members.status_code == 200
    assert set(members.json()["data"]["added"]) == set(ids + [revoked])

    version_id = publish_version(app)
    response = client.post(
        f"/api/v1/runtime-groups/{group_id}/publish",
        json={"config_version_id": version_id},
        headers={**admin_headers, "Idempotency-Key": "batch-1"},
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    statuses = {r["runtime_id"]: r["status"] for r in data["results"]}
    for runtime_id in ids:
        assert statuses[runtime_id] == "desired_set"
    assert statuses[revoked] == "skipped"
    assert data["summary"]["desired_set"] == 3

    # 缺 Idempotency-Key → 400
    missing = client.post(
        f"/api/v1/runtime-groups/{group_id}/publish",
        json={"config_version_id": version_id}, headers=admin_headers,
    )
    assert missing.status_code == 400
    assert missing.json()["error"]["code"] == "IDEMPOTENCY_KEY_REQUIRED"


def test_canary_pilot_then_expand(client, admin_headers):
    app = client.app
    ids = [make_runtime(app, f"canary-{i}") for i in range(3)]
    group = client.post("/api/v1/runtime-groups", json={"name": "canary-group"},
                        headers=admin_headers).json()["data"]
    client.post(f"/api/v1/runtime-groups/{group['id']}/members",
                json={"runtime_ids": ids}, headers=admin_headers)
    version_id = publish_version(app, name="canary-v1")
    clear_desired(app, ids[1:])

    created = client.post(
        f"/api/v1/runtime-groups/{group['id']}/canary",
        json={"config_version_id": version_id, "pilot_runtime_id": ids[0]},
        headers={**admin_headers, "Idempotency-Key": "canary-1"},
    )
    assert created.status_code == 201, created.text
    canary = created.json()["data"]
    assert canary["status"] == "pending"
    assert canary["pilot_runtime_id"] == ids[0]

    # 试点未应用 → 停止，其余成员 desired 不变
    with app.state.session_factory() as db:
        others_before = {rid: db.get(Runtime, rid).desired_version_id for rid in ids[1:]}
    stopped = client.post(f"/api/v1/canary/{canary['id']}/advance", headers=admin_headers)
    assert stopped.status_code == 200, stopped.text
    data = stopped.json()["data"]
    assert data["status"] == "stopped"
    assert data["stop_reason"] == "PILOT_NOT_APPLIED"
    with app.state.session_factory() as db:
        assert {rid: db.get(Runtime, rid).desired_version_id for rid in ids[1:]} == others_before

    # 试点应用成功后重新推进 → 扩大 → 全部应用 → succeeded
    set_applied(app, ids[0], version_id)
    expanded = client.post(f"/api/v1/canary/{canary['id']}/advance", headers=admin_headers)
    assert expanded.status_code == 200
    assert expanded.json()["data"]["status"] in {"expanding", "succeeded"}
    for runtime_id in ids[1:]:
        set_applied(app, runtime_id, version_id)
    done = client.post(f"/api/v1/canary/{canary['id']}/advance", headers=admin_headers)
    assert done.json()["data"]["status"] == "succeeded"
    assert done.json()["data"]["applied_count"] == 3


def test_canary_member_not_ready_stops_expansion(client, admin_headers):
    app = client.app
    ready = make_runtime(app, "ready-1", capabilities=["fast_runner", "mcp"])
    # 登记 MCP Server 后，未声明 mcp 能力的成员不 ready
    client.post("/api/v1/mcp-servers", json={
        "name": "readiness-mcp", "transport": "http", "endpoint": "http://mock-mcp:8091",
    }, headers=admin_headers)
    not_ready = make_runtime(app, "not-ready", capabilities=["fast_runner"])
    group = client.post("/api/v1/runtime-groups", json={"name": "readiness-group"},
                        headers=admin_headers).json()["data"]
    client.post(f"/api/v1/runtime-groups/{group['id']}/members",
                json={"runtime_ids": [ready, not_ready]}, headers=admin_headers)
    version_id = publish_version(app, name="readiness-v1")
    clear_desired(app, [not_ready])

    canary = client.post(
        f"/api/v1/runtime-groups/{group['id']}/canary",
        json={"config_version_id": version_id, "pilot_runtime_id": ready},
        headers={**admin_headers, "Idempotency-Key": "readiness-1"},
    ).json()["data"]
    set_applied(app, ready, version_id)
    advanced = client.post(f"/api/v1/canary/{canary['id']}/advance", headers=admin_headers)
    result = advanced.json()["data"]
    assert result["status"] == "stopped"
    assert result["stop_reason"].startswith("MEMBER_NOT_READY:")
    assert result["results"][not_ready]["status"] == "blocked"
    with app.state.session_factory() as db:
        actual = db.get(Runtime, not_ready).desired_version_id
        assert actual is None, (result, actual, version_id)


def test_canary_pilot_must_be_ready_and_in_group(client, admin_headers):
    app = client.app
    member = make_runtime(app, "member-1")
    outsider = make_runtime(app, "outsider-1")
    group = client.post("/api/v1/runtime-groups", json={"name": "pilot-group"},
                        headers=admin_headers).json()["data"]
    client.post(f"/api/v1/runtime-groups/{group['id']}/members",
                json={"runtime_ids": [member]}, headers=admin_headers)
    version_id = publish_version(app, name="pilot-v1")

    wrong = client.post(
        f"/api/v1/runtime-groups/{group['id']}/canary",
        json={"config_version_id": version_id, "pilot_runtime_id": outsider},
        headers={**admin_headers, "Idempotency-Key": "pilot-wrong"},
    )
    assert wrong.status_code == 400
    assert wrong.json()["error"]["code"] == "PILOT_NOT_IN_GROUP"

    with app.state.session_factory() as db:
        begin_immediate(db)
        db.get(ConfigVersion, version_id).status = "validated"
        db.commit()
    unpublished = client.post(
        f"/api/v1/runtime-groups/{group['id']}/canary",
        json={"config_version_id": version_id},
        headers={**admin_headers, "Idempotency-Key": "pilot-unpublished"},
    )
    assert unpublished.status_code == 409
    assert unpublished.json()["error"]["code"] == "VERSION_NOT_PUBLISHED"
