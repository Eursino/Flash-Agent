"""v1.1 W1-2：legacy SKILL 回填工具（migrate + delete + ``--rollback``）回归。

覆盖卡验收的四步实证（计划 → 实跑 → 幂等重跑 → 回退）与安全/事务语义：

1. **聚合/去重/冲突**：同名同内容跨 Profile → 一个技能两条绑定；同名异内容 →
   ``-p<slug>`` 后缀 + 人工复核清单；一 Profile 多技能；``SKILL.md`` 与脚本分别落
   ``doc`` / ``script``；
2. **D3=立刻删除**：迁移校验通过后 legacy ``kind='SKILL'`` 行全删（含历史版本、
   草稿行），SOUL/AGENTS/USER/MEMORY/OTHER 一行不动；
3. **dry-run 零写入**：数据库行数与快照目录都不变；
4. **幂等**：重复执行「无事可做」；重放 legacy 数据不重复建技能、不误删；
5. **回退**：按快照逐列还原 legacy 行并清理本次新建的技能/版本/文件/绑定；
   回退后再迁移可重放；回退幂等；被后续数据引用时 fail-closed；
6. **事务性**：单 Profile 失败只回滚该 Profile，其余已提交，legacy 行未删；
7. **脏数据口径**：缺 SKILL.md / 非 ``skills/`` 路径在 ``--strict`` 下拒绝、``--lenient``
   下降级并告警；sha256 与正文不一致一律拒绝（不静默「修正」）。
"""

from __future__ import annotations

import importlib.util
import json
import os
import stat
import sys
from pathlib import Path
from types import ModuleType

import pytest
from sqlalchemy import func, select

from console.db.base import create_db_engine, create_session_factory, session_scope, text_order
from console.db.models import (
    ConfigSkillSnapshot,
    Profile,
    ProfileArtifact,
    Skill,
    SkillBinding,
    SkillFile,
    SkillVersion,
)
from console.services import resource_service
from console.services import skill_backfill_service as service
from shared.protocols.skill_artifacts import sha256_text

ROOT = Path(__file__).resolve().parents[1]
EARLY = "2026-01-01T00:00:00Z"

NOTE_MD = "# note\n\n整理笔记用的技能。\n"
NOTE_SCRIPT = "print('note ok')\n"
SUMMARIZE_MD_V1 = "# summarize\n\n摘要 v1。\n"
SUMMARIZE_MD_V2 = "# summarize\n\n摘要 v2（当前生效）。\n"
SUMMARIZE_MD_BETA = "# summarize\n\nBeta 自己的摘要版本。\n"
SOUL_MD = "# soul\n\n人格设定。\n"
AGENTS_MD = "# agents\n\n操作规程。\n"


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
        db,
        profile=profile,
        kind=kind,
        path=path,
        body=body,
        created_by=None,
        status=status,
        allow_legacy_skill=kind == "SKILL",
    )


def _make_profile(db, slug: str, name: str | None = None) -> Profile:
    return resource_service.create_profile(
        db, name=name or slug.title(), slug=slug, description="", created_by=None
    )


def seed_sample(factory) -> dict[str, str]:
    """3 个 Profile 样本库：多技能 + 同名同内容 + 同名异内容 + 历史版本 + SOUL/AGENTS。

    - alpha：``note``（SKILL.md + scripts/run.py）、``summarize``（v1 历史 + v2 生效）；
    - beta：``note`` 与 alpha **逐字相同**（应去重为同一 Skill + 第二条绑定）、
      ``summarize`` 与 alpha **同名异内容**（应映射为 ``summarize-pbeta``）；
    - gamma：只有 SOUL/AGENTS（回填不得触碰）。
    """
    with session_scope(factory) as db:
        alpha = _make_profile(db, "alpha")
        beta = _make_profile(db, "beta")
        gamma = _make_profile(db, "gamma")
        db.flush()
        _artifact(db, alpha, kind="SKILL", path="skills/note/SKILL.md", body=NOTE_MD)
        _artifact(db, alpha, kind="SKILL", path="skills/note/scripts/run.py", body=NOTE_SCRIPT)
        old = _artifact(
            db, alpha, kind="SKILL", path="skills/summarize/SKILL.md", body=SUMMARIZE_MD_V1
        )
        # 历史中间版本：published_at 更早 → 不是生效版本，只随 legacy 行删除
        old.published_at = EARLY
        _artifact(
            db, alpha, kind="SKILL", path="skills/summarize/SKILL.md", body=SUMMARIZE_MD_V2
        )
        _artifact(db, beta, kind="SKILL", path="skills/note/SKILL.md", body=NOTE_MD)
        _artifact(db, beta, kind="SKILL", path="skills/note/scripts/run.py", body=NOTE_SCRIPT)
        _artifact(
            db, beta, kind="SKILL", path="skills/summarize/SKILL.md", body=SUMMARIZE_MD_BETA
        )
        _artifact(db, gamma, kind="SOUL", path="SOUL.md", body=SOUL_MD)
        _artifact(db, gamma, kind="AGENTS", path="AGENTS.md", body=AGENTS_MD)
        _artifact(db, gamma, kind="USER", path="USER.md", body="# user\n\n用户画像。\n")
        _artifact(db, gamma, kind="MEMORY", path="MEMORY.md", body="# memory\n\n长期记忆。\n")
        _artifact(db, gamma, kind="OTHER", path="notes/extra.md", body="# other\n\n备注。\n")
        db.flush()
        return {"alpha": alpha.id, "beta": beta.id, "gamma": gamma.id}


