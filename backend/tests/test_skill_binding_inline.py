"""v1.1 W1-3：绑定 → 内联解析器 + 黄金对照（legacy 内联 vs 新模型绑定内联逐 sha 相等）。

覆盖卡验收：

1. **黄金对照**（≥3 个样本 Profile：多技能 / 跨 Profile 共享同一 Skill / 含脚本）：
   回填前用 ``profile_inline_service.inline_profile_for_publish`` 捕获 legacy 生效内联
   sha256 清单 → ``skill_backfill_service`` 执行回填（migrate + delete）→ 新解析器
   ``skill_binding_service.resolve_profile_skills`` 产出绑定内联清单 → **逐 sha256 相等**；
   SOUL/AGENTS 内容与顺序不变、legacy SKILL 行已删除；
2. **版本策略**：``follow_published`` 取最新 published 并固化为具体 version_id；
   ``pinned`` 锁定指定已发布版本；
3. **负向 fail-closed**：pinned 指向 draft/revoked/他技能版本、follow_published 但无
   published 版本、技能归档、缺入口文档、文件/版本 manifest sha 不符 —— 错误码明确；
4. **线协议口径**：只发入口文档 + 白名单脚本（非脚本附件不下发），与 legacy 同口径；
5. **merge 纯函数**：SOUL/AGENTS 逐字不动，技能文档以解析结果为准（不叠加 legacy）。
"""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest
from sqlalchemy import func, select

from console.api.errors import ApiError
from console.db.base import create_db_engine, create_session_factory, session_scope
from console.db.models import (
    Profile,
    ProfileArtifact,
    Skill,
    SkillBinding,
    SkillFile,
    SkillVersion,
)
from console.services import profile_inline_service
from console.services import resource_service
from console.services import skill_backfill_service as backfill
from console.services import skill_binding_service as service
from shared.protocols.profile_prompt import assemble_documents, prompt_order_key
from tests.skill_model_testkit import legacy_inline_expectation
from shared.protocols.skill_artifacts import (
    SKILL_FILE_NAME,
    SKILL_SCRIPT_EXTENSIONS,
    sha256_text,
    suffix_of,
)

ROOT = Path(__file__).resolve().parents[1]
EARLY = "2026-01-01T00:00:00Z"
LATER = "2026-02-01T00:00:00Z"

SOUL_MD = "# soul\n\n人格设定。\n"
AGENTS_MD = "# agents\n\n操作规程。\n"
NOTE_MD = "# note\n\n整理笔记用的技能。\n"
NOTE_SCRIPT = "print('note ok')\n"
SUMMARIZE_V1 = "# summarize\n\n摘要 v1。\n"
SUMMARIZE_V2 = "# summarize\n\n摘要 v2（当前生效）。\n"
SUMMARIZE_BETA = "# summarize\n\nBeta 自己的摘要版本。\n"
TRANSLATE_MD = "# translate\n\n翻译用的技能。\n"
GREET_MD = "# greet\n\n打招呼。\n"


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------
@pytest.fixture()
def runtime(migrated_db):
    engine = create_db_engine(migrated_db)
    factory = create_session_factory(engine)
    yield {"url": migrated_db, "engine": engine, "factory": factory}
    engine.dispose()


def _artifact(db, profile, *, kind, path, body, status="published"):
    return resource_service.create_artifact(
        db, profile=profile, kind=kind, path=path, body=body,
        created_by=None, status=status, allow_legacy_skill=kind == "SKILL",
    )


def _make_profile(db, slug: str, name: str | None = None) -> Profile:
    return resource_service.create_profile(
        db, name=name or slug.title(), slug=slug, description="", created_by=None
    )


