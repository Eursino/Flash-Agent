"""B-01 验收：迁移 0001 建 25 张基线表、升级/降级、PRAGMA、与 DDL 基线一致。"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

import pytest

# v1.1 设计 §9.2：本文件断言 SQLite 专有语义（文件库/WAL/写闸/PRAGMA/DDL 基线），
# PG 全量矩阵用 -m "not sqlite_only" 排除；随 SQLite 路径退役（W4）整块删除。
pytestmark = pytest.mark.sqlite_only
from sqlalchemy import inspect

# v1.1 W3-7：写闸/PRAGMA/忙等预算都是 SQLite 方言符号，已从 ``console.db.base``
# （方言中立门面）移出；本文件本来就是 sqlite_only 回归套件。
from console.db.dialect.sqlite import (
    DRIVER_BUSY_TIMEOUT_MAX_MS,
    DRIVER_BUSY_TIMEOUT_MS,
    LOCK_RETRY_TOTAL_SECONDS,
    create_db_engine,
    read_pragmas,
    sqlite_busy_timeout_ms,
    write_gate_timeout_ms,
)
from tests.conftest import downgrade, upgrade

ROOT = Path(__file__).resolve().parents[1]
BASELINE_SQL = ROOT / "docs" / "schema_baseline_v1.sql"

EXPECTED_TABLES = {
    "fa_users", "fa_roles", "fa_user_roles", "fa_nodes", "fa_config_templates",
    "fa_config_versions", "fa_runtimes", "fa_runtime_groups", "fa_runtime_group_members",
    "fa_enrollment_tokens", "fa_device_credentials", "fa_secrets", "fa_secret_bindings",
    "fa_provider_presets", "fa_profiles", "fa_profile_artifacts", "fa_mcp_servers",
    "fa_channels", "fa_config_assignments", "fa_operations", "fa_operation_events",
    "fa_test_runs", "fa_metric_samples", "fa_audit_events", "fa_backups",
}


def _tables(db_file: Path) -> set[str]:
    with sqlite3.connect(db_file) as conn:
        return {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%' AND name != 'alembic_version'"
            )
        }


def _normalize(sql: str) -> str:
    text = re.sub(r"\s+", " ", sql.strip()).lower()
    text = text.replace("if not exists ", "")
    return text.rstrip(" ;")


def _schema(db_file: Path) -> dict[tuple[str, str], str]:
    with sqlite3.connect(db_file) as conn:
        rows = conn.execute(
            "SELECT type, name, sql FROM sqlite_master "
            "WHERE name NOT LIKE 'sqlite_autoindex_%' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    return {(row[0], row[1]): _normalize(row[2] or "") for row in rows}


def test_migration_0001_creates_25_baseline_tables(db_path: Path, db_url: str) -> None:
    upgrade(db_url, "0001_initial")
    tables = _tables(db_path)
    assert len(tables) == 25, sorted(tables)
    assert tables == EXPECTED_TABLES
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 1


def test_head_adds_user_sessions_table(db_path: Path, db_url: str) -> None:
    upgrade(db_url, "head")
    tables = _tables(db_path)
    assert len(tables) == 36
    assert "fa_user_sessions" in tables
    assert "fa_control_messages" in tables
    assert "fa_canary_releases" in tables
    # SEC-007：高风险操作二次确认凭据表
    assert "fa_confirmations" in tables
    # CM-006：Runtime 标签表
    assert "fa_runtime_tags" in tables
    # v1.1 W1-1：Skill 独立化六表（0012）
    assert {
        "fa_skills", "fa_skill_versions", "fa_skill_files",
        "fa_skill_dependencies", "fa_skill_bindings", "fa_config_skill_snapshots",
    } <= tables
    with sqlite3.connect(db_path) as conn:
        # 0006 通道归属、0007 二次确认、0008 Runtime 标签、0009 标签表达式索引、
        # 0010 配置重试账本 + 组件健康、0011 灰度批次、0012 Skill 六表、
        # 0013 privileged ack 列、0014 备份元数据列；user_version 跟随 head（m-4：14）。
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 14
        assignment_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(fa_config_assignments)")
        }
        # AUD-005 审查 R1 / MAJOR-1：按期望版本记的应用失败次数（退避 + 上限）
        assert {"apply_attempts", "apply_attempts_version_id"} <= assignment_columns
        runtime_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(fa_runtimes)")
        }
        # AUD-005 审查 R1 / MINOR-2：最近一次心跳的组件健康
        assert "health_components_json" in runtime_columns


def test_migration_0011_adds_canary_batches(db_path: Path, db_url: str) -> None:
    """0011：batch_size / batches_json / idempotency_key + 幂等部分唯一索引。

    存量行回填 1 / [] / ''（不伪造历史批次、不伪造幂等键）。
    """
    upgrade(db_url, "0008_runtime_tags")
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO fa_canary_releases (id, group_id, config_version_id, status, phase,"
            " members_json, results_json, created_at, updated_at) VALUES"
            " ('c-1', 'g-1', 'v-1', 'pending', 'pilot', '[]', '{}',"
            " '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
        )
        conn.commit()
    upgrade(db_url, "head")
    with sqlite3.connect(db_path) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(fa_canary_releases)")}
        assert {"batch_size", "batches_json", "idempotency_key"} <= columns
        assert conn.execute(
            "SELECT batch_size, batches_json, idempotency_key"
            " FROM fa_canary_releases WHERE id = 'c-1'"
        ).fetchone() == (1, "[]", "")
        indexes = {row[1] for row in conn.execute("PRAGMA index_list(fa_canary_releases)")}
        assert "uq_canary_idempotency" in indexes
        # head 已推进到 0014（0012 Skill 六表 → 0013 ack → 0014 备份元数据），
        # user_version 跟随 head（m-4 口径：head 号 == user_version）
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 14
        # 空键不参与唯一约束：存量行不会互相冲突
        conn.execute(
            "INSERT INTO fa_canary_releases (id, group_id, config_version_id, status, phase,"
            " members_json, results_json, created_at, updated_at) VALUES"
            " ('c-2', 'g-1', 'v-1', 'pending', 'pilot', '[]', '{}',"
            " '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
        )
        conn.commit()
        # 非空键 + 同 created_by 重复 → 唯一约束生效
        conn.execute(
            "INSERT INTO fa_canary_releases (id, group_id, config_version_id, status, phase,"
            " members_json, results_json, idempotency_key, created_by, created_at, updated_at)"
            " VALUES ('c-3', 'g-1', 'v-1', 'pending', 'pilot', '[]', '{}', 'k-1', 'u-1',"
            " '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
        )
        conn.commit()
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO fa_canary_releases (id, group_id, config_version_id, status,"
                " phase, members_json, results_json, idempotency_key, created_by,"
                " created_at, updated_at) VALUES ('c-4', 'g-1', 'v-1', 'pending', 'pilot',"
                " '[]', '{}', 'k-1', 'u-1', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
            )


def test_migration_0006_adds_channel_runtime_scope(db_path: Path, db_url: str) -> None:
    """0006：fa_channels.runtime_id + 索引；单 Runtime 时历史通道自动回填归属。"""
    upgrade(db_url, "0005_artifact_status")
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO fa_runtimes (id, name, status, runtime_version, protocol_version,"
            " capabilities_json, created_at, updated_at) VALUES"
            " ('rt-1', 'rt-1', 'online', '0.1.0', '1.0', '[]',"
            " '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO fa_channels (id, name, channel_type, settings_json,"
            " created_at, updated_at) VALUES"
            " ('ch-1', 'wecom-1', 'wecom', '{}',"
            " '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
        )
        conn.commit()
    upgrade(db_url, "head")
    with sqlite3.connect(db_path) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(fa_channels)")}
        assert "runtime_id" in columns
        indexes = {row[1] for row in conn.execute("PRAGMA index_list(fa_channels)")}
        assert "ix_fa_channels_runtime_id" in indexes
        # 0009 之后 head 的 user_version = 9；0006 自身写的是 6，这里只断言列/索引/回填
        assert conn.execute("PRAGMA user_version").fetchone()[0] >= 6
        # 单 Runtime 部署：历史通道回填到唯一 Runtime
        assert conn.execute(
            "SELECT runtime_id FROM fa_channels WHERE id = 'ch-1'"
        ).fetchone()[0] == "rt-1"


def test_migrated_schema_matches_ddl_baseline(db_path: Path, db_url: str, tmp_path: Path) -> None:
    """迁移产物必须与 docs/schema_baseline_v1.sql 逐句一致。"""
    upgrade(db_url, "0001_initial")

    baseline_db = tmp_path / "baseline.db"
    with sqlite3.connect(baseline_db) as conn:
        conn.executescript(BASELINE_SQL.read_text(encoding="utf-8"))

    migrated = _schema(db_path)
    baseline = _schema(baseline_db)
    migrated = {key: value for key, value in migrated.items() if key[1] != "alembic_version"}

    missing = sorted(set(baseline) - set(migrated))
    extra = sorted(set(migrated) - set(baseline))
    assert not missing, f"迁移缺少对象: {missing}"
    assert not extra, f"迁移多出对象: {extra}"

    diffs = {
        key: (baseline[key], migrated[key])
        for key in baseline
        if baseline[key] != migrated[key]
    }
    assert not diffs, f"DDL 定义不一致: {list(diffs)[:5]}"


def test_downgrade_returns_to_empty_and_upgrade_again(db_path: Path, db_url: str) -> None:
    upgrade(db_url, "head")
    downgrade(db_url, "0001_initial")
    assert "fa_user_sessions" not in _tables(db_path)
    assert _tables(db_path) == EXPECTED_TABLES

    downgrade(db_url, "base")
    assert _tables(db_path) == set()
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 0

    upgrade(db_url, "head")
    assert _tables(db_path) == EXPECTED_TABLES | {
        "fa_user_sessions", "fa_control_messages", "fa_canary_releases",
        "fa_confirmations",
        "fa_runtime_tags",
        # v1.1 W1-1 / 0012
        "fa_skills", "fa_skill_versions", "fa_skill_files",
        "fa_skill_dependencies", "fa_skill_bindings", "fa_config_skill_snapshots",
    }


def test_audit_events_are_append_only(db_url: str) -> None:
    """SEC-009：存储层拒绝删除/篡改审计事件（即使有人绕过 API）。"""
    upgrade(db_url, "head")
    engine = create_db_engine(db_url)
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO fa_audit_events (id, action, target_type, target_id, outcome, created_at)"
            " VALUES ('a1','test.action','x','1','success','2026-01-01T00:00:00Z')"
        )
    with engine.begin() as conn:
        with pytest.raises(Exception):
            conn.exec_driver_sql("DELETE FROM fa_audit_events WHERE id='a1'")
    with engine.begin() as conn:
        with pytest.raises(Exception):
            conn.exec_driver_sql("UPDATE fa_audit_events SET action='tampered' WHERE id='a1'")
    engine.dispose()


def test_pragmas_are_enforced_on_every_connection(db_url: str) -> None:
    upgrade(db_url, "head")
    engine = create_db_engine(db_url)
    pragmas = read_pragmas(engine)
    assert pragmas["journal_mode"].lower() == "wal"
    assert pragmas["synchronous"] == 2  # FULL
    assert pragmas["foreign_keys"] == 1
    # DEF-005（P0）契约：驱动层忙等是写闸的**后备**，不是主防线。
    # - 默认 min(写闸预算, DRIVER_BUSY_TIMEOUT_MAX_MS=500)，且不低于
    #   DRIVER_BUSY_TIMEOUT_MS=250（写闸预算被调到 250ms 以下时仍保留 250ms，
    #   避免跨进程锁竞争被瞬间放大成 SQLITE_BUSY）；
    # - 进程内串行化由 GatedSession 写闸完成；超出驱动忙等的跨进程等待由
    #   begin_immediate() 的 Python 重试（sleep 释放 GIL）在写闸预算内消化。
    busy_timeout = sqlite_busy_timeout_ms()
    assert pragmas["busy_timeout"] == busy_timeout
    assert DRIVER_BUSY_TIMEOUT_MS <= busy_timeout <= DRIVER_BUSY_TIMEOUT_MAX_MS
    assert busy_timeout <= write_gate_timeout_ms(), "驱动忙等不得超过写闸预算（默认 6000ms）"
    assert LOCK_RETRY_TOTAL_SECONDS >= 5.0

    # 新连接（连接池新建）也必须带同样 PRAGMA
    with engine.connect() as conn:
        assert conn.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
    engine.dispose()


def test_foreign_keys_are_enforced(db_url: str) -> None:
    upgrade(db_url, "head")
    engine = create_db_engine(db_url)
    with engine.begin() as conn:
        with pytest.raises(Exception):
            conn.exec_driver_sql(
                "INSERT INTO fa_user_roles (user_id, role_id) VALUES ('nope','nope')"
            )
    engine.dispose()


def test_indexes_exist(db_url: str) -> None:
    upgrade(db_url, "head")
    engine = create_db_engine(db_url)
    con = sqlite3.connect(engine.url.database)
    names = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    con.close()
    engine.dispose()
    for expected in {
        "idx_runtime_status", "idx_runtime_node", "idx_node_status", "idx_enroll_target",
        "idx_device_status", "idx_config_status", "idx_config_reconcile",
        "idx_operation_status", "idx_operation_runtime", "idx_operation_events",
        "idx_test_runtime", "idx_metric_time", "idx_audit_time", "idx_audit_actor",
        "idx_profile_artifacts", "idx_user_sessions_user",
        # CM-006 标签：原样索引 + 大小写不敏感筛选用的表达式索引（0009）
        "idx_runtime_tags_tag", "idx_runtime_tags_tag_lower",
    }:
        assert expected in names, expected


def test_orm_metadata_matches_migrated_schema(db_url: str) -> None:
    """ORM 模型与迁移产物列集合必须一致（防止模型漂移）。"""
    from console.db import models  # noqa: F401
    from console.db.base import Base

    upgrade(db_url, "head")
    engine = create_db_engine(db_url)
    inspector = inspect(engine)

    migrated_tables = set(inspector.get_table_names()) - {"alembic_version"}
    assert migrated_tables == set(Base.metadata.tables), (
        migrated_tables ^ set(Base.metadata.tables)
    )
    for table_name, table in Base.metadata.tables.items():
        db_columns = {col["name"] for col in inspector.get_columns(table_name)}
        orm_columns = {col.name for col in table.columns}
        assert db_columns == orm_columns, table_name
    engine.dispose()


def test_check_constraints_reject_invalid_status(db_url: str) -> None:
    upgrade(db_url, "head")
    engine = create_db_engine(db_url)
    with engine.begin() as conn:
        with pytest.raises(Exception):
            conn.exec_driver_sql(
                "INSERT INTO fa_users (id, username, password_hash, status, created_at, updated_at)"
                " VALUES ('u1','u1','h','bogus','now','now')"
            )
    engine.dispose()


def test_username_is_case_insensitive_unique(db_url: str) -> None:
    upgrade(db_url, "head")
    engine = create_db_engine(db_url)
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO fa_users (id, username, password_hash, created_at, updated_at)"
            " VALUES ('u1','Admin','h','now','now')"
        )
    with engine.begin() as conn:
        with pytest.raises(Exception):
            conn.exec_driver_sql(
                "INSERT INTO fa_users (id, username, password_hash, created_at, updated_at)"
                " VALUES ('u2','admin','h','now','now')"
            )
    engine.dispose()


# ---------------------------------------------------------------------------
# CM-006 / 0009 标签表的 schema 级回归（R1 审查 MINOR m9）
# 审查指出：唯一约束 / CHECK / 索引 / 级联删除此前只有探针证据，CI 删掉某条约束不会红。
# ---------------------------------------------------------------------------
def _insert_runtime(conn, runtime_id: str) -> None:
    conn.exec_driver_sql(
        "INSERT INTO fa_runtimes (id, name, status, runtime_version, protocol_version,"
        " capabilities_json, created_at, updated_at) VALUES"
        f" ('{runtime_id}', '{runtime_id}', 'online', '0.1.0', '1.0', '[]',"
        " '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
    )


def _insert_tag(conn, tag_id: str, runtime_id: str, tag: str) -> None:
    conn.exec_driver_sql(
        "INSERT INTO fa_runtime_tags (id, runtime_id, tag, created_at) VALUES"
        f" ('{tag_id}', '{runtime_id}', '{tag}', '2026-01-01T00:00:00Z')"
    )


def test_runtime_tags_constraints_enforced(db_url: str) -> None:
    """唯一约束、长度 CHECK、级联删除、表达式索引都必须真实生效。"""
    upgrade(db_url, "head")
    engine = create_db_engine(db_url)
    with engine.begin() as conn:
        _insert_runtime(conn, "rt-tags-1")
        _insert_tag(conn, "tag-1", "rt-tags-1", "prod")

    # (runtime_id, tag) 唯一：重复打标不能积累重复行
    with engine.begin() as conn:
        with pytest.raises(Exception):
            _insert_tag(conn, "tag-2", "rt-tags-1", "prod")

    # length(tag) BETWEEN 1 AND 32：绕过 API 的脏标签被 CHECK 挡住
    for bad_tag in ("", "x" * 33):
        with engine.begin() as conn:
            with pytest.raises(Exception):
                _insert_tag(conn, f"tag-bad-{len(bad_tag)}", "rt-tags-1", bad_tag)

    # 32 字符边界仍然接受
    with engine.begin() as conn:
        _insert_tag(conn, "tag-32", "rt-tags-1", "y" * 32)

    # 物理删除 Runtime → 标签级联清空（注销是软状态，不清标签，见 fix_log §5）
    with engine.begin() as conn:
        conn.exec_driver_sql("DELETE FROM fa_runtimes WHERE id = 'rt-tags-1'")
    with engine.begin() as conn:
        leftover = conn.exec_driver_sql(
            "SELECT COUNT(*) FROM fa_runtime_tags WHERE runtime_id = 'rt-tags-1'"
        ).scalar()
    assert leftover == 0, "物理删除 Runtime 后标签应被外键级联清理"
    engine.dispose()


def test_migration_0009_expression_index_roundtrip(db_url: str) -> None:
    """0009 只新增表达式索引：升级建索引、降级删索引，标签行不受影响。"""

    def index_names() -> set[str]:
        engine = create_db_engine(db_url)
        with engine.begin() as conn:
            names = {
                row[0]
                for row in conn.exec_driver_sql(
                    "SELECT name FROM sqlite_master WHERE type='index'"
                )
            }
        engine.dispose()
        return names

    def user_version() -> int:
        engine = create_db_engine(db_url)
        with engine.begin() as conn:
            value = conn.exec_driver_sql("PRAGMA user_version").scalar()
        engine.dispose()
        return int(value)

    upgrade(db_url, "head")
    engine = create_db_engine(db_url)
    with engine.begin() as conn:
        index_sql = conn.exec_driver_sql(
            "SELECT sql FROM sqlite_master WHERE type='index'"
            " AND name='idx_runtime_tags_tag_lower'"
        ).scalar()
        assert index_sql is not None
        assert "lower(tag)" in index_sql.replace(" ", "").lower()
    engine.dispose()
    # head 现为 0014（0013 ack 列 / 0014 备份元数据挂在 0012 之后）：user_version 跟随 head
    assert user_version() == 14

    downgrade(db_url, "0008_runtime_tags")
    names = index_names()
    assert "idx_runtime_tags_tag_lower" not in names
    assert "idx_runtime_tags_tag" in names
    assert user_version() == 8

    upgrade(db_url, "head")
    assert "idx_runtime_tags_tag_lower" in index_names()
