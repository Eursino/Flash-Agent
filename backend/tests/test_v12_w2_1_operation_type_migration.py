"""v1.2 F1 W2-1：迁移 0017（``operation_type`` CHECK 增 provision/deprovision）门禁。

四组断言：

1. **静态**：单 head 是 0017（合入 main 后由 0016 顺延，down=``0016_node_docker_tls``）；
   PG 分支只 DROP/ADD CHECK（按定义动态匹配约束名，不写死 PG 自动命名）；
   SQLite 分支是 12 步重建且带着两条既有索引；
2. **冻结链一致**：模块 ``_SQLITE_UPGRADE`` 与 ``scripts/sqlite_upgrade/ddl/
   0017_*.sql``（``--upgrade-source`` 数据面）逐条相同 —— 防止两处 SQLite DDL 漂移；
3. **真实 SQLite 往返**：用 0001 冻结 DDL 建 ``fa_operations`` 等表 → ``upgrade()``
   → provision 可写 / 未知类型被拒 / 行与索引/外键保留 → ``downgrade()`` → provision
   被拒、config_apply 仍可写 → 再 ``upgrade()``；
4. **真实 PG 往返**（``FA_TEST_PG_URL``，隔离 schema）：head 约束放行 provision、
   拒绝未知类型；降到 0015 后 provision 被拒；再升回 head 恢复放行。
"""

from __future__ import annotations

import importlib
import sqlite3
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError

from tests.conftest import PG_ADMIN_URL, downgrade, upgrade

ROOT = Path(__file__).resolve().parents[1]
FROZEN = ROOT / "scripts" / "sqlite_upgrade" / "ddl"
REVISION = "0017_operation_type_provision"

_REFERENCED_TABLES = ("fa_users", "fa_runtimes", "fa_nodes", "fa_operations", "fa_operation_events")


def _module():
    return importlib.import_module(f"console.migrations.versions.{REVISION}")


def _frozen_statements(revision_file: str) -> list[str]:
    raw = (FROZEN / revision_file).read_text(encoding="utf-8")
    statements = []
    for chunk in raw.split("\n-- @@stmt"):
        statement = "\n".join(
            line for line in chunk.splitlines() if not line.lstrip().startswith("-- ")
        ).strip()
        if statement:
            statements.append(statement)
    return statements


# ------------------------------------------------------------------ 静态


def test_single_head_is_0018() -> None:
    from tests.conftest import alembic_config
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(alembic_config("postgresql+psycopg://unused@localhost/x"))
    # v1.3 方案甲（t_b89ab7c1）把 head 从 0017 推进到 0018（灰度流水版本引用 SET NULL +
    # 版本号快照）；0017 的断言（约束按定义匹配、SQLite 重建）在本文件其余用例里保持不变。
    assert script.get_heads() == ["0018_canary_version_snapshot"]


def test_pg_branch_drops_by_definition_and_adds_both_types() -> None:
    module = _module()
    joined = "\n".join(module._PG_UPGRADE)
    # 约束名不写死：迁移建库是 PG 自动命名（fa_operations_operation_type_check），
    # ORM create_all 建库是 ck_fa_operations_type —— 必须按定义匹配。
    assert "pg_get_constraintdef(c.oid) LIKE '%operation_type%'" in joined
    assert "to_regclass('fa_operations')" in joined
    assert "DROP CONSTRAINT %I" in joined
    assert "'provision'" in joined and "'deprovision'" in joined
    for token in ("PRAGMA", "json_valid", "AUTOINCREMENT", " BLOB"):
        assert token not in joined
    downgrade_joined = "\n".join(module._PG_DOWNGRADE)
    assert "'provision'" not in downgrade_joined
    assert "'config_apply'" in downgrade_joined


def test_sqlite_branch_is_rebuild_with_indexes() -> None:
    module = _module()
    joined = "\n".join(module._SQLITE_UPGRADE)
    assert "CREATE TABLE fa_operations__v0017" in joined
    assert "INSERT INTO fa_operations__v0017" in joined
    assert "DROP TABLE fa_operations" in joined
    assert "RENAME TO fa_operations" in joined
    for index in ("idx_operation_status", "idx_operation_runtime"):
        assert index in joined
    assert "PRAGMA" not in joined  # user_version 只在冻结链数据面里写
    assert "'provision'" in joined and "'deprovision'" in joined
    assert "'provision'" not in "\n".join(module._SQLITE_DOWNGRADE)


