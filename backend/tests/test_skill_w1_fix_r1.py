"""v1.1 W1-fix-R1：pinned 回滚（MAJOR-1）与回滚门禁收敛（MINOR-1..5）的回归。

为什么用**真子进程**跑 CLI：MAJOR-1 的缺陷形态是「未捕获 DB 异常 → ``exit=1`` +
stdout 空 + traceback」，这是**进程级**语义（``module.main()`` 的返回值证不了它），
所以核心用例一律 ``subprocess.run(sys.executable, scripts/backfill_skill_model.py …)``，
断言退出码、stdout JSON 的 ``status`` / ``error.code``。

覆盖：
* MAJOR-1：``--binding-policy pinned`` apply → ``--rollback`` 全流程 exit=0，restored
  逐列 == 基线（0012 的 ``ON DELETE SET NULL`` + ``CHECK`` 组合不再被踩）；
* MAJOR-1 收敛面：回滚期间抛 ``SQLAlchemyError`` → ``exit=3`` + ``ROLLBACK_DB_ERROR``；
* MINOR-3：部分失败 → 重跑 → 回退旧快照 → ``ROLLBACK_MIXED_STATE``（不再留混合态）；
* MINOR-4：只新建版本的运行被依赖引用 → ``ROLLBACK_EXTRA_DEPENDENCIES``（不再裸撞 FK）；
* 同族加固：快照之外的绑定仍 pinned 到本次新建版本 → ``ROLLBACK_VERSION_BOUND``；
* MINOR-1：解析器对每条绑定只调一次 ``_resolved_files``；
* MINOR-2：冲突清单带上被撞存量的 ``existing_skill_id`` / ``existing_manifest_sha256``；
* MINOR-5：``resolve_profile_skills`` 形参显式 ``profile_id``（传 slug 一律 404）。
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from console.db.base import create_db_engine, create_session_factory, session_scope
from console.db.models import (
    Profile,
    ProfileArtifact,
    Skill,
    SkillBinding,
    SkillDependency,
    SkillFile,
    SkillVersion,
)
from console.services import resource_service
from console.services import skill_backfill_service as backfill
from console.services import skill_binding_service as bindings_service
from shared.protocols.skill_artifacts import sha256_text

ROOT = Path(__file__).resolve().parents[1]
EARLY = "2026-01-01T00:00:00Z"

BRIEF_MD = "# brief\n\n写摘要用的技能。\n"
BRIEF_SCRIPT = "print('brief ok')\n"
REPORT_MD = "# report\n\n出报告的技能。\n"
SUMMARIZE_MD = "# summarize\n\nAlpha 的摘要口径。\n"
SUMMARIZE_BETA = "# summarize\n\nBeta 自己的摘要版本。\n"
SOUL_MD = "# soul\n\n人格设定。\n"

ARTIFACT_COLUMNS = (
    "id",
    "profile_id",
    "kind",
    "path",
    "version",
    "sha256",
    "body",
    "status",
    "published_at",
    "created_by",
    "created_at",
)


# ---------------------------------------------------------------------------
# 夹具与工具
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


def seed(factory) -> dict[str, str]:
    """alpha：brief（含脚本）+ summarize；beta：brief 同内容（去重）+ summarize 异内容（冲突）；
    gamma：只有 SOUL（无 legacy SKILL 行，用于「快照外引用」场景）。"""
    with session_scope(factory) as db:
        alpha = resource_service.create_profile(
            db, name="Alpha", slug="alpha", description="", created_by=None
        )
        beta = resource_service.create_profile(
            db, name="Beta", slug="beta", description="", created_by=None
        )
        gamma = resource_service.create_profile(
            db, name="Gamma", slug="gamma", description="", created_by=None
        )
        db.flush()
        for profile, kind, path, body in (
            (alpha, "SKILL", "skills/brief/SKILL.md", BRIEF_MD),
            (alpha, "SKILL", "skills/brief/scripts/run.py", BRIEF_SCRIPT),
            (alpha, "SKILL", "skills/summarize/SKILL.md", SUMMARIZE_MD),
            (beta, "SKILL", "skills/brief/SKILL.md", BRIEF_MD),
            (beta, "SKILL", "skills/summarize/SKILL.md", SUMMARIZE_BETA),
            (gamma, "SOUL", "SOUL.md", SOUL_MD),
        ):
            _artifact(db, profile, kind=kind, path=path, body=body)
        db.flush()
        return {"alpha": alpha.id, "beta": beta.id, "gamma": gamma.id}


def baseline_rows(factory) -> list[dict]:
    with factory() as db:
        rows = db.scalars(
            select(ProfileArtifact)
            .where(ProfileArtifact.kind == "SKILL")
            .order_by(ProfileArtifact.profile_id, ProfileArtifact.path, ProfileArtifact.version)
        ).all()
        return [{column: getattr(row, column) for column in ARTIFACT_COLUMNS} for row in rows]


def new_model_counts(factory) -> dict[str, int]:
    from sqlalchemy import func

    with factory() as db:
        return {
            model.__tablename__: int(db.scalar(select(func.count()).select_from(model)) or 0)
            for model in (Skill, SkillVersion, SkillFile, SkillBinding, SkillDependency)
        }


def cli_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "backfill_skill_model_cli_fix_r1", ROOT / "scripts" / "backfill_skill_model.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run_cli(runtime, tmp_path: Path, *args: str) -> tuple[subprocess.CompletedProcess[str], dict]:
    """真子进程跑 CLI（``--json``），返回 ``(proc, payload)``。"""
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "backfill_skill_model.py"),
            "--database-url",
            runtime["url"],
            "--snapshot-dir",
            str(tmp_path / "snapshots"),
            "--json",
            *args,
        ],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )
    payload = json.loads(proc.stdout) if proc.stdout.strip() else {}
    return proc, payload


# ---------------------------------------------------------------------------
# MAJOR-1：pinned apply → rollback 全流程（子进程）
# ---------------------------------------------------------------------------
def test_pinned_cli_apply_then_rollback_restores_every_column(runtime, tmp_path):
    seed(runtime["factory"])
    baseline = baseline_rows(runtime["factory"])

    proc, applied = run_cli(runtime, tmp_path, "--binding-policy", "pinned")

    assert proc.returncode == 0, proc.stderr
    assert applied["status"] == "committed"
    snapshot_path = Path(applied["snapshot_path"])
    assert snapshot_path.exists()
    with runtime["factory"]() as db:
        pinned = db.scalars(select(SkillBinding)).all()
    assert pinned and all(row.version_policy == "pinned" for row in pinned)
    assert all(row.pinned_version_id for row in pinned)

    # 旧实现（先删 versions）在这里抛 IntegrityError：exit=1、stdout 空、什么都还原不了。
    proc, rolled = run_cli(runtime, tmp_path, "--rollback", "--snapshot", str(snapshot_path))

    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip(), "回滚必须输出 JSON 载荷"
    assert rolled["status"] == "restored"
    assert rolled["result"]["legacy_rows_restored"] == len(baseline)
    assert rolled["result"]["bindings_removed"] == len(pinned)
    snapshot_payload = json.loads(snapshot_path.read_text(encoding="utf-8"))
    assert rolled["result"]["versions_removed"] == len(snapshot_payload["created"]["versions"])
    assert rolled["result"]["skills_removed"] == len(snapshot_payload["created"]["skills"])
    assert rolled["result"]["files_removed"] == len(snapshot_payload["created"]["files"])
    # 逐列 == 基线（含 published_at/created_by/created_at）
    assert baseline_rows(runtime["factory"]) == baseline
    counts = new_model_counts(runtime["factory"])
    assert counts == {
        "fa_skills": 0,
        "fa_skill_versions": 0,
        "fa_skill_files": 0,
        "fa_skill_bindings": 0,
        "fa_skill_dependencies": 0,
    }


def test_pinned_cli_rollback_is_idempotent(runtime, tmp_path):
    """pinned 场景也不能破坏既有幂等语义（第二次回滚 0 还原、0 删除）。"""
    seed(runtime["factory"])
    _, applied = run_cli(runtime, tmp_path, "--binding-policy", "pinned")
    snapshot_path = applied["snapshot_path"]

    first_proc, _ = run_cli(runtime, tmp_path, "--rollback", "--snapshot", snapshot_path)
    before = baseline_rows(runtime["factory"])
    second_proc, second = run_cli(runtime, tmp_path, "--rollback", "--snapshot", snapshot_path)

    assert first_proc.returncode == 0 and second_proc.returncode == 0, second_proc.stderr
    assert second["result"]["legacy_rows_restored"] == 0
    assert second["result"]["legacy_rows_already_present"] == len(before)
    assert baseline_rows(runtime["factory"]) == before


# ---------------------------------------------------------------------------
# MAJOR-1 收敛面：DB 异常 → exit=3 + ROLLBACK_DB_ERROR（JSON）
# ---------------------------------------------------------------------------
def test_rollback_db_error_is_converted_to_exit3_json(runtime, tmp_path, monkeypatch, capsys):
    """回滚期间的 ``SQLAlchemyError`` 必须收敛（不是 traceback → exit=1）。"""
    seed(runtime["factory"])
    _, applied = run_cli(runtime, tmp_path)
    snapshot_path = applied["snapshot_path"]
    counts_before = new_model_counts(runtime["factory"])

    module = cli_module()

    def boom(*_args, **_kwargs):  # noqa: ANN002, ANN003
        raise IntegrityError(
            "DELETE FROM fa_skill_bindings", {}, Exception("CHECK constraint failed")
        )

    monkeypatch.setattr(module.service, "rollback", boom)
    code = module.main(
        [
            "--database-url",
            runtime["url"],
            "--snapshot",
            snapshot_path,
            "--rollback",
            "--json",
        ]
    )
    payload = json.loads(capsys.readouterr().out)

    assert code == 3                                  # 不是 1（「部分 Profile 失败」语义）
    assert payload["status"] == "refused"
    assert payload["error"]["code"] == "ROLLBACK_DB_ERROR"
    assert payload["error"]["details"]["exception"] == "IntegrityError"
    assert counts_before == new_model_counts(runtime["factory"])   # 探针未改库


# ---------------------------------------------------------------------------
# MINOR-3：新旧模型混合态 fail-closed（子进程回滚旧快照）
# ---------------------------------------------------------------------------
def test_rollback_refuses_mixed_state_after_partial_then_rerun(runtime, tmp_path):
    ids = seed(runtime["factory"])
    with runtime["factory"]() as db:
        plan = backfill.build_plan(db)
    snapshot_path = tmp_path / "snapshots" / "run1.snapshot.json"
    snapshot = plan.snapshot_payload(database={"dialect": "sqlite"}, created_at=backfill.utc_now())
    backfill.write_snapshot(snapshot_path, snapshot)

    def hook(_db, profile_plan):  # noqa: ANN001
        if profile_plan.profile_slug == "beta":
            raise backfill.BackfillError("INJECTED", "模拟 beta 写入失败")

    partial = backfill.apply_plan(runtime["factory"], plan, begin_write=True, hook=hook)
    assert partial["status"] == "partial"
    proc, rerun = run_cli(runtime, tmp_path)              # 重跑：只处理 beta
    assert proc.returncode == 0 and rerun["status"] == "committed"
    counts_after_rerun = new_model_counts(runtime["factory"])
    assert counts_after_rerun["fa_skill_bindings"] >= 2

    proc, refused = run_cli(runtime, tmp_path, "--rollback", "--snapshot", str(snapshot_path))

    assert proc.returncode == 3
    assert refused["status"] == "refused"
    assert refused["error"]["code"] == "ROLLBACK_MIXED_STATE"
    details = refused["error"]["details"]
    assert details["profile_id"] in {ids["alpha"], ids["beta"]}
    assert details["bindings"]                      # 快照之外的重跑绑定
    assert details["skills"]                        # 诊断用：涉及的技能名
    # fail-closed：库内零变动（legacy 行仍未还原、重跑新建行仍在）
    assert new_model_counts(runtime["factory"]) == counts_after_rerun
    assert baseline_rows(runtime["factory"]) == []


# ---------------------------------------------------------------------------
# MINOR-4：只新建版本的运行也做引用检查（不再裸撞 FK RESTRICT）
# ---------------------------------------------------------------------------
def test_rollback_refuses_version_dependency_when_only_versions_created(runtime, tmp_path):
    seed(runtime["factory"])
    first_proc, first = run_cli(runtime, tmp_path)
    assert first_proc.returncode == 0 and first["status"] == "committed"

    # 给存量技能补一条草稿 legacy 行 → 第二次运行只新建版本、不新建技能
    with session_scope(runtime["factory"], write=True) as db:
        alpha = db.scalar(select(Profile).where(Profile.slug == "alpha"))
        _artifact(
            db,
            alpha,
            kind="SKILL",
            path="skills/brief/SKILL.md",
            body="# brief\n\n草稿版。\n",
            status="draft",
        )
        db.flush()
    second_proc, second = run_cli(runtime, tmp_path)
    assert second_proc.returncode == 0 and second["status"] == "committed"
    assert second["stats"]["skills_new"] == 0          # 只新建版本
    assert second["stats"]["skill_versions_new"] == 1

    with session_scope(runtime["factory"], write=True) as db:
        brief = db.scalar(select(Skill).where(Skill.name == "brief"))
        draft = db.scalar(
            select(SkillVersion).where(
                SkillVersion.skill_id == brief.id, SkillVersion.status == "draft"
            )
        )
        assert draft is not None
        db.add(
            SkillDependency(
                id="dep-fix-r1",
                skill_version_id=draft.id,
                depends_on_skill_id=brief.id,
                version_constraint=">=1",
                optional=0,
            )
        )
        db.flush()

    counts_before = new_model_counts(runtime["factory"])
    proc, refused = run_cli(runtime, tmp_path, "--rollback", "--snapshot", second["snapshot_path"])

    # 旧实现：``if not skill_ids: return`` 提前返回 → 删版本直撞 FK RESTRICT（exit=1）
    assert proc.returncode == 3
    assert refused["status"] == "refused"
    assert refused["error"]["code"] == "ROLLBACK_EXTRA_DEPENDENCIES"
    assert new_model_counts(runtime["factory"]) == counts_before


def test_rollback_refuses_version_still_pinned_outside_snapshot(runtime, tmp_path):
    """快照之外的绑定 pinned 到本次新建版本 → ROLLBACK_VERSION_BOUND（同 MAJOR-1 一族）。"""
    ids = seed(runtime["factory"])
    proc, applied = run_cli(runtime, tmp_path)
    assert proc.returncode == 0
    with session_scope(runtime["factory"], write=True) as db:
        brief = db.scalar(select(Skill).where(Skill.name == "brief"))
        version = db.scalar(
            select(SkillVersion).where(
                SkillVersion.skill_id == brief.id, SkillVersion.status == "published"
            )
        )
        db.add(
            SkillBinding(
                id="extra-pinned",
                profile_id=ids["gamma"],
                skill_id=brief.id,
                version_policy="pinned",
                pinned_version_id=version.id,
                priority=100,
                enabled=1,
                created_by=None,
                created_at=EARLY,
                updated_at=EARLY,
            )
        )
        db.flush()

    counts_before = new_model_counts(runtime["factory"])
    proc, refused = run_cli(runtime, tmp_path, "--rollback", "--snapshot", applied["snapshot_path"])

    assert proc.returncode == 3
    assert refused["error"]["code"] == "ROLLBACK_VERSION_BOUND"
    assert refused["error"]["details"]["bindings"] == ["extra-pinned"]
    assert new_model_counts(runtime["factory"]) == counts_before


# ---------------------------------------------------------------------------
# MINOR-1：解析器对每条绑定只解析一次文件集
# ---------------------------------------------------------------------------
def test_resolver_calls_resolved_files_once_per_binding(runtime, monkeypatch):
    ids = seed(runtime["factory"])
    backfill.apply_plan(runtime["factory"], _plan(runtime), begin_write=True)
    calls: list[str] = []
    real = bindings_service._resolved_files

    def spy(skill, version, rows):  # noqa: ANN001
        calls.append(skill.name)
        return real(skill, version, rows)

    monkeypatch.setattr(bindings_service, "_resolved_files", spy)
    with runtime["factory"]() as db:
        enabled = len(
            db.scalars(
                select(SkillBinding).where(
                    SkillBinding.profile_id == ids["alpha"], SkillBinding.enabled == 1
                )
            ).all()
        )
        resolved = bindings_service.resolve_profile_skills(db, ids["alpha"])

    assert enabled == 2                                  # brief + summarize
    assert sorted(calls) == ["brief", "summarize"]       # 每条绑定恰好一次
    assert len(resolved.documents) == enabled


# ---------------------------------------------------------------------------
# MINOR-2：冲突清单带上被撞存量的 skill_id / manifest
# ---------------------------------------------------------------------------
def test_conflicts_record_collided_existing_manifest(runtime):
    """同名异内容冲突必须带上「被撞的存量技能」id + manifest（旧实现为 None）。"""
    seed(runtime["factory"])
    with runtime["factory"]() as db:
        plan = backfill.build_plan(db)
    # 本样本有两处同名异内容：brief（beta 少一个脚本文件）、summarize（正文不同）
    conflicts = {item["source_name"]: item for item in plan.conflicts}
    assert set(conflicts) == {"brief", "summarize"}
    for source_name, mapped in (("brief", "brief-pbeta"), ("summarize", "summarize-pbeta")):
        conflict = conflicts[source_name]
        collided = plan.skills[source_name]            # 先入索引的同名技能
        assert conflict["mapped_name"] == mapped
        assert conflict["existing_skill_id"] == collided.id
        assert conflict["existing_manifest_sha256"] == collided.published.manifest_sha256
        assert conflict["existing_manifest_sha256"]    # 旧实现这里是 None
        incoming = plan.skills[f"{source_name}-pbeta"].published.manifest_sha256
        assert conflict["incoming_manifest_sha256"] == incoming
        assert conflict["incoming_manifest_sha256"] != conflict["existing_manifest_sha256"]
        assert conflict["reason"].startswith("同名异内容")


# ---------------------------------------------------------------------------
# MINOR-5：resolve_profile_skills 形参口径（profile_id，不是 slug）
# ---------------------------------------------------------------------------
def test_resolve_profile_skills_takes_profile_id_not_slug(runtime):
    import inspect

    from console.api.errors import ApiError

    signature = inspect.signature(bindings_service.resolve_profile_skills)
    assert list(signature.parameters) == ["db", "profile_id"]

    seed(runtime["factory"])
    with runtime["factory"]() as db:
        with pytest.raises(ApiError) as excinfo:
            bindings_service.resolve_profile_skills(db, "alpha")
        assert excinfo.value.code == "PROFILE_NOT_FOUND"
        assert excinfo.value.status_code == 404
        assert excinfo.value.details["profile_id"] == "alpha"


def _plan(runtime):  # noqa: ANN001 - 小工具：读事务里建计划
    with runtime["factory"]() as db:
        return backfill.build_plan(db)
