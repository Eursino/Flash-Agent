"""v1.1 W2-3：legacy SKILL 写路径下线 + 导入/恢复自动回填（D3=立刻删除，无读兼容）。

覆盖卡验收（``docs/design/v1.1/02_skill_model.md`` §5.4、§9 兼容矩阵）：

1. **写拒绝**：``POST /profiles/{id}/artifacts`` ``kind='SKILL'`` → 400
   ``SKILL_ARTIFACT_DEPRECATED``（消息引导独立技能库 API + 回填工具），零落库；
   legacy SKILL 草稿的 ``:publish`` 同样拒绝（不留「已删除但仍在生效」混合态）；
2. **其它 kind 不受影响**：SOUL/AGENTS/USER/MEMORY/OTHER 建版本/发布/内联行为不变，
   内联只含 SOUL/AGENTS；
3. **残留 fail-closed**：未跑回填的库（仍有 legacy SKILL 行，含草稿）发布配置 →
   409 ``SKILL_LEGACY_BACKFILL_REQUIRED``，绝不静默忽略；
4. **回填后只解析绑定**：回填（migrate+delete）后发布产物 = 绑定解析结果，与 v1.0
   legacy 期望值逐 sha256 相等；
5. **导入/恢复**：1.0 备份导入允许写 legacy 行，但导入循环内立即 migrate+delete
   （同事务）→ 技能库 + 绑定就绪；脏数据导入 → 400 ``IMPORT_SKILL_BACKFILL_FAILED``
   且整包回滚（无半截状态）。
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from sqlalchemy import func, select

from console.api.errors import ApiError
from console.db.models import (
    ConfigVersion,
    Profile,
    ProfileArtifact,
    Skill,
    SkillBinding,
)
from console.services import (
    config_service,
    export_service,
    profile_inline_service,
    resource_service,
    skill_backfill_service,
)
from shared.protocols.config_schema import default_runtime_config
from shared.protocols.skill_artifacts import sha256_text
from tests.skill_model_testkit import seed_legacy_artifact

SOUL_MD = "# soul\n\n人格设定。\n"
AGENTS_MD = "# agents\n\n操作规程。\n"
NOTE_MD = "# note\n\n整理笔记用的技能。\n"
NOTE_SCRIPT = "print('note ok')\n"


def _make_profile(app, slug: str | None = None) -> str:
    with app.state.session_factory() as db:
        profile = resource_service.create_profile(
            db, name="W2-3", slug=slug or f"w23-{uuid.uuid4().hex[:8]}",
            description="", created_by=None,
        )
        db.commit()
        return profile.id


def _body(profile_id: str) -> dict[str, Any]:
    body = default_runtime_config()
    body["provider"] = {
        "base_url": "http://mock-llm:8090/v1", "model": "mock-small",
        "vendor": "openai_compatible",
    }
    body["profile"] = {"profile_id": profile_id}
    return body


def _publish(app, profile_id: str, *, ack: bool = False) -> str:
    body = _body(profile_id)
    with app.state.session_factory() as db:
        template = config_service.create_template(
            db, name=f"tpl-{uuid.uuid4().hex[:8]}", scope_type="global", scope_id="",
            body=body, created_by=None,
        )
        version = config_service.create_version(
            db, template_id=template.id, body=body, change_summary="w2-3", created_by=None,
        )
        outcome = config_service.validate_version(db, version.id)
        assert outcome.valid, outcome.errors
        config_service.publish_version(
            db, version_id=version.id, publisher_id="publisher-1",
            acknowledge_privileged_skills=ack,
        )
        db.commit()
        return version.id


def _stored_profile(app, version_id: str) -> dict[str, Any]:
    with app.state.session_factory() as db:
        return json.loads(db.get(ConfigVersion, version_id).body_json)["profile"]


def _legacy_skill_rows(app) -> int:
    with app.state.session_factory() as db:
        return int(
            db.scalar(
                select(func.count()).select_from(ProfileArtifact)
                .where(ProfileArtifact.kind == "SKILL")
            ) or 0
        )


def _client_headers(admin_headers: dict[str, str]) -> dict[str, str]:
    return {**admin_headers, "Content-Type": "application/json"}


# ---------------------------------------------------------------------------
# 1. 写拒绝
# ---------------------------------------------------------------------------
def test_artifact_skill_write_returns_400_and_writes_nothing(client, admin_headers, app) -> None:
    headers = _client_headers(admin_headers)
    created = client.post(
        "/api/v1/profiles",
        json={"name": "写拒绝", "slug": f"w23-w-{uuid.uuid4().hex[:8]}"},
        headers=headers,
    )
    assert created.status_code == 201, created.text
    profile_id = created.json()["data"]["id"]

    rejected = client.post(
        f"/api/v1/profiles/{profile_id}/artifacts",
        json={"kind": "SKILL", "path": "skills/x/SKILL.md", "body": "# x\n"},
        headers=headers,
    )
    assert rejected.status_code == 400, rejected.text
    error = rejected.json()["error"]
    assert error["code"] == "SKILL_ARTIFACT_DEPRECATED"
    assert "/api/v1/skills" in error["message"]
    assert error["details"]["backfill"] == "scripts/backfill_skill_model.py"
    with app.state.session_factory() as db:
        assert db.scalar(
            select(func.count()).select_from(ProfileArtifact)
            .where(ProfileArtifact.profile_id == profile_id)
        ) == 0


def test_legacy_skill_artifact_publish_returns_400(app, client, admin_headers) -> None:
    headers = _client_headers(admin_headers)
    profile_id = _make_profile(app)
    with app.state.session_factory() as db:
        profile = db.get(Profile, profile_id)
        artifact = seed_legacy_artifact(
            db, profile, kind="SKILL", path="skills/note/SKILL.md", body=NOTE_MD,
            status="draft",
        )
        db.commit()
        artifact_id = artifact.id

    rejected = client.post(
        f"/api/v1/profiles/{profile_id}/artifacts/{artifact_id}:publish",
        json={},
        headers=headers,
    )
    assert rejected.status_code == 400, rejected.text
    assert rejected.json()["error"]["code"] == "SKILL_ARTIFACT_DEPRECATED"
    # MINOR-1：错误文案 + details.replacement 必须指向**真实注册路由**（旧文案是
    # ``.../{version}:publish``，按冒号形态调用会 404）。这里直接对 OpenAPI paths 校验，
    # 以后改路由时该用例会跟着红。
    error = rejected.json()["error"]
    replacement = error["details"]["replacement"]
    assert replacement == "/api/v1/skills/{skill_id}/versions/{version}/publish"
    assert ":publish" not in replacement and ":publish" not in error["message"]
    assert replacement in set(client.app.openapi()["paths"]), replacement
    with app.state.session_factory() as db:
        assert db.get(ProfileArtifact, artifact_id).status == "draft"


# ---------------------------------------------------------------------------
# 2. 其它 kind 不受影响
# ---------------------------------------------------------------------------
def test_other_artifact_kinds_unaffected(client, admin_headers, app) -> None:
    headers = _client_headers(admin_headers)
    created = client.post(
        "/api/v1/profiles",
        json={"name": "其它 kind", "slug": f"w23-k-{uuid.uuid4().hex[:8]}"},
        headers=headers,
    )
    profile_id = created.json()["data"]["id"]
    base = f"/api/v1/profiles/{profile_id}/artifacts"

    published: dict[str, str] = {}
    for kind, path, body in (
        ("SOUL", "SOUL.md", SOUL_MD),
        ("AGENTS", "AGENTS.md", AGENTS_MD),
        ("USER", "USER.md", "用户档案"),
        ("MEMORY", "MEMORY.md", "长期记忆"),
        ("OTHER", "notes/readme.md", "其它制品"),
    ):
        response = client.post(base, json={"kind": kind, "path": path, "body": body},
                               headers=headers)
        assert response.status_code == 201, (kind, response.text)
        artifact_id = response.json()["data"]["id"]
        if kind in {"SOUL", "AGENTS"}:
            ok = client.post(f"{base}/{artifact_id}:publish", json={}, headers=headers)
            assert ok.status_code == 200, (kind, ok.text)
            published[kind] = body

    version_id = _publish(app, profile_id)
    profile = _stored_profile(app, version_id)
    assert [doc["kind"] for doc in profile["documents"]] == ["SOUL", "AGENTS"]
    assert [doc["sha256"] for doc in profile["documents"]] == [
        sha256_text(published["SOUL"]), sha256_text(published["AGENTS"])
    ]
    assert profile["skill_files"] == []

    listing = client.get(f"{base}?kind=USER", headers=headers)
    assert listing.status_code == 200
    assert listing.json()["total"] == 1


# ---------------------------------------------------------------------------
# 3. 残留 legacy SKILL 行 fail-closed（含草稿）
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("legacy_status", ["published", "draft"])
def test_publish_fails_closed_on_legacy_skill_residue(app, legacy_status) -> None:
    profile_id = _make_profile(app)
    with app.state.session_factory() as db:
        profile = db.get(Profile, profile_id)
        seed_legacy_artifact(db, profile, kind="SOUL", path="SOUL.md", body=SOUL_MD)
        seed_legacy_artifact(
            db, profile, kind="SKILL", path="skills/note/SKILL.md", body=NOTE_MD,
            status=legacy_status,
        )
        db.commit()

    body = _body(profile_id)
    with app.state.session_factory() as db:
        template = config_service.create_template(
            db, name=f"tpl-{uuid.uuid4().hex[:8]}", scope_type="global", scope_id="",
            body=body, created_by=None,
        )
        version = config_service.create_version(
            db, template_id=template.id, body=body, change_summary="residue", created_by=None,
        )
        version.status = "validated"
        db.add(version)
        db.flush()
        # MINOR-2：同一问题在校验面必须保留稳定 code（不再只剩中文文案）；
        # 发布失败会 rollback，所以校验断言必须在本事务内先跑。
        outcome = config_service.validate_version(db, version.id)
        assert outcome.valid is False
        assert [item.code for item in outcome.issues] == [
            profile_inline_service.SKILL_LEGACY_BACKFILL_REQUIRED
        ], outcome.issues
        assert outcome.issues[0].details["backfill"] == "scripts/backfill_skill_model.py"
        # 旧字符串面逐字保留（前端/日志既有口径不破）
        assert any("backfill_skill_model.py" in text for text in outcome.errors)
        with pytest.raises(ApiError) as excinfo:
            config_service.publish_version(
                db, version_id=version.id, publisher_id="publisher-1"
            )
        error = excinfo.value
        assert db.get(ConfigVersion, version.id).status == "validated"
    assert error.code == profile_inline_service.SKILL_LEGACY_BACKFILL_REQUIRED
    assert error.status_code == 409
    assert error.details["legacy_rows"] == 1
    assert error.details["legacy_published_rows"] == (1 if legacy_status == "published" else 0)
    assert error.details["backfill"] == "scripts/backfill_skill_model.py"
    assert "/api/v1/skills" not in error.message  # 引导的是回填工具而不是新 API


# ---------------------------------------------------------------------------
# 4. 回填后发布只解析绑定（逐 sha256 与 v1.0 期望相等）
# ---------------------------------------------------------------------------
def test_publish_after_backfill_uses_bindings_only(app) -> None:
    profile_id = _make_profile(app)
    with app.state.session_factory() as db:
        profile = db.get(Profile, profile_id)
        seed_legacy_artifact(db, profile, kind="SOUL", path="SOUL.md", body=SOUL_MD)
        seed_legacy_artifact(db, profile, kind="SKILL", path="skills/note/SKILL.md",
                             body=NOTE_MD)
        seed_legacy_artifact(db, profile, kind="SKILL",
                             path="skills/note/scripts/run.py", body=NOTE_SCRIPT)
        db.commit()
        # 回填前先把 v1.0 期望值（含技能文档 + 脚本）记下来
        expected_docs = {
            "skills/note/SKILL.md": sha256_text(NOTE_MD),
            "SOUL.md": sha256_text(SOUL_MD),
        }
        expected_files = {"skills/note/scripts/run.py": sha256_text(NOTE_SCRIPT)}

        outcome = skill_backfill_service.backfill_profile_in_session(
            db, profile_id, write_snapshot_file=False
        )
        db.commit()
    assert outcome["status"] == "committed", outcome
    assert outcome["legacy_rows_deleted"] == 2
    assert _legacy_skill_rows(app) == 0

    with app.state.session_factory() as db:
        assert db.scalar(select(func.count()).select_from(Skill)) == 1
        assert db.scalar(select(func.count()).select_from(SkillBinding)) == 1

    # 含脚本 → privileged → 发布需要一次显式确认
    version_id = _publish(app, profile_id, ack=True)
    profile = _stored_profile(app, version_id)
    got_docs = {doc["path"]: doc["sha256"] for doc in profile["documents"]}
    got_files = {item["path"]: item["sha256"] for item in profile["skill_files"]}
    assert got_docs == expected_docs
    assert got_files == expected_files
    assert [doc["path"] for doc in profile["documents"]][0] == "SOUL.md"


# ---------------------------------------------------------------------------
# 5. 导入/恢复：自动 migrate + delete（同事务）
# ---------------------------------------------------------------------------
def _bundle(slug: str, artifacts: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "export_schema_version": export_service.EXPORT_SCHEMA_VERSION,
        "generated_at": "2026-01-01T00:00:00Z",
        "secrets": [],
        "profiles": [{"name": slug, "slug": slug, "description": "", "artifacts": artifacts}],
        "provider_presets": [],
        "mcp_servers": [],
        "channels": [],
        "config_templates": [],
    }


def test_import_bundle_auto_backfills_and_deletes_legacy(client, admin_headers, app) -> None:
    headers = _client_headers(admin_headers)
    slug = f"w23-import-{uuid.uuid4().hex[:8]}"
    bundle = _bundle(slug, [
        {"kind": "SOUL", "path": "SOUL.md", "body": SOUL_MD},
        {"kind": "SKILL", "path": "skills/note/SKILL.md", "body": NOTE_MD},
        {"kind": "SKILL", "path": "skills/note/scripts/run.py", "body": NOTE_SCRIPT},
    ])
    imported = client.post("/api/v1/config-import", json={"bundle": bundle}, headers=headers)
    assert imported.status_code == 200, imported.text
    data = imported.json()["data"]
    assert data["created"]["skills"] and data["created"]["skill_bindings"]
    assert any("已回填" in warning for warning in data["warnings"])

    with app.state.session_factory() as db:
        profile = db.scalar(select(Profile).where(Profile.slug == slug))
        assert profile is not None
        profile_id = profile.id
        # legacy 行已被删除（导入 + 回填同事务）
        assert db.scalar(
            select(func.count()).select_from(ProfileArtifact)
            .where(ProfileArtifact.profile_id == profile_id,
                   ProfileArtifact.kind == "SKILL")
        ) == 0
        # SOUL 不受影响
        assert db.scalar(
            select(func.count()).select_from(ProfileArtifact)
            .where(ProfileArtifact.profile_id == profile_id,
                   ProfileArtifact.kind == "SOUL")
        ) == 1
        binding = db.scalar(
            select(SkillBinding).where(SkillBinding.profile_id == profile_id)
        )
        assert binding is not None and binding.version_policy == "follow_published"
        skill = db.get(Skill, binding.skill_id)
        assert skill.name == "note"
        assert skill.risk_level == "privileged"  # 含脚本只升不降

    # 恢复后可正常发布（绑定解析产出与导入包内容逐 sha 一致）
    version_id = _publish(app, profile_id, ack=True)
    profile = _stored_profile(app, version_id)
    got = {doc["path"]: doc["sha256"] for doc in profile["documents"]}
    assert got == {"SOUL.md": sha256_text(SOUL_MD),
                   "skills/note/SKILL.md": sha256_text(NOTE_MD)}
    assert [item["path"] for item in profile["skill_files"]] == [
        "skills/note/scripts/run.py"
    ]


def test_import_bundle_dirty_legacy_skill_fails_closed(client, admin_headers, app) -> None:
    """缺 SKILL.md 的 legacy 数据 → 整包拒绝（400）且回滚：无 Profile / 无残留行。"""
    headers = _client_headers(admin_headers)
    slug = f"w23-dirty-{uuid.uuid4().hex[:8]}"
    bundle = _bundle(slug, [
        {"kind": "SKILL", "path": "skills/broken/scripts/a.py", "body": "print(1)\n"},
    ])
    rejected = client.post("/api/v1/config-import", json={"bundle": bundle}, headers=headers)
    assert rejected.status_code == 400, rejected.text
    error = rejected.json()["error"]
    assert error["code"] == "IMPORT_SKILL_BACKFILL_FAILED"
    assert error["details"]["backfill"] == "scripts/backfill_skill_model.py"

    with app.state.session_factory() as db:
        assert db.scalar(select(Profile).where(Profile.slug == slug)) is None
        assert db.scalar(
            select(func.count()).select_from(ProfileArtifact)
            .where(ProfileArtifact.kind == "SKILL")
        ) == 0


def test_import_dry_run_does_not_persist_or_write_snapshot(client, admin_headers, app) -> None:
    headers = _client_headers(admin_headers)
    slug = f"w23-dry-{uuid.uuid4().hex[:8]}"
    bundle = _bundle(slug, [
        {"kind": "SKILL", "path": "skills/note/SKILL.md", "body": NOTE_MD},
    ])
    preview = client.post(
        "/api/v1/config-import", json={"bundle": bundle, "dry_run": True}, headers=headers
    )
    assert preview.status_code == 200, preview.text
    assert preview.json()["data"]["dry_run"] is True
    with app.state.session_factory() as db:
        assert db.scalar(select(Profile).where(Profile.slug == slug)) is None
        assert db.scalar(select(func.count()).select_from(Skill)) == 0
