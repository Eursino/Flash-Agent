"""v1.1 W2-2：绑定解析接入配置发布 + usage 快照 + privileged ack。

覆盖卡验收（``docs/design/v1.1/02_skill_model.md`` §5.3、ADR-002 线协议零变更）：

1. **发布接入**：``profile_inline_service`` 把 Profile 自己已发布的 SOUL/AGENTS 与
   挂载 Skills 汇聚进 ``body.profile``（``skills/<slug>/SKILL.md`` + ``skills/<slug>/scripts/...``）；
2. **跟随/固定**：``follow_published`` 取最新 published 并在配置版本里固化具体版本；
   ``pinned`` 锁定指定已发布版本；技能后续发新版不回溯已发布配置；
3. **fail-closed**：无 published 版本 / pinned 已下架 → 校验报错、发布 409，绝不静默；
4. **快照**：发布时逐技能一行 ``fa_config_skill_snapshots``（skill_id / version_id /
   manifest_sha256 / resolved_at）；
5. **privileged ack**：含 privileged（或含脚本）技能必须显式确认，否则
   ``409 SKILL_PRIVILEGED_ACK_REQUIRED`` 且零写入；确认后 ack 记 Console 列；
6. **线协议零变更**：发布产物仍通过 Runtime 1.0 schema（``validate_config_body``），
   ``body.profile`` 段不新增字段；黄金对照：回填前后发布产物逐 sha256 相等、
   SOUL/AGENTS 逐字不变；
7. **迁移 0013**：单 head、升级/降级往返、三列可空 TEXT。
"""

from __future__ import annotations

import hashlib
import json
import uuid
from pathlib import Path
from typing import Any

import pytest
from alembic.script import ScriptDirectory
from sqlalchemy import inspect, select

from console.api.errors import ApiError
from console.db.base import create_db_engine
from console.db.models import ConfigSkillSnapshot, ConfigVersion, Profile, Skill, SkillVersion
from console.services import (
    config_service,
    profile_inline_service,
    resource_service,
    skill_backfill_service as backfill,
    skill_binding_service,
    skill_mount_service,
    skill_service,
)
from shared.protocols.config_schema import (
    RUNTIME_CONFIG_SCHEMA,
    default_runtime_config,
)
from shared.protocols.skill_artifacts import SKILL_FILE_NAME, sha256_text  # noqa: F401
from tests.conftest import alembic_config, downgrade, upgrade
from tests.skill_model_testkit import legacy_inline_expectation

ROOT = Path(__file__).resolve().parents[1]
NOW = "2026-01-01T00:00:00Z"

SOUL_MD = "# soul\n\n人格设定（发布接入后必须逐字不变）。\n"
AGENTS_MD = "# agents\n\n操作规程。\n"
NOTE_MD = "# note\n\n整理笔记用的技能。\n"
NOTE_SCRIPT = "print('note ok')\n"
GREET_MD = "# greet\n\n打招呼（纯文档技能）。\n"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _body(profile_id: str | None = None, slug: str | None = None) -> dict[str, Any]:
    body = default_runtime_config()
    body["provider"] = {
        "base_url": "http://mock-llm:8090/v1",
        "model": "mock-small",
        "vendor": "openai_compatible",
    }
    if profile_id or slug:
        body["profile"] = {"profile_id": profile_id} if profile_id else {"slug": slug}
    return body


def _publish_config(app, body: dict[str, Any], *, ack: bool = False) -> str:
    """建模板 → 草稿 → 校验 → 发布；返回配置版本 id。"""
    factory = app.state.session_factory
    with factory() as db:
        template = config_service.create_template(
            db,
            name=f"tpl-{uuid.uuid4().hex[:8]}",
            scope_type="global",
            scope_id="",
            body=body,
            created_by=None,
        )
        version = config_service.create_version(
            db, template_id=template.id, body=body, change_summary="W2-2", created_by=None
        )
        outcome = config_service.validate_version(db, version.id)
        assert outcome.valid, outcome.errors
        published, _affected = config_service.publish_version(
            db,
            version_id=version.id,
            publisher_id="publisher-1",
            acknowledge_privileged_skills=ack,
        )
        assert published.status == "published"
        db.commit()
        return version.id


def _make_profile(app, slug: str) -> str:
    with app.state.session_factory() as db:
        profile = resource_service.create_profile(
            db, name=slug.title(), slug=slug, description="", created_by=None
        )
        db.commit()
        return profile.id