def _snapshot_dir(tmp_path: Path) -> Path:
    return tmp_path / "snapshots"


def _plan(factory, **kwargs) -> service.BackfillPlan:
    with factory() as db:
        return service.build_plan(db, **kwargs)


def _count(factory, model) -> int:
    with factory() as db:
        return int(db.scalar(select(func.count()).select_from(model)) or 0)


def _counts(factory) -> dict[str, int]:
    with factory() as db:
        legacy_skill_rows = int(
            db.scalar(
                select(func.count())
                .select_from(ProfileArtifact)
                .where(ProfileArtifact.kind == "SKILL")
            )
            or 0
        )
    return {
        "skills": _count(factory, Skill),
        "versions": _count(factory, SkillVersion),
        "files": _count(factory, SkillFile),
        "bindings": _count(factory, SkillBinding),
        "legacy_skill_rows": legacy_skill_rows,
    }


def _legacy_rows(factory, kind: str = "SKILL") -> list[dict]:
    with factory() as db:
        rows = db.scalars(
            select(ProfileArtifact)
            .where(ProfileArtifact.kind == kind)
            .order_by(ProfileArtifact.profile_id, ProfileArtifact.path, ProfileArtifact.version)
        ).all()
        return [_row_dict(row) for row in rows]


def _row_dict(row: ProfileArtifact) -> dict:
    return {
        "id": row.id,
        "profile_id": row.profile_id,
        "kind": row.kind,
        "path": row.path,
        "version": row.version,
        "sha256": row.sha256,
        "body": row.body,
        "status": row.status,
        "published_at": row.published_at,
        "created_by": row.created_by,
        "created_at": row.created_at,
    }


def _cli_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "backfill_skill_model_cli", ROOT / "scripts" / "backfill_skill_model.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run_cli(capsys, runtime, tmp_path: Path, *args: str) -> tuple[int, dict]:
    module = _cli_module()
    code = module.main(
        [
            "--database-url",
            runtime["url"],
            "--snapshot-dir",
            str(_snapshot_dir(tmp_path)),
            "--json",
            *args,
        ]
    )
    captured = capsys.readouterr()
    payload = json.loads(captured.out) if captured.out.strip() else {}
    return code, payload


def _apply(runtime, tmp_path: Path, *, snapshot_dir: Path | None = None):
    plan = _plan(runtime["factory"])
    assert not plan.blocking, plan.errors
    created_at = service.utc_now()
    snapshot_path = (snapshot_dir or _snapshot_dir(tmp_path)) / "snapshot.json"
    snapshot = plan.snapshot_payload(database={"dialect": "sqlite"}, created_at=created_at)
    service.write_snapshot(snapshot_path, snapshot)
    result = service.apply_plan(runtime["factory"], plan, begin_write=True)
    return plan, result, snapshot_path, snapshot


