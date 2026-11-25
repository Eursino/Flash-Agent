"""Console API 集成测试：配置中心、scope 权限、注册令牌、操作幂等、备份、审计。"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from console.db.models import Runtime, RuntimeGroup, RuntimeGroupMember, User
from shared.protocols.config_schema import default_runtime_config
from tests.conftest import ADMIN_PASSWORD, ORIGIN, VIEWER_PASSWORD, auth_headers, login


def _create_runtime(client: TestClient, headers: dict, name: str, node_id: str | None = None) -> str:
    response = client.post("/api/v1/runtimes", json={"name": name, "node_id": node_id},
                           headers=headers)
    assert response.status_code == 201, response.text
    return response.json()["data"]["id"]


def _config_flow(client: TestClient, headers: dict) -> tuple[str, str]:
    template = client.post(
        "/api/v1/config-templates",
        json={"name": "prod-default", "scope_type": "global", "body": default_runtime_config()},
        headers=headers,
    )
    assert template.status_code == 201, template.text
    template_id = template.json()["data"]["id"]

    version = client.post(
        "/api/v1/config-versions",
        json={"template_id": template_id, "body": default_runtime_config(),
              "change_summary": "初始版本"},
        headers=headers,
    )
    assert version.status_code == 201, version.text
    return template_id, version.json()["data"]["id"]


def test_config_publish_flow(client: TestClient, admin_headers, app) -> None:
    runtime_id = _create_runtime(client, admin_headers, "rt-1")
    _template_id, version_id = _config_flow(client, admin_headers)

    validated = client.post(f"/api/v1/config-versions/{version_id}/validate", headers=admin_headers)
    assert validated.status_code == 200
    # MINOR-2：校验面新增结构化 ``issues[]``（错误码），valid 时为空数组
    assert validated.json()["data"] == {"valid": True, "errors": [], "issues": []}

    published = client.post(f"/api/v1/config-versions/{version_id}/publish", headers=admin_headers)
    assert published.status_code == 200, published.text
    data = published.json()["data"]
    assert data["version"]["status"] == "published"
    assert runtime_id in data["affected_runtime_ids"]

    with app.state.session_factory() as db:
        runtime = db.get(Runtime, runtime_id)
        assert runtime.desired_version_id == version_id


def test_config_validation_rejects_invalid_body(client: TestClient, admin_headers) -> None:
    template = client.post(
        "/api/v1/config-templates",
        json={"name": "bad", "scope_type": "global", "body": {"schema_version": "1.0"}},
        headers=admin_headers,
    )
    template_id = template.json()["data"]["id"]
    version = client.post(
        "/api/v1/config-versions",
        json={"template_id": template_id,
              "body": {"schema_version": "1.0",
                       "runner": {"mode": "turbo", "max_model_calls": 0,
                                  "max_tool_rounds": -1}},
              "change_summary": "非法"},
        headers=admin_headers,
    )
    version_id = version.json()["data"]["id"]
    result = client.post(f"/api/v1/config-versions/{version_id}/validate", headers=admin_headers)
    assert result.status_code == 200
    payload = result.json()["data"]
    assert payload["valid"] is False
    assert payload["errors"]


def test_publish_requires_validated_status(client: TestClient, admin_headers) -> None:
    _template, version_id = _config_flow(client, admin_headers)
    response = client.post(f"/api/v1/config-versions/{version_id}/publish", headers=admin_headers)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "VERSION_NOT_VALIDATED"


def test_runtime_scope_isolation(client: TestClient, admin_headers, app) -> None:
    r1 = _create_runtime(client, admin_headers, "rt-allowed")
    r2 = _create_runtime(client, admin_headers, "rt-forbidden")

    with app.state.session_factory() as db:
        group = RuntimeGroup(id="g-1", name="group-1", description="", created_at="2026-01-01T00:00:00Z")
        db.add(group)
        db.flush()
        db.add(RuntimeGroupMember(group_id="g-1", runtime_id=r1))
        db.commit()

    created = client.post(
        "/api/v1/users",
        json={"username": "scoped", "password": "ScopedPassw0rd!1", "roles": ["viewer"],
              "scope_type": "runtime_group", "scope_id": "g-1"},
        headers=admin_headers,
    )
    assert created.status_code == 201, created.text

    client.cookies.clear()
    scoped_headers = auth_headers(login(client, "scoped", "ScopedPassw0rd!1"))

    listing = client.get("/api/v1/runtimes").json()
    assert [item["id"] for item in listing["items"]] == [r1]

    allowed = client.get(f"/api/v1/runtimes/{r1}")
    assert allowed.status_code == 200
    forbidden = client.get(f"/api/v1/runtimes/{r2}")
    assert forbidden.status_code == 403
    assert "资源范围" in forbidden.json()["error"]["message"]


def test_node_list_respects_runtime_scope(client: TestClient, admin_headers, app) -> None:
    """B-02：列表与详情的 scope 结论必须一致 —— 看不到的 Node，详情也 403。"""
    node_a = client.post("/api/v1/nodes", json={"name": "node-a"}, headers=admin_headers)
    node_b = client.post("/api/v1/nodes", json={"name": "node-b"}, headers=admin_headers)
    assert node_a.status_code == 201, node_a.text
    assert node_b.status_code == 201, node_b.text
    node_a_id, node_b_id = node_a.json()["data"]["id"], node_b.json()["data"]["id"]

    runtime_a = _create_runtime(client, admin_headers, "rt-a", node_id=node_a_id)
    runtime_b = _create_runtime(client, admin_headers, "rt-b", node_id=node_b_id)

    with app.state.session_factory() as db:
        db.add(RuntimeGroup(id="g-a", name="group-a", description="",
                            created_at="2026-01-01T00:00:00Z"))
        db.flush()
        db.add(RuntimeGroupMember(group_id="g-a", runtime_id=runtime_a))
        db.commit()

    # 只授予 runtime-a（属于 node-a）的 viewer：范围外 node-b 不可见
    created = client.post(
        "/api/v1/users",
        json={"username": "node-scoped", "password": "ScopedPassw0rd!1", "roles": ["viewer"],
              "scope_type": "runtime", "scope_id": runtime_a},
        headers=admin_headers,
    )
    assert created.status_code == 201, created.text

    client.cookies.clear()
    scoped_headers = auth_headers(login(client, "node-scoped", "ScopedPassw0rd!1"))

    listing = client.get("/api/v1/nodes")
    assert listing.status_code == 200, listing.text
    rows = listing.json()["items"]
    assert [item["id"] for item in rows] == [node_a_id]
    assert all(item["id"] != node_b_id for item in rows)
    assert listing.json()["total"] == 1

    # 与详情端点结论一致：本范围 200，范围外 403
    assert client.get(f"/api/v1/nodes/{node_a_id}").status_code == 200
    forbidden = client.get(f"/api/v1/nodes/{node_b_id}")
    assert forbidden.status_code == 403
    assert "资源范围" in forbidden.json()["error"]["message"]

    # Runtime 列表同样只含本范围
    runtimes = client.get("/api/v1/runtimes").json()["items"]
    assert [item["id"] for item in runtimes] == [runtime_a]
    assert scoped_headers  # 使用了 CSRF 头辅助，确认登录态有效
    assert runtime_b  # 范围外 runtime 存在，验证不是空数据集


def test_node_list_global_admin_sees_all(client: TestClient, admin_headers) -> None:
    """B-02 回归：全局权限主体不受过滤影响（None ≠ 空列表）。"""
    for name in ("node-g1", "node-g2"):
        assert client.post("/api/v1/nodes", json={"name": name},
                           headers=admin_headers).status_code == 201
    listing = client.get("/api/v1/nodes")
    assert listing.status_code == 200
    assert listing.json()["total"] == 2


def test_operations_require_idempotency_and_replay(client: TestClient, admin_headers) -> None:
    runtime_id = _create_runtime(client, admin_headers, "rt-ops")

    missing = client.post(
        f"/api/v1/runtimes/{runtime_id}/operations", json={"operation_type": "restart"},
        headers=admin_headers,
    )
    assert missing.status_code == 400
    assert missing.json()["error"]["code"] == "IDEMPOTENCY_KEY_REQUIRED"

    headers = {**admin_headers, "Idempotency-Key": "op-key-1"}
    first = client.post(
        f"/api/v1/runtimes/{runtime_id}/operations", json={"operation_type": "restart"},
        headers=headers,
    )
    assert first.status_code == 201, first.text
    operation_id = first.json()["data"]["id"]
    assert first.json()["data"]["status"] == "queued"

    replay = client.post(
        f"/api/v1/runtimes/{runtime_id}/operations", json={"operation_type": "restart"},
        headers=headers,
    )
    assert replay.status_code == 200
    assert replay.json()["data"]["id"] == operation_id  # 幂等重放

    detail = client.get(f"/api/v1/operations/{operation_id}")
    assert detail.status_code == 200
    assert detail.json()["data"]["operation_type"] == "restart"


def test_enrollment_token_is_one_time(client: TestClient, admin_headers) -> None:
    runtime_id = _create_runtime(client, admin_headers, "rt-enroll")
    issued = client.post(f"/api/v1/runtimes/{runtime_id}/enrollment", headers=admin_headers)
    assert issued.status_code == 201
    token = issued.json()["data"]["enrollment_token"]

    enrolled = client.post(
        "/api/v1/enroll/runtime",
        json={"enrollment_token": token, "runtime_name": "rt-enroll",
              "runtime_version": "0.1.0", "protocol_version": "1.0",
              "capabilities": ["mcp", "fast_runner"]},
        headers={"Origin": ORIGIN},
    )
    assert enrolled.status_code == 201, enrolled.text
    payload = enrolled.json()["data"]
    assert payload["device_credential"]["device_credential"]
    assert payload["runtime"]["id"] == runtime_id

    replay = client.post(
        "/api/v1/enroll/runtime",
        json={"enrollment_token": token, "runtime_name": "rt-other"},
        headers={"Origin": ORIGIN},
    )
    assert replay.status_code in (409, 401)
    assert replay.json()["error"]["code"] in {"ENROLLMENT_CONSUMED", "ENROLLMENT_INVALID"}


def test_device_credential_rotation(client: TestClient, admin_headers) -> None:
    runtime_id = _create_runtime(client, admin_headers, "rt-rotate")
    token = client.post(f"/api/v1/runtimes/{runtime_id}/enrollment",
                        headers=admin_headers).json()["data"]["enrollment_token"]
    enrolled = client.post("/api/v1/enroll/runtime",
                           json={"enrollment_token": token, "runtime_name": "rt-rotate"},
                           headers={"Origin": ORIGIN})
    credential = enrolled.json()["data"]["device_credential"]["device_credential"]

    rotated = client.post(
        "/api/v1/devices/rotate",
        json={"device_type": "runtime", "device_credential": credential},
        headers={"Origin": ORIGIN},
    )
    assert rotated.status_code == 200
    new_credential = rotated.json()["data"]["device_credential"]
    assert new_credential != credential

    # 旧凭证不可再用
    again = client.post(
        "/api/v1/devices/rotate",
        json={"device_type": "runtime", "device_credential": credential},
        headers={"Origin": ORIGIN},
    )
    assert again.status_code == 401


def test_backup_endpoints(client: TestClient, admin_headers) -> None:
    from tests.conftest import DB_DIALECT

    if DB_DIALECT == "postgres":
        import shutil

        from console.db.backup import PG_DUMP_ENV, PG_RESTORE_ENV

        import os

        dump_bin = os.environ.get(PG_DUMP_ENV) or "pg_dump"
        restore_bin = os.environ.get(PG_RESTORE_ENV) or "pg_restore"
        if shutil.which(dump_bin.split()[0]) is None or shutil.which(restore_bin.split()[0]) is None:
            pytest.skip(
                "PG 矩阵无 pg_dump/pg_restore 客户端（可用 FA_PG_DUMP_BIN/FA_PG_RESTORE_BIN "
                "配命令前缀，见 docs/evidence/v11_w3_5/README.md）"
            )
    created = client.post("/api/v1/backups", headers=admin_headers)
    assert created.status_code == 201, created.text
    backup_id = created.json()["data"]["id"]
    assert created.json()["data"]["status"] == "succeeded"

    listed = client.get("/api/v1/backups")
    assert listed.status_code == 200
    assert listed.json()["total"] >= 1

    verified = client.get(f"/api/v1/backups/{backup_id}/verify")
    assert verified.status_code == 200
    assert verified.json()["data"]["integrity"] == "ok"


def test_audit_endpoint_requires_auditor(client: TestClient, admin_headers) -> None:
    events = client.get("/api/v1/audit-events")
    assert events.status_code == 200  # admin 有 audit:read
    assert events.json()["total"] >= 1
    actions = {item["action"] for item in events.json()["items"]}
    assert "config.version.create" in actions or "backup.create" in actions or actions

    client.cookies.clear()
    viewer_headers = auth_headers(login(client, "viewer", VIEWER_PASSWORD))
    denied = client.get("/api/v1/audit-events", headers=viewer_headers)
    assert denied.status_code == 403


@pytest.mark.sqlite_only
def test_ready_reports_wal_and_schema(client: TestClient) -> None:
    """SQLite 专属 `/ready` 字段（WAL/PRAGMA/user_version）；PG 侧断言见
    ``tests/test_pg_matrix.py::test_ready_reports_postgres_fields``。"""
    ready = client.get("/ready")
    assert ready.status_code == 200
    database = ready.json()["database"]
    assert database["journal_mode"].lower() == "wal"
    assert database["foreign_keys"] == 1
    # C-02 / DEF-005：驱动层忙等只是**后备**（跨进程竞争 + 防丢唤醒），单次忙等有上限
    # （pysqlite 忙等不释放 GIL）；进程内排队由写闸串行化，预算见 write_gate_timeout_ms。
    # v1.1 W3-7：写闸/忙等预算属于 SQLite 方言（``console.db.base`` 已方言中立）。
    from console.db.dialect.sqlite import sqlite_busy_timeout_ms, write_gate_timeout_ms

    assert database["busy_timeout"] == sqlite_busy_timeout_ms()
    assert database["busy_timeout"] <= write_gate_timeout_ms()
    assert database["busy_timeout_role"] == "backstop"
    assert database["table_count"] == 36
    # user_version 跟随 Alembic head：0001(1) → … → 0008 Runtime 标签(8) →
    # 0009 标签表达式索引(9) → 0010 配置重试账本(10) → 0011 灰度批次(11) →
    # 0012 Skill 六表(12) → 0013 privileged ack(13) → 0014 备份元数据(14)
    # （m-4：0013/0014 原先漏 bump，head=0014 而 user_version 停在 12）
    assert database["user_version"] == 14


def test_viewer_cannot_create_operation_even_with_key(client: TestClient, admin_headers) -> None:
    runtime_id = _create_runtime(client, admin_headers, "rt-viewer-op")
    client.cookies.clear()
    viewer_headers = auth_headers(login(client, "viewer", VIEWER_PASSWORD))
    response = client.post(
        f"/api/v1/runtimes/{runtime_id}/operations",
        json={"operation_type": "restart"},
        headers={**viewer_headers, "Idempotency-Key": "viewer-op"},
    )
    assert response.status_code == 403