def test_frozen_chain_matches_module_sqlite_statements() -> None:
    module = _module()
    frozen = _frozen_statements("0017_operation_type_provision.sql")
    assert frozen[-1] == "PRAGMA user_version = 17"
    assert frozen[:-1] == list(module._SQLITE_UPGRADE)


# ------------------------------------------------------------------ 真实 SQLite


@pytest.fixture()
def sqlite_legacy(tmp_path: Path) -> Path:
    """用 0001 冻结 DDL 的**原样语句**建 5 张相关表（v1.0 形状）。"""
    path = tmp_path / "legacy.db"
    chunks = _frozen_statements("0001_initial.sql")
    creates = [
        statement
        for statement in chunks
        if statement.lstrip().upper().startswith("CREATE TABLE")
        and any(f"CREATE TABLE IF NOT EXISTS {name} " in statement for name in _REFERENCED_TABLES)
    ]
    assert len(creates) == len(_REFERENCED_TABLES), creates
    indexes = [
        statement
        for statement in chunks
        if statement.lstrip().upper().startswith("CREATE INDEX")
        and "ON fa_operations" in statement
    ]
    assert len(indexes) == 2

    connection = sqlite3.connect(path)
    try:
        for statement in creates + indexes:
            connection.execute(statement)
        now = "2026-01-01T00:00:00Z"
        connection.execute(
            "INSERT INTO fa_users (id, username, display_name, password_hash, status,"
            " created_at, updated_at) VALUES ('u-1','admin','管理员','x','active',?,?)",
            (now, now),
        )
        connection.execute(
            "INSERT INTO fa_runtimes (id, node_id, name, status, created_at, updated_at)"
            " VALUES ('rt-1', NULL, 'rt-1', 'online', ?, ?)",
            (now, now),
        )
        connection.execute(
            "INSERT INTO fa_operations (id, runtime_id, node_id, operation_type,"
            " idempotency_key, status, phase, requested_by, request_json, result_json,"
            " created_at) VALUES ('op-1','rt-1',NULL,'config_apply','k-1','queued','',"
            " NULL,'{}',NULL,?)",
            (now,),
        )
        connection.execute(
            "INSERT INTO fa_operation_events (id, operation_id, sequence, phase, status,"
            " message, created_at) VALUES ('ev-1','op-1',1,'','queued','',?)",
            (now,),
        )
        connection.commit()
    finally:
        connection.close()
    return path


def _sqlite_run(path: Path, direction: str) -> None:
    module = _module()
    engine = create_engine(f"sqlite:///{path}")
    try:
        with engine.begin() as connection:
            context = MigrationContext.configure(connection)
            with Operations.context(context):
                getattr(module, direction)()
    finally:
        engine.dispose()


def _sqlite_try_insert(path: Path, operation_id: str, operation_type: str) -> None:
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            "INSERT INTO fa_operations (id, runtime_id, node_id, operation_type,"
            " idempotency_key, status, phase, requested_by, request_json, result_json,"
            " created_at) VALUES (?, 'rt-1', NULL, ?, ?, 'queued', '', NULL, '{}', NULL,"
            " '2026-01-01T00:00:00Z')",
            (operation_id, operation_type, f"k-{operation_id}"),
        )
        connection.commit()
    finally:
        connection.close()


def _sqlite_delete(path: Path, operation_id: str) -> None:
    connection = sqlite3.connect(path)
    try:
        connection.execute("DELETE FROM fa_operations WHERE id = ?", (operation_id,))
        connection.commit()
    finally:
        connection.close()


def _sqlite_ops(path: Path) -> list[tuple]:
    connection = sqlite3.connect(path)
    try:
        return connection.execute(
            "SELECT id, operation_type, idempotency_key FROM fa_operations ORDER BY id"
        ).fetchall()
    finally:
        connection.close()


def _sqlite_indexes(path: Path) -> set[str]:
    connection = sqlite3.connect(path)
    try:
        rows = connection.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='fa_operations'"
        ).fetchall()
        return {row[0] for row in rows}
    finally:
        connection.close()