# ---------------------------------------------------------------------------
# 1) 计划：聚合 / 去重 / 冲突映射
# ---------------------------------------------------------------------------
def test_plan_aggregates_profiles_dedupes_and_maps_conflicts(runtime, tmp_path):
    seed_sample(runtime["factory"])
    plan = _plan(runtime["factory"])

    assert plan.blocking is False
    stats = plan.stats
    assert stats["profiles_scanned"] == 3
    assert stats["profiles_with_legacy_skills"] == 2  # gamma 只有 SOUL/AGENTS
    assert stats["legacy_skill_rows"] == 7
    assert stats["skills_total"] == 3
    assert sorted(plan.skills) == ["note", "summarize", "summarize-pbeta"]
    # 同名异内容 → 后缀映射，进人工复核清单
    assert len(plan.conflicts) == 1
    conflict = plan.conflicts[0]
    assert conflict["profile_slug"] == "beta"
    assert conflict["source_name"] == "summarize"
    assert conflict["mapped_name"] == "summarize-pbeta"
    assert conflict["incoming_manifest_sha256"] == plan.skills["summarize-pbeta"].published.manifest_sha256
    # 绑定：alpha 2（note + summarize）+ beta 2（note 复用 + summarize-pbeta）
    bindings = [item for profile in plan.profiles for item in profile.bindings]
    assert len(bindings) == 4
    note_bindings = [item for item in bindings if item.skill_name == "note"]
    assert len(note_bindings) == 2
    assert len({item.skill_id for item in note_bindings}) == 1  # 跨 Profile 去重为同一 Skill
    assert {item.profile_slug for item in note_bindings} == {"alpha", "beta"}
    assert all(item.version_policy == "follow_published" for item in bindings)
    assert all(item.pinned_version_id is None for item in bindings)
    # 含脚本 → privileged；纯文档 → read_only
    assert plan.skills["note"].risk_level == "privileged"
    assert plan.skills["summarize"].risk_level == "read_only"
    # 只导入生效版本：alpha 的 summarize 是 v2 内容（历史 v1 不还原成技能版本）
    assert plan.skills["summarize"].published.files[0].body == SUMMARIZE_MD_V2
    assert plan.skills["note"].published.files[1].content_kind == "script"


def test_manifest_sha256_formula_is_golden(runtime):
    seed_sample(runtime["factory"])
    plan = _plan(runtime["factory"])
    note = plan.skills["note"].published
    pairs = [(item.rel_path, item.sha256) for item in note.files]
    assert note.manifest_sha256 == service.manifest_sha256(pairs)
    # 与设计 §4.2 的逐字口径一致：sha256(排序后的 "rel\0sha\n" 串)
    payload = "".join(f"{rel}\0{sha}\n" for rel, sha in sorted(pairs))
    assert note.manifest_sha256 == sha256_text(payload)
    assert pairs == [
        ("SKILL.md", sha256_text(NOTE_MD)),
        ("scripts/run.py", sha256_text(NOTE_SCRIPT)),
    ]


# ---------------------------------------------------------------------------
# 2) dry-run：完整计划 + 零写入
# ---------------------------------------------------------------------------
def test_dry_run_prints_plan_and_writes_nothing(runtime, tmp_path, capsys):
    seed_sample(runtime["factory"])
    before_counts = _counts(runtime["factory"])
    before_rows = _legacy_rows(runtime["factory"])

    code, payload = run_cli(capsys, runtime, tmp_path, "--dry-run")

    assert code == 0
    assert payload["mode"] == "dry-run"
    assert payload["snapshot_path"]                     # 计划里给出快照落点
    assert payload["stats"]["skills_new"] == 3
    assert payload["stats"]["bindings_new"] == 4
    assert payload["stats"]["legacy_skill_rows"] == 7
    assert [item["mapped_name"] for item in payload["conflicts"]] == ["summarize-pbeta"]
    deletion = {
        row["id"] for profile in payload["profiles"] for row in profile["legacy_rows_to_delete"]
    }
    assert deletion == {row["id"] for row in before_rows}   # 待删除清单完整
    assert _counts(runtime["factory"]) == before_counts      # 零写入
    assert not _snapshot_dir(tmp_path).exists()              # 连快照都不落盘


