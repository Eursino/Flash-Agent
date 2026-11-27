"""W3-4：PostgreSQL 备份 / 校验 / 恢复 + 容量/健康 PG 化。

两组用例：

1. **静态/子进程桩**（SQLite 矩阵里也跑）：``pg_restore --list`` 目录解析、
   归档缺失/空/损坏 fail-closed、``pg_dump`` 非 0 退出时**不留半截文件**、
   口令不进异常文本、``BackupResult`` 元数据（dialect/format/server_version）；
2. **真实 PG**（需要 ``FA_TEST_PG_URL`` + 可用的 ``pg_dump``/``pg_restore``，
   否则跳过）：``pg_dump -Fc`` → 校验 → 恢复到全新空库 → 行数/head 一致；
   拒绝恢复回源库 / 非空库；容量快照（库大小/表膨胀）与 ``/ready`` 字段形状兼容。
"""

from __future__ import annotations

import os
import subprocess
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url

from console.db.backup import (
    DEFAULT_PG_DUMP,
    DEFAULT_PG_RESTORE,
    PG_DUMP_ENV,
    PG_RESTORE_ENV,
    BackupError,
    _as_pg_url,
    _command_parts,
    _parse_toc,
    _pg_connection_args,
    create_postgres_backup,
    postgres_row_counts,
    restore_postgres_backup,
    verify_postgres_backup,
)
from console.db.dialect import create_db_engine, get_profile
from tests.conftest import upgrade

PG_URL = os.environ.get("FA_TEST_PG_URL", "").strip()

# v1.1 设计 §9.1：本文件全部用例只对 PostgreSQL 有意义（pg_dump/pg_restore 演练），
# SQLite 回归矩阵 -m "not pg_only" 直接排除。
pytestmark = pytest.mark.pg_only

#: 桩归档里的目录文本（真实 ``pg_restore --list`` 的形状）
TOC_FIXTURE = """\
;
; Archive created at 2026-11-25 10:00:00 UTC
;     dbname: flashagent
;     TOC Entries: 5
;     Format: CUSTOM
;     Dumped from database version: 16.16
;     Dumped by pg_dump version: 16.16
;
1; 3079 0 EXTENSION - plpgsql
2; 1259 16385 TABLE public fa_users flashagent_owner
3; 1259 16400 TABLE public fa_profiles flashagent_owner
4; 0 0 TABLE DATA public fa_users flashagent_owner
5; 0 0 TABLE DATA public fa_profiles flashagent_owner
"""


def _write_stub(path: Path, body: str) -> Path:
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(0o755)
    return path


@pytest.fixture()
def stub_tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """把 pg_dump/pg_restore 换成 shell 桩（成功口径：把目录文本当作归档）。"""
    fake_archive = tmp_path / "fake.toc"
    fake_archive.write_text(TOC_FIXTURE, encoding="utf-8")
    dump = _write_stub(tmp_path / "pg_dump", f'cat "{fake_archive}"\n')
    restore = _write_stub(tmp_path / "pg_restore", "cat\n")  # 读 stdin 原样回显（= --list 输出）
    monkeypatch.setenv(PG_DUMP_ENV, str(dump))
    monkeypatch.setenv(PG_RESTORE_ENV, str(restore))
    return {"dump": dump, "restore": restore, "archive": fake_archive}


# --------------------------------------------------------------- 静态/桩用例


def test_parse_toc_extracts_tables_and_header() -> None:
    parsed = _parse_toc(TOC_FIXTURE)
    assert parsed["tables"] == ["fa_profiles", "fa_users"]
    assert parsed["entries"] == 5
    meta = parsed["meta"]
    assert meta["dbname"] == "flashagent"
    assert meta["format"] == "CUSTOM"
    assert meta["dumped from database version"] == "16.16"