def test_sqlite_upgrade_downgrade_roundtrip(sqlite_legacy: Path) -> None:
    module = _module()
    assert any("'provision'" in statement for statement in module._SQLITE_UPGRADE)

    _sqlite_run(sqlite_legacy, "upgrade")
    assert _sqlite_ops(sqlite_legacy) == [("op-1", "config_apply", "k-1")]
    assert _sqlite_indexes(sqlite_legacy) >= {"idx_operation_status", "idx_operation_runtime"}

    # 升级后：provision 可写，未知类型被 CHECK 拒绝
    _sqlite_try_insert(sqlite_legacy, "op-provision", "provision")
    with pytest.raises(sqlite3.IntegrityError):
        _sqlite_try_insert(sqlite_legacy, "op-bogus", "bogus_type")
    assert _sqlite_ops(sqlite_legacy) == [
        ("op-1", "config_apply", "k-1"),
        ("op-provision", "provision", "k-op-provision"),
    ]

    # 外键（fa_operation_events → fa_operations）仍在且指向重建后的表
    connection = sqlite3.connect(sqlite_legacy)
    try:
        fk_tables = {
            row[2]
            for row in connection.execute("PRAGMA foreign_key_list(fa_operation_events)").fetchall()
        }
        assert fk_tables == {"fa_operations"}
        assert connection.execute("PRAGMA foreign_key_check(fa_operation_events)").fetchall() == []
    finally:
        connection.close()

    # 降级前删掉 provision 行（新类型数据本就无法满足旧 CHECK，属预期行为）
    _sqlite_delete(sqlite_legacy, "op-provision")
    _sqlite_run(sqlite_legacy, "downgrade")
    assert _sqlite_ops(sqlite_legacy) == [("op-1", "config_apply", "k-1")]
    assert _sqlite_indexes(sqlite_legacy) >= {"idx_operation_status", "idx_operation_runtime"}
    with pytest.raises(sqlite3.IntegrityError):
        _sqlite_try_insert(sqlite_legacy, "op-provision-2", "provision")
    _sqlite_try_insert(sqlite_legacy, "op-restart", "restart")

    # 再升级：往返后再次放行 provision，且既有行全在
    _sqlite_run(sqlite_legacy, "upgrade")
    _sqlite_try_insert(sqlite_legacy, "op-provision-3", "provision")
    assert [row[1] for row in _sqlite_ops(sqlite_legacy)] == [
        "config_apply",
        "provision",
        "restart",
    ]


# ------------------------------------------------------------------ 真实 PG


@pytest.mark.pg
def test_pg_upgrade_and_downgrade_check_bounds(db_url: str) -> None:
    if not PG_ADMIN_URL:
        pytest.skip("FA_TEST_PG_URL 未设置")

    upgrade(db_url, "head")
    engine = create_engine(db_url)
    now = "2026-01-01T00:00:00Z"

    def insert(operation_id: str, operation_type: str) -> None:
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO fa_operations (id, runtime_id, node_id, operation_type,"
                    " idempotency_key, status, phase, requested_by, request_json,"
                    " result_json, created_at) VALUES (:id, NULL, NULL, :t, :k, 'queued',"
                    " '', NULL, '{}'::jsonb, NULL, :now)"
                ),
                {"id": operation_id, "t": operation_type, "k": f"k-{operation_id}", "now": now},
            )

    try:
        insert("op-provision", "provision")
        insert("op-deprovision", "deprovision")
        with pytest.raises(IntegrityError):
            insert("op-bogus", "bogus_type")

        with engine.connect() as connection:
            conname = connection.execute(
                text(
                    "SELECT c.conname FROM pg_constraint c WHERE c.conrelid ="
                    " to_regclass('fa_operations') AND c.contype = 'c'"
                    " AND pg_get_constraintdef(c.oid) LIKE '%operation_type%'"
                )
            ).scalars().all()
        assert conname == ["ck_fa_operations_type"], conname

        # 新类型行不满足旧 CHECK，降级前先清掉（迁移降级遇违约数据应显式失败，不静默丢行）
        with engine.begin() as connection:
            connection.execute(
                text("DELETE FROM fa_operations WHERE id IN ('op-provision','op-deprovision')")
            )
        downgrade(db_url, "0015_audit_runtime_id")
        with pytest.raises(IntegrityError):
            insert("op-provision-2", "provision")
        insert("op-restart", "restart")

        upgrade(db_url, "head")
        insert("op-provision-3", "provision")
    finally:
        engine.dispose()