# ---------------------------------------------------------------------------
# 3) 实跑：迁移 + 立即删除 legacy 行
# ---------------------------------------------------------------------------
def test_apply_migrates_then_deletes_legacy_skill_rows(runtime, tmp_path, capsys):
    ids = seed_sample(runtime["factory"])
    before = _legacy_rows(runtime["factory"])
    other_kinds_before = {
        kind: _legacy_rows(runtime["factory"], kind=kind)
        for kind in ("SOUL", "AGENTS", "USER", "MEMORY", "OTHER")
    }

    code, payload = run_cli(capsys, runtime, tmp_path, "--snapshot", str(tmp_path / "snap" / "run.snapshot.json"))

    assert code == 0
    assert payload["status"] == "committed"
    assert payload["result"]["profiles_committed"] == 2

    counts = _counts(runtime["factory"])
    assert counts["skills"] == 3
    assert counts["versions"] == 3
    assert counts["files"] == 4
    assert counts["bindings"] == 4
    # D3=立刻删除：legacy kind='SKILL' 一行不剩，其它 kind 原样
    assert _legacy_rows(runtime["factory"]) == []
    for kind, rows_before in other_kinds_before.items():
        assert _legacy_rows(runtime["factory"], kind=kind) == rows_before
        assert rows_before, f"{kind} 样本缺失"

    with runtime["factory"]() as db:
        note = db.scalar(select(Skill).where(Skill.name == "note"))
        assert note is not None and note.risk_level == "privileged"
        version = db.scalar(
            select(SkillVersion).where(
                SkillVersion.skill_id == note.id, SkillVersion.status == "published"
            )
        )
        files = db.scalars(
            select(SkillFile)
            .where(SkillFile.skill_version_id == version.id)
            # 字节序（PG COLLATE "C" / SQLite BINARY）：与 console.services.skill_service
            # 的文件清单口径一致，避免 PG 默认 locale 把 scripts/ 排到 SKILL.md 前。
            .order_by(text_order(db, SkillFile.rel_path))
        ).all()
        assert [(row.rel_path, row.sha256) for row in files] == [
            ("SKILL.md", sha256_text(NOTE_MD)),
            ("scripts/run.py", sha256_text(NOTE_SCRIPT)),
        ]
        assert version.manifest_sha256 == service.manifest_sha256(
            [(row.rel_path, row.sha256) for row in files]
        )
        assert version.published_at is not None  # published ⇔ published_at
        assert version.file_count == 2
        assert version.total_bytes == sum(len(row.body.encode()) for row in files)

        bindings = db.scalars(
            select(SkillBinding).where(SkillBinding.skill_id == note.id)
        ).all()
        assert {row.profile_id for row in bindings} == {ids["alpha"], ids["beta"]}
        assert all(row.version_policy == "follow_published" for row in bindings)
        assert all(row.pinned_version_id is None for row in bindings)
        assert all(row.enabled == 1 for row in bindings)

        summarize_beta = db.scalar(select(Skill).where(Skill.name == "summarize-pbeta"))
        beta_version = db.scalar(
            select(SkillVersion).where(SkillVersion.skill_id == summarize_beta.id)
        )
        body = db.scalar(
            select(SkillFile.body).where(SkillFile.skill_version_id == beta_version.id)
        )
        assert body == SUMMARIZE_MD_BETA

    # 快照 / 报告落盘
    snapshot_path = Path(payload["snapshot_path"])
    report_path = Path(payload["report_path"])
    assert snapshot_path.exists() and report_path.exists()
    assert stat.S_IMODE(os.stat(snapshot_path).st_mode) == 0o600
    snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
    assert snapshot["snapshot_schema"] == service.SNAPSHOT_SCHEMA
    assert len(snapshot["legacy_rows"]) == len(before)
    assert {row["id"] for row in snapshot["legacy_rows"]} == {row["id"] for row in before}
    assert all(
        set(row) >= {"id", "profile_id", "kind", "path", "version", "sha256", "body",
                     "status", "published_at", "created_by", "created_at"}
        for row in snapshot["legacy_rows"]
    )
    assert len(snapshot["created"]["skills"]) == 3
    assert len(snapshot["created"]["versions"]) == 3
    assert len(snapshot["created"]["files"]) == 4
    assert len(snapshot["created"]["bindings"]) == 4
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["result"]["status"] == "committed"
    assert report["result"]["profiles_committed"] == 2