def _add_artifact(app, profile_id: str, *, kind: str, path: str, body: str) -> str:
    with app.state.session_factory() as db:
        profile = db.get(Profile, profile_id)
        artifact = resource_service.create_artifact(
            db, profile=profile, kind=kind, path=path, body=body,
            created_by=None, status="published",
            allow_legacy_skill=kind == "SKILL",
        )
        db.commit()
        return artifact.id


def _make_skill(db, name: str, *, risk_level: str = "read_only",
                files: dict[str, str] | None = None,
                publish: bool = True) -> tuple[Any, SkillVersion]:
    skill = skill_service.create_skill(db, name=name, display_name=name, risk_level=risk_level)
    version = skill_service.create_version(
        db,
        skill,
        skill_md=f"# {name}\n\n技能正文 v1。\n",
        files=[{"rel_path": rel, "body": text} for rel, text in (files or {}).items()],
    )
    if publish:
        skill_service.publish_version(db, skill, version.version)
    return skill, version


def _mount(db, profile_id: str, items: list[dict[str, Any]]) -> None:
    skill_mount_service.replace_profile_skills(db, profile_id, items)


def _snapshots(app, version_id: str) -> list[ConfigSkillSnapshot]:
    with app.state.session_factory() as db:
        return list(
            db.scalars(
                select(ConfigSkillSnapshot)
                .where(ConfigSkillSnapshot.config_version_id == version_id)
                .order_by(ConfigSkillSnapshot.skill_id)
            )
        )


def _stored_profile(app, version_id: str) -> dict[str, Any]:
    with app.state.session_factory() as db:
        version = db.get(ConfigVersion, version_id)
        return json.loads(version.body_json)["profile"]


def _doc_triples(profile: dict[str, Any]) -> list[tuple[str, str, str]]:
    return sorted((doc["kind"], doc["path"], doc["sha256"]) for doc in profile["documents"])


def _file_pairs(profile: dict[str, Any]) -> list[tuple[str, str]]:
    return [(item["path"], item["sha256"]) for item in profile["skill_files"]]


# ---------------------------------------------------------------------------
# 1. 发布接入：SOUL/AGENTS + 挂载技能汇聚
# ---------------------------------------------------------------------------
def test_publish_inlines_mounted_skills_with_soul_agents(app) -> None:
    profile_id = _make_profile(app, "publish-main")
    _add_artifact(app, profile_id, kind="SOUL", path="SOUL.md", body=SOUL_MD)
    _add_artifact(app, profile_id, kind="AGENTS", path="AGENTS.md", body=AGENTS_MD)
    with app.state.session_factory() as db:
        doc_skill, doc_version = _make_skill(db, "greet")
        priv_skill, priv_version = _make_skill(
            db, "note", risk_level="privileged", files={"scripts/run.py": NOTE_SCRIPT}
        )
        _mount(
            db,
            profile_id,
            [
                {"skill_id": doc_skill.id, "version_mode": "latest"},
                {"skill_id": priv_skill.id, "version_mode": "latest"},
            ],
        )
        db.commit()
        doc_skill_id, doc_version_id = doc_skill.id, doc_version.id
        priv_skill_id, priv_version_id = priv_skill.id, priv_version.id

    version_id = _publish_config(app, _body(profile_id=profile_id), ack=True)
    profile = _stored_profile(app, version_id)

    # 顺序 SOUL → AGENTS → skills/<slug>/SKILL.md（prompt_order_key）
    assert [doc["kind"] for doc in profile["documents"]] == ["SOUL", "AGENTS", "SKILL", "SKILL"]
    assert [doc["path"] for doc in profile["documents"]] == [
        "SOUL.md", "AGENTS.md", "skills/greet/SKILL.md", "skills/note/SKILL.md",
    ]
    # SOUL/AGENTS 逐字不变
    assert profile["documents"][0]["body"] == SOUL_MD
    assert profile["documents"][1]["body"] == AGENTS_MD
    # 脚本只进 skill_files（不进 system_prompt）
    assert _file_pairs(profile) == [("skills/note/scripts/run.py", _sha(NOTE_SCRIPT))]
    assert profile["manifest"][2:] == [
        {"kind": "SKILL", "path": "skills/greet/SKILL.md", "version": 1,
         "sha256": _sha("# greet\n\n技能正文 v1。\n")},
        {"kind": "SKILL", "path": "skills/note/SKILL.md", "version": 1,
         "sha256": _sha("# note\n\n技能正文 v1。\n")},
    ]
    assert profile["prompt_chars"] > 0

    # 快照逐技能一行
    snapshots = _snapshots(app, version_id)
    assert {(row.skill_id, row.skill_version_id) for row in snapshots} == {
        (doc_skill_id, doc_version_id),
        (priv_skill_id, priv_version_id),
    }
    assert all(row.manifest_sha256 and row.resolved_at for row in snapshots)


