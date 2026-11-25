"""C-05：SQLite 磁盘满 fail-closed。

验证：
- 写请求在空间不足时被 507 STORAGE_FULL 拒绝，且不落任何业务数据（无半截事务）；
- 读请求与 /health 仍可用（便于排障与导出）；
- /ready 在存储不可写时 503（编排器摘流量）；
- 备份在空间不足时 fail-closed，不产生半截备份文件；
- sqlite ``disk is full`` 运行期错误映射为 507，``database is locked`` 映射为 503。

阈值来源：``Settings.min_free_disk_bytes``（环境变量 ``FA_MIN_FREE_DISK_BYTES``）；
测试直接修改 ``app.state.settings``，避免依赖进程级环境变量与 fixture 创建顺序。
"""

from __future__ import annotations

import sqlite3

import pytest

# v1.1 设计 §9.2：本文件断言 SQLite 专有语义（文件库/WAL/写闸/PRAGMA/DDL 基线），
# PG 全量矩阵用 -m "not sqlite_only" 排除；随 SQLite 路径退役（W4）整块删除。
pytestmark = pytest.mark.sqlite_only

from console.db.storage import (
    StorageFullError,
    assert_storage_writable,
    is_busy_error,
    is_disk_full_error,
    storage_status,
)

HUGE_REQUIREMENT_BYTES = 50_000_000 * 1024 * 1024  # ~48 TiB：任何测试机都不可能满足


def force_storage_full(app) -> None:
    app.state.settings.min_free_disk_bytes = HUGE_REQUIREMENT_BYTES


def test_storage_status_reports_not_writable(tmp_path) -> None:
    status = storage_status(tmp_path, min_free=HUGE_REQUIREMENT_BYTES)
    assert status["writable"] is False
    assert status["min_free_bytes"] > status["free_bytes"]

    with pytest.raises(StorageFullError) as excinfo:
        assert_storage_writable(tmp_path, min_free=HUGE_REQUIREMENT_BYTES)
    assert "free_bytes" in excinfo.value.details
    assert "min_free_bytes" in excinfo.value.details


def test_write_rejected_without_side_effects(app, client, admin_headers) -> None:
    from console.db.models import Node

    with app.state.session_factory() as db:
        before = db.query(Node).count()

    force_storage_full(app)
    response = client.post(
        "/api/v1/nodes",
        json={"name": "node-disk-full", "host_label": "test"},
        headers=admin_headers,
    )
    assert response.status_code == 507, response.text
    body = response.json()
    assert body["error"]["code"] == "STORAGE_FULL"
    assert body["error"]["details"]["retryable"] is False
    assert "磁盘" in body["error"]["message"]

    with app.state.session_factory() as db:
        assert db.query(Node).count() == before
        assert db.query(Node).filter(Node.name == "node-disk-full").first() is None


def test_read_and_liveness_still_work_when_disk_full(app, client, admin_headers) -> None:
    force_storage_full(app)
    assert client.get("/health").status_code == 200
    # 读接口不受影响（仅写入口被拦截）
    assert client.get("/api/v1/nodes", headers=admin_headers).status_code == 200


def test_ready_returns_503_when_storage_full(app, client) -> None:
    force_storage_full(app)
    response = client.get("/ready")
    assert response.status_code == 503, response.text
    body = response.json()
    assert body["status"] == "storage_full"
    assert body["storage"]["writable"] is False


def test_backup_fails_closed_when_storage_full(app, client, admin_headers) -> None:
    from pathlib import Path

    from console.db.models import Backup

    force_storage_full(app)
    response = client.post("/api/v1/backups", headers=admin_headers)
    assert response.status_code == 507, response.text
    assert response.json()["error"]["code"] == "STORAGE_FULL"

    with app.state.session_factory() as db:
        assert db.query(Backup).count() == 0
    backup_dir = Path(app.state.settings.backup_dir)
    assert list(backup_dir.glob("*.db")) == []


def test_guard_can_be_disabled(app, client, admin_headers) -> None:
    """排障时可通过 FA_STORAGE_GUARD_ENABLED=false 关闭写前预检（默认开启）。"""
    force_storage_full(app)
    app.state.settings.storage_guard_enabled = False
    response = client.post(
        "/api/v1/nodes",
        json={"name": "node-guard-off", "host_label": "test"},
        headers=admin_headers,
    )
    assert response.status_code == 201, response.text


def test_sqlite_error_classification() -> None:
    assert is_disk_full_error(sqlite3.OperationalError("database or disk is full"))
    assert is_disk_full_error(sqlite3.OperationalError("disk is full"))
    assert not is_disk_full_error(sqlite3.OperationalError("no such table: x"))
    assert is_busy_error(sqlite3.OperationalError("database is locked"))
    assert not is_busy_error(sqlite3.OperationalError("disk I/O error"))