def test_parse_toc_ignores_two_word_kind_noise() -> None:
    """``TABLE DATA`` 必须整体作为类型，表名不能被 ``TABLE`` 前缀吃掉。"""
    parsed = _parse_toc("7; 0 0 TABLE DATA public fa_backups owner\n")
    assert parsed["tables"] == ["fa_backups"]


def test_verify_rejects_missing_and_empty_file(tmp_path: Path) -> None:
    with pytest.raises(BackupError, match="不存在"):
        verify_postgres_backup(tmp_path / "nope.dump")
    empty = tmp_path / "empty.dump"
    empty.write_bytes(b"")
    with pytest.raises(BackupError, match="为空"):
        verify_postgres_backup(empty)


def test_verify_fails_closed_when_restore_rejects_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bad = _write_stub(tmp_path / "pg_restore", 'echo "pg_restore: error: input file is not a valid archive" >&2\nexit 1\n')
    truncated = tmp_path / "truncated.dump"
    truncated.write_bytes(b"PGDMP\x01\x0f\x00" + b"\x00" * 32)
    monkeypatch.setenv(PG_RESTORE_ENV, str(bad))
    with pytest.raises(BackupError, match="pg_restore --list 失败"):
        verify_postgres_backup(truncated)


def test_verify_checks_expected_table_count(stub_tools: dict[str, Path]) -> None:
    report = verify_postgres_backup(stub_tools["archive"], expected_tables=2)
    assert report["integrity"] == "ok"
    assert report["dialect"] == "postgresql"
    assert report["backup_format"] == "custom"
    assert report["server_version"] == "16.16"
    with pytest.raises(BackupError, match="表数量不符"):
        verify_postgres_backup(stub_tools["archive"], expected_tables=36)


def test_create_pg_backup_metadata_and_partial_cleanup(
    stub_tools: dict[str, Path], tmp_path: Path
) -> None:
    engine = create_db_engine(
        f"postgresql+psycopg://fa_backup_probe:secret-pw@127.0.0.1:5432/flashagent?sslmode=disable"
    )
    backup_dir = tmp_path / "backups"
    result = create_postgres_backup(engine, backup_dir, label="unit")
    engine.dispose()

    path = Path(result.file_path)
    assert path.exists() and path.suffix == ".dump"
    assert result.dialect == "postgresql"
    assert result.backup_format == "custom"
    assert result.server_version == "16.16"
    assert len(result.checksum) == 64
    assert result.size_bytes == path.stat().st_size
    # 没有残留 .partial-*（失败/成功都不留半截文件）
    assert [p.name for p in backup_dir.iterdir() if ".partial-" in p.name] == []