def seed_golden(factory) -> dict[str, str]:
    """3 个样本 Profile（alice 多技能+脚本 / bob 跨 Profile 共享 note / carol 纯文档技能）。

    注意：这里**刻意不放同名异内容**样本 —— 该冲突会被回填按 ``<name>-p<slug>`` 后缀改名，
    从而改变下发的 ``skills/<name>/`` 路径（设计 §12 K2 已知行为变化），单独由
    ``test_same_name_different_content_renames_path`` 显式断言，不与黄金对照混在一起。
    """
    with session_scope(factory) as db:
        alice = _make_profile(db, "alice")
        bob = _make_profile(db, "bob")
        carol = _make_profile(db, "carol")
        db.flush()
        for profile in (alice, bob, carol):
            _artifact(db, profile, kind="SOUL", path="SOUL.md", body=SOUL_MD)
            _artifact(db, profile, kind="AGENTS", path="AGENTS.md", body=AGENTS_MD)
        # alice：一 Profile 多技能 + 脚本 + 历史版本（v1 不是生效版本）
        _artifact(db, alice, kind="SKILL", path="skills/note/SKILL.md", body=NOTE_MD)
        _artifact(db, alice, kind="SKILL", path="skills/note/scripts/run.py", body=NOTE_SCRIPT)
        old = _artifact(
            db, alice, kind="SKILL", path="skills/summarize/SKILL.md", body=SUMMARIZE_V1
        )
        old.published_at = EARLY
        _artifact(
            db, alice, kind="SKILL", path="skills/summarize/SKILL.md", body=SUMMARIZE_V2
        )
        # bob：note 与 alice 逐字相同（去重 → 同一 Skill 两条绑定）；translate 是另一技能
        _artifact(db, bob, kind="SKILL", path="skills/note/SKILL.md", body=NOTE_MD)
        _artifact(db, bob, kind="SKILL", path="skills/note/scripts/run.py", body=NOTE_SCRIPT)
        _artifact(
            db, bob, kind="SKILL", path="skills/translate/SKILL.md", body=TRANSLATE_MD
        )
        # carol：纯文档技能（无脚本）
        _artifact(db, carol, kind="SKILL", path="skills/greet/SKILL.md", body=GREET_MD)
        db.flush()
        return {"alice": alice.id, "bob": bob.id, "carol": carol.id}


def _inline_profile(db, slug: str) -> dict:
    _, inlined = profile_inline_service.inline_profile_for_publish(
        db, {"profile": {"slug": slug}}
    )
    assert inlined is not None
    return inlined


def _doc_triples(profile: dict) -> list[tuple[str, str, str]]:
    return [
        (doc["kind"], doc["path"], doc["sha256"])
        for doc in sorted(profile["documents"], key=prompt_order_key)
    ]


def _file_pairs(profile: dict) -> list[tuple[str, str]]:
    return [(item["path"], item["sha256"]) for item in profile["skill_files"]]


def _bodies(profile: dict) -> dict[str, str]:
    return {doc["path"]: doc["body"] for doc in profile["documents"]}


def _legacy_skill_rows(db) -> int:
    return int(
        db.scalar(
            select(func.count())
            .select_from(ProfileArtifact)
            .where(ProfileArtifact.kind == "SKILL")
        )
        or 0
    )


# ---------------------------------------------------------------------------
# 新模型行构造（负向/版本策略用例直接落库，精确控制状态）
# ---------------------------------------------------------------------------
def _make_skill(db, name: str, *, status: str = "active", risk_level: str = "read_only") -> Skill:
    skill = Skill(
        id=str(uuid.uuid4()),
        name=name,
        display_name=name,
        description="",
        risk_level=risk_level,
        status=status,
        labels_json="[]",
        owner_id=None,
        created_at=EARLY,
        updated_at=EARLY,
    )
    db.add(skill)
    db.flush()
    return skill


