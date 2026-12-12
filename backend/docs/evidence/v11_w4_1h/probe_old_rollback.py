"""一次性探针（不提交）：baseline @564a14b 的 `--rollback` 旧行为。

对应 MINOR-6（计划外残留仍报 ok）与 W4-6 R3 MINOR-1（live-WAL 时回滚不可用）。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from tests.test_migrate_sqlite_to_pg import (
    ADMIN_PASSWORD_HASH,
    NOW,
    _pg_execute,
    _pg_scalar,
    _run_tool,
    _seed_sqlite,
)

pytestmark = [pytest.mark.pg, pytest.mark.pg_only]


def test_old_minor6_leftover_reports_ok(tmp_path: Path, db_url: str) -> None:
    source = tmp_path / "flash_agent_console.db"
    _seed_sqlite(source)
    assert _run_tool(
        tmp_path, f"sqlite:///{source}", db_url, "--allow-empty-json", "--fresh"
    )["exit_code"] == 0
    _pg_execute(db_url, 'CREATE TABLE "fa_review_extra" (id text PRIMARY KEY)')
    _pg_execute(db_url, 'INSERT INTO "fa_review_extra" (id) VALUES (%s)', ("x-1",))

    result = _run_tool(tmp_path, f"sqlite:///{source}", db_url, "--rollback")
    print(
        "\nOLD-MINOR6 exit=",
        result["exit_code"],
        "ok=",
        (result["report"].get("rollback") or {}).get("ok"),
        "extra_rows=",
        _pg_scalar(db_url, 'SELECT COUNT(*) FROM "fa_review_extra"'),
    )
    assert result["exit_code"] == 0
    assert result["report"]["rollback"]["ok"] is True
    assert _pg_scalar(db_url, 'SELECT COUNT(*) FROM "fa_review_extra"') == 1


def test_old_w46minor1_rollback_blocked_by_live_wal(tmp_path: Path, db_url: str) -> None:
    source = tmp_path / "flash_agent_console.db"
    _seed_sqlite(source)
    assert _run_tool(
        tmp_path, f"sqlite:///{source}", db_url, "--allow-empty-json", "--fresh"
    )["exit_code"] == 0
    writer = sqlite3.connect(source)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute(
            "INSERT INTO fa_users (id, username, display_name, password_hash, status,"
            " created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
            ("u-wal9", "u-wal9", "x", ADMIN_PASSWORD_HASH, "active", NOW, NOW),
        )
        writer.commit()
        result = _run_tool(tmp_path, f"sqlite:///{source}", db_url, "--rollback")
        print(
            "\nOLD-W46-R3-MINOR1 exit=",
            result["exit_code"],
            "error=",
            result["report"].get("error"),
        )
        assert result["exit_code"] == 1
        assert "-wal" in result["report"]["error"]
    finally:
        writer.close()
