"""v1.1 W1-1：迁移 0012（Skill 独立化六表）的 schema 级回归。

覆盖三层：
1. **迁移本身**：六表 + 五索引建成、单 head、降级往返后 0011 schema 逐对象复原；
2. **DDL 约束真实生效**：版本状态/时间戳一致性、体积上限、挂载策略、唯一键、
   外键 RESTRICT/CASCADE（防止「约束只写在设计文档里」）；
3. **双方言契约**：同一迁移的 PostgreSQL 分支必须是 JSONB + ``jsonb_typeof``、
   不得出现 SQLite 专属语法（``json_valid`` / ``PRAGMA``）；SQLite 分支保持基线风格。
   本机无 PostgreSQL，PG 分支实跑留待 W3（`01` §9.1 / G5）。
"""

from __future__ import annotations

import importlib.util
import sqlite3
from pathlib import Path
from types import ModuleType

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import inspect

# v1.1 设计 §9.2：本文件断言 0012/0013 的 **SQLite DDL 基线**（sqlite3 逐字节对比）；
# PG 侧表/索引/迁移断言由 tests/test_pg_matrix.py + tests/test_pg_profile.py 覆盖。
pytestmark = pytest.mark.sqlite_only
from sqlalchemy.exc import IntegrityError

from console.db.base import create_db_engine
from tests.conftest import downgrade, upgrade

ROOT = Path(__file__).resolve().parents[1]
MIGRATION_PATH = ROOT / "console" / "migrations" / "versions" / "0012_skill_model.py"

SKILL_TABLES = {
    "fa_skills",
    "fa_skill_versions",
    "fa_skill_files",
    "fa_skill_dependencies",
    "fa_skill_bindings",
    "fa_config_skill_snapshots",
}

SKILL_INDEXES = {
    "idx_skills_status",
    "idx_skill_versions_status",
    "idx_skill_files_version",
    "idx_skill_bindings_profile",
    "idx_config_skill_snapshots_skill",
}

NOW = "2026-11-25T00:00:00Z"


def _migration_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("migration_0012", MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _schema_snapshot(db_path: Path) -> dict[tuple[str, str], str]:
    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(
            "SELECT type, name, sql FROM sqlite_master "
            "WHERE name NOT LIKE 'sqlite_autoindex_%' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    return {(row[0], row[1]): (row[2] or "") for row in rows}


def _tables(db_path: Path) -> set[str]:
    with sqlite3.connect(db_path) as conn:
        return {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
                " AND name NOT LIKE 'sqlite_%' AND name != 'alembic_version'"
            )
        }


def _user_version(db_path: Path) -> int:
    with sqlite3.connect(db_path) as conn:
        return conn.execute("PRAGMA user_version").fetchone()[0]


def _seed(engine) -> None:
    """最小依赖图：user / profile / skill / published version / binding。"""
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO fa_users (id, username, password_hash, created_at, updated_at)"
            f" VALUES ('u-1','u-1','h','{NOW}','{NOW}')"
        )
        conn.exec_driver_sql(
            "INSERT INTO fa_profiles (id, name, slug, created_at, updated_at)"
            f" VALUES ('p-1','p1','p1','{NOW}','{NOW}')"
        )
        conn.exec_driver_sql(
            "INSERT INTO fa_skills (id, name, labels_json, created_at, updated_at)"
            f" VALUES ('s-1','demo-skill','[\"db\"]','{NOW}','{NOW}')"
        )
        conn.exec_driver_sql(
            "INSERT INTO fa_skill_versions (id, skill_id, version, status, created_at,"
            f" published_at, file_count, total_bytes)"
            f" VALUES ('v-1','s-1',1,'published','{NOW}','{NOW}',1,12)"
        )
        conn.exec_driver_sql(
            "INSERT INTO fa_skill_files (id, skill_version_id, rel_path, sha256, body,"
            f" size_bytes, content_kind)"
            f" VALUES ('f-1','v-1','SKILL.md','sha','# demo',12,'doc')"
        )
        conn.exec_driver_sql(
            "INSERT INTO fa_skill_bindings (id, profile_id, skill_id, version_policy,"
            f" priority, enabled, created_at, updated_at)"
            f" VALUES ('b-1','p-1','s-1','follow_published',100,1,'{NOW}','{NOW}')"
        )


def _expect_integrity_error(engine, sql: str) -> None:
    with engine.begin() as conn:
        with pytest.raises(IntegrityError):
            conn.exec_driver_sql(sql)