def test_disabled_binding_is_not_inlined(app) -> None:
    profile_id = _make_profile(app, "publish-disabled")
    _add_artifact(app, profile_id, kind="SOUL", path="SOUL.md", body=SOUL_MD)
    with app.state.session_factory() as db:
        skill, _version = _make_skill(db, "sleepy")
        _mount(db, profile_id, [{"skill_id": skill.id, "version_mode": "latest",
                                 "enabled": False}])
        db.commit()
        skill_id = skill.id

    version_id = _publish_config(app, _body(profile_id=profile_id))
    profile = _stored_profile(app, version_id)
    assert [doc["path"] for doc in profile["documents"]] == ["SOUL.md"]
    assert _snapshots(app, version_id) == []
    assert skill_id  # 挂载存在但禁用 → 不解析


# ---------------------------------------------------------------------------
# 2. follow_published / pinned + 快照固化（不回溯）
# ---------------------------------------------------------------------------
def test_follow_published_freezes_resolved_version_in_snapshot(app) -> None:
    profile_id = _make_profile(app, "publish-follow")
    _add_artifact(app, profile_id, kind="SOUL", path="SOUL.md", body=SOUL_MD)
    with app.state.session_factory() as db:
        skill, v1 = _make_skill(db, "follow-skill")
        _mount(db, profile_id, [{"skill_id": skill.id, "version_mode": "latest"}])
        db.commit()
        skill_row = db.get(Skill, skill.id)
        v2 = skill_service.create_version(
            db, skill_row, skill_md="# follow-skill\n\n技能正文 v2。\n"
        )
        skill_service.publish_version(db, skill_row, v2.version)
        db.commit()
        skill_id, v1_id, v2_id = skill.id, v1.id, v2.id

    version_1 = _publish_config(app, _body(profile_id=profile_id))
    profile_1 = _stored_profile(app, version_1)
    skill_doc = next(d for d in profile_1["documents"] if d["kind"] == "SKILL")
    assert skill_doc["version"] == 2
    assert skill_doc["sha256"] == _sha("# follow-skill\n\n技能正文 v2。\n")
    assert [row.skill_version_id for row in _snapshots(app, version_1)] == [v2_id]

    # 技能再发 v3：已发布配置版本不回溯；新发布才重新解析
    with app.state.session_factory() as db:
        skill_row = db.get(Skill, skill_id)
        v3 = skill_service.create_version(
            db, skill_row, skill_md="# follow-skill\n\n技能正文 v3。\n"
        )
        skill_service.publish_version(db, skill_row, v3.version)
        db.commit()
        v3_id = v3.id
    assert _stored_profile(app, version_1) == profile_1
    assert [row.skill_version_id for row in _snapshots(app, version_1)] == [v2_id]

    version_2 = _publish_config(app, _body(profile_id=profile_id))
    profile_2 = _stored_profile(app, version_2)
    assert next(d for d in profile_2["documents"] if d["kind"] == "SKILL")["version"] == 3
    assert [row.skill_version_id for row in _snapshots(app, version_2)] == [v3_id]
    # 两个配置版本各自固化，互不影响
    assert [row.skill_version_id for row in _snapshots(app, version_1)] == [v2_id]
    assert v1_id != v2_id