def _make_version(db, skill: Skill, version: int, *, status: str = "published",
                  files: dict[str, str] | None = None) -> SkillVersion:
    contents = files or {SKILL_FILE_NAME: f"# {skill.name}\n\nv{version}\n"}
    rows = [(rel, sha256_text(body), body) for rel, body in contents.items()]
    manifest = backfill.manifest_sha256((rel, digest) for rel, digest, _ in rows)
    record = SkillVersion(
        id=str(uuid.uuid4()),
        skill_id=skill.id,
        version=version,
        status=status,
        entry_rel_path=SKILL_FILE_NAME,
        manifest_sha256=manifest,
        file_count=len(rows),
        total_bytes=sum(len(body.encode("utf-8")) for _, _, body in rows),
        changelog="",
        based_on_version=None,
        created_by=None,
        created_at=LATER,
        published_at=LATER if status == "published" else None,
        revoked_at=LATER if status == "revoked" else None,
    )
    db.add(record)
    db.flush()
    for rel, digest, body in rows:
        db.add(
            SkillFile(
                id=str(uuid.uuid4()),
                skill_version_id=record.id,
                rel_path=rel,
                sha256=digest,
                body=body,
                size_bytes=len(body.encode("utf-8")),
                content_kind="script" if suffix_of(rel) in SKILL_SCRIPT_EXTENSIONS else "doc",
            )
        )
    db.flush()
    return record


def _bind(db, profile: Profile, skill: Skill, *, policy: str = "follow_published",
          pinned: SkillVersion | None = None, priority: int = 100,
          enabled: int = 1) -> SkillBinding:
    binding = SkillBinding(
        id=str(uuid.uuid4()),
        profile_id=profile.id,
        skill_id=skill.id,
        version_policy=policy,
        pinned_version_id=pinned.id if pinned is not None else None,
        priority=priority,
        enabled=enabled,
        created_by=None,
        created_at=EARLY,
        updated_at=EARLY,
    )
    db.add(binding)
    db.flush()
    return binding


def _profile_with_skill(db, slug: str) -> Profile:
    profile = _make_profile(db, slug)
    db.flush()
    return profile


# ---------------------------------------------------------------------------
# 1. 黄金对照
# ---------------------------------------------------------------------------
def test_golden_binding_inline_matches_legacy_sha256(runtime):
    """回填前 legacy 生效内联 vs 回填后绑定解析内联：逐 sha256 相等；SOUL/AGENTS 不变。"""
    ids = seed_golden(runtime["factory"])
    factory = runtime["factory"]

    with session_scope(factory) as db:
        # v1.1 W2-3：生产代码已无 legacy 读分支，期望值由测试侧按 v1.0 语义构造。
        before = {slug: legacy_inline_expectation(db, ids[slug]) for slug in ids}
        plan = backfill.build_plan(db)
    assert plan.blocking is False, plan.errors
    outcome = backfill.apply_plan(factory, plan)
    assert outcome["status"] == "committed", outcome

    with session_scope(factory) as db:
        assert _legacy_skill_rows(db) == 0
        for slug in ids:
            base = _inline_profile(db, slug)  # 回填后只剩 SOUL/AGENTS（legacy SKILL 已删）
            resolved = service.resolve_profile_skills(db, ids[slug])
            merged = service.merge_inlined_profile(base, resolved)

            # 线协议硬证明：documents[] / skill_files[] sha256 清单逐条相等
            assert _doc_triples(merged) == _doc_triples(before[slug]), slug
            assert _file_pairs(merged) == _file_pairs(before[slug]), slug
            assert _bodies(merged) == _bodies(before[slug]), slug
            # 路径集合与顺序也相等（SOUL → AGENTS → skills/<name>/SKILL.md）
            assert [doc["path"] for doc in merged["documents"]] == [
                doc["path"] for doc in before[slug]["documents"]
            ], slug
            # SOUL/AGENTS 逐字 + 相对顺序不变
            soul_agents = [doc for doc in merged["documents"] if doc["kind"] != "SKILL"]
            assert soul_agents == [
                doc for doc in before[slug]["documents"] if doc["kind"] != "SKILL"
            ], slug

        # 跨 Profile 共享同一 Skill：alice/bob 的 note 解析到同一 skill_id / version_id
        alice = service.resolve_profile_skills(db, ids["alice"])
        bob = service.resolve_profile_skills(db, ids["bob"])
        note_alice = next(item for item in alice.skills if item["slug"] == "note")
        note_bob = next(item for item in bob.skills if item["slug"] == "note")
        assert note_alice["skill_id"] == note_bob["skill_id"]
        assert note_alice["version_id"] == note_bob["version_id"]
        # 同名异内容在回填时被映射为独立技能（``-p<slug>`` 后缀）——见独立用例
        assert {item["slug"] for item in alice.skills} == {"note", "summarize"}
        assert {item["slug"] for item in bob.skills} == {"note", "translate"}
        # per-skill manifest 四要素齐备；version 是技能版本（与 legacy artifact version 可不同）
        for summary in (*alice.skills, *bob.skills):
            assert summary["skill_id"] and summary["slug"]
            assert summary["version"] >= 1 and summary["sha256"]
            assert summary["manifest_sha256"]