# ---------------------------------------------------------------------------
# 1. 迁移：建表 / 单 head / 往返
# ---------------------------------------------------------------------------
def test_0012_creates_skill_tables_and_indexes(db_path: Path, db_url: str) -> None:
    upgrade(db_url, "head")
    tables = _tables(db_path)
    assert SKILL_TABLES <= tables
    assert len(tables) == 36  # 30 @0011 + 6
    # head 已到 0014（0013 ack / 0014 备份元数据），user_version 跟随 head（m-4）
    assert _user_version(db_path) == 14

    con = sqlite3.connect(db_path)
    try:
        indexes = {row[0] for row in con.execute(
            "SELECT name FROM sqlite_master WHERE type='index'"
        )}
        assert SKILL_INDEXES <= indexes
        # 0012 只新增对象：既有 25 张基线表仍由 0001 建立（不被本迁移改写）
        artifacts_sql = con.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='fa_profile_artifacts'"
        ).fetchone()[0]
        assert "kind IN ('SOUL','AGENTS','SKILL','USER','MEMORY','OTHER')" in artifacts_sql
    finally:
        con.close()


def test_0012_is_single_head() -> None:
    """单 head 纪律：0012 之后新增的迁移（如 0013 privileged ack）必须串成一条链。"""
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "console" / "migrations"))
    script = ScriptDirectory.from_config(cfg)
    heads = script.get_heads()
    assert len(heads) == 1, heads
    revisions = {rev.revision for rev in script.walk_revisions()}
    # 0012 仍在这条链上（后续迁移只能接在它后面，不得另开分支）
    assert "0012_skill_model" in revisions


def test_0012_downgrade_restores_0011_schema(db_path: Path, db_url: str) -> None:
    upgrade(db_url, "0011_canary_batches")
    before = _schema_snapshot(db_path)

    upgrade(db_url, "head")
    assert SKILL_TABLES <= _tables(db_path)

    downgrade(db_url, "0011_canary_batches")
    after = _schema_snapshot(db_path)
    # 逐对象复原：不多不少、DDL 文本逐字相同（索引与表一起回滚）
    assert set(after) == set(before)
    assert after == before
    assert _user_version(db_path) == 11

    # 再升一次：迁移可重放（升级路径幂等的前提）
    upgrade(db_url, "head")
    assert SKILL_TABLES <= _tables(db_path)
    # head=0014（0013 ack / 0014 备份元数据），user_version 跟随 head（m-4）
    assert _user_version(db_path) == 14


def test_orm_metadata_declares_skill_tables(db_url: str) -> None:
    from console.db import models  # noqa: F401
    from console.db.base import Base

    upgrade(db_url, "head")
    engine = create_db_engine(db_url)
    try:
        inspector = inspect(engine)
        for table in SKILL_TABLES:
            assert table in Base.metadata.tables, table
            db_columns = {col["name"] for col in inspector.get_columns(table)}
            orm_columns = {col.name for col in Base.metadata.tables[table].columns}
            assert db_columns == orm_columns, table
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# 2. DDL 约束真实生效
# ---------------------------------------------------------------------------
def test_skill_version_publish_invariant(db_url: str) -> None:
    """``published`` ⇔ ``published_at IS NOT NULL``；版本号非负且唯一。"""
    upgrade(db_url, "head")
    engine = create_db_engine(db_url)
    try:
        _seed(engine)
        _expect_integrity_error(
            engine,
            "INSERT INTO fa_skill_versions (id, skill_id, version, status, created_at)"
            f" VALUES ('v-2','s-1',2,'published','{NOW}')",
        )
        _expect_integrity_error(
            engine,
            "INSERT INTO fa_skill_versions (id, skill_id, version, status, created_at,"
            f" published_at) VALUES ('v-3','s-1',3,'draft','{NOW}','{NOW}')",
        )
        _expect_integrity_error(
            engine,
            "INSERT INTO fa_skill_versions (id, skill_id, version, status, created_at)"
            f" VALUES ('v-4','s-1',0,'draft','{NOW}')",
        )
        # 同一技能重复版本号
        _expect_integrity_error(
            engine,
            "INSERT INTO fa_skill_versions (id, skill_id, version, status, created_at)"
            f" VALUES ('v-5','s-1',1,'draft','{NOW}')",
        )
        # 正常草稿版本可写入
        with engine.begin() as conn:
            conn.exec_driver_sql(
                "INSERT INTO fa_skill_versions (id, skill_id, version, status, created_at)"
                f" VALUES ('v-6','s-1',2,'draft','{NOW}')"
            )
    finally:
        engine.dispose()