def test_pinned_keeps_requested_published_version(app) -> None:
    profile_id = _make_profile(app, "publish-pinned")
    _add_artifact(app, profile_id, kind="SOUL", path="SOUL.md", body=SOUL_MD)
    with app.state.session_factory() as db:
        skill, v1 = _make_skill(db, "pin-skill")
        v2 = skill_service.create_version(db, skill, skill_md="# pin-skill\n\nv2 正文。\n")
        skill_service.publish_version(db, skill, v2.version)
        _mount(
            db,
            profile_id,
            [{"skill_id": skill.id, "version_mode": "pinned", "pinned_version": 1}],
        )
        db.commit()
        v1_id = v1.id

    version_id = _publish_config(app, _body(profile_id=profile_id))
    profile = _stored_profile(app, version_id)
    skill_doc = next(d for d in profile["documents"] if d["kind"] == "SKILL")
    assert skill_doc["version"] == 1
    assert skill_doc["body"] == "# pin-skill\n\n技能正文 v1。\n"
    assert [row.skill_version_id for row in _snapshots(app, version_id)] == [v1_id]


# ---------------------------------------------------------------------------
# 3. fail-closed（校验报错 + 发布拒绝，零写入）
# ---------------------------------------------------------------------------
def test_follow_published_without_published_version_fails_closed(app) -> None:
    profile_id = _make_profile(app, "publish-noversion")
    with app.state.session_factory() as db:
        skill, published = _make_skill(db, "draft-skill")
        _mount(db, profile_id, [{"skill_id": skill.id, "version_mode": "latest"}])
        db.commit()
        # 挂载本身要求 latest 能解析到已发布版本；随后下架该版本 → 发布期必须 fail-closed
        published = db.get(SkillVersion, published.id)
        published.status = "revoked"
        published.published_at = None
        published.revoked_at = NOW
        db.commit()
    body = _body(profile_id=profile_id)
    with app.state.session_factory() as db:
        template = config_service.create_template(
            db, name=f"tpl-{uuid.uuid4().hex[:8]}", scope_type="global", scope_id="",
            body=body, created_by=None,
        )
        version = config_service.create_version(
            db, template_id=template.id, body=body, change_summary="no published", created_by=None
        )
        db.commit()
        version_id = version.id

    with app.state.session_factory() as db:
        outcome = config_service.validate_version(db, version_id)
        assert outcome.valid is False
        assert any("没有任何已发布版本" in error for error in outcome.errors), outcome.errors
        db.rollback()
    with app.state.session_factory() as db:
        assert db.get(ConfigVersion, version_id).status == "draft"

    version_id_2 = None
    with app.state.session_factory() as db:
        # 校验失败不能发布；强制标 validated 后发布也必须 409 fail-closed
        row = db.get(ConfigVersion, version_id)
        row.status = "validated"
        db.commit()
        version_id_2 = row.id
    with app.state.session_factory() as db:
        with pytest.raises(ApiError) as excinfo:
            config_service.publish_version(
                db, version_id=version_id_2, publisher_id="publisher-1"
            )
        assert excinfo.value.code == skill_binding_service.SKILL_NO_PUBLISHED_VERSION
        db.rollback()
    with app.state.session_factory() as db:
        assert db.get(ConfigVersion, version_id_2).status == "validated"
        assert _snapshots(app, version_id_2) == []


def test_pinned_revoked_version_fails_closed(app) -> None:
    profile_id = _make_profile(app, "publish-revoked")
    with app.state.session_factory() as db:
        skill, version = _make_skill(db, "revoked-skill")
        _mount(
            db,
            profile_id,
            [{"skill_id": skill.id, "version_mode": "pinned", "pinned_version": 1}],
        )
        # 下架 API 属于后续卡；这里直接迁移到 revoked 以覆盖 fail-closed 口径
        # （0012 DDL：``status='published'`` ⇔ ``published_at IS NOT NULL``）
        version.status = "revoked"
        version.published_at = None
        version.revoked_at = NOW
        db.commit()
    body = _body(profile_id=profile_id)
    with app.state.session_factory() as db:
        template = config_service.create_template(
            db, name=f"tpl-{uuid.uuid4().hex[:8]}", scope_type="global", scope_id="",
            body=body, created_by=None,
        )
        config_version = config_service.create_version(
            db, template_id=template.id, body=body, change_summary="revoked", created_by=None
        )
        config_version.status = "validated"
        db.commit()
        config_version_id = config_version.id
    with app.state.session_factory() as db:
        with pytest.raises(ApiError) as excinfo:
            config_service.publish_version(
                db, version_id=config_version_id, publisher_id="publisher-1", 
                acknowledge_privileged_skills=True,
            )
        assert excinfo.value.code == skill_binding_service.SKILL_VERSION_REVOKED
        db.rollback()
    with app.state.session_factory() as db:
        assert db.get(ConfigVersion, config_version_id).status == "validated"
    assert _snapshots(app, config_version_id) == []