def test_golden_version_numbers_are_skill_versions_not_artifact_versions(runtime):
    """legacy artifact v2 → 技能 v1（生效集只导入一版）：sha 相等而 version 字段按新模型。"""
    ids = seed_golden(runtime["factory"])
    factory = runtime["factory"]
    with session_scope(factory) as db:
        before = legacy_inline_expectation(db, ids["alice"])
        plan = backfill.build_plan(db)
    backfill.apply_plan(factory, plan)
    with session_scope(factory) as db:
        merged = service.merge_inlined_profile(
            _inline_profile(db, "alice"),
            service.resolve_profile_skills(db, ids["alice"]),
        )
        legacy_doc = next(d for d in before["documents"] if d["path"] == "skills/summarize/SKILL.md")
        new_doc = next(d for d in merged["documents"] if d["path"] == "skills/summarize/SKILL.md")
        assert new_doc["sha256"] == legacy_doc["sha256"]
        assert new_doc["body"] == legacy_doc["body"] == SUMMARIZE_V2
        assert legacy_doc["version"] == 2
        assert new_doc["version"] == 1


def test_same_name_different_content_renames_path(runtime):
    """同名异内容（设计 K2）：回填改名为 ``<name>-p<slug>``，正文 sha 不变但下发路径变了。

    这是 v1.1 唯一一处**已知的线协议可见差异**（技能身份全局唯一 → 撞名必须改名），
    黄金对照因此不混入该样本；本用例把差异钉死在测试里，供 W1-4 审查与升级 runbook 引用。
    """
    factory = runtime["factory"]
    with session_scope(factory) as db:
        alpha = _make_profile(db, "alpha")
        beta = _make_profile(db, "beta")
        db.flush()
        for profile in (alpha, beta):
            _artifact(db, profile, kind="SOUL", path="SOUL.md", body=SOUL_MD)
        _artifact(db, alpha, kind="SKILL", path="skills/summarize/SKILL.md", body=SUMMARIZE_V1)
        _artifact(db, beta, kind="SKILL", path="skills/summarize/SKILL.md", body=SUMMARIZE_BETA)
        db.flush()
        ids = {"alpha": alpha.id, "beta": beta.id}
        before_beta = legacy_inline_expectation(db, ids["beta"])
        plan = backfill.build_plan(db)
    assert plan.blocking is False
    backfill.apply_plan(factory, plan)
    with session_scope(factory) as db:
        merged = service.merge_inlined_profile(
            _inline_profile(db, "beta"),
            service.resolve_profile_skills(db, ids["beta"]),
        )
        legacy = next(
            d for d in before_beta["documents"] if d["path"] == "skills/summarize/SKILL.md"
        )
        new = next(
            d for d in merged["documents"] if d["kind"] == "SKILL"
        )
        # 正文/摘要不变（内容没丢），只有工作区路径因撞名被加后缀
        assert new["body"] == legacy["body"] == SUMMARIZE_BETA
        assert new["sha256"] == legacy["sha256"]
        assert new["path"] == "skills/summarize-pbeta/SKILL.md"
        # 冲突映射在计划里有记录（人工复核清单）
        mapped = [item for item in plan.conflicts if item["source_name"] == "summarize"]
        assert mapped and mapped[0]["mapped_name"] == "summarize-pbeta"
        assert mapped[0]["profile_slug"] == "beta"


