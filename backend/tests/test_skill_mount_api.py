"""v1.1 W2-1b：Profile 多条挂载 API + 使用面 + 技能依赖。

覆盖卡验收：

1. **多挂载 / 排序**：``PUT /profiles/{id}/skills`` 整体替换挂载集，``GET`` 按
   ``sort_order`` 返回 ``version_mode`` 与 ``resolved_version``；
2. **版本模式**：``latest`` 跟随最新已发布版（发新版后自动解析到新版本）、``pinned``
   锁定版本号；
3. **负向**：技能不存在 404、pinned 指向未发布/下架/不存在 400、重复挂载 409、
   非法排序 400、归档技能 409、latest 无已发布版本 409、Profile 不存在 404；
4. **原子性**：校验失败 = 零变更（原挂载保持不变）；
5. **越权**：viewer 写 403、runtime scope 的 system_admin 写 403、匿名 401；
6. **审计**：``profile.skills.mount|unmount|reorder`` 成功 + 失败双路径，
   ``skill.dependency.set`` 成功 + 失败；
7. **使用面**：``GET /skills/{id}/usage`` 覆盖 Profile / 配置版本 / Runtime 三层；
8. **依赖**：声明/替换、草稿only、白名单约束、自依赖、重复、不满足、可选依赖、
   成环、风险传递、发布期 fail-closed；
9. **契约**：4 个新 path 模板 / 5 个 operation 出现在 OpenAPI。
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from console.db.models import (
    AuditEvent,
    ConfigSkillSnapshot,
    ConfigTemplate,
    ConfigVersion,
    Runtime,
    SkillDependency,
    SkillVersion,
)
from console.services import skill_mount_service
from console.services.audit_service import NO_POST_VALUE, NO_PRIOR_VALUE, content_hash
from tests.conftest import ORIGIN, VIEWER_PASSWORD, auth_headers, login

NOW = "2026-01-01T00:00:00Z"
SKILL_MD = "# skill\n\n正文。\n"
SCRIPT = "print('ok')\n"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _create_skill(client, headers, name: str, **over) -> dict:
    response = client.post("/api/v1/skills", json={"name": name, **over}, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()["data"]


def _create_version(client, headers, skill_id: str, *, skill_md: str = SKILL_MD,
                    files: list[dict] | None = None, **extra) -> dict:
    response = client.post(
        f"/api/v1/skills/{skill_id}/versions",
        json={"skill_md": skill_md, "files": files or [], **extra},
        headers=headers,
    )
    assert response.status_code == 201, response.text
    return response.json()["data"]


def _publish(client, headers, skill_id: str, version: int = 1):
    return client.post(
        f"/api/v1/skills/{skill_id}/versions/{version}/publish", headers=headers
    )


def _published_skill(client, headers, name: str, **over) -> dict:
    skill = _create_skill(client, headers, name, **over)
    _create_version(client, headers, skill["id"])
    published = _publish(client, headers, skill["id"])
    assert published.status_code == 200, published.text
    return skill


def _create_profile(client, headers, slug: str = "alpha", name: str | None = None) -> str:
    response = client.post(
        "/api/v1/profiles",
        json={"name": name or slug.title(), "slug": slug},
        headers=headers,
    )
    assert response.status_code == 201, response.text
    return response.json()["data"]["id"]


def _put_mounts(client, headers, profile_id: str, skills: list[dict]):
    return client.put(
        f"/api/v1/profiles/{profile_id}/skills", json={"skills": skills}, headers=headers
    )


def _get_mounts(client, headers, profile_id: str):
    return client.get(f"/api/v1/profiles/{profile_id}/skills", headers=headers)


def _mount_item(skill_id: str, **over) -> dict:
    return {"skill_id": skill_id, **over}


def _audits(app, action: str, outcome: str = "success") -> list[AuditEvent]:
    with app.state.session_factory() as db:
        return list(
            db.scalars(
                select(AuditEvent)
                .where(AuditEvent.action == action, AuditEvent.outcome == outcome)
                .order_by(AuditEvent.created_at, AuditEvent.id)
            )
        )


def _revoke_version(app, skill_id: str, version: int = 1) -> None:
    with app.state.session_factory() as db:
        row = db.scalar(
            select(SkillVersion).where(
                SkillVersion.skill_id == skill_id, SkillVersion.version == version
            )
        )
        assert row is not None
        row.status = "revoked"
        row.revoked_at = NOW
        row.published_at = None
        db.commit()


def _put_dependencies(client, headers, skill_id: str, version: int, deps: list[dict]):
    return client.put(
        f"/api/v1/skills/{skill_id}/versions/{version}/dependencies",
        json={"dependencies": deps},
        headers=headers,
    )


# ---------------------------------------------------------------------------
# 1) 多挂载 / 排序 / 解析版本
# ---------------------------------------------------------------------------
def test_put_multiple_mounts_orders_by_sort_order(client, admin_headers) -> None:
    profile_id = _create_profile(client, admin_headers)
    first = _published_skill(client, admin_headers, "alpha-skill")
    second = _published_skill(client, admin_headers, "beta-skill")

    response = _put_mounts(
        client, admin_headers, profile_id,
        [_mount_item(second["id"]), _mount_item(first["id"])],
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["added"] == [second["id"], first["id"]]
    assert data["removed"] == [] and data["updated"] == []
    assert [item["skill_id"] for item in data["skills"]] == [second["id"], first["id"]]
    assert [item["sort_order"] for item in data["skills"]] == [10, 20]
    assert all(item["version_mode"] == "latest" for item in data["skills"])
    assert all(item["resolved_version"] == 1 for item in data["skills"])
    assert all(item["resolvable"] for item in data["skills"])

    listed = _get_mounts(client, admin_headers, profile_id)
    assert listed.status_code == 200, listed.text
    body = listed.json()["data"]
    assert body["profile_id"] == profile_id
    assert body["resolvable"] is True
    assert [item["slug"] for item in body["skills"]] == ["beta-skill", "alpha-skill"]
    assert [item["name"] for item in body["skills"]] == ["beta-skill", "alpha-skill"]


def test_explicit_sort_order_is_persisted(client, admin_headers) -> None:
    profile_id = _create_profile(client, admin_headers)
    skill = _published_skill(client, admin_headers, "sort-skill")
    response = _put_mounts(
        client, admin_headers, profile_id, [_mount_item(skill["id"], sort_order=5)]
    )
    assert response.status_code == 200, response.text
    assert response.json()["data"]["skills"][0]["sort_order"] == 5


def test_reorder_and_version_mode_change_are_updated(client, admin_headers) -> None:
    profile_id = _create_profile(client, admin_headers)
    first = _published_skill(client, admin_headers, "one-skill")
    second = _published_skill(client, admin_headers, "two-skill")
    assert _put_mounts(
        client, admin_headers, profile_id,
        [_mount_item(first["id"]), _mount_item(second["id"])],
    ).status_code == 200

    swapped = _put_mounts(
        client, admin_headers, profile_id,
        [
            _mount_item(second["id"], version_mode="pinned", pinned_version=1),
            _mount_item(first["id"]),
        ],
    )
    assert swapped.status_code == 200, swapped.text
    data = swapped.json()["data"]
    assert data["added"] == [] and data["removed"] == []
    assert set(data["updated"]) == {first["id"], second["id"]}
    pinned = next(item for item in data["skills"] if item["skill_id"] == second["id"])
    assert pinned["version_mode"] == "pinned"
    assert pinned["pinned_version"] == 1
    assert pinned["resolved_version"] == 1
    assert pinned["sort_order"] == 10


def test_latest_mode_follows_newly_published_version(client, admin_headers) -> None:
    profile_id = _create_profile(client, admin_headers)
    skill = _published_skill(client, admin_headers, "follow-skill")
    assert _put_mounts(
        client, admin_headers, profile_id, [_mount_item(skill["id"])]
    ).status_code == 200
    _create_version(client, admin_headers, skill["id"])
    assert _publish(client, admin_headers, skill["id"], 2).status_code == 200

    mounted = _get_mounts(client, admin_headers, profile_id).json()["data"]["skills"][0]
    assert mounted["version_mode"] == "latest"
    assert mounted["resolved_version"] == 2


# ---------------------------------------------------------------------------
# 2) 负向：挂载校验
# ---------------------------------------------------------------------------
def test_mount_unknown_skill_returns_404(client, admin_headers) -> None:
    profile_id = _create_profile(client, admin_headers)
    response = _put_mounts(client, admin_headers, profile_id, [_mount_item("missing")])
    assert response.status_code == 404, response.text
    assert response.json()["error"]["code"] == "SKILL_NOT_FOUND"


def test_mount_pinned_to_draft_returns_400(client, admin_headers) -> None:
    profile_id = _create_profile(client, admin_headers)
    skill = _published_skill(client, admin_headers, "pin-skill")
    _create_version(client, admin_headers, skill["id"])
    response = _put_mounts(
        client, admin_headers, profile_id,
        [_mount_item(skill["id"], version_mode="pinned", pinned_version=2)],
    )
    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "SKILL_VERSION_NOT_PUBLISHED"


def test_mount_pinned_to_revoked_returns_400(client, admin_headers, app) -> None:
    profile_id = _create_profile(client, admin_headers)
    skill = _published_skill(client, admin_headers, "revoked-pin")
    _revoke_version(app, skill["id"], 1)
    response = _put_mounts(
        client, admin_headers, profile_id,
        [_mount_item(skill["id"], version_mode="pinned", pinned_version=1)],
    )
    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "SKILL_VERSION_REVOKED"


def test_mount_pinned_to_unknown_version_returns_400(client, admin_headers) -> None:
    profile_id = _create_profile(client, admin_headers)
    skill = _published_skill(client, admin_headers, "pin-missing")
    response = _put_mounts(
        client, admin_headers, profile_id,
        [_mount_item(skill["id"], version_mode="pinned", pinned_version=9)],
    )
    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "SKILL_VERSION_NOT_FOUND"


def test_mount_duplicate_skill_returns_409(client, admin_headers) -> None:
    profile_id = _create_profile(client, admin_headers)
    skill = _published_skill(client, admin_headers, "dup-skill")
    response = _put_mounts(
        client, admin_headers, profile_id, [_mount_item(skill["id"]), _mount_item(skill["id"])]
    )
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "SKILL_DUPLICATE_MOUNT"


def test_concurrent_duplicate_mount_maps_to_409(
    client, admin_headers, app, monkeypatch
) -> None:
    """MINOR-4：并发 PUT 撞 ``UQ(profile_id, skill_id)`` → 409（不能是 500）。

    模拟口径：第二个请求「读现状」发生在第一个请求提交之前（``_mount_rows`` 被短路为
    空集），于是它试图再次插入同一 (profile, skill) 行，命中数据库唯一约束。
    """
    profile_id = _create_profile(client, admin_headers, slug="concurrent")
    skill = _published_skill(client, admin_headers, "concurrent-skill")
    assert _put_mounts(
        client, admin_headers, profile_id, [_mount_item(skill["id"])]
    ).status_code == 200

    monkeypatch.setattr(skill_mount_service, "_mount_rows", lambda db, pid: [])
    response = _put_mounts(client, admin_headers, profile_id, [_mount_item(skill["id"])])
    assert response.status_code == 409, response.text
    error = response.json()["error"]
    assert error["code"] == "SKILL_DUPLICATE_MOUNT"
    assert error["details"]["reason"] == "concurrent_write"
    assert error["details"]["profile_id"] == profile_id
    monkeypatch.undo()

    # 回滚不破坏既有挂载，且失败留下审计（按挂载意图）
    mounts = _get_mounts(client, admin_headers, profile_id)
    assert [item["skill_id"] for item in mounts.json()["data"]["skills"]] == [skill["id"]]
    failures = _audits(app, "profile.skills.mount", "failure")
    assert failures and failures[-1].after_sha256 not in {None, content_hash(NO_POST_VALUE)}


def test_mount_latest_without_published_version_returns_409(client, admin_headers) -> None:
    profile_id = _create_profile(client, admin_headers)
    skill = _create_skill(client, admin_headers, "draft-only")
    _create_version(client, admin_headers, skill["id"])
    response = _put_mounts(client, admin_headers, profile_id, [_mount_item(skill["id"])])
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "SKILL_NO_PUBLISHED_VERSION"


def test_mount_archived_skill_returns_409(client, admin_headers) -> None:
    profile_id = _create_profile(client, admin_headers)
    skill = _published_skill(client, admin_headers, "archived-skill")
    patched = client.patch(
        f"/api/v1/skills/{skill['id']}", json={"status": "archived"}, headers=admin_headers
    )
    assert patched.status_code == 200, patched.text
    response = _put_mounts(client, admin_headers, profile_id, [_mount_item(skill["id"])])
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "SKILL_ARCHIVED"


@pytest.mark.parametrize(
    "mounts,code",
    [
        ([{"skill_id": "__FIRST__", "sort_order": 10},
          {"skill_id": "__SECOND__", "sort_order": 10}], "SKILL_MOUNT_ORDER_INVALID"),
        ([{"skill_id": "__FIRST__", "sort_order": 10},
          {"skill_id": "__SECOND__"}], "SKILL_MOUNT_ORDER_INVALID"),
        ([{"skill_id": "__FIRST__", "sort_order": 20},
          {"skill_id": "__SECOND__", "sort_order": 10}], "SKILL_MOUNT_ORDER_INVALID"),
        ([{"skill_id": "__FIRST__", "version_mode": "pinned"}],
         "SKILL_PINNED_VERSION_REQUIRED"),
        ([{"skill_id": "__FIRST__", "version_mode": "latest", "pinned_version": 1}],
         "SKILL_PINNED_VERSION_NOT_APPLICABLE"),
    ],
)
def test_mount_invalid_payloads_rejected(
    client, admin_headers, mounts: list[dict], code: str
) -> None:
    profile_id = _create_profile(client, admin_headers)
    first = _published_skill(client, admin_headers, "first-skill")
    second = _published_skill(client, admin_headers, "second-skill")
    payload = [
        {
            **item,
            "skill_id": first["id"] if item["skill_id"] == "__FIRST__" else
            (second["id"] if item["skill_id"] == "__SECOND__" else item["skill_id"]),
        }
        for item in mounts
    ]
    response = _put_mounts(client, admin_headers, profile_id, payload)
    assert response.status_code in {400, 409}, response.text
    assert response.json()["error"]["code"] == code


def test_mount_unknown_profile_returns_404(client, admin_headers) -> None:
    skill = _published_skill(client, admin_headers, "any-skill")
    response = _put_mounts(client, admin_headers, "no-such-profile", [_mount_item(skill["id"])])
    assert response.status_code == 404, response.text
    assert response.json()["error"]["code"] == "PROFILE_NOT_FOUND"
    assert _get_mounts(client, admin_headers, "no-such-profile").status_code == 404


def test_failed_put_is_atomic(client, admin_headers) -> None:
    profile_id = _create_profile(client, admin_headers)
    keep = _published_skill(client, admin_headers, "keep-skill")
    draft_only = _create_skill(client, admin_headers, "draft-only-2")
    _create_version(client, admin_headers, draft_only["id"])
    assert _put_mounts(
        client, admin_headers, profile_id, [_mount_item(keep["id"], sort_order=30)]
    ).status_code == 200

    failed = _put_mounts(
        client, admin_headers, profile_id,
        [_mount_item(draft_only["id"], sort_order=10),
         _mount_item(keep["id"], sort_order=99)],
    )
    assert failed.status_code == 409, failed.text
    listed = _get_mounts(client, admin_headers, profile_id).json()["data"]["skills"]
    assert [(item["skill_id"], item["sort_order"]) for item in listed] == [(keep["id"], 30)]


def test_unmount_removes_binding(client, admin_headers) -> None:
    profile_id = _create_profile(client, admin_headers)
    first = _published_skill(client, admin_headers, "remove-a")
    second = _published_skill(client, admin_headers, "remove-b")
    assert _put_mounts(
        client, admin_headers, profile_id, [_mount_item(first["id"]), _mount_item(second["id"])]
    ).status_code == 200
    response = _put_mounts(client, admin_headers, profile_id, [_mount_item(second["id"])])
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["removed"] == [first["id"]]
    assert [item["skill_id"] for item in data["skills"]] == [second["id"]]


# ---------------------------------------------------------------------------
# 3) 越权
# ---------------------------------------------------------------------------
def test_viewer_can_read_but_not_write_mounts(client, admin_headers) -> None:
    profile_id = _create_profile(client, admin_headers)
    skill = _published_skill(client, admin_headers, "rbac-skill")
    assert _get_mounts(client, admin_headers, profile_id).status_code == 200

    client.cookies.clear()
    viewer = auth_headers(login(client, "viewer", VIEWER_PASSWORD))
    assert _get_mounts(client, viewer, profile_id).status_code == 200
    denied = _put_mounts(client, viewer, profile_id, [_mount_item(skill["id"])])
    assert denied.status_code == 403, denied.text


def test_runtime_scoped_admin_cannot_write_mounts(client, admin_headers) -> None:
    profile_id = _create_profile(client, admin_headers)
    skill = _published_skill(client, admin_headers, "scope-skill")
    created = client.post(
        "/api/v1/users",
        json={
            "username": "scoped-mounts",
            "password": "ScopedPassw0rd!1",
            "roles": ["system_admin"],
            "scope_type": "runtime",
            "scope_id": "rt-mount-scope",
        },
        headers=admin_headers,
    )
    assert created.status_code == 201, created.text
    client.cookies.clear()
    scoped = auth_headers(login(client, "scoped-mounts", "ScopedPassw0rd!1"))
    denied = _put_mounts(client, scoped, profile_id, [_mount_item(skill["id"])])
    assert denied.status_code == 403, denied.text


def test_anonymous_mount_access_rejected(client, admin_headers) -> None:
    profile_id = _create_profile(client, admin_headers)
    client.cookies.clear()
    assert _get_mounts(client, {}, profile_id).status_code == 401
    assert client.put(
        f"/api/v1/profiles/{profile_id}/skills",
        json={"skills": []},
        headers={"Origin": ORIGIN},
    ).status_code == 401


# ---------------------------------------------------------------------------
# 4) 审计（成功 + 失败双路径）
# ---------------------------------------------------------------------------
def test_mount_audit_success_paths(client, admin_headers, app) -> None:
    profile_id = _create_profile(client, admin_headers)
    first = _published_skill(client, admin_headers, "audit-a")
    second = _published_skill(client, admin_headers, "audit-b")
    assert _put_mounts(
        client, admin_headers, profile_id, [_mount_item(first["id"])]
    ).status_code == 200
    assert _put_mounts(
        client, admin_headers, profile_id,
        [_mount_item(second["id"]), _mount_item(first["id"])],
    ).status_code == 200
    assert _put_mounts(
        client, admin_headers, profile_id, [_mount_item(second["id"], sort_order=10)]
    ).status_code == 200

    mount_audits = _audits(app, "profile.skills.mount")
    assert len(mount_audits) == 2
    assert mount_audits[0].target_type == "skill_binding"
    assert mount_audits[0].before_sha256 == content_hash(NO_PRIOR_VALUE)
    assert mount_audits[0].after_sha256 not in {None, content_hash(NO_PRIOR_VALUE)}
    assert mount_audits[0].actor_id

    reorder = _audits(app, "profile.skills.reorder")[-1]
    assert reorder.before_sha256 and reorder.after_sha256
    assert reorder.before_sha256 != reorder.after_sha256

    unmount = _audits(app, "profile.skills.unmount")[-1]
    assert unmount.before_sha256 not in {None, content_hash(NO_POST_VALUE)}
    assert unmount.after_sha256 == content_hash(NO_POST_VALUE)


def test_mount_audit_failure_paths(client, admin_headers, app) -> None:
    profile_id = _create_profile(client, admin_headers)
    mounted = _published_skill(client, admin_headers, "audit-mount-keep")
    broken = _published_skill(client, admin_headers, "audit-broken")
    _create_version(client, admin_headers, broken["id"])
    assert _put_mounts(
        client, admin_headers, profile_id, [_mount_item(mounted["id"])]
    ).status_code == 200

    failed = _put_mounts(
        client, admin_headers, profile_id,
        [_mount_item(broken["id"], version_mode="pinned", pinned_version=2)],
    )
    assert failed.status_code == 400, failed.text

    mount_failures = _audits(app, "profile.skills.mount", "failure")
    assert mount_failures, "挂载失败必须留审计"
    last = mount_failures[-1]
    assert last.before_sha256 is not None
    assert last.after_sha256 is not None
    assert last.before_sha256 != last.after_sha256

    # 同一次失败里「移除既有挂载」的意图也要留失败审计（整体替换语义）
    unmount_failures = _audits(app, "profile.skills.unmount", "failure")
    assert unmount_failures, "卸载意图失败必须留审计"

    # 未知技能同样落失败审计
    assert _put_mounts(
        client, admin_headers, profile_id, [_mount_item("ghost-skill")]
    ).status_code == 404
    assert len(_audits(app, "profile.skills.mount", "failure")) >= 2


# ---------------------------------------------------------------------------
# 5) 使用面
# ---------------------------------------------------------------------------
def test_skill_usage_covers_profiles_config_versions_and_runtimes(
    client, admin_headers, app
) -> None:
    skill = _published_skill(client, admin_headers, "usage-skill")
    profile_a = _create_profile(client, admin_headers, "usage-a")
    profile_b = _create_profile(client, admin_headers, "usage-b")
    assert _put_mounts(
        client, admin_headers, profile_a, [_mount_item(skill["id"])]
    ).status_code == 200
    assert _put_mounts(
        client, admin_headers, profile_b,
        [_mount_item(skill["id"], version_mode="pinned", pinned_version=1)],
    ).status_code == 200

    with app.state.session_factory() as db:
        version = db.scalar(select(SkillVersion).where(SkillVersion.skill_id == skill["id"]))
        template = ConfigTemplate(
            id=str(uuid.uuid4()), name="usage-template", scope_type="global",
            scope_id="", body_json="{}", created_at=NOW, updated_at=NOW,
        )
        db.add(template)
        db.flush()
        config_version = ConfigVersion(
            id=str(uuid.uuid4()), template_id=template.id, version_no=1,
            status="published", schema_version="1.0", body_json="{}",
            body_sha256="0" * 64, created_at=NOW, published_at=NOW,
        )
        db.add(config_version)
        db.flush()
        db.add(
            ConfigSkillSnapshot(
                config_version_id=config_version.id, skill_id=skill["id"],
                skill_version_id=version.id, manifest_sha256=version.manifest_sha256,
                resolved_at=NOW,
            )
        )
        db.flush()
        db.add(
            Runtime(
                id=str(uuid.uuid4()), node_id=None, name="usage-runtime",
                status="online", desired_version_id=config_version.id,
                created_at=NOW, updated_at=NOW,
            )
        )
        db.commit()

    response = client.get(f"/api/v1/skills/{skill['id']}/usage", headers=admin_headers)
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["profile_count"] == 2
    assert {item["profile_slug"] for item in data["profiles"]} == {"usage-a", "usage-b"}
    modes = {item["profile_slug"]: item["version_mode"] for item in data["profiles"]}
    assert modes == {"usage-a": "latest", "usage-b": "pinned"}
    assert all(item["resolved_version"] == 1 for item in data["profiles"])
    assert data["config_version_count"] == 1
    assert data["config_versions"][0]["skill_version_id"] == version.id
    assert data["runtime_count"] == 1
    assert data["runtimes"][0]["name"] == "usage-runtime"


def test_skill_usage_unknown_skill_404(client, admin_headers) -> None:
    assert client.get("/api/v1/skills/nope/usage", headers=admin_headers).status_code == 404


# ---------------------------------------------------------------------------
# 6) 依赖
# ---------------------------------------------------------------------------
def test_dependency_set_get_and_audit(client, admin_headers, app) -> None:
    target = _published_skill(client, admin_headers, "dep-target")
    owner = _create_skill(client, admin_headers, "dep-owner")
    _create_version(client, admin_headers, owner["id"])

    response = _put_dependencies(
        client, admin_headers, owner["id"], 1,
        [{"depends_on_skill_id": target["id"], "version_constraint": ">=:1"}],
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["version_status"] == "draft"
    assert data["dependencies"][0]["depends_on_skill_name"] == "dep-target"
    assert data["dependencies"][0]["satisfied"] is True
    assert data["dependencies"][0]["resolved_version"] == 1

    fetched = client.get(
        f"/api/v1/skills/{owner['id']}/dependencies?version=1", headers=admin_headers
    )
    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["data"]["dependencies"] == data["dependencies"]

    audit = _audits(app, "skill.dependency.set")[-1]
    assert audit.target_type == "skill_version"
    assert audit.before_sha256 and audit.after_sha256
    assert audit.before_sha256 != audit.after_sha256


def test_dependency_on_published_version_is_immutable(client, admin_headers) -> None:
    target = _published_skill(client, admin_headers, "dep-target-2")
    owner = _published_skill(client, admin_headers, "dep-owner-2")
    response = _put_dependencies(
        client, admin_headers, owner["id"], 1,
        [{"depends_on_skill_id": target["id"], "version_constraint": "exact:1"}],
    )
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "SKILL_VERSION_IMMUTABLE"


@pytest.mark.parametrize(
    "dep,status_code,code",
    [
        ({"depends_on_skill_id": "__SELF__", "version_constraint": "exact:1"}, 400,
         "SKILL_DEPENDENCY_SELF"),
        ({"depends_on_skill_id": "__TARGET__", "version_constraint": "~=1"}, 400,
         "SKILL_DEPENDENCY_CONSTRAINT_INVALID"),
        ({"depends_on_skill_id": "__TARGET__", "version_constraint": "exact:9"}, 400,
         "SKILL_DEPENDENCY_UNSATISFIED"),
        ({"depends_on_skill_id": "ghost", "version_constraint": "exact:1"}, 404,
         "SKILL_NOT_FOUND"),
    ],
)
def test_dependency_invalid_declarations(
    client, admin_headers, dep: dict, status_code: int, code: str
) -> None:
    target = _published_skill(client, admin_headers, "dep-target-3")
    owner = _create_skill(client, admin_headers, "dep-owner-3")
    _create_version(client, admin_headers, owner["id"])
    resolved = dict(dep)
    if resolved["depends_on_skill_id"] == "__SELF__":
        resolved["depends_on_skill_id"] = owner["id"]
    elif resolved["depends_on_skill_id"] == "__TARGET__":
        resolved["depends_on_skill_id"] = target["id"]
    response = _put_dependencies(client, admin_headers, owner["id"], 1, [resolved])
    assert response.status_code == status_code, response.text
    assert response.json()["error"]["code"] == code


def test_dependency_duplicate_target_rejected(client, admin_headers) -> None:
    target = _published_skill(client, admin_headers, "dep-target-4")
    owner = _create_skill(client, admin_headers, "dep-owner-4")
    _create_version(client, admin_headers, owner["id"])
    response = _put_dependencies(
        client, admin_headers, owner["id"], 1,
        [
            {"depends_on_skill_id": target["id"], "version_constraint": "exact:1"},
            {"depends_on_skill_id": target["id"], "version_constraint": ">=:1"},
        ],
    )
    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "SKILL_DEPENDENCY_DUPLICATE"


def test_optional_dependency_may_be_unsatisfied(client, admin_headers) -> None:
    target = _published_skill(client, admin_headers, "dep-target-5")
    owner = _create_skill(client, admin_headers, "dep-owner-5")
    _create_version(client, admin_headers, owner["id"])
    response = _put_dependencies(
        client, admin_headers, owner["id"], 1,
        [{"depends_on_skill_id": target["id"], "version_constraint": "exact:9",
          "optional": True}],
    )
    assert response.status_code == 200, response.text
    dep = response.json()["data"]["dependencies"][0]
    assert dep["optional"] is True
    assert dep["satisfied"] is False
    assert dep["resolved_version"] is None


def test_dependency_cycle_rejected(client, admin_headers) -> None:
    first = _published_skill(client, admin_headers, "cycle-a")
    second = _create_skill(client, admin_headers, "cycle-b")
    _create_version(client, admin_headers, second["id"])
    # a 的草稿版本依赖 b
    _create_version(client, admin_headers, first["id"])
    assert _put_dependencies(
        client, admin_headers, first["id"], 2,
        [{"depends_on_skill_id": second["id"], "version_constraint": "exact:1",
          "optional": True}],
    ).status_code == 200
    # 反向声明 → 成环
    cycle = _put_dependencies(
        client, admin_headers, second["id"], 1,
        [{"depends_on_skill_id": first["id"], "version_constraint": ">=:1",
          "optional": True}],
    )
    assert cycle.status_code == 400, cycle.text
    assert cycle.json()["error"]["code"] == "SKILL_DEPENDENCY_CYCLE"


def test_dependency_risk_propagation(client, admin_headers) -> None:
    privileged = _create_skill(
        client, admin_headers, "risky-target", risk_level="privileged"
    )
    _create_version(
        client, admin_headers, privileged["id"],
        files=[{"rel_path": "scripts/run.py", "body": SCRIPT}],
    )
    assert _publish(client, admin_headers, privileged["id"], 1).status_code == 200

    owner = _create_skill(client, admin_headers, "plain-owner")
    _create_version(client, admin_headers, owner["id"])
    blocked = _put_dependencies(
        client, admin_headers, owner["id"], 1,
        [{"depends_on_skill_id": privileged["id"], "version_constraint": "exact:1"}],
    )
    assert blocked.status_code == 409, blocked.text
    assert blocked.json()["error"]["code"] == "SKILL_RISK_UNDERSTATED"
    assert blocked.json()["error"]["details"]["required_risk_level"] == "privileged"

    raised = client.patch(
        f"/api/v1/skills/{owner['id']}", json={"risk_level": "privileged"},
        headers=admin_headers,
    )
    assert raised.status_code == 200, raised.text
    allowed = _put_dependencies(
        client, admin_headers, owner["id"], 1,
        [{"depends_on_skill_id": privileged["id"], "version_constraint": "exact:1"}],
    )
    assert allowed.status_code == 200, allowed.text
    data = allowed.json()["data"]
    assert data["effective_risk_level"] == "privileged"
    assert data["dependencies"][0]["effective_risk_level"] == "privileged"


def test_publish_blocked_when_dependency_became_unsatisfied(
    client, admin_headers, app
) -> None:
    target = _published_skill(client, admin_headers, "publish-target")
    owner = _create_skill(client, admin_headers, "publish-owner")
    _create_version(client, admin_headers, owner["id"])
    assert _put_dependencies(
        client, admin_headers, owner["id"], 1,
        [{"depends_on_skill_id": target["id"], "version_constraint": "exact:1"}],
    ).status_code == 200
    # 目标版本被下架 → 依赖不再可满足 → 发布必须 fail-closed
    _revoke_version(app, target["id"], 1)
    blocked = _publish(client, admin_headers, owner["id"], 1)
    assert blocked.status_code == 409, blocked.text
    assert blocked.json()["error"]["code"] == "SKILL_DEPENDENCY_UNSATISFIED"
    assert _audits(app, "skill.version.publish", "failure")
    with app.state.session_factory() as db:
        row = db.scalar(
            select(SkillVersion).where(
                SkillVersion.skill_id == owner["id"], SkillVersion.version == 1
            )
        )
        assert row.status == "draft", "发布失败必须零变更"


def test_dependency_audit_failure_path(client, admin_headers, app) -> None:
    target = _published_skill(client, admin_headers, "dep-audit-target")
    owner = _published_skill(client, admin_headers, "dep-audit-owner")
    response = _put_dependencies(
        client, admin_headers, owner["id"], 1,
        [{"depends_on_skill_id": target["id"], "version_constraint": "exact:1"}],
    )
    assert response.status_code == 409, response.text
    failures = _audits(app, "skill.dependency.set", "failure")
    assert failures, "依赖写入失败必须留审计"
    assert failures[-1].before_sha256 is not None
    assert failures[-1].after_sha256 is not None


def test_dependency_write_requires_global_write(client, admin_headers) -> None:
    target = _published_skill(client, admin_headers, "dep-rbac-target")
    owner = _create_skill(client, admin_headers, "dep-rbac-owner")
    _create_version(client, admin_headers, owner["id"])
    client.cookies.clear()
    viewer = auth_headers(login(client, "viewer", VIEWER_PASSWORD))
    assert client.get(
        f"/api/v1/skills/{owner['id']}/dependencies", headers=viewer
    ).status_code == 200
    denied = _put_dependencies(
        client, viewer, owner["id"], 1,
        [{"depends_on_skill_id": target["id"], "version_constraint": "exact:1"}],
    )
    assert denied.status_code == 403, denied.text


def test_publish_blocked_when_dependency_risk_is_higher(client, admin_headers) -> None:
    """风险传递在**发布期**也要 fail-closed（不只声明时）。"""
    privileged = _create_skill(client, admin_headers, "risk-target", risk_level="privileged")
    _create_version(
        client, admin_headers, privileged["id"], files=[{"rel_path": "scripts/x.py", "body": SCRIPT}]
    )
    assert _publish(client, admin_headers, privileged["id"], 1).status_code == 200

    owner = _create_skill(client, admin_headers, "risk-owner", risk_level="privileged")
    _create_version(client, admin_headers, owner["id"])
    assert _put_dependencies(
        client, admin_headers, owner["id"], 1,
        [{"depends_on_skill_id": privileged["id"], "version_constraint": ">=:1"}],
    ).status_code == 200
    # 声明后把自身风险级别降回去（自身无脚本版本，允许）→ 发布期必须拦住
    lowered = client.patch(
        f"/api/v1/skills/{owner['id']}", json={"risk_level": "read_only"},
        headers=admin_headers,
    )
    assert lowered.status_code == 200, lowered.text
    blocked = _publish(client, admin_headers, owner["id"], 1)
    assert blocked.status_code == 409, blocked.text
    assert blocked.json()["error"]["code"] == "SKILL_RISK_UNDERSTATED"
    assert blocked.json()["error"]["details"]["required_risk_level"] == "privileged"


def test_disabled_mount_listed_but_not_resolved_against_publish(
    client, admin_headers
) -> None:
    profile_id = _create_profile(client, admin_headers)
    draft_only = _create_skill(client, admin_headers, "disabled-draft")
    _create_version(client, admin_headers, draft_only["id"])
    response = _put_mounts(
        client, admin_headers, profile_id,
        [_mount_item(draft_only["id"], enabled=False)],
    )
    assert response.status_code == 200, response.text
    listed = _get_mounts(client, admin_headers, profile_id).json()["data"]["skills"][0]
    assert listed["enabled"] is False
    assert listed["version_mode"] == "latest"
    assert listed["resolved_version"] is None


# ---------------------------------------------------------------------------
# 7) 契约
# ---------------------------------------------------------------------------
def test_new_paths_present_in_openapi(client) -> None:
    spec = client.app.openapi()
    paths = spec["paths"]
    assert "/api/v1/profiles/{profile_id}/skills" in paths
    assert set(paths["/api/v1/profiles/{profile_id}/skills"]) >= {"get", "put"}
    assert "/api/v1/skills/{skill_id}/usage" in paths
    assert "/api/v1/skills/{skill_id}/dependencies" in paths
    assert "/api/v1/skills/{skill_id}/versions/{version}/dependencies" in paths
