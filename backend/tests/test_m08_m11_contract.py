"""M-08 / M-09 / M-11 契约测试。

覆盖第 1 轮审查的 MAJOR 缺口：
- M-08 ``PATCH /config-versions/{id}`` + ``If-Match``/``etag``（428/409/200 三态）；
- M-08 ``GET /runtimes/{id}/logs``（脱敏摘要 + scope 403）；
- M-09 Artifact ``status`` 与 ``:publish``（草稿不影响生效版本）；
- M-11 ``RuntimeOut``/``NodeOut``/``AuditEventOut`` 补齐字段 + ``GET /operations`` 列表。
"""

from __future__ import annotations

from fastapi.testclient import TestClient

from console.db.models import RuntimeGroup, RuntimeGroupMember
from console.services.audit_service import NO_PRIOR_VALUE, content_hash
from shared.protocols.config_schema import default_runtime_config
from tests.conftest import auth_headers, login


def _create_runtime(client: TestClient, headers: dict, name: str, node_id: str | None = None) -> str:
    response = client.post("/api/v1/runtimes", json={"name": name, "node_id": node_id},
                           headers=headers)
    assert response.status_code == 201, response.text
    return response.json()["data"]["id"]


def _create_draft(client: TestClient, headers: dict) -> tuple[str, str]:
    template = client.post(
        "/api/v1/config-templates",
        json={"name": "m08-default", "scope_type": "global", "body": default_runtime_config()},
        headers=headers,
    )
    assert template.status_code == 201, template.text
    template_id = template.json()["data"]["id"]
    version = client.post(
        "/api/v1/config-versions",
        json={"template_id": template_id, "body": default_runtime_config(),
              "change_summary": "草稿 v1"},
        headers=headers,
    )
    assert version.status_code == 201, version.text
    return template_id, version.json()["data"]["id"]


# --------------------------------------------------------------------------- M-08
def test_config_draft_patch_requires_if_match(client: TestClient, admin_headers) -> None:
    """缺失 If-Match → 428（不带令牌编辑会让两个编辑者互相覆盖）。"""
    _, version_id = _create_draft(client, admin_headers)
    response = client.patch(f"/api/v1/config-versions/{version_id}",
                            json={"change_summary": "无令牌"}, headers=admin_headers)
    assert response.status_code == 428, response.text
    assert response.json()["error"]["code"] == "PRECONDITION_REQUIRED"
    assert response.json()["error"]["details"]["etag"]


def test_config_draft_patch_rejects_stale_etag(client: TestClient, admin_headers) -> None:
    """etag 不匹配 → 409 ETAG_MISMATCH，且不落库。"""
    _, version_id = _create_draft(client, admin_headers)
    response = client.patch(
        f"/api/v1/config-versions/{version_id}",
        json={"change_summary": "过期令牌"},
        headers={**admin_headers, "If-Match": "deadbeef"},
    )
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "ETAG_MISMATCH"

    body = client.get(f"/api/v1/config-versions?page=1&page_size=50").json()["items"][0]
    assert body["change_summary"] == "草稿 v1"