def test_resolver_is_read_only(runtime):
    """解析不写库：六表与 legacy 行数在解析前后不变。"""
    factory = runtime["factory"]
    ids = seed_golden(factory)
    counts = lambda db: (  # noqa: E731
        int(db.scalar(select(func.count()).select_from(Skill)) or 0),
        int(db.scalar(select(func.count()).select_from(SkillVersion)) or 0),
        int(db.scalar(select(func.count()).select_from(SkillFile)) or 0),
        int(db.scalar(select(func.count()).select_from(SkillBinding)) or 0),
        _legacy_skill_rows(db),
    )
    with session_scope(factory) as db:
        plan = backfill.build_plan(db)
    backfill.apply_plan(factory, plan)
    with session_scope(factory) as db:
        before = counts(db)
        service.resolve_profile_skills(db, ids["alice"])
        service.resolve_profile_skills(db, ids["bob"])
        assert counts(db) == before


# ---------------------------------------------------------------------------
# 2. 版本策略
# ---------------------------------------------------------------------------
def test_follow_published_picks_latest_and_freezes_version(runtime):
    factory = runtime["factory"]
    with session_scope(factory) as db:
        profile = _profile_with_skill(db, "policy")
        skill = _make_skill(db, "policy-skill")
        v2 = _make_version(db, skill, 2, files={SKILL_FILE_NAME: "# v2\n"})
        _make_version(db, skill, 3, status="draft", files={SKILL_FILE_NAME: "# v3 draft\n"})
        _bind(db, profile, skill, policy="follow_published")

        resolved = service.resolve_profile_skills(db, profile.id)
        assert resolved.skills[0]["version_id"] == v2.id
        assert resolved.documents[0]["sha256"] == sha256_text("# v2\n")
        assert resolved.documents[0]["version"] == 2

        # 新发布 v4 → follow_published 跟随最新（v3 仍是草稿，不参与）
        v4 = _make_version(db, skill, 4, files={SKILL_FILE_NAME: "# v4\n"})
        resolved = service.resolve_profile_skills(db, profile.id)
        assert resolved.skills[0]["version_id"] == v4.id
        assert resolved.documents[0]["body"] == "# v4\n"


def test_pinned_stays_on_requested_published_version(runtime):
    factory = runtime["factory"]
    with session_scope(factory) as db:
        profile = _profile_with_skill(db, "pinned")
        skill = _make_skill(db, "pinned-skill")
        v1 = _make_version(db, skill, 1, files={SKILL_FILE_NAME: "# v1\n"})
        _make_version(db, skill, 2, files={SKILL_FILE_NAME: "# v2\n"})
        _bind(db, profile, skill, policy="pinned", pinned=v1)
        resolved = service.resolve_profile_skills(db, profile.id)
        assert resolved.skills[0]["version_id"] == v1.id
        assert resolved.skills[0]["version_policy"] == "pinned"
        assert resolved.documents[0]["body"] == "# v1\n"


def test_pinned_draft_fails_closed(runtime):
    factory = runtime["factory"]
    with session_scope(factory) as db:
        profile = _profile_with_skill(db, "pinned-draft")
        skill = _make_skill(db, "pinned-draft-skill")
        draft = _make_version(db, skill, 1, status="draft", files={SKILL_FILE_NAME: "# draft\n"})
        _bind(db, profile, skill, policy="pinned", pinned=draft)
        with pytest.raises(ApiError) as excinfo:
            service.resolve_profile_skills(db, profile.id)
        assert excinfo.value.code == service.SKILL_VERSION_NOT_PUBLISHED
        assert excinfo.value.status_code == 409
        assert excinfo.value.details["status"] == "draft"