# ---------------------------------------------------------------------------
# 4. privileged ack
# ---------------------------------------------------------------------------
def test_privileged_skill_requires_ack_and_records_confirmation(app) -> None:
    profile_id = _make_profile(app, "publish-ack")
    _add_artifact(app, profile_id, kind="SOUL", path="SOUL.md", body=SOUL_MD)
    with app.state.session_factory() as db:
        skill, version = _make_skill(
            db, "ack-skill", risk_level="privileged", files={"scripts/x.py": "print(1)\n"}
        )
        _mount(db, profile_id, [{"skill_id": skill.id, "version_mode": "latest"}])
        db.commit()
        skill_id, skill_version_id, manifest = skill.id, version.id, version.manifest_sha256

    body = _body(profile_id=profile_id)
    with app.state.session_factory() as db:
        template = config_service.create_template(
            db, name=f"tpl-{uuid.uuid4().hex[:8]}", scope_type="global", scope_id="",
            body=body, created_by=None,
        )
        config_version = config_service.create_version(
            db, template_id=template.id, body=body, change_summary="ack", created_by=None
        )
        assert config_service.validate_version(db, config_version.id).valid is True
        db.commit()
        config_version_id = config_version.id

    # 未确认：409，且零写入（状态仍是 validated、无快照、无 ack）
    with app.state.session_factory() as db:
        with pytest.raises(ApiError) as excinfo:
            config_service.publish_version(
                db, version_id=config_version_id, publisher_id="publisher-1"
            )
        assert excinfo.value.code == config_service.SKILL_PRIVILEGED_ACK_REQUIRED
        assert excinfo.value.status_code == 409
        assert excinfo.value.details["skills"][0]["skill_id"] == skill_id
        db.rollback()
    with app.state.session_factory() as db:
        row = db.get(ConfigVersion, config_version_id)
        assert row.status == "validated"
        assert row.privileged_ack_by is None and row.privileged_ack_at is None
        assert row.privileged_ack_sha256 is None
    assert _snapshots(app, config_version_id) == []

    # 确认后发布成功，ack 记 Console 列（发布人 / 时间 / 技能集摘要）
    with app.state.session_factory() as db:
        published, _affected = config_service.publish_version(
            db, version_id=config_version_id, publisher_id="publisher-1",
            acknowledge_privileged_skills=True,
        )
        db.commit()
        assert published.privileged_ack_by == "publisher-1"
        assert published.privileged_ack_at
        expected_digest = hashlib.sha256(
            f"{skill_id}\0{skill_version_id}\0{manifest}".encode("utf-8")
        ).hexdigest()
        assert published.privileged_ack_sha256 == expected_digest
    assert [row.skill_version_id for row in _snapshots(app, config_version_id)] == [
        skill_version_id
    ]


def test_document_only_skill_needs_no_ack(app) -> None:
    profile_id = _make_profile(app, "publish-noack")
    _add_artifact(app, profile_id, kind="SOUL", path="SOUL.md", body=SOUL_MD)
    with app.state.session_factory() as db:
        skill, _version = _make_skill(db, "plain-skill")
        _mount(db, profile_id, [{"skill_id": skill.id, "version_mode": "latest"}])
        db.commit()

    version_id = _publish_config(app, _body(profile_id=profile_id))  # 不带 ack
    with app.state.session_factory() as db:
        row = db.get(ConfigVersion, version_id)
        assert row.status == "published"
        assert row.privileged_ack_by is None
        assert row.privileged_ack_sha256 is None
    assert len(_snapshots(app, version_id)) == 1