def test_skill_file_limits_and_uniqueness(db_url: str) -> None:
    upgrade(db_url, "head")
    engine = create_db_engine(db_url)
    try:
        _seed(engine)
        # 单文件 ≤256KB
        _expect_integrity_error(
            engine,
            "INSERT INTO fa_skill_files (id, skill_version_id, rel_path, sha256, body,"
            " size_bytes, content_kind) VALUES ('f-big','v-1','scripts/x.py','sha','b',"
            " 262145,'script')",
        )
        # content_kind 白名单
        _expect_integrity_error(
            engine,
            "INSERT INTO fa_skill_files (id, skill_version_id, rel_path, sha256, body,"
            " size_bytes, content_kind) VALUES ('f-kind','v-1','a.md','sha','b',1,'weird')",
        )
        # (skill_version_id, rel_path) 唯一
        _expect_integrity_error(
            engine,
            "INSERT INTO fa_skill_files (id, skill_version_id, rel_path, sha256, body,"
            " size_bytes, content_kind) VALUES ('f-dup','v-1','SKILL.md','sha','b',1,'doc')",
        )
        # 版本文件数 ≤64
        _expect_integrity_error(
            engine,
            "UPDATE fa_skill_versions SET file_count = 65 WHERE id = 'v-1'",
        )
        # 版本总字节 ≤2MiB
        _expect_integrity_error(
            engine,
            "UPDATE fa_skill_versions SET total_bytes = 2097153 WHERE id = 'v-1'",
        )
    finally:
        engine.dispose()


def test_skill_binding_policy_and_uniqueness(db_url: str) -> None:
    upgrade(db_url, "head")
    engine = create_db_engine(db_url)
    try:
        _seed(engine)
        # pinned 必须指定版本（防止「锁定了但没锁到东西」）
        _expect_integrity_error(
            engine,
            "INSERT INTO fa_skill_bindings (id, profile_id, skill_id, version_policy,"
            f" created_at, updated_at) VALUES ('b-2','p-1','s-1','pinned','{NOW}','{NOW}')",
        )
        # 非法策略值
        _expect_integrity_error(
            engine,
            "INSERT INTO fa_skill_bindings (id, profile_id, skill_id, version_policy,"
            f" created_at, updated_at) VALUES ('b-3','p-1','s-1','latest','{NOW}','{NOW}')",
        )
        # 同一 profile 不重复挂载同一技能
        _expect_integrity_error(
            engine,
            "INSERT INTO fa_skill_bindings (id, profile_id, skill_id, version_policy,"
            f" created_at, updated_at) VALUES ('b-4','p-1','s-1','follow_published',"
            f"'{NOW}','{NOW}')",
        )
        # pinned_version_id = NULL + follow_published 是默认形态（跟随最新已发布版）
        with engine.begin() as conn:
            row = conn.exec_driver_sql(
                "SELECT version_policy, pinned_version_id FROM fa_skill_bindings"
                " WHERE id = 'b-1'"
            ).one()
        assert tuple(row) == ("follow_published", None)
    finally:
        engine.dispose()


def test_skill_reference_guard_and_profile_cascade(db_url: str) -> None:
    """技能被挂载时不可删除（RESTRICT）；删除 profile 级联清理挂载。"""
    upgrade(db_url, "head")
    engine = create_db_engine(db_url)
    try:
        _seed(engine)
        _expect_integrity_error(engine, "DELETE FROM fa_skills WHERE id = 's-1'")

        # 版本/文件同样 RESTRICT：已发布内容不因父行被删而丢历史
        _expect_integrity_error(engine, "DELETE FROM fa_skill_versions WHERE id = 'v-1'")

        with engine.begin() as conn:
            conn.exec_driver_sql("DELETE FROM fa_profiles WHERE id = 'p-1'")
        with engine.begin() as conn:
            remaining = conn.exec_driver_sql(
                "SELECT COUNT(*) FROM fa_skill_bindings"
            ).scalar()
        assert remaining == 0
    finally:
        engine.dispose()


def test_skill_metadata_checks(db_url: str) -> None:
    upgrade(db_url, "head")
    engine = create_db_engine(db_url)
    try:
        _seed(engine)
        _expect_integrity_error(
            engine,
            "INSERT INTO fa_skills (id, name, risk_level, created_at, updated_at)"
            f" VALUES ('s-bad','bad-risk','root','{NOW}','{NOW}')",
        )
        _expect_integrity_error(
            engine,
            "INSERT INTO fa_skills (id, name, status, created_at, updated_at)"
            f" VALUES ('s-bad2','bad-status','deleted','{NOW}','{NOW}')",
        )
        # labels_json 必须是合法 JSON（SQLite 侧基线风格）
        _expect_integrity_error(
            engine,
            "INSERT INTO fa_skills (id, name, labels_json, created_at, updated_at)"
            f" VALUES ('s-bad3','bad-labels','not-json','{NOW}','{NOW}')",
        )
        # name 全局唯一
        _expect_integrity_error(
            engine,
            "INSERT INTO fa_skills (id, name, created_at, updated_at)"
            f" VALUES ('s-dup','demo-skill','{NOW}','{NOW}')",
        )
    finally:
        engine.dispose()