def test_pinned_revoked_fails_closed(runtime):
    factory = runtime["factory"]
    with session_scope(factory) as db:
        profile = _profile_with_skill(db, "pinned-revoked")
        skill = _make_skill(db, "pinned-revoked-skill")
        revoked = _make_version(
            db, skill, 1, status="revoked", files={SKILL_FILE_NAME: "# revoked\n"}
        )
        _bind(db, profile, skill, policy="pinned", pinned=revoked)
        with pytest.raises(ApiError) as excinfo:
            service.resolve_profile_skills(db, profile.id)
        assert excinfo.value.code == service.SKILL_VERSION_REVOKED
        assert excinfo.value.details["version"] == 1


def test_follow_published_without_published_version_fails_closed(runtime):
    factory = runtime["factory"]
    with session_scope(factory) as db:
        profile = _profile_with_skill(db, "no-published")
        skill = _make_skill(db, "draft-only-skill")
        _make_version(db, skill, 1, status="draft", files={SKILL_FILE_NAME: "# draft\n"})
        _bind(db, profile, skill, policy="follow_published")
        with pytest.raises(ApiError) as excinfo:
            service.resolve_profile_skills(db, profile.id)
        assert excinfo.value.code == service.SKILL_NO_PUBLISHED_VERSION
        assert excinfo.value.status_code == 409
        assert excinfo.value.details["skill_id"] == skill.id


def test_pinned_version_from_other_skill_fails_closed(runtime):
    factory = runtime["factory"]
    with session_scope(factory) as db:
        profile = _profile_with_skill(db, "foreign-pin")
        skill = _make_skill(db, "owner-skill")
        other = _make_skill(db, "other-skill")
        foreign = _make_version(db, other, 1, files={SKILL_FILE_NAME: "# other\n"})
        _bind(db, profile, skill, policy="pinned", pinned=foreign)
        with pytest.raises(ApiError) as excinfo:
            service.resolve_profile_skills(db, profile.id)
        assert excinfo.value.code == service.SKILL_VERSION_NOT_FOUND


def test_archived_skill_fails_closed(runtime):
    factory = runtime["factory"]
    with session_scope(factory) as db:
        profile = _profile_with_skill(db, "archived")
        skill = _make_skill(db, "archived-skill", status="archived")
        _make_version(db, skill, 1, files={SKILL_FILE_NAME: "# archived\n"})
        _bind(db, profile, skill, policy="follow_published")
        with pytest.raises(ApiError) as excinfo:
            service.resolve_profile_skills(db, profile.id)
        assert excinfo.value.code == service.SKILL_ARCHIVED


# ---------------------------------------------------------------------------
# 3. 数据完整性 / 结构 fail-closed
# ---------------------------------------------------------------------------
def test_entry_document_missing_fails_closed(runtime):
    factory = runtime["factory"]
    with session_scope(factory) as db:
        profile = _profile_with_skill(db, "no-entry")
        skill = _make_skill(db, "no-entry-skill")
        _make_version(db, skill, 1, files={"scripts/run.py": "print(1)\n"})
        _bind(db, profile, skill)
        with pytest.raises(ApiError) as excinfo:
            service.resolve_profile_skills(db, profile.id)
        assert excinfo.value.code == service.SKILL_ENTRY_MISSING


def test_skill_file_sha_mismatch_fails_closed(runtime):
    factory = runtime["factory"]
    with session_scope(factory) as db:
        profile = _profile_with_skill(db, "file-sha")
        skill = _make_skill(db, "file-sha-skill")
        version = _make_version(db, skill, 1, files={SKILL_FILE_NAME: "# real body\n"})
        row = db.scalar(
            select(SkillFile).where(SkillFile.skill_version_id == version.id)
        )
        row.sha256 = sha256_text("# tampered\n")
        _bind(db, profile, skill)
        with pytest.raises(ApiError) as excinfo:
            service.resolve_profile_skills(db, profile.id)
        assert excinfo.value.code == service.SKILL_FILE_SHA_MISMATCH
        assert excinfo.value.status_code == 409


