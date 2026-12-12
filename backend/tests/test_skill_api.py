"""v1.1 W2-1a：Skill 独立资源 REST API（CRUD / 版本 / 发布 / 删除守卫）。

覆盖卡验收：

1. **正向**：创建 → 列表（分页/搜索/状态筛选 + 最新版本号/最新已发布版本号/引用计数）
   → 详情（引用 Profile 摘要）→ PATCH 元数据 → 版本创建（SKILL.md + 白名单脚本，
   sha256 校验、版本号递增、based_on_version）→ 发布（published_at/published_by）
   → 版本历史 → 删除（无引用时）；
2. **负向**：非法 slug、重复 slug、空 SKILL.md、脚本白名单违规、路径穿越、重复路径、
   sha256 不符、发布非草稿/不存在版本、风险级别低估、归档后新建版本、名称发布后不可改；
3. **删除守卫**：仍被 Profile 挂载 / 被其他技能依赖 → ``409 SKILL_IN_USE`` + 引用方清单；
4. **越权**：viewer 写 403、runtime scope 的 system_admin 写 403、未登录 401；
5. **审计**：5 个动作的成功 + 失败双路径（SEC-005 before/after 语义 + AUD-006 失败独立提交）；
6. **契约**：4 个新 path 模板 / 8 个 operation 出现在 OpenAPI（全量副本同步由
   ``test_openapi_contract_sync`` 守）。
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from console.db.models import (
    AuditEvent,
    SkillBinding,
    SkillDependency,
    SkillFile,
    SkillVersion,
)
from console.services import resource_service
from console.services.audit_service import NO_POST_VALUE, NO_PRIOR_VALUE, content_hash
from shared.protocols.skill_artifacts import sha256_text
from tests.conftest import ORIGIN, VIEWER_PASSWORD, auth_headers, login

NOW = "2026-01-01T00:00:00Z"
SKILL_MD = "# summarize\n\n摘要技能。\n"
SCRIPT = "print('summarize ok')\n"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _create(client, headers, name: str = "summarize", **over):
    body = {"name": name, **over}
    return client.post("/api/v1/skills", json=body, headers=headers)


def _create_skill(client, headers, name: str = "summarize", **over) -> dict:
    response = _create(client, headers, name, **over)
    assert response.status_code == 201, response.text
    return response.json()["data"]


def _create_version(client, headers, skill_id: str, *, skill_md: str = SKILL_MD,
                    files: list[dict] | None = None, **extra):
    body = {"skill_md": skill_md, "files": files or [], **extra}
    return client.post(f"/api/v1/skills/{skill_id}/versions", json=body, headers=headers)


def _publish(client, headers, skill_id: str, version: int = 1):
    return client.post(
        f"/api/v1/skills/{skill_id}/versions/{version}/publish", headers=headers
    )


def _audits(app, action: str | None = None, outcome: str | None = None) -> list[AuditEvent]:
    with app.state.session_factory() as db:
        query = select(AuditEvent)
        if action:
            query = query.where(AuditEvent.action == action)
        if outcome:
            query = query.where(AuditEvent.outcome == outcome)
        return list(db.scalars(query.order_by(AuditEvent.created_at, AuditEvent.id)))


def _bind_skill(app, skill_id: str, slug: str = "alpha") -> tuple[str, str]:
    """直接建 Profile + 绑定（挂载 API 属 W2-1b，本卡只做删除守卫取证）。"""
    with app.state.session_factory() as db:
        profile = resource_service.create_profile(
            db, name=slug.title(), slug=slug, description="", created_by=None
        )
        binding_id = str(uuid.uuid4())
        db.add(
            SkillBinding(
                id=binding_id,
                profile_id=profile.id,
                skill_id=skill_id,
                version_policy="follow_published",
                pinned_version_id=None,
                priority=10,
                enabled=1,
                created_by=None,
                created_at=NOW,
                updated_at=NOW,
            )
        )
        db.commit()
        return profile.id, binding_id


def _unbind(app, binding_id: str) -> None:
    with app.state.session_factory() as db:
        binding = db.get(SkillBinding, binding_id)
        assert binding is not None
        db.delete(binding)
        db.commit()


# ---------------------------------------------------------------------------
# 1) 正向主链路
# ---------------------------------------------------------------------------
def test_create_list_detail_and_versions_roundtrip(client, admin_headers, app) -> None:
    created = _create_skill(
        client, admin_headers, "summarize",
        display_name="摘要", description="把长文缩成摘要", labels=["writing"],
        risk_level="privileged",
    )
    assert created["name"] == "summarize"
    assert created["risk_level"] == "privileged"
    assert created["status"] == "active"
    assert created["labels"] == ["writing"]
    assert created["latest_version"] is None
    assert created["latest_published_version"] is None
    assert created["binding_count"] == 0

    version = _create_version(
        client, admin_headers, created["id"],
        files=[{"rel_path": "scripts/run.py", "body": SCRIPT}],
        changelog="首个版本",
    )
    assert version.status_code == 201, version.text
    v1 = version.json()["data"]
    assert v1["version"] == 1
    assert v1["status"] == "draft"
    assert v1["file_count"] == 2
    assert {item["rel_path"] for item in v1["files"]} == {"SKILL.md", "scripts/run.py"}
    assert len(v1["manifest_sha256"]) == 64

    # 列表：最新版本号 1 / 无已发布版本
    listed = client.get("/api/v1/skills", headers=admin_headers)
    assert listed.status_code == 200, listed.text
    body = listed.json()
    assert body["total"] == 1
    item = body["items"][0]
    assert item["latest_version"] == 1
    assert item["latest_published_version"] is None

    # 详情：draft 不进入 latest_published_version
    detail = client.get(f"/api/v1/skills/{created['id']}", headers=admin_headers).json()["data"]
    assert detail["latest_version"] == 1
    assert detail["latest_published_version"] is None
    assert detail["references"] == []

    published = _publish(client, admin_headers, created["id"])
    assert published.status_code == 200, published.text
    pv = published.json()["data"]
    assert pv["status"] == "published"
    assert pv["published_at"] is not None
    assert pv["published_by"]  # 请求主体回显（持久发布者由审计 actor 承载）

    detail = client.get(f"/api/v1/skills/{created['id']}", headers=admin_headers).json()["data"]
    assert detail["latest_published_version"] == 1

    # 版本历史倒序
    versions = client.get(
        f"/api/v1/skills/{created['id']}/versions", headers=admin_headers
    ).json()
    assert versions["total"] == 1
    assert versions["items"][0]["version"] == 1
    assert "body" not in versions["items"][0]["files"][0]


def test_versions_include_body_returns_file_bodies(client, admin_headers) -> None:
    """P2-1（v1.1 旅程缺陷）：``include_body=true`` 的 HTTP 响应必须带 files[].body。

    基线缺失该键（``SkillFileOut`` 未声明 body → FastAPI ``response_model`` 序列化把
    service 层已产出的正文剥掉），前端「另存草稿 / 基于版本预填」因此拿到空正文 + 0 B 脚本。
    """
    skill = _create_skill(client, admin_headers)
    created = _create_version(
        client, admin_headers, skill["id"],
        files=[{"rel_path": "scripts/run.py", "body": SCRIPT}],
    )
    assert created.status_code == 201, created.text

    # 未请求正文：与历史契约一致 —— body 键不出现
    plain = client.get(
        f"/api/v1/skills/{skill['id']}/versions", headers=admin_headers
    ).json()["items"][0]
    assert all("body" not in item for item in plain["files"])

    # 请求正文：SKILL.md 与脚本正文都必须在响应里，且与 sha/size 自洽
    full = client.get(
        f"/api/v1/skills/{skill['id']}/versions?include_body=true", headers=admin_headers
    )
    assert full.status_code == 200, full.text
    version = full.json()["items"][0]
    files = {item["rel_path"]: item for item in version["files"]}
    assert set(files) == {"SKILL.md", "scripts/run.py"}
    assert files["SKILL.md"]["body"] == SKILL_MD
    assert files["scripts/run.py"]["body"] == SCRIPT
    for item in version["files"]:
        assert sha256_text(item["body"]) == item["sha256"]
        assert len(item["body"].encode("utf-8")) == item["size_bytes"]


def test_second_version_increments_and_based_on(client, admin_headers) -> None:
    skill = _create_skill(client, admin_headers)
    first = _create_version(client, admin_headers, skill["id"]).json()["data"]
    second = _create_version(
        client, admin_headers, skill["id"], skill_md="# summarize\n\nv2\n",
        based_on_version=first["version"],
    ).json()["data"]
    assert second["version"] == 2
    assert second["based_on_version"] == 1
    assert second["status"] == "draft"


def test_list_search_status_filter_and_pagination(client, admin_headers) -> None:
    _create_skill(client, admin_headers, "alpha-skill", display_name="Alpha")
    beta = _create_skill(client, admin_headers, "beta-skill", description="beta desc")
    client.patch(f"/api/v1/skills/{beta['id']}", json={"status": "archived"},
                 headers=admin_headers)

    searched = client.get("/api/v1/skills?q=alpha", headers=admin_headers).json()
    assert [item["name"] for item in searched["items"]] == ["alpha-skill"]

    archived = client.get("/api/v1/skills?status=archived", headers=admin_headers).json()
    assert [item["name"] for item in archived["items"]] == ["beta-skill"]

    paged = client.get("/api/v1/skills?page=2&page_size=1", headers=admin_headers).json()
    assert paged["total"] == 2
    assert paged["page"] == 2
    assert len(paged["items"]) == 1

    bad_status = client.get("/api/v1/skills?status=bogus", headers=admin_headers)
    assert bad_status.status_code == 400
    assert bad_status.json()["error"]["code"] == "SKILL_STATUS_INVALID"

    # LIKE 通配符按字面匹配（% / _ 不放大成「匹配一切」）
    assert client.get("/api/v1/skills?q=%25", headers=admin_headers).json()["total"] == 0
    assert client.get("/api/v1/skills?q=_", headers=admin_headers).json()["total"] == 0


def test_patch_empty_body_rejected(client, admin_headers) -> None:
    skill = _create_skill(client, admin_headers)
    response = client.patch(f"/api/v1/skills/{skill['id']}", json={},
                            headers=admin_headers)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "SKILL_UPDATE_EMPTY"


def test_patch_metadata_and_reference_summary(client, admin_headers, app) -> None:
    skill = _create_skill(client, admin_headers)
    _bind_skill(app, skill["id"], slug="gamma")

    patched = client.patch(
        f"/api/v1/skills/{skill['id']}",
        json={"display_name": "新名字", "description": "新描述", "labels": ["a", "b"],
              "risk_level": "business_write"},
        headers=admin_headers,
    )
    assert patched.status_code == 200, patched.text
    data = patched.json()["data"]
    assert data["display_name"] == "新名字"
    assert data["labels"] == ["a", "b"]
    assert data["risk_level"] == "business_write"

    detail = client.get(f"/api/v1/skills/{skill['id']}", headers=admin_headers).json()["data"]
    assert detail["binding_count"] == 1
    assert detail["references"][0]["profile_slug"] == "gamma"
    assert detail["references"][0]["version_policy"] == "follow_published"


# ---------------------------------------------------------------------------
# 2) 负向：名称 / 版本内容
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("bad_name", ["Bad Name", "UPPER", "-lead", "a", "名字", "x" * 64])
def test_invalid_skill_name_rejected(client, admin_headers, bad_name: str) -> None:
    response = _create(client, admin_headers, bad_name)
    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "SKILL_NAME_INVALID"


def test_duplicate_skill_name_conflict(client, admin_headers) -> None:
    _create_skill(client, admin_headers, "duplicate")
    response = _create(client, admin_headers, "duplicate")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "SKILL_NAME_TAKEN"


def test_empty_skill_md_rejected_on_create(client, admin_headers) -> None:
    skill = _create_skill(client, admin_headers)
    whitespace = _create_version(client, admin_headers, skill["id"], skill_md="   \n\t ")
    assert whitespace.status_code == 400
    assert whitespace.json()["error"]["code"] == "SKILL_ENTRY_INVALID"

    missing = client.post(
        f"/api/v1/skills/{skill['id']}/versions", json={"files": []}, headers=admin_headers
    )
    assert missing.status_code == 400
    assert missing.json()["error"]["code"] == "VALIDATION_ERROR"


def test_script_whitelist_and_path_guards(client, admin_headers) -> None:
    skill = _create_skill(client, admin_headers)

    not_script = _create_version(
        client, admin_headers, skill["id"],
        files=[{"rel_path": "assets/logo.txt", "body": "hello"}],
    )
    assert not_script.status_code == 400
    assert not_script.json()["error"]["code"] == "SKILL_FILE_TYPE_NOT_ALLOWED"

    traversal = _create_version(
        client, admin_headers, skill["id"],
        files=[{"rel_path": "../evil.py", "body": "print(1)"}],
    )
    assert traversal.status_code == 400
    assert traversal.json()["error"]["code"] == "SKILL_FILE_PATH_INVALID"

    reserved = _create_version(
        client, admin_headers, skill["id"],
        files=[{"rel_path": "SKILL.md", "body": "# other"}],
    )
    assert reserved.status_code == 400
    assert reserved.json()["error"]["code"] == "SKILL_FILE_RESERVED_PATH"

    duplicated = _create_version(
        client, admin_headers, skill["id"],
        files=[
            {"rel_path": "scripts/a.py", "body": "print(1)"},
            {"rel_path": "scripts/a.py", "body": "print(2)"},
        ],
    )
    assert duplicated.status_code == 400
    assert duplicated.json()["error"]["code"] == "SKILL_FILE_DUPLICATE_PATH"

    mismatched = _create_version(
        client, admin_headers, skill["id"],
        files=[{"rel_path": "scripts/a.py", "body": "print(1)", "sha256": "0" * 64}],
    )
    assert mismatched.status_code == 400
    assert mismatched.json()["error"]["code"] == "SKILL_FILE_SHA_MISMATCH"

    good = _create_version(
        client, admin_headers, skill["id"],
        files=[{"rel_path": "scripts/a.py", "body": "print(1)",
                "sha256": sha256_text("print(1)")}],
    )
    assert good.status_code == 201, good.text
    # 兼容 legacy 形态路径：带 skills/<name>/ 前缀自动归一化
    prefixed = _create_version(
        client, admin_headers, skill["id"],
        files=[{"rel_path": f"skills/{skill['name']}/scripts/b.py", "body": "print(2)"}],
    )
    assert prefixed.status_code == 201, prefixed.text
    rel_paths = {item["rel_path"] for item in prefixed.json()["data"]["files"]}
    assert rel_paths == {"SKILL.md", "scripts/b.py"}


def test_oversized_file_and_total_bytes(client, admin_headers) -> None:
    skill = _create_skill(client, admin_headers)
    too_big = _create_version(
        client, admin_headers, skill["id"],
        files=[{"rel_path": "scripts/big.py", "body": "x" * (256 * 1024 + 1)}],
    )
    assert too_big.status_code in {400, 413}, too_big.text

    # 单文件 ≤256KB，但总量 >2MiB：9 个 250KB 脚本
    many = [
        {"rel_path": f"scripts/part{i}.py", "body": "x" * (250 * 1024)} for i in range(9)
    ]
    total = _create_version(client, admin_headers, skill["id"], files=many)
    assert total.status_code == 400
    assert total.json()["error"]["code"] == "SKILL_VERSION_TOO_LARGE"


def test_publish_guards(client, admin_headers, app) -> None:
    skill = _create_skill(client, admin_headers)
    missing = _publish(client, admin_headers, skill["id"], 99)
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "SKILL_VERSION_NOT_FOUND"

    _create_version(client, admin_headers, skill["id"])
    ok = _publish(client, admin_headers, skill["id"], 1)
    assert ok.status_code == 200

    again = _publish(client, admin_headers, skill["id"], 1)
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "SKILL_VERSION_ALREADY_PUBLISHED"

    # 名称发布后不可改
    rename = client.patch(
        f"/api/v1/skills/{skill['id']}", json={"name": "renamed"}, headers=admin_headers
    )
    assert rename.status_code == 409
    assert rename.json()["error"]["code"] == "SKILL_NAME_IMMUTABLE"

    # 空入口文档 / sha 篡改：直接改库模拟绕过服务层的半发布态
    _create_version(client, admin_headers, skill["id"], skill_md="# v2\n")
    with app.state.session_factory() as db:
        version = db.scalar(
            select(SkillVersion).where(
                SkillVersion.skill_id == skill["id"], SkillVersion.version == 2
            )
        )
        entry = db.scalar(
            select(SkillFile).where(
                SkillFile.skill_version_id == version.id, SkillFile.rel_path == "SKILL.md"
            )
        )
        entry.body = "   "
        db.commit()
    empty = _publish(client, admin_headers, skill["id"], 2)
    assert empty.status_code == 409
    assert empty.json()["error"]["code"] == "SKILL_ENTRY_EMPTY"

    with app.state.session_factory() as db:
        version = db.scalar(
            select(SkillVersion).where(
                SkillVersion.skill_id == skill["id"], SkillVersion.version == 2
            )
        )
        entry = db.scalar(
            select(SkillFile).where(
                SkillFile.skill_version_id == version.id, SkillFile.rel_path == "SKILL.md"
            )
        )
        entry.body = "# V2\n"
        db.commit()
    tampered = _publish(client, admin_headers, skill["id"], 2)
    assert tampered.status_code == 409
    assert tampered.json()["error"]["code"] == "SKILL_FILE_SHA_MISMATCH"

    # 文件行被整体改写（sha 与 body 自洽但 manifest 未更新）→ manifest 不一致
    with app.state.session_factory() as db:
        version = db.scalar(
            select(SkillVersion).where(
                SkillVersion.skill_id == skill["id"], SkillVersion.version == 2
            )
        )
        entry = db.scalar(
            select(SkillFile).where(
                SkillFile.skill_version_id == version.id, SkillFile.rel_path == "SKILL.md"
            )
        )
        entry.body = "# v2x\n"
        entry.sha256 = sha256_text(entry.body)
        entry.size_bytes = len(entry.body.encode("utf-8"))
        db.commit()
    manifest_mismatch = _publish(client, admin_headers, skill["id"], 2)
    assert manifest_mismatch.status_code == 409
    assert manifest_mismatch.json()["error"]["code"] == "SKILL_MANIFEST_MISMATCH"


def test_missing_entry_file_blocks_publish(client, admin_headers, app) -> None:
    skill = _create_skill(client, admin_headers)
    _create_version(client, admin_headers, skill["id"])
    with app.state.session_factory() as db:
        version = db.scalar(select(SkillVersion).where(SkillVersion.skill_id == skill["id"]))
        entry = db.scalar(
            select(SkillFile).where(
                SkillFile.skill_version_id == version.id, SkillFile.rel_path == "SKILL.md"
            )
        )
        db.delete(entry)
        db.commit()
    response = _publish(client, admin_headers, skill["id"], 1)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "SKILL_ENTRY_MISSING"


def test_script_version_requires_privileged_risk(client, admin_headers) -> None:
    skill = _create_skill(client, admin_headers, "scripted", risk_level="read_only")
    _create_version(
        client, admin_headers, skill["id"],
        files=[{"rel_path": "scripts/run.py", "body": SCRIPT}],
    )
    blocked = _publish(client, admin_headers, skill["id"], 1)
    assert blocked.status_code == 409
    assert blocked.json()["error"]["code"] == "SKILL_RISK_UNDERSTATED"

    raised = client.patch(
        f"/api/v1/skills/{skill['id']}", json={"risk_level": "privileged"},
        headers=admin_headers,
    )
    assert raised.status_code == 200
    assert _publish(client, admin_headers, skill["id"], 1).status_code == 200

    # 已发布版本含脚本 → 不允许把风险级别降回去
    downgrade = client.patch(
        f"/api/v1/skills/{skill['id']}", json={"risk_level": "read_only"},
        headers=admin_headers,
    )
    assert downgrade.status_code == 409
    assert downgrade.json()["error"]["code"] == "SKILL_RISK_UNDERSTATED"


def test_archived_skill_rejects_new_versions(client, admin_headers) -> None:
    skill = _create_skill(client, admin_headers)
    client.patch(f"/api/v1/skills/{skill['id']}", json={"status": "archived"},
                 headers=admin_headers)
    response = _create_version(client, admin_headers, skill["id"])
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "SKILL_ARCHIVED"


# ---------------------------------------------------------------------------
# 3) 删除守卫
# ---------------------------------------------------------------------------
def test_delete_blocked_when_mounted_with_referrer_list(client, admin_headers, app) -> None:
    skill = _create_skill(client, admin_headers)
    profile_id, binding_id = _bind_skill(app, skill["id"], slug="alpha")

    blocked = client.delete(f"/api/v1/skills/{skill['id']}", headers=admin_headers)
    assert blocked.status_code == 409, blocked.text
    error = blocked.json()["error"]
    assert error["code"] == "SKILL_IN_USE"
    assert error["details"]["references"][0]["profile_id"] == profile_id
    assert error["details"]["references"][0]["profile_slug"] == "alpha"
    assert error["details"]["references"][0]["binding_id"] == binding_id

    # 解绑后可删；删除同时清理版本与文件
    _create_version(client, admin_headers, skill["id"])
    _unbind(app, binding_id)
    deleted = client.delete(f"/api/v1/skills/{skill['id']}", headers=admin_headers)
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["data"]["name"] == skill["name"]

    assert client.get(f"/api/v1/skills/{skill['id']}", headers=admin_headers).status_code == 404
    with app.state.session_factory() as db:
        assert db.scalar(select(SkillVersion).where(SkillVersion.skill_id == skill["id"])) is None
        assert db.scalar(
            select(SkillFile)
            .join(SkillVersion, SkillVersion.id == SkillFile.skill_version_id)
            .where(SkillVersion.skill_id == skill["id"])
        ) is None


def test_delete_blocked_by_skill_dependency(client, admin_headers, app) -> None:
    base = _create_skill(client, admin_headers, "base-skill")
    dependent = _create_skill(client, admin_headers, "dependent-skill")
    _create_version(client, admin_headers, dependent["id"])
    with app.state.session_factory() as db:
        version = db.scalar(
            select(SkillVersion).where(SkillVersion.skill_id == dependent["id"])
        )
        db.add(
            SkillDependency(
                id=str(uuid.uuid4()),
                skill_version_id=version.id,
                depends_on_skill_id=base["id"],
                version_constraint=">=:1",
                optional=0,
            )
        )
        db.commit()

    blocked = client.delete(f"/api/v1/skills/{base['id']}", headers=admin_headers)
    assert blocked.status_code == 409
    error = blocked.json()["error"]
    assert error["code"] == "SKILL_IN_USE"
    assert error["details"]["dependencies"][0]["skill_name"] == "dependent-skill"


def test_delete_blocked_when_published_version_exists(client, admin_headers, app) -> None:
    """MINOR-3：已发布历史不可物理删除（设计 02 §4.3），拒绝且零变更。"""
    skill = _create_skill(client, admin_headers, "published-keep")
    assert _create_version(client, admin_headers, skill["id"]).status_code == 201
    assert _publish(client, admin_headers, skill["id"], 1).status_code == 200

    blocked = client.delete(f"/api/v1/skills/{skill['id']}", headers=admin_headers)
    assert blocked.status_code == 409, blocked.text
    error = blocked.json()["error"]
    assert error["code"] == "SKILL_PUBLISHED_IMMUTABLE"
    assert [item["version"] for item in error["details"]["published_versions"]] == [1]
    assert error["details"]["config_versions"] == []
    # 下架引导：明确给出 PATCH status=archived，而不是让人硬删
    assert error["details"]["replacement"] == {
        "method": "PATCH", "path": f"/api/v1/skills/{skill['id']}",
    }

    # 零变更：技能、版本、文件都原样保留
    assert client.get(f"/api/v1/skills/{skill['id']}", headers=admin_headers).status_code == 200
    with app.state.session_factory() as db:
        assert db.scalar(
            select(SkillVersion).where(SkillVersion.skill_id == skill["id"])
        ) is not None
        assert db.scalar(
            select(SkillFile)
            .join(SkillVersion, SkillVersion.id == SkillFile.skill_version_id)
            .where(SkillVersion.skill_id == skill["id"])
        ) is not None

    # 归档是「下架」，不等于删除：历史仍不允许物理删除
    archived = client.patch(
        f"/api/v1/skills/{skill['id']}", json={"status": "archived"}, headers=admin_headers
    )
    assert archived.status_code == 200, archived.text
    again = client.delete(f"/api/v1/skills/{skill['id']}", headers=admin_headers)
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "SKILL_PUBLISHED_IMMUTABLE"


# ---------------------------------------------------------------------------
# 4) 越权
# ---------------------------------------------------------------------------
def test_viewer_can_read_but_not_write(client, admin_headers) -> None:
    skill = _create_skill(client, admin_headers)
    # viewer_headers fixture 会覆盖同一个 client 的登录 Cookie，这里显式切换会话
    client.cookies.clear()
    viewer_headers = auth_headers(login(client, "viewer", VIEWER_PASSWORD))
    listed = client.get("/api/v1/skills", headers=viewer_headers)
    assert listed.status_code == 200, listed.text
    assert listed.json()["total"] == 1

    assert client.get(f"/api/v1/skills/{skill['id']}",
                      headers=viewer_headers).status_code == 200
    forbidden = _create(client, viewer_headers, "viewer-skill")
    assert forbidden.status_code == 403, forbidden.text
    assert client.post(
        f"/api/v1/skills/{skill['id']}/versions",
        json={"skill_md": SKILL_MD}, headers=viewer_headers,
    ).status_code == 403
    assert client.delete(
        f"/api/v1/skills/{skill['id']}", headers=viewer_headers
    ).status_code == 403


def test_runtime_scoped_admin_cannot_write_global_skill(client, admin_headers) -> None:
    created = client.post(
        "/api/v1/users",
        json={
            "username": "scoped-skills",
            "password": "ScopedPassw0rd!1",
            "roles": ["system_admin"],
            "scope_type": "runtime",
            "scope_id": "rt-skills-scope",
        },
        headers=admin_headers,
    )
    assert created.status_code == 201, created.text
    client.cookies.clear()
    scoped = auth_headers(login(client, "scoped-skills", "ScopedPassw0rd!1"))

    denied = _create(client, scoped, "scoped-skill")
    assert denied.status_code == 403, denied.text
    assert "全局" in denied.json()["error"]["message"]


def test_anonymous_access_rejected(client) -> None:
    client.cookies.clear()
    assert client.get("/api/v1/skills").status_code == 401
    assert client.post("/api/v1/skills", json={"name": "anon"},
                       headers={"Origin": ORIGIN}).status_code == 401


# ---------------------------------------------------------------------------
# 5) 审计
# ---------------------------------------------------------------------------
def test_audit_success_paths_carry_before_after(client, admin_headers, app) -> None:
    skill = _create_skill(client, admin_headers)
    client.patch(f"/api/v1/skills/{skill['id']}", json={"display_name": "x"},
                 headers=admin_headers)
    _create_version(client, admin_headers, skill["id"])
    _publish(client, admin_headers, skill["id"], 1)
    # MINOR-3：已发布技能不可物理删除（409），删除成功审计改用「只有草稿」的技能取证
    blocked = client.delete(f"/api/v1/skills/{skill['id']}", headers=admin_headers)
    assert blocked.status_code == 409
    assert blocked.json()["error"]["code"] == "SKILL_PUBLISHED_IMMUTABLE"
    draft_only = _create_skill(client, admin_headers, "audit-deletable")
    assert client.delete(
        f"/api/v1/skills/{draft_only['id']}", headers=admin_headers
    ).status_code == 200

    create_audit = _audits(app, "skill.create", "success")[-1]
    assert create_audit.before_sha256 == content_hash(NO_PRIOR_VALUE)
    assert create_audit.after_sha256 not in {None, content_hash(NO_PRIOR_VALUE)}
    assert create_audit.actor_id

    update_audit = _audits(app, "skill.update", "success")[-1]
    assert update_audit.before_sha256 and update_audit.after_sha256
    assert update_audit.before_sha256 != update_audit.after_sha256

    version_audit = _audits(app, "skill.version.create", "success")[-1]
    assert version_audit.target_type == "skill_version"
    assert version_audit.before_sha256 and version_audit.after_sha256

    publish_audit = _audits(app, "skill.version.publish", "success")[-1]
    assert publish_audit.before_sha256 != publish_audit.after_sha256
    assert publish_audit.actor_id
    assert publish_audit.request_id

    delete_audit = _audits(app, "skill.delete", "success")[-1]
    assert delete_audit.before_sha256 != content_hash(NO_POST_VALUE)
    assert delete_audit.after_sha256 == content_hash(NO_POST_VALUE)


def test_audit_failure_paths_committed_independently(client, admin_headers, app) -> None:
    _create_skill(client, admin_headers, "unique-skill")
    # 重复 slug → 失败审计（409 之后仍应留在库里，AUD-006）
    conflict = _create(client, admin_headers, "unique-skill")
    assert conflict.status_code == 409
    failures = _audits(app, "skill.create", "failure")
    assert failures, "重复创建必须留下 failure 审计"
    assert failures[-1].after_sha256 not in {None, content_hash(NO_PRIOR_VALUE)}
    assert failures[-1].target_id == "unique-skill"

    # 删除守卫 409 → failure 审计带真实 before 快照
    skill = _create_skill(client, admin_headers, "mounted-skill")
    _bind_skill(app, skill["id"], slug="delta")
    blocked = client.delete(f"/api/v1/skills/{skill['id']}", headers=admin_headers)
    assert blocked.status_code == 409
    delete_failures = _audits(app, "skill.delete", "failure")
    assert delete_failures
    assert delete_failures[-1].before_sha256 not in {None, content_hash(NO_PRIOR_VALUE)}

    # MINOR-3 守卫同样留 failure 审计（已发布历史不可物理删除）
    published = _create_skill(client, admin_headers, "published-guard")
    _create_version(client, admin_headers, published["id"])
    assert _publish(client, admin_headers, published["id"], 1).status_code == 200
    immutable = client.delete(f"/api/v1/skills/{published['id']}", headers=admin_headers)
    assert immutable.status_code == 409
    assert immutable.json()["error"]["code"] == "SKILL_PUBLISHED_IMMUTABLE"
    guard_failures = _audits(app, "skill.delete", "failure")
    assert guard_failures[-1].target_id == published["id"]
    assert guard_failures[-1].before_sha256 not in {None, content_hash(NO_PRIOR_VALUE)}

    # 版本创建失败（白名单违规）与发布失败都各有 failure 审计
    bad_version = _create_version(
        client, admin_headers, skill["id"],
        files=[{"rel_path": "scripts/x.txt", "body": "nope"}],
    )
    assert bad_version.status_code == 400
    assert _audits(app, "skill.version.create", "failure")

    _create_version(client, admin_headers, skill["id"])
    assert _publish(client, admin_headers, skill["id"], 99).status_code == 404
    publish_failures = _audits(app, "skill.version.publish", "failure")
    assert publish_failures
    assert publish_failures[-1].after_sha256 not in {None, content_hash(NO_PRIOR_VALUE)}


# ---------------------------------------------------------------------------
# 6) 契约
# ---------------------------------------------------------------------------
def test_openapi_declares_skill_endpoints(client, admin_headers) -> None:
    spec = client.get("/openapi.json").json()
    paths = spec["paths"]
    assert "get" in paths["/api/v1/skills"]
    assert "post" in paths["/api/v1/skills"]
    assert {"get", "patch", "delete"} <= set(paths["/api/v1/skills/{skill_id}"])
    assert {"get", "post"} <= set(paths["/api/v1/skills/{skill_id}/versions"])
    assert "post" in paths["/api/v1/skills/{skill_id}/versions/{version}/publish"]
    assert "SkillOut" in spec["components"]["schemas"]
    assert "SkillVersionOut" in spec["components"]["schemas"]