def test_skill_dependency_uniqueness(db_url: str) -> None:
    upgrade(db_url, "head")
    engine = create_db_engine(db_url)
    try:
        _seed(engine)
        with engine.begin() as conn:
            conn.exec_driver_sql(
                "INSERT INTO fa_skills (id, name, created_at, updated_at)"
                f" VALUES ('s-2','other-skill','{NOW}','{NOW}')"
            )
            conn.exec_driver_sql(
                "INSERT INTO fa_skill_dependencies (id, skill_version_id,"
                f" depends_on_skill_id, version_constraint, optional)"
                f" VALUES ('d-1','v-1','s-2','>=:1',0)"
            )
        _expect_integrity_error(
            engine,
            "INSERT INTO fa_skill_dependencies (id, skill_version_id,"
            " depends_on_skill_id, version_constraint, optional)"
            " VALUES ('d-2','v-1','s-2','exact:1',0)",
        )
        _expect_integrity_error(
            engine,
            "INSERT INTO fa_skill_dependencies (id, skill_version_id,"
            " depends_on_skill_id, version_constraint, optional)"
            " VALUES ('d-3','v-1','s-1','>=:1',2)",
        )
    finally:
        engine.dispose()


def test_config_skill_snapshot_pk_and_cascade(db_url: str) -> None:
    upgrade(db_url, "head")
    engine = create_db_engine(db_url)
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql(
                "INSERT INTO fa_users (id, username, password_hash, created_at, updated_at)"
                f" VALUES ('u-1','u-1','h','{NOW}','{NOW}')"
            )
            conn.exec_driver_sql(
                "INSERT INTO fa_config_templates (id, name, scope_type, body_json,"
                f" created_at, updated_at) VALUES ('t-1','t1','global','{{}}','{NOW}','{NOW}')"
            )
            conn.exec_driver_sql(
                "INSERT INTO fa_config_versions (id, template_id, version_no, body_json,"
                f" body_sha256, created_at) VALUES ('cv-1','t-1',1,'{{}}','sha','{NOW}')"
            )
            for skill_id in ("s-1", "s-2"):
                conn.exec_driver_sql(
                    "INSERT INTO fa_config_skill_snapshots (config_version_id, skill_id,"
                    " skill_version_id, manifest_sha256, resolved_at)"
                    f" VALUES ('cv-1','{skill_id}','v-1','m','{NOW}')"
                )
        # (config_version_id, skill_id) 是主键：同一配置版本同一技能只能一行
        with engine.begin() as conn:
            with pytest.raises(IntegrityError):
                conn.exec_driver_sql(
                    "INSERT INTO fa_config_skill_snapshots (config_version_id, skill_id,"
                    " skill_version_id, manifest_sha256, resolved_at)"
                    f" VALUES ('cv-1','s-1','v-2','m2','{NOW}')"
                )
        # 配置版本删除 → 快照级联删除
        with engine.begin() as conn:
            conn.exec_driver_sql("DELETE FROM fa_config_versions WHERE id = 'cv-1'")
        with engine.begin() as conn:
            left = conn.exec_driver_sql(
                "SELECT COUNT(*) FROM fa_config_skill_snapshots"
            ).scalar()
        assert left == 0
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# 3. 双方言契约（PG 分支静态断言；实跑留 W3）
# ---------------------------------------------------------------------------
def test_postgresql_branch_uses_jsonb_and_no_sqlite_syntax() -> None:
    module = _migration_module()
    statements = module._ddl_statements("postgresql")
    joined = "\n".join(statements)
    assert "labels_json JSONB NOT NULL DEFAULT '[]'::jsonb" in joined
    assert "jsonb_typeof(labels_json) = 'array'" in joined
    assert "json_valid" not in joined
    assert "PRAGMA" not in joined
    assert "AUTOINCREMENT" not in joined
    # 六表 + 五索引
    assert sum(1 for s in statements if s.startswith("CREATE TABLE")) == 6
    assert sum(1 for s in statements if s.startswith("CREATE INDEX")) == 5


def test_sqlite_branch_keeps_baseline_style() -> None:
    module = _migration_module()
    joined = "\n".join(module._ddl_statements("sqlite"))
    assert "labels_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(labels_json))" in joined
    assert "JSONB" not in joined
    assert "jsonb_typeof" not in joined


def test_downgrade_statements_drop_indexes_before_tables() -> None:
    module = _migration_module()
    statements = module._drop_statements()
    kinds = ["index" if s.startswith("DROP INDEX") else "table" for s in statements]
    assert kinds == ["index"] * 5 + ["table"] * 6
    # 表顺序与建表相反：先删快照/挂载，最后删技能库
    dropped_tables = [s.rsplit(" ", 1)[-1] for s in statements if s.startswith("DROP TABLE")]
    assert dropped_tables[-1] == "fa_skills"
    assert dropped_tables[0] == "fa_config_skill_snapshots"