def test_manifest_sha_mismatch_fails_closed(runtime):
    factory = runtime["factory"]
    with session_scope(factory) as db:
        profile = _profile_with_skill(db, "manifest-sha")
        skill = _make_skill(db, "manifest-sha-skill")
        version = _make_version(db, skill, 1, files={SKILL_FILE_NAME: "# body\n"})
        version.manifest_sha256 = "0" * 64
        _bind(db, profile, skill)
        with pytest.raises(ApiError) as excinfo:
            service.resolve_profile_skills(db, profile.id)
        assert excinfo.value.code == service.SKILL_MANIFEST_SHA_MISMATCH


def test_version_without_files_fails_closed(runtime):
    factory = runtime["factory"]
    with session_scope(factory) as db:
        profile = _profile_with_skill(db, "no-files")
        skill = _make_skill(db, "no-files-skill")
        db.add(
            SkillVersion(
                id=str(uuid.uuid4()), skill_id=skill.id, version=1, status="published",
                entry_rel_path=SKILL_FILE_NAME, manifest_sha256="0" * 64, file_count=0,
                total_bytes=0, changelog="", based_on_version=None, created_by=None,
                created_at=LATER, published_at=LATER, revoked_at=None,
            )
        )
        db.flush()
        _bind(db, profile, skill)
        with pytest.raises(ApiError) as excinfo:
            service.resolve_profile_skills(db, profile.id)
        assert excinfo.value.code == service.SKILL_VERSION_NO_FILES


# ---------------------------------------------------------------------------
# 4. 线协议口径 / 排序 / 限额
# ---------------------------------------------------------------------------
def test_only_entry_and_whitelisted_scripts_are_inlined(runtime):
    """与 legacy 同口径：入口 SKILL.md 进 documents，白名单脚本进 skill_files，其它附件不下发。"""
    factory = runtime["factory"]
    with session_scope(factory) as db:
        profile = _profile_with_skill(db, "wire")
        skill = _make_skill(db, "wire-skill", risk_level="privileged")
        _make_version(
            db,
            skill,
            1,
            files={
                SKILL_FILE_NAME: "# wire\n",
                "scripts/run.py": "print('ok')\n",
                "notes/readme.md": "# 附件文档（v1.0 线协议不下发）\n",
            },
        )
        _bind(db, profile, skill)
        resolved = service.resolve_profile_skills(db, profile.id)
        assert [doc["path"] for doc in resolved.documents] == ["skills/wire-skill/SKILL.md"]
        assert [item["path"] for item in resolved.skill_files] == [
            "skills/wire-skill/scripts/run.py"
        ]
        assert resolved.skills[0]["file_count"] == 1
        assert resolved.manifest[0] == {
            "kind": "SKILL",
            "path": "skills/wire-skill/SKILL.md",
            "version": 1,
            "sha256": sha256_text("# wire\n"),
        }


def test_disabled_binding_ignored_and_priority_order(runtime):
    factory = runtime["factory"]
    with session_scope(factory) as db:
        profile = _profile_with_skill(db, "order")
        low = _make_skill(db, "z-late")
        high = _make_skill(db, "a-early")
        off = _make_skill(db, "b-off")
        _make_version(db, low, 1, files={SKILL_FILE_NAME: "# late\n"})
        _make_version(db, high, 1, files={SKILL_FILE_NAME: "# early\n"})
        _make_version(db, off, 1, files={SKILL_FILE_NAME: "# off\n"})
        _bind(db, profile, low, priority=300)
        _bind(db, profile, high, priority=10)
        _bind(db, profile, off, priority=20, enabled=0)

        resolved = service.resolve_profile_skills(db, profile.id)
        # per-skill manifest 按 (priority, name) 排序；禁用绑定不参与
        assert [item["slug"] for item in resolved.skills] == ["a-early", "z-late"]
        assert [item["priority"] for item in resolved.skills] == [10, 300]
        # 线协议 documents 仍按 prompt_order_key（kind, path）排序
        assert [doc["path"] for doc in resolved.documents] == [
            "skills/a-early/SKILL.md",
            "skills/z-late/SKILL.md",
        ]