# ---------------------------------------------------------------------------
# 5. API 层：发布确认（HTTP 409 / 200）
# ---------------------------------------------------------------------------
def _api_publish_setup(client, headers, *, risk_level: str, files: dict[str, str] | None) -> tuple[str, str]:
    profile = client.post(
        "/api/v1/profiles",
        json={"name": "API 确认", "slug": f"api-ack-{uuid.uuid4().hex[:8]}", "description": ""},
        headers=headers,
    )
    assert profile.status_code == 201, profile.text
    profile_id = profile.json()["data"]["id"]
    artifact = client.post(
        f"/api/v1/profiles/{profile_id}/artifacts",
        json={"kind": "SOUL", "path": "SOUL.md", "body": SOUL_MD},
        headers=headers,
    )
    assert artifact.status_code == 201, artifact.text
    artifact_id = artifact.json()["data"]["id"]
    assert client.post(
        f"/api/v1/profiles/{profile_id}/artifacts/{artifact_id}:publish", json={}, headers=headers
    ).status_code == 200

    created = client.post(
        "/api/v1/skills",
        json={"name": f"api-skill-{uuid.uuid4().hex[:6]}", "risk_level": risk_level},
        headers=headers,
    )
    assert created.status_code == 201, created.text
    skill_id = created.json()["data"]["id"]
    version = client.post(
        f"/api/v1/skills/{skill_id}/versions",
        json={
            "skill_md": f"# {skill_id}\n\nAPI 技能正文。\n",
            "files": [{"rel_path": rel, "body": text} for rel, text in (files or {}).items()],
        },
        headers=headers,
    )
    assert version.status_code == 201, version.text
    assert client.post(
        f"/api/v1/skills/{skill_id}/versions/1/publish", headers=headers
    ).status_code == 200, "技能发布失败"
    mounted = client.put(
        f"/api/v1/profiles/{profile_id}/skills",
        json={"skills": [{"skill_id": skill_id, "version_mode": "latest"}]},
        headers=headers,
    )
    assert mounted.status_code == 200, mounted.text

    body = _body(profile_id=profile_id)
    template = client.post(
        "/api/v1/config-templates",
        json={"name": f"api-tpl-{uuid.uuid4().hex[:8]}", "scope_type": "global",
              "scope_id": "", "body": body},
        headers=headers,
    )
    assert template.status_code == 201, template.text
    config_version = client.post(
        "/api/v1/config-versions",
        json={"template_id": template.json()["data"]["id"], "body": body,
              "change_summary": "W2-2 ack"},
        headers=headers,
    )
    assert config_version.status_code == 201, config_version.text
    version_id = config_version.json()["data"]["id"]
    validated = client.post(
        f"/api/v1/config-versions/{version_id}/validate", json={}, headers=headers
    )
    assert validated.status_code == 200 and validated.json()["data"]["valid"] is True, validated.text
    return profile_id, version_id


def test_publish_api_blocks_privileged_without_ack(client, admin_headers) -> None:
    headers = {**admin_headers, "Content-Type": "application/json"}
    _profile_id, version_id = _api_publish_setup(
        client, headers, risk_level="privileged", files={"scripts/run.py": "print('x')\n"}
    )
    blocked = client.post(f"/api/v1/config-versions/{version_id}/publish", json={}, headers=headers)
    assert blocked.status_code == 409, blocked.text
    payload = blocked.json()
    assert payload["error"]["code"] == "SKILL_PRIVILEGED_ACK_REQUIRED"
    assert payload["error"]["details"]["skills"]

    confirmed = client.post(
        f"/api/v1/config-versions/{version_id}/publish",
        json={"acknowledge_privileged_skills": True},
        headers=headers,
    )
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["data"]["version"]["status"] == "published"

    # 未知字段一律拒绝（避免「多传一个 true」绕过确认口径）
    rejected = client.post(
        f"/api/v1/config-versions/{version_id}/publish",
        json={"acknowledged": True},
        headers=headers,
    )
    assert rejected.status_code == 400, rejected.text


# ---------------------------------------------------------------------------
# 6. 线协议零变更 + 黄金对照（legacy 内联 vs 绑定内联逐 sha256 相等）
# ---------------------------------------------------------------------------
def test_published_body_is_still_runtime_schema_1_0(app) -> None:
    profile_id = _make_profile(app, "publish-wire")
    _add_artifact(app, profile_id, kind="SOUL", path="SOUL.md", body=SOUL_MD)
    with app.state.session_factory() as db:
        skill, _version = _make_skill(db, "wire-skill")
        _mount(db, profile_id, [{"skill_id": skill.id, "version_mode": "latest"}])
        db.commit()

    version_id = _publish_config(app, _body(profile_id=profile_id))
    with app.state.session_factory() as db:
        stored = json.loads(db.get(ConfigVersion, version_id).body_json)
    # schema_version 仍是 1.0，且整份 body 通过 Runtime 1.0 校验（additionalProperties=false）
    assert stored["schema_version"] == "1.0"
    assert config_service.validate_config_body(stored).valid is True
    profile_schema = RUNTIME_CONFIG_SCHEMA["properties"]["profile"]
    assert "skills" not in profile_schema["properties"]
    assert set(stored["profile"]) <= set(profile_schema["properties"])
    assert "skills" not in stored["profile"]
    # 技能只以 v1.0 既有字段出现
    for doc in stored["profile"]["documents"]:
        assert set(doc) == {"kind", "path", "version", "sha256", "body"}
    for item in stored["profile"]["skill_files"]:
        assert set(item) == {"path", "version", "sha256", "body"}