def test_apply_cli_with_implicit_snapshot_dir(runtime, tmp_path, capsys):
    """不传 --snapshot 时按默认目录（库同级 skill_backfill/）落盘。"""
    seed_sample(runtime["factory"])
    module = _cli_module()
    code = module.main(["--database-url", runtime["url"], "--json", "--dry-run"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["snapshot_path"].endswith(".snapshot.json")
    assert "skill_backfill" in Path(payload["snapshot_path"]).parent.name


# ---------------------------------------------------------------------------
# 4) 幂等
# ---------------------------------------------------------------------------
def test_second_run_is_noop(runtime, tmp_path, capsys):
    seed_sample(runtime["factory"])
    code, first = run_cli(capsys, runtime, tmp_path)
    assert code == 0 and first["status"] == "committed"
    counts_after_first = _counts(runtime["factory"])
    snapshot_files = sorted(_snapshot_dir(tmp_path).glob("*.snapshot.json"))
    assert len(snapshot_files) == 1

    code, second = run_cli(capsys, runtime, tmp_path)

    assert code == 0
    assert second["status"] == "no-op"
    assert _counts(runtime["factory"]) == counts_after_first  # 不重复创建、不误删
    assert sorted(_snapshot_dir(tmp_path).glob("*.snapshot.json")) == snapshot_files


def test_replayed_legacy_rows_reuse_existing_skills(runtime, tmp_path):
    """1.0 备份导入会把 legacy 行写回：重放后仍复用同一 Skill/绑定，不重复创建。"""
    seed_sample(runtime["factory"])
    original_rows = _legacy_rows(runtime["factory"])
    plan, result, _snapshot_path, _snapshot = _apply(runtime, tmp_path)
    assert result["status"] == "committed"
    with runtime["factory"]() as db:
        skills_before = {row.name: row.id for row in db.scalars(select(Skill)).all()}
        bindings_before = {
            (row.profile_id, row.skill_id)
            for row in db.scalars(select(SkillBinding)).all()
        }

    # 逐列重放 legacy 行（模拟 1.0 备份恢复）
    with session_scope(runtime["factory"], write=True) as db:
        for row in original_rows:
            db.add(ProfileArtifact(**row))
        db.flush()

    plan2 = _plan(runtime["factory"])
    assert plan2.blocking is False
    assert plan2.stats["skills_new"] == 0        # 同名同内容全部复用
    assert plan2.stats["bindings_new"] == 0      # 绑定已存在 → 跳过
    result2 = service.apply_plan(runtime["factory"], plan2, begin_write=True)
    assert result2["status"] == "committed"

    with runtime["factory"]() as db:
        assert {row.name: row.id for row in db.scalars(select(Skill)).all()} == skills_before
        assert {
            (row.profile_id, row.skill_id) for row in db.scalars(select(SkillBinding)).all()
        } == bindings_before
    assert _legacy_rows(runtime["factory"]) == []   # 重放的行也被删除


# ---------------------------------------------------------------------------
# 5) 回退
# ---------------------------------------------------------------------------
def test_rollback_restores_legacy_rows_and_cleans_new_model(runtime, tmp_path, capsys):
    seed_sample(runtime["factory"])
    before = _legacy_rows(runtime["factory"])
    code, payload = run_cli(capsys, runtime, tmp_path)
    assert code == 0
    snapshot_path = payload["snapshot_path"]

    code, rollback_payload = run_cli(capsys, runtime, tmp_path, "--rollback", "--snapshot", snapshot_path)

    assert code == 0
    assert rollback_payload["status"] == "restored"
    assert rollback_payload["result"]["legacy_rows_restored"] == len(before)
    assert _counts(runtime["factory"]) == {
        "skills": 0,
        "versions": 0,
        "files": 0,
        "bindings": 0,
        "legacy_skill_rows": len(before),
    }
    assert _legacy_rows(runtime["factory"]) == before          # 逐列完整还原
    restored = _legacy_rows(runtime["factory"])
    assert all(row["sha256"] == sha256_text(row["body"]) for row in restored)

    # 回退后可重放迁移（快照里的 created 行已清理干净）
    plan = _plan(runtime["factory"])
    assert plan.blocking is False
    result = service.apply_plan(runtime["factory"], plan, begin_write=True)
    assert result["status"] == "committed"
    assert _counts(runtime["factory"])["skills"] == 3
    assert _legacy_rows(runtime["factory"]) == []


def test_rollback_is_idempotent(runtime, tmp_path, capsys):
    seed_sample(runtime["factory"])
    code, payload = run_cli(capsys, runtime, tmp_path)
    assert code == 0
    snapshot_path = payload["snapshot_path"]

    code, first = run_cli(capsys, runtime, tmp_path, "--rollback", "--snapshot", snapshot_path)
    assert code == 0
    counts = _counts(runtime["factory"])
    code, second = run_cli(capsys, runtime, tmp_path, "--rollback", "--snapshot", snapshot_path)
    assert code == 0
    assert second["result"]["legacy_rows_restored"] == 0
    assert second["result"]["legacy_rows_already_present"] == counts["legacy_skill_rows"]
    assert second["result"]["skills_removed"] == 0
    assert _counts(runtime["factory"]) == counts


def test_rollback_refuses_when_new_skill_is_referenced(runtime, tmp_path, capsys):
    """新建技能被快照之外的绑定引用时 fail-closed（不级联删别人的数据）。"""
    ids = seed_sample(runtime["factory"])
    code, payload = run_cli(capsys, runtime, tmp_path)
    assert code == 0
    snapshot_path = payload["snapshot_path"]
    with session_scope(runtime["factory"], write=True) as db:
        note = db.scalar(select(Skill).where(Skill.name == "note"))
        rows_before = len(db.scalars(select(ProfileArtifact)).all())
        db.add(
            SkillBinding(
                id="extra-binding",
                profile_id=ids["gamma"],
                skill_id=note.id,
                version_policy="follow_published",
                pinned_version_id=None,
                priority=100,
                enabled=1,
                created_by=None,
                created_at=EARLY,
                updated_at=EARLY,
            )
        )
        db.flush()

    code, refused = run_cli(capsys, runtime, tmp_path, "--rollback", "--snapshot", snapshot_path)

    assert code == 3
    assert refused["error"]["code"] == "ROLLBACK_EXTRA_BINDINGS"
    # 整体未变动：新建技能/版本/绑定仍在，legacy 行仍为 0
    assert _counts(runtime["factory"])["skills"] == 3
    with runtime["factory"]() as db:
        assert len(db.scalars(select(ProfileArtifact)).all()) == rows_before


def test_rollback_requires_snapshot(runtime, tmp_path, capsys):
    seed_sample(runtime["factory"])
    code, payload = run_cli(capsys, runtime, tmp_path, "--rollback")
    assert code == 3
    assert payload["error"]["code"] == "SNAPSHOT_NOT_FOUND"


# ---------------------------------------------------------------------------
# 6) 事务性：单 Profile 失败不影响其余
# ---------------------------------------------------------------------------
def test_profile_failure_rolls_back_only_that_profile(runtime, tmp_path):
    ids = seed_sample(runtime["factory"])
    plan = _plan(runtime["factory"])
    alpha_rows = next(p for p in plan.profiles if p.profile_slug == "alpha").legacy_rows
    beta_rows = next(p for p in plan.profiles if p.profile_slug == "beta").legacy_rows
    created_at = service.utc_now()
    snapshot_path = _snapshot_dir(tmp_path) / "snapshot.json"
    service.write_snapshot(
        snapshot_path,
        plan.snapshot_payload(database={"dialect": "sqlite"}, created_at=created_at),
    )

    def hook(db, profile_plan):  # noqa: ANN001
        if profile_plan.profile_slug == "beta":
            raise service.BackfillError("INJECTED", "模拟 beta 写入失败")

    result = service.apply_plan(runtime["factory"], plan, begin_write=True, hook=hook)

    assert result["status"] == "partial"
    assert result["profiles_committed"] == 1
    assert result["profiles_failed"] == 1
    failed = [item for item in result["profiles"] if item["status"] != "committed"]
    assert failed[0]["profile_slug"] == "beta"
    assert failed[0]["error"]["code"] == "INJECTED"
    # alpha 已提交、legacy 行已删；beta 一条未动（含未删 legacy 行）
    with runtime["factory"]() as db:
        alpha_left = db.scalars(
            select(ProfileArtifact).where(ProfileArtifact.profile_id == ids["alpha"])
        ).all()
        beta_left = db.scalars(
            select(ProfileArtifact).where(ProfileArtifact.profile_id == ids["beta"])
        ).all()
    assert alpha_left == []
    assert len(alpha_rows) == 4
    assert len(beta_left) == len(beta_rows) == 3
    with runtime["factory"]() as db:
        # beta 独有的技能/绑定没有半截落库
        assert db.scalar(select(Skill).where(Skill.name == "summarize-pbeta")) is None
        assert (
            db.scalar(
                select(SkillBinding).where(SkillBinding.profile_id == ids["beta"])
            )
            is None
        )
    # 修好后重跑：只处理 beta（alpha 已无 legacy 行），复用 alpha 建的 note
    plan2 = _plan(runtime["factory"])
    assert [p.profile_slug for p in plan2.profiles] == ["beta"]
    assert plan2.stats["skills_new"] == 1  # 只新建 summarize-pbeta
    result2 = service.apply_plan(runtime["factory"], plan2, begin_write=True)
    assert result2["status"] == "committed"
    assert _counts(runtime["factory"])["skills"] == 3
    assert _legacy_rows(runtime["factory"]) == []   # alpha/beta 的 legacy 行全部删除


# ---------------------------------------------------------------------------
# 7) 草稿 / 脏数据 / 策略
# ---------------------------------------------------------------------------
def test_drafts_are_imported_unpublished_and_do_not_change_online(runtime, tmp_path):
    with session_scope(runtime["factory"]) as db:
        profile = _make_profile(db, "drafty")
        db.flush()
        _artifact(db, profile, kind="SKILL", path="skills/live/SKILL.md", body=NOTE_MD)
        _artifact(db, profile, kind="SKILL", path="skills/live/scripts/run.py", body=NOTE_SCRIPT)
        _artifact(
            db, profile, kind="SKILL", path="skills/live/SKILL.md",
            body="# live\n\n草稿版入口。\n", status="draft",
        )
        # 只有草稿的技能：导入草稿版本但不建绑定
        _artifact(
            db, profile, kind="SKILL", path="skills/draftonly/SKILL.md",
            body="# draftonly\n\n还没发布。\n", status="draft",
        )
        db.flush()

    plan = _plan(runtime["factory"])
    assert plan.blocking is False
    live = plan.skills["live"]
    assert live.published.version == 1 and live.published.status == "published"
    assert [item.version for item in live.drafts] == [2]
    assert live.drafts[0].files[0].body.startswith("# live\n\n草稿版入口")
    draft_only = plan.skills["draftonly"]
    assert draft_only.published is None
    assert [item.version for item in draft_only.drafts] == [1]
    bindings = [item for profile in plan.profiles for item in profile.bindings]
    assert [item.skill_name for item in bindings] == ["live"]   # draftonly 不建绑定

    result = service.apply_plan(runtime["factory"], plan, begin_write=True)
    assert result["status"] == "committed"
    with runtime["factory"]() as db:
        draft_row = db.scalar(
            select(SkillVersion)
            .join(Skill, Skill.id == SkillVersion.skill_id)
            .where(Skill.name == "live", SkillVersion.status == "draft")
        )
        assert draft_row.published_at is None
        assert draft_row.based_on_version == 1
        draft_only_version = db.scalar(
            select(SkillVersion)
            .join(Skill, Skill.id == SkillVersion.skill_id)
            .where(Skill.name == "draftonly")
        )
        assert draft_only_version.status == "draft"
        assert (
            db.scalar(
                select(SkillBinding).where(
                    SkillBinding.skill_id == draft_only_version.skill_id
                )
            )
            is None
        )


def test_missing_entry_doc_strict_then_lenient(runtime, tmp_path, capsys):
    with session_scope(runtime["factory"]) as db:
        profile = _make_profile(db, "broken")
        db.flush()
        _artifact(db, profile, kind="SKILL", path="skills/noentry/scripts/a.py", body="print(1)\n")
        db.flush()

    code, payload = run_cli(capsys, runtime, tmp_path, "--dry-run")
    assert code == 2
    assert payload["blocking"] is True
    assert [item["code"] for item in payload["errors"]] == ["LEGACY_SKILL_MISSING_ENTRY"]

    code, payload = run_cli(capsys, runtime, tmp_path, "--lenient")
    assert code == 0
    assert payload["status"] == "committed"
    with runtime["factory"]() as db:
        version = db.scalar(select(SkillVersion).join(Skill).where(Skill.name == "noentry"))
        entry = db.scalar(
            select(SkillFile).where(
                SkillFile.skill_version_id == version.id,
                SkillFile.rel_path == "SKILL.md",
            )
        )
        assert entry is not None
        assert "回填占位" in entry.body
        assert version.file_count == 2
        assert version.manifest_sha256 == service.manifest_sha256(
            (row.rel_path, row.sha256)
            for row in db.scalars(
                select(SkillFile).where(SkillFile.skill_version_id == version.id)
            ).all()
        )


def test_sha_mismatch_is_rejected(runtime, tmp_path):
    with session_scope(runtime["factory"], write=True) as db:
        profile = _make_profile(db, "tampered")
        db.flush()
        artifact = _artifact(
            db, profile, kind="SKILL", path="skills/x/SKILL.md", body="# x\n\n正文。\n"
        )
        artifact.sha256 = "0" * 64
        db.flush()
    plan = _plan(runtime["factory"])
    assert plan.blocking is True
    assert [item["code"] for item in plan.errors] == ["LEGACY_SKILL_SHA_MISMATCH"]
    # --lenient 不放宽数据完整性错误（否则会写进 sha 与正文不符的文件）
    lenient = _plan(runtime["factory"], strict=False)
    assert lenient.blocking is True
    assert [item["code"] for item in lenient.errors] == ["LEGACY_SKILL_SHA_MISMATCH"]
    with pytest.raises(service.BackfillError) as excinfo:
        service.apply_plan(runtime["factory"], plan, begin_write=True)
    assert excinfo.value.code == "PLAN_NOT_EXECUTABLE"


def test_rollback_rejects_incomplete_snapshot(runtime, tmp_path):
    seed_sample(runtime["factory"])
    plan = _plan(runtime["factory"])
    created_at = service.utc_now()
    path = _snapshot_dir(tmp_path) / "broken.snapshot.json"
    payload = plan.snapshot_payload(database={"dialect": "sqlite"}, created_at=created_at)
    payload["legacy_rows"][0].pop("published_at")   # 少一列 → 无法逐列还原
    service.write_snapshot(path, payload)
    with pytest.raises(service.BackfillError) as excinfo:
        service.rollback(runtime["factory"], service.read_snapshot(path), begin_write=True)
    assert excinfo.value.code == "SNAPSHOT_INCOMPLETE"


def test_unsupported_path_strict_rejects_lenient_warns(runtime, tmp_path, capsys):
    with session_scope(runtime["factory"]) as db:
        profile = _make_profile(db, "legacyjunk")
        db.flush()
        # 历史脏数据：SKILL 制品不在 skills/<name>/ 结构下
        _artifact(db, profile, kind="SKILL", path="SKILL.md", body="# stray\n")
        _artifact(db, profile, kind="SKILL", path="skills/ok/SKILL.md", body="# ok\n")
        db.flush()

    plan = _plan(runtime["factory"])
    assert plan.blocking is True
    assert [item["code"] for item in plan.errors] == ["LEGACY_SKILL_PATH_UNSUPPORTED"]

    code, payload = run_cli(capsys, runtime, tmp_path, "--lenient")
    assert code == 0
    assert any("无法聚合为技能" in item for item in payload["warnings"])
    with runtime["factory"]() as db:
        names = {row.name for row in db.scalars(select(Skill)).all()}
    assert names == {"ok"}                     # 脏行只删除、不聚合
    assert _legacy_rows(runtime["factory"]) == []


def test_pinned_policy_pins_imported_version(runtime, tmp_path):
    seed_sample(runtime["factory"])
    plan = _plan(runtime["factory"], binding_policy="pinned")
    assert plan.blocking is False
    bindings = [item for profile in plan.profiles for item in profile.bindings]
    assert all(item.version_policy == "pinned" for item in bindings)
    assert all(item.pinned_version_id for item in bindings)
    result = service.apply_plan(runtime["factory"], plan, begin_write=True)
    assert result["status"] == "committed"
    with runtime["factory"]() as db:
        for binding in db.scalars(select(SkillBinding)).all():
            version = db.get(SkillVersion, binding.pinned_version_id)
            assert version is not None and version.status == "published"


def test_invalid_policy_rejected(runtime):
    seed_sample(runtime["factory"])
    with pytest.raises(service.BackfillError) as excinfo:
        _plan(runtime["factory"], binding_policy="latest")
    assert excinfo.value.code == "INVALID_BINDING_POLICY"


# ---------------------------------------------------------------------------
# 8) 兼容入口（02 §8 设计名）
# ---------------------------------------------------------------------------
def test_design_name_alias_delegates(runtime, tmp_path):
    seed_sample(runtime["factory"])
    spec = importlib.util.spec_from_file_location(
        "import_legacy_skills_cli", ROOT / "scripts" / "import_legacy_skills.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.main.__module__ == "backfill_skill_model"

    plan = _plan(runtime["factory"])
    assert plan.stats["skills_total"] == 3