def test_skill_file_limit_fails_closed(runtime, monkeypatch):
    factory = runtime["factory"]
    monkeypatch.setattr(service, "MAX_PROFILE_SKILL_FILES", 1)
    with session_scope(factory) as db:
        profile = _profile_with_skill(db, "too-many")
        first = _make_skill(db, "first-skill")
        second = _make_skill(db, "second-skill")
        _make_version(
            db, first, 1, files={SKILL_FILE_NAME: "# a\n", "scripts/a.py": "print('a')\n"}
        )
        _make_version(
            db, second, 1, files={SKILL_FILE_NAME: "# b\n", "scripts/b.py": "print('b')\n"}
        )
        _bind(db, profile, first)
        _bind(db, profile, second)
        with pytest.raises(ApiError) as excinfo:
            service.resolve_profile_skills(db, profile.id)
        assert excinfo.value.code == "PROFILE_TOO_MANY_SKILL_FILES"


def test_profile_not_found_fails_closed(runtime):
    factory = runtime["factory"]
    with session_scope(factory) as db:
        with pytest.raises(ApiError) as excinfo:
            service.resolve_profile_skills(db, "missing-profile-id")
        assert excinfo.value.code == "PROFILE_NOT_FOUND"


# ---------------------------------------------------------------------------
# 5. merge 纯函数
# ---------------------------------------------------------------------------
def test_merge_preserves_soul_agents_and_replaces_skill_documents(runtime):
    ids = seed_golden(runtime["factory"])
    factory = runtime["factory"]
    with session_scope(factory) as db:
        before = legacy_inline_expectation(db, ids["carol"])
        plan = backfill.build_plan(db)
    backfill.apply_plan(factory, plan)
    with session_scope(factory) as db:
        resolved = service.resolve_profile_skills(db, ids["carol"])
        # 传入一份「带 legacy SKILL 文档」的旧内联：merge 必须以解析结果为准，不叠加
        stale = {
            "profile_id": ids["carol"],
            "profile_slug": "carol",
            "documents": [
                *before["documents"],
                {
                    "kind": "SKILL",
                    "path": "skills/legacy-only/SKILL.md",
                    "version": 9,
                    "sha256": "f" * 64,
                    "body": "# stale\n",
                },
            ],
            "manifest": list(before["manifest"]),
            "skill_files": [{"path": "skills/legacy-only/x.py", "version": 9,
                             "sha256": "e" * 64, "body": "print(1)\n"}],
            "assembled_sha256": "d" * 64,
            "prompt_chars": 1,
            "prompt_limit": 65536,
        }
        merged = service.merge_inlined_profile(stale, resolved)
        skill_paths = [doc["path"] for doc in merged["documents"] if doc["kind"] == "SKILL"]
        assert skill_paths == ["skills/greet/SKILL.md"]
        assert "skills/legacy-only/SKILL.md" not in [
            doc["path"] for doc in merged["documents"]
        ]
        assert merged["skill_files"] == []
        # SOUL/AGENTS 逐字不动且仍在最前（顺序 SOUL → AGENTS → SKILL）
        assert [doc["kind"] for doc in merged["documents"]] == ["SOUL", "AGENTS", "SKILL"]
        # 摘要字段按合并后的内容重算，不是沿用旧值
        assert merged["assembled_sha256"] != "d" * 64
        assert merged["prompt_chars"] == len(assemble_documents({"documents": merged["documents"]}))
        # 入参未被就地修改
        assert len(stale["documents"]) == 4
        assert stale["assembled_sha256"] == "d" * 64