def test_create_pg_backup_failure_leaves_no_partial_and_hides_password(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    failing = _write_stub(
        tmp_path / "pg_dump",
        'echo "pg_dump: error: connection failed (password=$PGPASSWORD)" >&2\nexit 2\n',
    )
    monkeypatch.setenv(PG_DUMP_ENV, str(failing))
    engine = create_db_engine(
        "postgresql+psycopg://fa_backup_probe:PaSSw0rd-must-not-leak@192.0.2.10:5432/flashagent"
    )
    backup_dir = tmp_path / "backups"
    with pytest.raises(BackupError) as excinfo:
        create_postgres_backup(engine, backup_dir)
    engine.dispose()

    message = str(excinfo.value)
    assert "pg_dump 失败" in message
    assert "PaSSw0rd-must-not-leak" not in message
    assert "***" in message  # 口令被替换
    assert not backup_dir.exists() or list(backup_dir.iterdir()) == []


def test_create_pg_backup_verify_failure_discards_temp_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    garbage_dump = _write_stub(tmp_path / "pg_dump", "echo 'not an archive'\n")
    failing_restore = _write_stub(tmp_path / "pg_restore", "exit 1\n")
    monkeypatch.setenv(PG_DUMP_ENV, str(garbage_dump))
    monkeypatch.setenv(PG_RESTORE_ENV, str(failing_restore))
    engine = create_db_engine("postgresql+psycopg://u:p@127.0.0.1:5432/db")
    backup_dir = tmp_path / "backups"
    with pytest.raises(BackupError):
        create_postgres_backup(engine, backup_dir)
    engine.dispose()
    assert list(backup_dir.iterdir()) == []


def test_restore_rejects_non_postgres_target(stub_tools: dict[str, Path], tmp_path: Path) -> None:
    with pytest.raises(BackupError, match="需要 PostgreSQL"):
        restore_postgres_backup(stub_tools["archive"], "sqlite:///tmp/x.db")


def test_restore_rejects_source_database(stub_tools: dict[str, Path]) -> None:
    with pytest.raises(BackupError, match="拒绝把备份恢复回源库"):
        restore_postgres_backup(
            stub_tools["archive"],
            "postgresql+psycopg://u:p@127.0.0.1:5432/flashagent",
            source_database="flashagent",
        )


def test_command_parts_supports_prefix_and_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(PG_DUMP_ENV, raising=False)
    assert _command_parts(PG_DUMP_ENV, DEFAULT_PG_DUMP) == ["pg_dump"]
    monkeypatch.setenv(PG_DUMP_ENV, "ssh -i key host -- docker exec -i pg pg_dump")
    assert _command_parts(PG_DUMP_ENV, DEFAULT_PG_DUMP)[-1] == "pg_dump"


# ------------------------------------------------------------------- 真实 PG


@pytest.fixture(scope="module")
def pg_client_tools() -> dict[str, str]:
    """真实 PG 用例需要可用的 pg_dump/pg_restore（否则 skip）。"""
    tools: dict[str, str] = {}
    for env_var, default, key in (
        (PG_DUMP_ENV, DEFAULT_PG_DUMP, "dump"),
        (PG_RESTORE_ENV, DEFAULT_PG_RESTORE, "restore"),
    ):
        proc: subprocess.CompletedProcess[bytes] | None = None
        try:
            proc = subprocess.run(
                [*_command_parts(env_var, default), "--version"],
                capture_output=True,
                timeout=30,
            )
        except (OSError, subprocess.SubprocessError) as exc:  # pragma: no cover - 环境相关
            pytest.skip(f"pg 客户端工具不可用（{type(exc).__name__}）")
        if proc is None or proc.returncode != 0:  # pragma: no cover - 环境相关
            pytest.skip(f"pg 客户端工具不可用（{key} --version 失败）")
        tools[key] = proc.stdout.decode("utf-8", errors="replace").strip()
    return tools


@pytest.fixture()
def pg_databases() -> Iterator[dict[str, Any]]:
    """两个临时库（源库 / 恢复目标），结束 DROP（含 FORCE）。"""
    if not PG_URL:
        pytest.skip("FA_TEST_PG_URL 未设置：跳过真实 PostgreSQL 备份用例")
    psycopg = pytest.importorskip("psycopg")
    url = make_url(PG_URL)
    raw_kwargs = {
        "host": url.host,
        "port": url.port,
        "user": url.username,
        "password": url.password,
        "connect_timeout": 10,
    }
    if url.query.get("sslmode"):
        raw_kwargs["sslmode"] = url.query["sslmode"]

    tag = uuid.uuid4().hex[:10]
    source_db, target_db, nonempty_db = (
        f"fa_bk_src_{tag}",
        f"fa_bk_dst_{tag}",
        f"fa_bk_busy_{tag}",
    )
    with psycopg.connect(dbname="postgres", **raw_kwargs) as admin:
        admin.autocommit = True
        with admin.cursor() as cur:
            for name in (source_db, target_db, nonempty_db):
                cur.execute(f'CREATE DATABASE "{name}"')

    def _url(dbname: str) -> str:
        return url.set(database=dbname).render_as_string(hide_password=False)

    try:
        yield {
            "source_url": _url(source_db),
            "target_url": _url(target_db),
            "nonempty_url": _url(nonempty_db),
            "source_db": source_db,
            "target_db": target_db,
            "nonempty_db": nonempty_db,
        }
    finally:
        for name in (source_db, target_db, nonempty_db):
            with psycopg.connect(dbname="postgres", **raw_kwargs) as admin:
                admin.autocommit = True
                with admin.cursor() as cur:
                    cur.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def _seed_pg(engine) -> None:
    with engine.begin() as conn:
        for index in range(3):
            conn.execute(
                text(
                    "INSERT INTO fa_users (id, username, password_hash, created_at, updated_at)"
                    " VALUES (:id, :username, :hash, :ts, :ts)"
                ),
                {
                    "id": f"w34-user-{index}",
                    "username": f"w34-user-{index}",
                    "hash": "x" * 60,
                    "ts": "2026-11-25T00:00:00Z",
                },
            )
        conn.execute(
            text(
                "INSERT INTO fa_audit_events (id, actor_type, action, target_type, target_id,"
                " detail_json, outcome, created_at)"
                " VALUES (:id, 'system', 'w3_4.drill', 'user', 'w34-user-0',"
                " CAST(:detail AS JSONB), 'success', :ts)"
            ),
            {"id": "w34-audit-0", "detail": "{}", "ts": "2026-11-25T00:00:00Z"},
        )


@pytest.mark.pg
def test_pg_backup_restore_drill(
    pg_client_tools: dict[str, str], pg_databases: dict[str, Any], tmp_path: Path
) -> None:
    upgrade(pg_databases["source_url"], "head")
    engine = create_db_engine(pg_databases["source_url"])
    _seed_pg(engine)
    profile = get_profile(engine)
    try:
        result = profile.export_backup(engine, tmp_path / "backups", label="pg")
        assert result.dialect == "postgresql"
        assert result.backup_format == "custom"
        assert result.server_version and result.server_version.count(".") >= 1

        report = profile.verify_backup(result.file_path, expected_tables=36)
        assert report["integrity"] == "ok"
        assert len(report["tables"]) == 36

        restore = profile.restore_backup(result.file_path, pg_databases["target_url"])
        assert restore["integrity"] == "ok"
        assert restore["table_count"] >= 36
        assert restore["alembic_head"] == "0017_operation_type_provision"

        source_counts = postgres_row_counts(pg_databases["source_url"])
        target_counts = postgres_row_counts(pg_databases["target_url"])
        assert set(source_counts) == set(target_counts)
        assert target_counts == source_counts
        assert target_counts["fa_users"] == 3
        assert target_counts["fa_audit_events"] == 1
    finally:
        engine.dispose()


@pytest.mark.pg
def test_pg_restore_refuses_nonempty_target(
    pg_client_tools: dict[str, str], pg_databases: dict[str, Any], tmp_path: Path
) -> None:
    upgrade(pg_databases["source_url"], "head")
    upgrade(pg_databases["nonempty_url"], "head")
    engine = create_db_engine(pg_databases["source_url"])
    try:
        result = get_profile(engine).export_backup(engine, tmp_path / "backups")
    finally:
        engine.dispose()
    with pytest.raises(BackupError, match="非空"):
        restore_postgres_backup(result.file_path, pg_databases["nonempty_url"])


@pytest.mark.pg
def test_pg_capacity_and_ready_shape(pg_databases: dict[str, Any]) -> None:
    upgrade(pg_databases["source_url"], "head")
    engine = create_db_engine(pg_databases["source_url"])
    profile = get_profile(engine)
    try:
        # 制造死元组，验证「表膨胀估算」不是恒 None 的空壳（PG16 上 relpages 在 pg_class）
        with engine.begin() as conn:
            for index in range(20):
                conn.exec_driver_sql(
                    "INSERT INTO fa_users (id, username, password_hash, created_at, updated_at)"
                    " VALUES (%s, %s, %s, %s, %s)",
                    (f"bloat-{index}", f"bloat-{index}", "x" * 60,
                     "2026-11-25T00:00:00Z", "2026-11-25T00:00:00Z"),
                )
            # psycopg 的占位符解析把字面量 % 当参数标记，这里按「清空本用例新建的表」删除
            conn.exec_driver_sql("DELETE FROM fa_users")

        capacity = profile.capacity(engine)
        assert capacity is not None
        assert capacity["database_bytes"] > 0
        assert capacity["writable"] is True and capacity["guard"] == "warning-only"
        assert set(capacity) >= {"bloat", "dead_tuple_ratio", "bloat_warning", "top_bloat_tables"}
        assert capacity["bloat"] is not None, "膨胀估算不应静默降级为 null（relpages 在 pg_class）"
        assert capacity["dead_tuple_ratio"] is not None
        if capacity["dead_tuple_ratio"] > 0:
            assert capacity["top_bloat_tables"], "有死元组时必须给出 top 表清单"
            assert capacity["bloat"]["dead_tuples"] > 0

        health = profile.health(engine)
        # v1.0 字段形状必须保留（前端/运维按字段存在性取值），PG 下值为 None
        for key in (
            "journal_mode",
            "synchronous",
            "foreign_keys",
            "busy_timeout",
            "busy_timeout_role",
            "busy_timeout_expected",
            "write_gate_timeout_ms",
            "user_version",
        ):
            assert key in health and health[key] is None
        assert health["storage_profile"] == "postgresql"
        assert health["database_size"] > 0
        assert health["alembic_head"] == "0017_operation_type_provision"
        assert health["in_recovery"] is False
        assert int(health["table_count"]) >= 36
    finally:
        engine.dispose()


# --------------------------------------------------- 口令脱敏回归（HOTFIX-BACKUP）
# v1.1 部署验收缺陷：``_as_pg_url(Engine)`` 曾走 ``make_url(str(engine.url))``，而
# SQLAlchemy 的 ``str(URL)`` 把口令渲染成 ``***`` —— 子进程拿到 ``PGPASSWORD=***``，
# pg_dump/pg_restore 一律 ``password authentication failed``（备份与恢复演练全不可用）。
# 回归口径：口令含 URL 元字符（``%``/``@``/``:``/``/``/``#``/``?``/``&``/空格…）时，
# 真实 PG 上 backup → restore drill 必须全程用真口令认证成功。

#: 覆盖「URL 需要百分号编码」+「alembic configparser 需转义」+「子进程 env 传递」的字符集
SPECIAL_PASSWORD = "Pa$$ w0rd-%:@/?#&+!=~ z"


def test_as_pg_url_keeps_real_password_for_subprocess() -> None:
    """``Engine`` → URL 归一化不得丢失口令（子进程只认 PGPASSWORD 里的真口令）。"""
    dsn = make_url("postgresql+psycopg://fa_bk_special@127.0.0.1:5432/flashagent").set(
        password=SPECIAL_PASSWORD
    )
    engine = create_db_engine(dsn.render_as_string(hide_password=False))
    try:
        url = _as_pg_url(engine)
        assert url.password == SPECIAL_PASSWORD, "口令被脱敏成 ***（pg_dump 会认证失败）"
        args, env = _pg_connection_args(url)
        assert env["PGPASSWORD"] == SPECIAL_PASSWORD
        assert SPECIAL_PASSWORD not in " ".join(args)  # 口令绝不进 argv
    finally:
        engine.dispose()


@pytest.fixture()
def pg_special_databases() -> Iterator[dict[str, Any]]:
    """建「口令含特殊字符」的专用角色 + 源库/空目标库（结束 DROP DATABASE/ROLE）。"""
    if not PG_URL:
        pytest.skip("FA_TEST_PG_URL 未设置：跳过真实 PostgreSQL 备份用例")
    psycopg = pytest.importorskip("psycopg")
    from psycopg import sql

    url = make_url(PG_URL)
    raw_kwargs = {
        "host": url.host,
        "port": url.port,
        "user": url.username,
        "password": url.password,
        "connect_timeout": 10,
    }
    if url.query.get("sslmode"):
        raw_kwargs["sslmode"] = url.query["sslmode"]

    tag = uuid.uuid4().hex[:10]
    role = f"fa_bk_sp_{tag}"
    source_db, target_db = f"fa_bk_sp_src_{tag}", f"fa_bk_sp_dst_{tag}"
    with psycopg.connect(dbname="postgres", **raw_kwargs) as admin:
        admin.autocommit = True
        with admin.cursor() as cur:
            # CREATE ROLE 是 utility 语句：口令不能走占位符（会原样发出 $1），
            # 用 psycopg.sql.Literal 让驱动做字面量转义（不手工拼串）。
            cur.execute(
                sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                    sql.Identifier(role), sql.Literal(SPECIAL_PASSWORD)
                )
            )
            for name in (source_db, target_db):
                cur.execute(f'CREATE DATABASE "{name}" OWNER "{role}"')

    def _url(dbname: str) -> str:
        return (
            url.set(username=role, password=SPECIAL_PASSWORD, database=dbname)
            .render_as_string(hide_password=False)
        )

    try:
        yield {
            "role": role,
            "source_url": _url(source_db),
            "target_url": _url(target_db),
            "source_db": source_db,
            "target_db": target_db,
        }
    finally:
        with psycopg.connect(dbname="postgres", **raw_kwargs) as admin:
            admin.autocommit = True
            with admin.cursor() as cur:
                for name in (source_db, target_db):
                    cur.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
                cur.execute(f'DROP ROLE IF EXISTS "{role}"')


