"""DEF-017：配置模板管理闭环（GET/PATCH/DELETE /api/v1/config-templates/{id}）。

人类实测：**无法通过 UI 配置 runtime** —— 配置发布必须先选模板，而模板只有
``GET /config-templates``（列表）与 ``POST /config-templates``（创建）两个端点，
既看不到单个模板的 ``body``/``scope``，也不能改名/改内容/改作用域，更不能删除建错的
模板。本文件锁定本次补齐的四个契约面：

1. **详情**：``GET`` 返回 ``body``/``scope``，404 明确、范围外 403；
2. **编辑**：``PATCH`` 改 name/body/scope，``configs:write`` + CSRF + 范围双重校验，
   写审计（``config.template.update``）；
3. **scope 变更约束**（本接口权威口径）：模板存在**已发布**版本 → ``409
   TEMPLATE_SCOPE_LOCKED`` + 已发布版本清单；只有 draft/validated（未下发）→ 允许改；
4. **删除**：被 ``config_versions`` 引用 → ``409 TEMPLATE_IN_USE`` + 引用清单
   （与守卫同源），未引用 → 204 + 审计（``config.template.delete``）。
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone

import pytest

from tests.conftest import VIEWER_PASSWORD, auth_headers, login

MIN_BODY = {"schema_version": "1.0"}


def now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


# ---------------------------------------------------------------------------
# 造数据（DB 直写 runtime/group；模板与版本一律走真实 HTTP 端点）
# ---------------------------------------------------------------------------
def _make_runtime(app, name: str | None = None, group_id: str | None = None) -> str:
    from console.db.models import Runtime, RuntimeGroup, RuntimeGroupMember

    runtime_id = str(uuid.uuid4())
    with app.state.session_factory() as db:
        db.add(Runtime(
            id=runtime_id, node_id=None, name=name or f"rt-{uuid.uuid4().hex[:8]}",
            status="online", runtime_version="0.1.0", protocol_version="1.0",
            capabilities_json="[]", created_at=now(), updated_at=now(),
        ))
        db.flush()
        if group_id:
            if db.get(RuntimeGroup, group_id) is None:
                db.add(RuntimeGroup(id=group_id, name=group_id, description="", created_at=now()))
                db.flush()
            db.add(RuntimeGroupMember(group_id=group_id, runtime_id=runtime_id))
        db.commit()
    return runtime_id


def _make_group(app, group_id: str) -> str:
    from console.db.models import RuntimeGroup

    with app.state.session_factory() as db:
        if db.get(RuntimeGroup, group_id) is None:
            db.add(RuntimeGroup(id=group_id, name=group_id, description="", created_at=now()))
            db.commit()
    return group_id


def _create_template(client, headers, *, name="tpl", scope_type="global", scope_id="",
                     body=None) -> dict:
    response = client.post(
        "/api/v1/config-templates",
        json={"name": name, "scope_type": scope_type, "scope_id": scope_id,
              "body": body if body is not None else MIN_BODY},
        headers=headers,
    )
    assert response.status_code == 201, response.text
    return response.json()["data"]


def _create_version(client, headers, template_id: str, *, body=None) -> dict:
    response = client.post(
        "/api/v1/config-versions",
        json={"template_id": template_id, "body": body if body is not None else MIN_BODY,
              "change_summary": "def-017"},
        headers=headers,
    )
    assert response.status_code == 201, response.text
    return response.json()["data"]


def _publish(client, headers, version_id: str) -> dict:
    validated = client.post(f"/api/v1/config-versions/{version_id}/validate", headers=headers)
    assert validated.status_code == 200, validated.text
    published = client.post(f"/api/v1/config-versions/{version_id}/publish", headers=headers)
    assert published.status_code == 200, published.text
    return published.json()["data"]


def _audit(app, action: str) -> list[dict]:
    from sqlalchemy import select

    from console.db.models import AuditEvent

    with app.state.session_factory() as session:
        events = session.scalars(
            select(AuditEvent).where(AuditEvent.action == action)
        ).all()
        return [
            {"target_id": e.target_id, "outcome": e.outcome,
             "detail": json.loads(e.detail_json or "{}"),
             "before_sha256": e.before_sha256, "after_sha256": e.after_sha256}
            for e in events
        ]


# ---------------------------------------------------------------------------
# 1. 详情
# ---------------------------------------------------------------------------
def test_get_template_returns_body_and_scope(client, admin_headers) -> None:
    body = {"schema_version": "1.0", "runner": {"max_tool_rounds": 7}}
    created = _create_template(client, admin_headers, name="tpl-detail", body=body)

    response = client.get(f"/api/v1/config-templates/{created['id']}")
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["id"] == created["id"]
    assert data["name"] == "tpl-detail"
    assert data["scope_type"] == "global" and data["scope_id"] == ""
    assert data["body"] == body, "详情必须带完整 body（配置表单据此回填）"
    assert data["schema_version"] == created["schema_version"]
    assert data["created_at"] and data["updated_at"]


def test_get_template_unknown_is_404(client, admin_headers) -> None:
    response = client.get("/api/v1/config-templates/does-not-exist")
    assert response.status_code == 404, response.text
    assert response.json()["error"]["code"] == "TEMPLATE_NOT_FOUND"


def test_get_template_requires_configs_read(client, admin_headers) -> None:
    created = _create_template(client, admin_headers)

    viewer_headers = auth_headers(login(client, "viewer", VIEWER_PASSWORD))
    forbidden = client.get(f"/api/v1/config-templates/{created['id']}", headers=viewer_headers)
    assert forbidden.status_code == 403, forbidden.text
    # viewer 无 configs:read：与列表端点头一致
    assert client.get("/api/v1/config-templates", headers=viewer_headers).status_code == 403

    client.cookies.clear()
    anonymous = client.get(f"/api/v1/config-templates/{created['id']}")
    assert anonymous.status_code == 401, anonymous.text


def test_get_template_is_scope_filtered_like_list(client, admin_headers, app) -> None:
    """列表看不到的模板，详情必须 403（不能靠猜 id 绕过 scope 隔离）。"""
    rt_allowed = _make_runtime(app, group_id="g-def017-a")
    _make_group(app, "g-def017-b")
    allowed = _create_template(client, admin_headers, name="tpl-a",
                               scope_type="runtime", scope_id=rt_allowed)
    denied = _create_template(client, admin_headers, name="tpl-b",
                              scope_type="runtime_group", scope_id="g-def017-b")

    created = client.post(
        "/api/v1/users",
        json={"username": "scoped-def017", "password": "ScopedPassw0rd!1",
              "roles": ["config_editor"], "scope_type": "runtime_group",
              "scope_id": "g-def017-a"},
        headers=admin_headers,
    )
    assert created.status_code == 201, created.text
    client.cookies.clear()
    scoped = auth_headers(login(client, "scoped-def017", "ScopedPassw0rd!1"))

    listed = client.get("/api/v1/config-templates", headers=scoped)
    assert listed.status_code == 200, listed.text
    ids = [item["id"] for item in listed.json()["items"]]
    assert ids == [allowed["id"]], "列表只含本范围模板"

    assert client.get(f"/api/v1/config-templates/{allowed['id']}",
                      headers=scoped).status_code == 200
    forbidden = client.get(f"/api/v1/config-templates/{denied['id']}", headers=scoped)
    assert forbidden.status_code == 403, forbidden.text
    assert "资源范围" in forbidden.json()["error"]["message"]


# ---------------------------------------------------------------------------
# 2. 编辑（name/body）
# ---------------------------------------------------------------------------
def test_patch_name_and_body_persists_and_audits(client, admin_headers, app) -> None:
    created = _create_template(client, admin_headers, name="tpl-old")
    before_audits = len(_audit(app, "config.template.update"))

    new_body = {"schema_version": "1.0", "runner": {"max_model_calls": 5}}
    response = client.patch(
        f"/api/v1/config-templates/{created['id']}",
        json={"name": "tpl-new", "body": new_body},
        headers=admin_headers,
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["name"] == "tpl-new"
    assert data["body"] == new_body
    assert data["updated_at"] >= created["updated_at"]

    # 落库可回读（详情端点与列表同源）
    reread = client.get(f"/api/v1/config-templates/{created['id']}").json()["data"]
    assert reread["name"] == "tpl-new" and reread["body"] == new_body

    audits = _audit(app, "config.template.update")
    assert len(audits) == before_audits + 1
    event = audits[-1]
    assert event["target_id"] == created["id"]
    assert event["outcome"] == "success"
    assert event["detail"]["changed_fields"] == ["name", "body"]
    # 审计只存摘要：内容变了 → before/after 哈希不同
    assert event["before_sha256"] != event["after_sha256"]


def test_patch_same_value_is_idempotent_noop(client, admin_headers, app) -> None:
    created = _create_template(client, admin_headers, name="tpl-same")
    before_audits = len(_audit(app, "config.template.update"))

    response = client.patch(
        f"/api/v1/config-templates/{created['id']}",
        json={"name": "tpl-same", "body": MIN_BODY},
        headers=admin_headers,
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["name"] == "tpl-same"
    assert data["updated_at"] == created["updated_at"], "无实际变更不得改 updated_at"
    assert len(_audit(app, "config.template.update")) == before_audits, "空操作不写审计"


def test_patch_empty_payload_is_400(client, admin_headers) -> None:
    created = _create_template(client, admin_headers)
    response = client.patch(f"/api/v1/config-templates/{created['id']}", json={},
                            headers=admin_headers)
    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "EMPTY_PATCH"


def test_patch_unknown_template_is_404(client, admin_headers) -> None:
    response = client.patch("/api/v1/config-templates/nope", json={"name": "x"},
                            headers=admin_headers)
    assert response.status_code == 404, response.text
    assert response.json()["error"]["code"] == "TEMPLATE_NOT_FOUND"


def test_patch_rejects_invalid_scope_inputs(client, admin_headers) -> None:
    created = _create_template(client, admin_headers)

    missing_scope_id = client.patch(
        f"/api/v1/config-templates/{created['id']}",
        json={"scope_type": "runtime", "scope_id": ""},
        headers=admin_headers,
    )
    assert missing_scope_id.status_code == 400, missing_scope_id.text
    assert missing_scope_id.json()["error"]["code"] == "INVALID_SCOPE"

    global_with_id = client.patch(
        f"/api/v1/config-templates/{created['id']}",
        json={"scope_type": "global", "scope_id": "should-be-empty"},
        headers=admin_headers,
    )
    assert global_with_id.status_code == 400, global_with_id.text
    assert global_with_id.json()["error"]["code"] == "INVALID_SCOPE"


def test_patch_rename_conflict_is_409(client, admin_headers) -> None:
    first = _create_template(client, admin_headers, name="dup-a")
    _create_template(client, admin_headers, name="dup-b")

    response = client.patch(f"/api/v1/config-templates/{first['id']}",
                            json={"name": "dup-b"}, headers=admin_headers)
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "TEMPLATE_EXISTS"


# ---------------------------------------------------------------------------
# 3. 编辑 scope（被版本引用时的约束策略）
# ---------------------------------------------------------------------------
def test_patch_scope_allowed_with_only_unpublished_versions(
    client, admin_headers, app
) -> None:
    """只有 draft 版本（未下发）→ 允许改 scope，且改后发布真正落到新 scope 的 runtime。"""
    rt_old = _make_runtime(app, name="rt-old")
    rt_new = _make_runtime(app, name="rt-new")
    created = _create_template(client, admin_headers, name="tpl-move",
                               scope_type="runtime", scope_id=rt_old)
    _create_version(client, admin_headers, created["id"])  # draft

    response = client.patch(
        f"/api/v1/config-templates/{created['id']}",
        json={"scope_type": "runtime", "scope_id": rt_new},
        headers=admin_headers,
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert (data["scope_type"], data["scope_id"]) == ("runtime", rt_new)

    # 新版本发布后只影响新 scope 的 runtime（旧 scope 不再被模板命中）
    version = _create_version(client, admin_headers, created["id"])
    published = _publish(client, admin_headers, version["id"])
    assert rt_new in published["affected_runtime_ids"]
    assert rt_old not in published["affected_runtime_ids"]


def test_patch_scope_to_global_clears_scope_id(client, admin_headers, app) -> None:
    """``PATCH {"scope_type": "global"}`` 只传归属类型即可，``scope_id`` 自动归一为空。"""
    rt = _make_runtime(app, name="rt-to-global")
    created = _create_template(client, admin_headers, name="tpl-to-global",
                               scope_type="runtime", scope_id=rt)

    response = client.patch(f"/api/v1/config-templates/{created['id']}",
                            json={"scope_type": "global"}, headers=admin_headers)
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert (data["scope_type"], data["scope_id"]) == ("global", "")

    # 反向：全局模板改成非全局必须同时给出 scope_id
    missing = client.patch(f"/api/v1/config-templates/{created['id']}",
                           json={"scope_type": "runtime"}, headers=admin_headers)
    assert missing.status_code == 400, missing.text
    assert missing.json()["error"]["code"] == "INVALID_SCOPE"


def test_patch_scope_locked_when_template_has_published_version(
    client, admin_headers, app
) -> None:
    rt_old = _make_runtime(app, name="rt-locked-old")
    rt_new = _make_runtime(app, name="rt-locked-new")
    created = _create_template(client, admin_headers, name="tpl-locked",
                               scope_type="runtime", scope_id=rt_old)
    version = _create_version(client, admin_headers, created["id"])
    _publish(client, admin_headers, version["id"])

    response = client.patch(
        f"/api/v1/config-templates/{created['id']}",
        json={"scope_type": "runtime", "scope_id": rt_new},
        headers=admin_headers,
    )
    assert response.status_code == 409, response.text
    error = response.json()["error"]
    assert error["code"] == "TEMPLATE_SCOPE_LOCKED"
    details = error["details"]
    assert details["template_id"] == created["id"]
    assert details["published_versions_count"] == 1
    assert details["published_versions"][0]["version_id"] == version["id"]
    assert details["published_versions"][0]["status"] == "published"
    assert details["requested_scope"] == {"scope_type": "runtime", "scope_id": rt_new}

    # 被拒后模板 scope 保持不变（不能半截生效）
    reread = client.get(f"/api/v1/config-templates/{created['id']}").json()["data"]
    assert (reread["scope_type"], reread["scope_id"]) == ("runtime", rt_old)

    # 改 name/body 仍然允许（锁定只针对 scope）
    renamed = client.patch(f"/api/v1/config-templates/{created['id']}",
                           json={"name": "tpl-locked-renamed"}, headers=admin_headers)
    assert renamed.status_code == 200, renamed.text


# ---------------------------------------------------------------------------
# 4. 权限（角色 + 范围 + CSRF）
# ---------------------------------------------------------------------------
def test_patch_requires_csrf(client, admin_headers) -> None:
    created = _create_template(client, admin_headers)
    # 保持登录态（cookie），但不带 X-CSRF-Token
    response = client.patch(f"/api/v1/config-templates/{created['id']}", json={"name": "x"})
    assert response.status_code == 403, response.text
    assert response.json()["error"]["code"] == "CSRF_INVALID"


def test_patch_and_delete_require_configs_write(client, admin_headers) -> None:
    created = _create_template(client, admin_headers)
    viewer_headers = auth_headers(login(client, "viewer", VIEWER_PASSWORD))

    patched = client.patch(f"/api/v1/config-templates/{created['id']}",
                           json={"name": "x"}, headers=viewer_headers)
    assert patched.status_code == 403, patched.text
    assert patched.json()["error"]["message"].startswith("缺少权限: configs:write")

    deleted = client.delete(f"/api/v1/config-templates/{created['id']}", headers=viewer_headers)
    assert deleted.status_code == 403, deleted.text
    assert deleted.json()["error"]["message"].startswith("缺少权限: configs:write")


def test_scoped_editor_cannot_move_template_out_of_its_scope(
    client, admin_headers, app
) -> None:
    """防越权搬移：能在 g-a 写 ≠ 能把模板挪进 g-b。"""
    _make_group(app, "g-def017-1")
    _make_group(app, "g-def017-2")
    mine = _create_template(client, admin_headers, name="tpl-mine",
                           scope_type="runtime_group", scope_id="g-def017-1")
    other = _create_template(client, admin_headers, name="tpl-other",
                            scope_type="runtime_group", scope_id="g-def017-2")

    created = client.post(
        "/api/v1/users",
        json={"username": "editor-def017", "password": "EditorPassw0rd!1",
              "roles": ["config_editor"], "scope_type": "runtime_group",
              "scope_id": "g-def017-1"},
        headers=admin_headers,
    )
    assert created.status_code == 201, created.text
    client.cookies.clear()
    editor = auth_headers(login(client, "editor-def017", "EditorPassw0rd!1"))

    # 本范围内改名：允许
    assert client.patch(f"/api/v1/config-templates/{mine['id']}",
                        json={"name": "tpl-mine-2"}, headers=editor).status_code == 200
    # 挪到无权管理的 g-2：403
    move_out = client.patch(f"/api/v1/config-templates/{mine['id']}",
                            json={"scope_type": "runtime_group", "scope_id": "g-def017-2"},
                            headers=editor)
    assert move_out.status_code == 403, move_out.text
    assert "资源范围" in move_out.json()["error"]["message"]
    # 范围外的模板：连编辑/删除都 403
    assert client.patch(f"/api/v1/config-templates/{other['id']}",
                        json={"name": "hijack"}, headers=editor).status_code == 403
    assert client.delete(f"/api/v1/config-templates/{other['id']}",
                         headers=editor).status_code == 403


# ---------------------------------------------------------------------------
# 5. 删除
# ---------------------------------------------------------------------------
def test_delete_template_in_use_is_409_with_reference_list(
    client, admin_headers, app
) -> None:
    created = _create_template(client, admin_headers, name="tpl-used")
    version = _create_version(client, admin_headers, created["id"])

    response = client.delete(f"/api/v1/config-templates/{created['id']}",
                             headers=admin_headers)
    assert response.status_code == 409, response.text
    error = response.json()["error"]
    assert error["code"] == "TEMPLATE_IN_USE"
    details = error["details"]
    assert details["template_id"] == created["id"]
    assert details["versions_count"] == 1
    assert details["versions"] == [
        {"version_id": version["id"], "version_no": version["version_no"], "status": "draft"}
    ]

    # 模板必须还在（拒绝删除不能留下半截状态）
    assert client.get(f"/api/v1/config-templates/{created['id']}").status_code == 200
    assert len(_audit(app, "config.template.delete")) == 0


def test_delete_unreferenced_template_is_204_and_audited(
    client, admin_headers, app
) -> None:
    created = _create_template(client, admin_headers, name="tpl-unused")

    response = client.delete(f"/api/v1/config-templates/{created['id']}",
                             headers=admin_headers)
    assert response.status_code == 204, response.text
    assert response.content == b""

    assert client.get(f"/api/v1/config-templates/{created['id']}").status_code == 404
    listed = client.get("/api/v1/config-templates").json()
    assert all(item["id"] != created["id"] for item in listed["items"])

    audits = _audit(app, "config.template.delete")
    assert len(audits) == 1
    assert audits[0]["target_id"] == created["id"]
    assert audits[0]["outcome"] == "success"


def test_delete_unknown_template_is_404(client, admin_headers) -> None:
    response = client.delete("/api/v1/config-templates/nope", headers=admin_headers)
    assert response.status_code == 404, response.text
    assert response.json()["error"]["code"] == "TEMPLATE_NOT_FOUND"


# ---------------------------------------------------------------------------
# 6. 契约：三个端点都在 OpenAPI 里（导出副本由 test_openapi_contract_sync 复核）
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("method", ["get", "patch", "delete"])
def test_template_item_endpoints_are_in_openapi(app, method: str) -> None:
    spec = app.openapi()
    assert method in spec["paths"]["/api/v1/config-templates/{template_id}"]