def test_golden_publish_output_matches_legacy_inline_sha256(app) -> None:
    """回填前 legacy 内联 → 回填 → 发布接入产物：逐 sha256 相等，SOUL/AGENTS 不变。"""
    profile_id = _make_profile(app, "golden")
    _add_artifact(app, profile_id, kind="SOUL", path="SOUL.md", body=SOUL_MD)
    _add_artifact(app, profile_id, kind="AGENTS", path="AGENTS.md", body=AGENTS_MD)
    _add_artifact(app, profile_id, kind="SKILL", path="skills/note/SKILL.md", body=NOTE_MD)
    _add_artifact(
        app, profile_id, kind="SKILL", path="skills/note/scripts/run.py", body=NOTE_SCRIPT
    )
    _add_artifact(app, profile_id, kind="SKILL", path="skills/greet/SKILL.md", body=GREET_MD)

    with app.state.session_factory() as db:
        # v1.1 W2-3：生产代码无 legacy 读分支，期望值由测试侧按 v1.0 语义构造。
        legacy = legacy_inline_expectation(db, profile_id)
        plan = backfill.build_plan(db)
    assert legacy is not None
    assert plan.blocking is False, plan.errors
    outcome = backfill.apply_plan(app.state.session_factory, plan)
    assert outcome["status"] == "committed", outcome

    # 回填后的 Profile 没有任何 legacy SKILL 制品，只能靠绑定解析发布
    with app.state.session_factory() as db:
        template = config_service.create_template(
            db, name=f"tpl-{uuid.uuid4().hex[:8]}", scope_type="global", scope_id="",
            body=_body(profile_id=profile_id), created_by=None,
        )
        config_version = config_service.create_version(
            db, template_id=template.id, body=_body(profile_id=profile_id),
            change_summary="golden", created_by=None,
        )
        assert config_service.validate_version(db, config_version.id).valid is True
        config_version_id = config_version.id
        db.commit()
    # note 含脚本 → 回填后 risk_level=privileged → 必须确认
    with app.state.session_factory() as db:
        with pytest.raises(ApiError) as excinfo:
            config_service.publish_version(
                db, version_id=config_version_id, publisher_id="publisher-1"
            )
        assert excinfo.value.code == config_service.SKILL_PRIVILEGED_ACK_REQUIRED
        db.rollback()
    with app.state.session_factory() as db:
        config_service.publish_version(
            db, version_id=config_version_id, publisher_id="publisher-1",
            acknowledge_privileged_skills=True,
        )
        db.commit()

    profile = _stored_profile(app, config_version_id)
    assert _doc_triples(profile) == _doc_triples(legacy)
    assert _file_pairs(profile) == _file_pairs(legacy)
    soul_agents = [doc for doc in profile["documents"] if doc["kind"] != "SKILL"]
    assert soul_agents == [doc for doc in legacy["documents"] if doc["kind"] != "SKILL"]
    with app.state.session_factory() as db:
        stored = json.loads(db.get(ConfigVersion, config_version_id).body_json)
    assert config_service.validate_config_body(stored).valid is True


# ---------------------------------------------------------------------------
# 6b. W2-minor 清账：校验面错误码（MINOR-2）/ 已发布历史删除守卫（MINOR-3）
# ---------------------------------------------------------------------------
def _draft_config(app, body: dict[str, Any], summary: str = "w2-minor") -> str:
    with app.state.session_factory() as db:
        template = config_service.create_template(
            db, name=f"tpl-{uuid.uuid4().hex[:8]}", scope_type="global", scope_id="",
            body=body, created_by=None,
        )
        version = config_service.create_version(
            db, template_id=template.id, body=body, change_summary=summary, created_by=None
        )
        db.commit()
        return version.id


