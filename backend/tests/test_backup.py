"""B-01 验收：SQLite Online Backup API 备份 / 校验 / 恢复。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

# v1.1 设计 §9.2：本文件断言 SQLite 专有语义（文件库/WAL/写闸/PRAGMA/DDL 基线），
# PG 全量矩阵用 -m "not sqlite_only" 排除；随 SQLite 路径退役（W4）整块删除。
pytestmark = pytest.mark.sqlite_only

# v1.1 W3-7：``console.db.backup`` 只剩 pg_dump/pg_restore；SQLite 文件备份
# （sqlite3 Online Backup API）实现搬到过渡期方言模块，随 W4-6 一起删除。
from console.db.backup import BackupError
from console.db.dialect.sqlite import create_db_engine
from console.db.dialect.sqlite_backup import (
    create_backup,
    restore_backup,
    verify_backup,
)
from console.services import backup_service
from tests.conftest import upgrade


def _seed_user(engine, user_id: str = "u-1") -> None:
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO fa_users (id, username, password_hash, created_at, updated_at)"
            " VALUES (?,?,?,?,?)",
            (user_id, f"user-{user_id}", "hash", "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"),
        )


def _user_count(db_file: Path) -> int:
    with sqlite3.connect(db_file) as conn:
        return conn.execute("SELECT COUNT(*) FROM fa_users").fetchone()[0]


def test_backup_restore_roundtrip(db_url: str, db_path: Path, tmp_path: Path) -> None:
    upgrade(db_url, "head")
    engine = create_db_engine(db_url)
    _seed_user(engine, "u-1")

    backup_dir = tmp_path / "backups"
    result = create_backup(engine, backup_dir, label="test")
    assert Path(result.file_path).exists()
    assert result.size_bytes > 0
    assert len(result.checksum) == 64

    # head @0012：30 张（0001–0011）+ 6 张 Skill 独立化表
    report = verify_backup(result.file_path, expected_tables=36)
    assert report["integrity"] == "ok"
    assert report["foreign_key_violations"] == 0

    # 制造差异：删除数据后恢复
    with engine.begin() as conn:
        conn.exec_driver_sql("DELETE FROM fa_users")
    assert _user_count(db_path) == 0
    engine.dispose()

    restore_report = restore_backup(result.file_path, db_path)
    assert restore_report["integrity"] == "ok"
    assert restore_report["safety_copy"]
    assert _user_count(db_path) == 1


def test_backup_survives_wal_mode_with_open_connection(db_url: str, db_path: Path, tmp_path: Path) -> None:
    """WAL 模式下未 checkpoint 的写入也必须进入备份。"""
    upgrade(db_url, "head")
    engine = create_db_engine(db_url)
    _seed_user(engine, "u-wal")
    # 保持连接不关闭（模拟在线库）
    with engine.connect() as conn:
        conn.exec_driver_sql("SELECT 1")
        result = create_backup(engine, tmp_path / "b")
    verify_backup(result.file_path, expected_tables=36)
    with sqlite3.connect(result.file_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM fa_users").fetchone()[0] == 1
    engine.dispose()


def test_verify_rejects_missing_file(tmp_path: Path) -> None:
    with pytest.raises(BackupError):
        verify_backup(tmp_path / "nope.db")


def test_verify_rejects_wrong_table_count(db_url: str, tmp_path: Path) -> None:
    upgrade(db_url, "head")
    engine = create_db_engine(db_url)
    result = create_backup(engine, tmp_path / "b")
    engine.dispose()
    with pytest.raises(BackupError):
        verify_backup(result.file_path, expected_tables=999)


def test_backup_service_records_status(app, db_url: str) -> None:
    upgrade(db_url, "head")
    factory = app.state.session_factory
    with factory() as db:
        record = backup_service.run_backup(
            db, engine=app.state.engine, backup_dir=app.state.settings.backup_dir, label="svc"
        )
        db.commit()
        assert record.status == "succeeded"
        assert record.checksum and len(record.checksum) == 64
        # v1.1 备份元数据（0014）：SQLite 过渡期路径同样落 dialect/format
        assert record.db_dialect == "sqlite"
        assert record.backup_format == "sqlite"
        listed = backup_service.list_backups(db)
        assert [r.id for r in listed] == [record.id]
        payload = backup_service.backup_payload(record)
        assert payload["db_dialect"] == "sqlite"
        report = backup_service.verify(record.id, db)
        assert report["integrity"] == "ok"
