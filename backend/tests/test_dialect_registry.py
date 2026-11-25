"""方言契约 + registry 自测（v1.1 W3-1 设计 §9.3-1）。

覆盖四条硬约束：

1. **URL → profile 解析**：sqlite / postgresql 双注册；Engine/Connection/Session 也能解析；
2. **未知方言 fail-closed**：``mysql://``、空串、``postgresql://``（无 psycopg 驱动后缀）
   一律拒绝，且错误信息不泄漏密码；
3. **SQLite profile 行为等价**：PRAGMA 基线、写闸/``BEGIN IMMEDIATE``、``/ready`` 字段形状、
   容量快照、upsert 语句与 v1.0 完全一致（本卡坚持零行为变化）；
4. **业务层 0 处方言判断**：审计脚本 ``--max-business-adapter 0`` 通过（门禁对齐 04 W3-1）。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import JSON, text
from sqlalchemy.orm import Session

# v1.1 W3-7：本模块断言 SQLite profile 等价性（PRAGMA/写闸/池参数），
# 这些符号只在 ``console.db.dialect.sqlite``；``console.db.base`` 已无 SQLite 符号。
from console.db.dialect import sqlite as base
from console.db.dialect import (
    create_db_engine,
    dialect_name,
    get_profile,
    local_database_path,
)
from console.db.dialect.contracts import DbErrorKind
from console.db.dialect.postgres import POSTGRES_PROFILE
from console.db.dialect.sqlite import SQLITE_PROFILE

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def sqlite_url(tmp_path: Path) -> str:
    return f"sqlite:///{tmp_path / 'console.db'}"


@pytest.fixture()
def engine(sqlite_url: str):
    eng = create_db_engine(sqlite_url)
    with eng.begin() as conn:
        conn.execute(text("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)"))
    yield eng
    eng.dispose()


# ---------------------------------------------------------------- registry


def test_url_scheme_resolves_profile(sqlite_url: str, engine) -> None:
    assert dialect_name(sqlite_url) == "sqlite"
    assert dialect_name("postgresql+psycopg://u:p@h:5432/db") == "postgresql"
    assert get_profile(sqlite_url) is SQLITE_PROFILE
    assert get_profile("postgresql+psycopg://u:p@h/db") is POSTGRES_PROFILE
    # Engine / Connection / Session 三条路径都解析到同一 profile
    assert get_profile(engine) is SQLITE_PROFILE
    with engine.connect() as conn:
        assert get_profile(conn) is SQLITE_PROFILE
    factory = base.create_session_factory(engine)
    with factory() as session:
        assert get_profile(session) is SQLITE_PROFILE


@pytest.mark.parametrize("bad_url", ["mysql://u@h/db", "", "oracle://u@h/db", "not-a-url"])
def test_unknown_dialect_fails_closed(bad_url: str) -> None:
    with pytest.raises(ValueError):
        get_profile(bad_url)
    with pytest.raises(ValueError):
        create_db_engine(bad_url)


def test_pg_url_requires_psycopg_driver_and_does_not_leak_secret() -> None:
    # 无驱动后缀 → 明确拒绝（v1.1 只接受 postgresql+psycopg://），且错误信息不含密码
    with pytest.raises(ValueError) as excinfo:
        create_db_engine("postgresql://user:super-secret@db.example/flashagent")
    assert "psycopg" in str(excinfo.value)
    assert "super-secret" not in str(excinfo.value)

    # 合法 URL 走 PG profile 建引擎（W3-2 起为真实实现）：不建连、不连库，池参数就位
    engine = create_db_engine("postgresql+psycopg://u:super-secret@db.example/flashagent")
    try:
        assert engine.dialect.name == "postgresql"
        assert engine.pool.size() == 16
        assert engine.pool._pre_ping is True  # noqa: SLF001 - 断言池配置
        assert "super-secret" not in str(engine.url)
    finally:
        engine.dispose()


# ------------------------------------------------------- SQLite equivalence


def test_sqlite_engine_keeps_v10_pragma_baseline(sqlite_url: str) -> None:
    engine = create_db_engine(sqlite_url)
    try:
        pragmas = base.read_pragmas(engine)
        assert pragmas["journal_mode"] == "wal"
        assert pragmas["synchronous"] == 2  # FULL
        assert pragmas["foreign_keys"] == 1
        assert pragmas["busy_timeout"] == base.sqlite_busy_timeout_ms()
        # 池参数与 v1.0 一致
        assert engine.pool.size() == base.POOL_SIZE
        assert engine.pool._max_overflow == base.MAX_OVERFLOW  # noqa: SLF001 - 断言池配置
        # profile.create_engine 与 registry.create_db_engine 等价
        engine2 = SQLITE_PROFILE.create_engine(sqlite_url)
        try:
            assert base.read_pragmas(engine2) == pragmas
        finally:
            engine2.dispose()
    finally:
        engine.dispose()


def test_sqlite_write_gate_and_begin_immediate_unchanged(engine) -> None:
    factory = base.create_session_factory(engine)
    session = factory()
    try:
        assert base.begin_immediate(session) is True
        assert SQLITE_PROFILE.holds_write_gate(session) is True
        assert base._WRITE_GATE.locked() is True
        session.execute(text("INSERT INTO t (v) VALUES ('x')"))
        session.commit()
        assert SQLITE_PROFILE.holds_write_gate(session) is False
        assert base._WRITE_GATE.locked() is False
    finally:
        session.close()


def test_health_and_capacity_shapes(engine) -> None:
    database = SQLITE_PROFILE.health(engine)
    assert set(database) == {
        "journal_mode",
        "synchronous",
        "foreign_keys",
        "busy_timeout",
        "busy_timeout_role",
        "busy_timeout_expected",
        "write_gate_timeout_ms",
        "user_version",
        "table_count",
    }
    assert database["journal_mode"] == "wal"
    assert database["busy_timeout_role"] == "backstop"
    assert database["table_count"] == 1

    capacity = SQLITE_PROFILE.capacity(engine)
    assert capacity is not None
    assert set(capacity) == {"path", "free_bytes", "min_free_bytes", "writable"}
    assert capacity["writable"] is True

    # 内存库没有文件语义 → capacity None（/ready 不返回 storage 块）
    from sqlalchemy import create_engine as sa_create_engine

    memory_engine = sa_create_engine("sqlite://")
    try:
        assert SQLITE_PROFILE.capacity(memory_engine) is None
        assert SQLITE_PROFILE.local_file_path(memory_engine) is None
    finally:
        memory_engine.dispose()


def test_json_type_and_upsert_statement_are_dialect_specific() -> None:
    assert isinstance(SQLITE_PROFILE.json_type, JSON)
    pg_json = POSTGRES_PROFILE.json_type
    assert type(pg_json).__name__ == "JSONB"

    from console.db.models import MetricSample

    sqlite_stmt = SQLITE_PROFILE.insert_statement(MetricSample)
    pg_stmt = POSTGRES_PROFILE.insert_statement(MetricSample)
    assert type(sqlite_stmt).__name__ == "Insert"
    assert type(pg_stmt).__name__ == "Insert"
    # 两者都支持 ON CONFLICT DO UPDATE（telemetry upsert 的语义基础）
    assert hasattr(sqlite_stmt, "on_conflict_do_update")
    assert hasattr(pg_stmt, "on_conflict_do_update")


def test_backup_contract_delegates_to_sqlite_backup(engine, tmp_path: Path) -> None:
    result = SQLITE_PROFILE.export_backup(engine, tmp_path / "backups", label="w3")
    report = SQLITE_PROFILE.verify_backup(result.file_path)
    assert report["integrity"] == "ok"
    assert report["foreign_key_violations"] == 0
    assert "t" in report["tables"]

    restored = tmp_path / "restored.db"
    restored_report = SQLITE_PROFILE.restore_backup(result.file_path, restored)
    assert restored.exists()
    assert restored_report["integrity"] == "ok"


def test_local_database_path_helper(sqlite_url: str) -> None:
    assert local_database_path(sqlite_url).name == "console.db"
    assert local_database_path("sqlite:///./var/x.db") == Path("var/x.db")
    assert local_database_path("sqlite:////abs/x.db") == Path("/abs/x.db")
    # 非文件方言 / 无法解析 → None（调用方回落默认目录，不抛错）
    assert local_database_path("postgresql+psycopg://u@h/db") is None
    assert local_database_path("") is None


# ------------------------------------------------------------ PG skeleton


class _FakePg(Exception):
    def __init__(self, sqlstate: str) -> None:
        super().__init__(sqlstate)
        self.sqlstate = sqlstate


@pytest.mark.parametrize(
    ("sqlstate", "kind", "retryable"),
    [
        ("53100", DbErrorKind.DISK_FULL, False),
        ("53200", DbErrorKind.DISK_FULL, False),
        ("53300", DbErrorKind.BUSY, False),
        ("57P03", DbErrorKind.UNAVAILABLE, False),
        ("40001", DbErrorKind.CONFLICT_RETRY, True),
        ("40P01", DbErrorKind.CONFLICT_RETRY, True),
        ("XX000", DbErrorKind.UNKNOWN, False),
    ],
)
def test_pg_skeleton_error_mapping(sqlstate: str, kind: DbErrorKind, retryable: bool) -> None:
    exc = _FakePg(sqlstate)
    assert POSTGRES_PROFILE.map_db_error(exc) is kind
    assert POSTGRES_PROFILE.is_retryable(exc) is retryable


def test_pg_profile_has_no_write_gate_semantics() -> None:
    assert POSTGRES_PROFILE.capabilities.supports_write_gate is False
    assert POSTGRES_PROFILE.capabilities.supports_begin_immediate is False
    assert POSTGRES_PROFILE.capabilities.supports_advisory_locks is True
    # PG 无闸可抢：两个接口都返回 True（= 现在可以直接写），
    # 否则 _touch_last_seen 这类「尽力而为」路径会永远跳过写入（W3-2）。
    assert POSTGRES_PROFILE.begin_immediate(None) is True  # type: ignore[arg-type]
    assert POSTGRES_PROFILE.try_begin_immediate(None) is True  # type: ignore[arg-type]
    assert POSTGRES_PROFILE.holds_write_gate(None) is False  # type: ignore[arg-type]
    assert POSTGRES_PROFILE.session_class() is Session


# ------------------------------------------------- SQLite 侧 JSON/upsert 等价性

def test_sqlite_json_helpers_match_v10_semantics(engine) -> None:
    """``json_text``/``json_type_check`` 在 SQLite 侧仍渲染成 v1.0 的 ``json_extract``/``json_valid``。"""
    from console.db.json import JSONDoc, json_text, json_type_check
    from console.db.models import ConfigVersion

    expression = json_text(engine, ConfigVersion.body_json, "model", "name")
    compiled = expression.compile(dialect=engine.dialect)
    assert "json_extract" in str(compiled)
    assert any("$.model.name" in str(value) for value in compiled.params.values())
    assert json_type_check(engine, "body_json") == "json_valid(body_json)"
    assert json_type_check(engine, "members_json", allow_array=True) == "json_valid(members_json)"
    assert isinstance(JSONDoc, JSON)


def test_sqlite_greatest_is_scalar_max(engine) -> None:
    """逐行最大值：SQLite 用标量 ``max()``（PG 用 ``greatest()``，见 test_pg_profile）。"""
    from console.db.dialect.sqlite import SQLITE_PROFILE

    expression = SQLITE_PROFILE.greatest(text("a"), text("b"))
    assert "max(" in str(expression.compile(dialect=engine.dialect)).lower()


def test_sqlite_upsert_helper_is_on_conflict(engine) -> None:
    from console.db.models import MetricSample
    from console.db.upsert import upsert_statement

    statement = upsert_statement(
        engine,
        MetricSample,
        {"runtime_id": "rt", "bucket_start": "b", "sample_count": 3},
        index_elements=[MetricSample.runtime_id, MetricSample.bucket_start],
    )
    sql = str(statement.compile(dialect=engine.dialect))
    assert "ON CONFLICT" in sql
    assert "excluded.sample_count" in sql


# ------------------------------------------------- business-layer confinement

def test_business_layer_has_zero_dialect_adapter_hits() -> None:
    """门禁：``console/api|services|control``、``runtime`` 0 处 adapter 命中。"""
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "audit" / "audit_sqlite_coupling.py")],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    report = json.loads(proc.stdout)
    confinement = report["confinement"]
    assert confinement["business_adapter_hits"] == 0, confinement["business_adapter"]
    assert report["totals"]["product_adapter_business"] == 0

    gated = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "audit" / "audit_sqlite_coupling.py"),
            "--max-business-adapter",
            "0",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert gated.returncode == 0, gated.stderr
    assert "OK business_adapter=0" in gated.stderr