@pytest.mark.pg
def test_pg_backup_restore_drill_with_special_char_password(
    pg_client_tools: dict[str, str], pg_special_databases: dict[str, Any], tmp_path: Path
) -> None:
    """端到端：特殊字符口令角色上 backup → 校验 → 恢复到空库（真口令认证）。"""
    upgrade(pg_special_databases["source_url"], "head")
    engine = create_db_engine(pg_special_databases["source_url"])
    try:
        _seed_pg(engine)
        result = create_postgres_backup(engine, tmp_path / "backups", label="special")
        assert result.dialect == "postgresql" and result.backup_format == "custom"
        assert result.size_bytes > 0
        report = verify_postgres_backup(result.file_path, expected_tables=36)
        assert report["integrity"] == "ok"

        restore = restore_postgres_backup(
            result.file_path,
            pg_special_databases["target_url"],
            source_database=pg_special_databases["source_db"],
        )
        assert restore["integrity"] == "ok"
        assert restore["table_count"] == 36
        source_counts = postgres_row_counts(pg_special_databases["source_url"])
        assert postgres_row_counts(pg_special_databases["target_url"]) == source_counts
        assert source_counts["fa_users"] == 3
    finally:
        engine.dispose()


def test_pg_dump_failure_message_redacts_special_password(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """失败路径：特殊字符口令同样不得出现在异常文本里（只走 PGPASSWORD）。"""
    failing = _write_stub(
        tmp_path / "pg_dump",
        'echo "pg_dump: error: connection to server failed (password=$PGPASSWORD)" >&2\nexit 2\n',
    )
    monkeypatch.setenv(PG_DUMP_ENV, str(failing))
    dsn = make_url("postgresql+psycopg://fa_bk_special@192.0.2.10:5432/flashagent").set(
        password=SPECIAL_PASSWORD
    )
    engine = create_db_engine(dsn.render_as_string(hide_password=False))
    try:
        with pytest.raises(BackupError) as excinfo:
            create_postgres_backup(engine, tmp_path / "backups")
    finally:
        engine.dispose()
    message = str(excinfo.value)
    assert "pg_dump 失败" in message
    assert SPECIAL_PASSWORD not in message
    assert "***" in message