def test_config_draft_patch_updates_body_and_rotates_etag(client: TestClient, admin_headers) -> None:
    """带正确 If-Match → 200，新 etag 等于新 body 的 sha256，并回写到 ETag 头。"""
    _, version_id = _create_draft(client, admin_headers)
    original = client.get("/api/v1/config-versions?page=1&page_size=50").json()["items"][0]
    assert original["etag"] == original["body_sha256"]

    new_body = default_runtime_config()
    new_body["logging"] = {**new_body.get("logging", {}), "level": "DEBUG"}
    response = client.patch(
        f"/api/v1/config-versions/{version_id}",
        json={"body": new_body, "change_summary": "调高日志级别"},
        headers={**admin_headers, "If-Match": original["etag"]},
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["etag"] == data["body_sha256"]
    assert data["etag"] != original["etag"]
    assert data["body"]["logging"]["level"] == "DEBUG"
    assert response.headers["ETag"] == data["etag"]

    # 旧 etag 立即失效（第二次拿旧令牌编辑必须 409）
    again = client.patch(
        f"/api/v1/config-versions/{version_id}",
        json={"change_summary": "重复提交"},
        headers={**admin_headers, "If-Match": original["etag"]},
    )
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "ETAG_MISMATCH"


def test_config_draft_patch_rejects_non_draft(client: TestClient, admin_headers) -> None:
    """已发布版本不允许原地改写（否则已下发 sha 与库内内容不一致）。"""
    _, version_id = _create_draft(client, admin_headers)
    etag = client.get("/api/v1/config-versions?page=1&page_size=50").json()["items"][0]["etag"]
    assert client.post(f"/api/v1/config-versions/{version_id}/validate",
                       headers=admin_headers).status_code == 200
    assert client.post(f"/api/v1/config-versions/{version_id}/publish",
                       headers=admin_headers).status_code == 200
    response = client.patch(
        f"/api/v1/config-versions/{version_id}",
        json={"change_summary": "改已发布"},
        headers={**admin_headers, "If-Match": etag},
    )
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "VERSION_STATE_INVALID"


# --------------------------------------------------------------------------- M-08 logs
def test_runtime_logs_returns_sanitized_digest(client: TestClient, admin_headers) -> None:
    """日志端点只回放动作/结果摘要，不含请求正文或令牌。"""
    runtime_id = _create_runtime(client, admin_headers, "log-rt")
    created = client.post(
        f"/api/v1/runtimes/{runtime_id}/operations",
        json={"operation_type": "restart", "params": {}},
        headers={**admin_headers, "Idempotency-Key": "log-rt-restart-1"},
    )
    assert created.status_code == 201, created.text

    response = client.get(f"/api/v1/runtimes/{runtime_id}/logs?limit=50")
    assert response.status_code == 200, response.text
    items = response.json()["items"]
    assert items, "至少应包含 runtime.create 审计与 operation 事件"
    assert all(item["runtime_id"] == runtime_id for item in items)
    assert {item["source"] for item in items} <= {"audit", "operation"}
    assert any(item["source"] == "operation" for item in items)
    # 时间倒序
    timestamps = [item["ts"] for item in items]
    assert timestamps == sorted(timestamps, reverse=True)
    # 脱敏：不存在正文/密钥字段，message 只是动作摘要
    serialized = response.text
    assert "password" not in serialized.lower()
    assert "token" not in serialized.lower()
    assert set(items[0]) == {"ts", "level", "message", "runtime_id", "source", "operation_id"}

    filtered = client.get(f"/api/v1/runtimes/{runtime_id}/logs?level=error")
    assert filtered.status_code == 200
    assert all(item["level"] == "error" for item in filtered.json()["items"])


def test_runtime_logs_enforces_scope(client: TestClient, admin_headers, app) -> None:
    """范围外 Runtime 的日志必须 403（与详情端点一致，不复述 B-02 的漏洞）。"""
    node_a = client.post("/api/v1/nodes", json={"name": "log-node-a"},
                         headers=admin_headers).json()["data"]["id"]
    node_b = client.post("/api/v1/nodes", json={"name": "log-node-b"},
                         headers=admin_headers).json()["data"]["id"]
    runtime_a = _create_runtime(client, admin_headers, "log-scope-a", node_id=node_a)
    runtime_b = _create_runtime(client, admin_headers, "log-scope-b", node_id=node_b)

    with app.state.session_factory() as db:
        db.add(RuntimeGroup(id="log-g", name="log-group", description="",
                            created_at="2026-01-01T00:00:00Z"))
        db.flush()
        db.add(RuntimeGroupMember(group_id="log-g", runtime_id=runtime_a))
        db.commit()

    created = client.post(
        "/api/v1/users",
        json={"username": "log-scoped", "password": "ScopedPassw0rd!1", "roles": ["viewer"],
              "scope_type": "runtime", "scope_id": runtime_a},
        headers=admin_headers,
    )
    assert created.status_code == 201, created.text

    client.cookies.clear()
    auth_headers(login(client, "log-scoped", "ScopedPassw0rd!1"))

    assert client.get(f"/api/v1/runtimes/{runtime_a}/logs").status_code == 200
    forbidden = client.get(f"/api/v1/runtimes/{runtime_b}/logs")
    assert forbidden.status_code == 403, forbidden.text
    assert "资源范围" in forbidden.json()["error"]["message"]


# --------------------------------------------------------------------------- M-09
def test_artifact_publish_gates_effective_version(client: TestClient, admin_headers) -> None:
    """草稿不影响生效版本：只有 :publish 之后 effective_only 才看得到。"""
    profile = client.post("/api/v1/profiles", json={"name": "artifact-bot", "slug": "artifact-bot"},
                          headers=admin_headers)
    assert profile.status_code == 201, profile.text
    profile_id = profile.json()["data"]["id"]
    base = f"/api/v1/profiles/{profile_id}/artifacts"

    v1 = client.post(base, json={"kind": "SOUL", "body": "# SOUL v1"}, headers=admin_headers)
    assert v1.status_code == 201, v1.text
    assert v1.json()["data"]["status"] == "draft"
    assert v1.json()["data"]["published_at"] is None
    artifact_id = v1.json()["data"]["id"]

    # 未发布 → 生效集合为空
    assert client.get(f"{base}?effective_only=true").json()["total"] == 0
    assert client.get(f"{base}?status=draft").json()["total"] == 1

    published = client.post(f"{base}/{artifact_id}:publish", headers=admin_headers)
    assert published.status_code == 200, published.text
    assert published.json()["data"]["status"] == "published"
    assert published.json()["data"]["published_at"]

    effective = client.get(f"{base}?effective_only=true").json()
    assert effective["total"] == 1
    assert effective["items"][0]["id"] == artifact_id
    assert effective["items"][0]["status"] == "published"

    # v2 草稿不抢生效位；发布 v2 后 v2 才成为生效版本
    v2 = client.post(base, json={"kind": "SOUL", "body": "# SOUL v2"}, headers=admin_headers)
    v2_id = v2.json()["data"]["id"]
    assert client.get(f"{base}?effective_only=true").json()["items"][0]["id"] == artifact_id
    assert client.post(f"{base}/{v2_id}:publish", headers=admin_headers).status_code == 200
    assert client.get(f"{base}?effective_only=true").json()["items"][0]["id"] == v2_id

    # 跨 profile 的 artifact_id 必须 404（不泄漏存在性）
    other = client.post("/api/v1/profiles", json={"name": "artifact-bot-2", "slug": "artifact-bot-2"},
                        headers=admin_headers).json()["data"]["id"]
    wrong = client.post(f"/api/v1/profiles/{other}/artifacts/{v2_id}:publish",
                        headers=admin_headers)
    assert wrong.status_code == 404
    assert wrong.json()["error"]["code"] == "ARTIFACT_NOT_FOUND"


# --------------------------------------------------------------------------- M-11
def test_fleet_dto_exposes_ui_fields(client: TestClient, admin_headers, app) -> None:
    """RuntimeOut/NodeOut 补齐 UI-04/06 所需字段（能力集、分组、在途任务数）。"""
    node = client.post("/api/v1/nodes", json={"name": "dto-node"}, headers=admin_headers)
    assert node.status_code == 201, node.text
    node_id = node.json()["data"]["id"]
    runtime_id = _create_runtime(client, admin_headers, "dto-rt", node_id=node_id)

    with app.state.session_factory() as db:
        db.add(RuntimeGroup(id="dto-g", name="dto-group", description="",
                            created_at="2026-01-01T00:00:00Z"))
        db.flush()
        db.add(RuntimeGroupMember(group_id="dto-g", runtime_id=runtime_id))
        db.commit()

    node_payload = client.get(f"/api/v1/nodes/{node_id}").json()["data"]
    assert node_payload["capabilities"] == []
    assert node_payload["runtime_count"] == 1
    assert node_payload["runtime_ids"] == [runtime_id]

    runtime_payload = client.get(f"/api/v1/runtimes/{runtime_id}").json()["data"]
    assert runtime_payload["capabilities"] == []
    assert runtime_payload["group_ids"] == ["dto-g"]
    assert runtime_payload["config_status"] == "unmanaged"
    assert runtime_payload["effective_config_sha256"] is None
    assert runtime_payload["in_flight_tasks"] == 0

    created = client.post(
        f"/api/v1/runtimes/{runtime_id}/operations",
        json={"operation_type": "restart", "params": {}},
        headers={**admin_headers, "Idempotency-Key": "dto-rt-restart-1"},
    )
    assert created.status_code == 201, created.text
    # 在途任务数必须真实反映，否则"重启前确认在途任务"的安全提示永远是 0
    assert client.get(f"/api/v1/runtimes/{runtime_id}").json()["data"]["in_flight_tasks"] == 1

    listing = client.get("/api/v1/runtimes").json()["items"]
    assert listing[0]["in_flight_tasks"] == 1


def test_operations_list_and_audit_dto(client: TestClient, admin_headers) -> None:
    """GET /operations（M-11/UI-15）与 AuditEventOut 补字段。"""
    runtime_id = _create_runtime(client, admin_headers, "ops-list-rt")
    created = client.post(
        f"/api/v1/runtimes/{runtime_id}/operations",
        json={"operation_type": "restart", "params": {}},
        headers={**admin_headers, "Idempotency-Key": "ops-list-1"},
    )
    assert created.status_code == 201, created.text
    operation_id = created.json()["data"]["id"]

    listing = client.get(f"/api/v1/operations?runtime_id={runtime_id}")
    assert listing.status_code == 200, listing.text
    assert listing.json()["total"] == 1
    assert listing.json()["items"][0]["id"] == operation_id
    assert listing.json()["items"][0]["runtime_id"] == runtime_id

    filtered = client.get(f"/api/v1/operations?runtime_id={runtime_id}&status=succeeded")
    assert filtered.json()["total"] == 0

    audit = client.get("/api/v1/audit-events?action=operation.create").json()["items"]
    assert audit, "创建 Operation 必须留审计"
    event = audit[0]
    assert event["actor_name"] == "admin"
    assert event["after_sha256"]
    assert isinstance(event["detail"], dict)
    # SEC-005 口径（docs/security/audit_before_after.md）：创建类操作的目标此前不存在，
    # before 用显式语义快照 ``NO_PRIOR_VALUE``（``{"exists": False}``）而非 null，
    # 保证每条写操作审计都有 before/after 哈希可抽查。
    assert event["before_sha256"] == content_hash(NO_PRIOR_VALUE)
    assert event["before_sha256"] is not None