def test_validate_api_keeps_skill_error_code(client, admin_headers, app) -> None:
    """MINOR-2：``/validate`` 的技能解析失败必须带 ``issues[].code``（与发布期同源）。"""
    profile_id = _make_profile(app, "validate-code")
    with app.state.session_factory() as db:
        skill, published = _make_skill(db, "validate-code-skill")
        _mount(db, profile_id, [{"skill_id": skill.id, "version_mode": "latest"}])
        db.commit()
        skill_id, version_id = skill.id, published.id
        # 挂载要求 latest 能解析；随后下架该版本 → 校验期必须暴露 code
        row = db.get(SkillVersion, version_id)
        row.status = "revoked"
        row.published_at = None
        row.revoked_at = NOW
        db.commit()

    config_version_id = _draft_config(app, _body(profile_id=profile_id))
    response = client.post(
        f"/api/v1/config-versions/{config_version_id}/validate", json={}, headers=admin_headers
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["valid"] is False
    assert [item["code"] for item in data["issues"]] == ["SKILL_NO_PUBLISHED_VERSION"], data
    assert data["issues"][0]["details"]["skill_id"] == skill_id
    # 旧字符串面逐字保留（errors 与 issues.message 一一对应）
    assert data["errors"] == [f"profile: {data['issues'][0]['message']}"]


def test_delete_guard_covers_config_snapshot_reference(client, admin_headers, app) -> None:
    """MINOR-3：即使版本已下架、挂载已解除，配置快照引用也阻止物理删除。"""
    profile_id = _make_profile(app, "snapshot-guard")
    with app.state.session_factory() as db:
        skill, version = _make_skill(db, "snapshot-guard-skill")
        _mount(db, profile_id, [{"skill_id": skill.id, "version_mode": "latest"}])
        db.commit()
        skill_id, version_id = skill.id, version.id

    config_version_id = _publish_config(app, _body(profile_id=profile_id))
    with app.state.session_factory() as db:
        assert len(
            list(db.scalars(select(ConfigSkillSnapshot).where(
                ConfigSkillSnapshot.skill_id == skill_id)))
        ) == 1
        # 下架版本 + 解绑 → 只剩 fa_config_skill_snapshots 引用
        row = db.get(SkillVersion, version_id)
        row.status = "revoked"
        row.published_at = None
        row.revoked_at = NOW
        db.commit()
        _mount(db, profile_id, [])
        db.commit()

    response = client.delete(f"/api/v1/skills/{skill_id}", headers=admin_headers)
    assert response.status_code == 409, response.text
    error = response.json()["error"]
    assert error["code"] == "SKILL_PUBLISHED_IMMUTABLE"
    assert error["details"]["published_versions"] == []
    assert [item["config_version_id"] for item in error["details"]["config_versions"]] == [
        config_version_id
    ]
    # 快照仍在（拒绝而不清库）
    with app.state.session_factory() as db:
        assert db.scalar(
            select(ConfigSkillSnapshot).where(ConfigSkillSnapshot.skill_id == skill_id)
        ) is not None


# ---------------------------------------------------------------------------
# 7. 迁移 0013：单 head / 往返 / 三列可空
# ---------------------------------------------------------------------------
def test_migration_0013_single_head_and_roundtrip(db_url: str) -> None:
    script = ScriptDirectory.from_config(alembic_config(db_url))
    heads = script.get_heads()
    assert len(heads) == 1, heads
    assert "0013_config_skill_ack" in {rev.revision for rev in script.walk_revisions()}

    upgrade(db_url, "head")
    engine = create_db_engine(db_url)
    try:
        columns = {col["name"]: col for col in inspect(engine).get_columns("fa_config_versions")}
    finally:
        engine.dispose()
    for name in ("privileged_ack_by", "privileged_ack_at", "privileged_ack_sha256"):
        assert name in columns
        assert columns[name]["nullable"] is True

    downgrade(db_url, "0012_skill_model")
    engine = create_db_engine(db_url)
    try:
        after = {col["name"] for col in inspect(engine).get_columns("fa_config_versions")}
    finally:
        engine.dispose()
    assert not {"privileged_ack_by", "privileged_ack_at", "privileged_ack_sha256"} & after
    upgrade(db_url, "head")
