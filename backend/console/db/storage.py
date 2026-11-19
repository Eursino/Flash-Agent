"""存储守卫：SQLite 磁盘满 fail-closed（需求 §8.1、C-05）。

设计原则
--------
- **写入前预检**：所有写请求（POST/PUT/PATCH/DELETE）在进入业务逻辑前检查数据库所在卷的可用空间，
  低于阈值直接 507 拒绝，不产生半截事务、不写坏 WAL；
- **运行期兜底**：SQLite 在写入瞬间返回 ``disk is full`` 时，统一映射为 507 ``STORAGE_FULL``，
  并明确「本次操作未生效」——绝不重试、绝不吞掉错误；
- **只读可用**：磁盘满时读接口与健康检查仍可工作，便于人工导出与排障。

阈值：``FA_MIN_FREE_DISK_MB``（默认 64 MiB）。备份需要约等于库大小的额外空间，
``backup_service`` 会按库大小抬高本次阈值。
"""

from __future__ import annotations

import os
import shutil
import sqlite3
from pathlib import Path

DEFAULT_MIN_FREE_MB = 50


class StorageFullError(RuntimeError):
    """磁盘空间不足：本次写入未执行（fail-closed）。"""

    def __init__(self, message: str, *, details: dict[str, object] | None = None) -> None:
        super().__init__(message)
        self.details = details or {}


def min_free_bytes() -> int:
    try:
        megabytes = int(os.environ.get("FA_MIN_FREE_DISK_MB", DEFAULT_MIN_FREE_MB))
    except ValueError:
        megabytes = DEFAULT_MIN_FREE_MB
    return max(1, megabytes) * 1024 * 1024


def free_bytes(path: str | Path) -> int:
    target = Path(path)
    probe = target if target.exists() else target.parent
    usage = shutil.disk_usage(str(probe))
    return usage.free


def storage_status(path: str | Path, *, min_free: int | None = None) -> dict[str, object]:
    threshold = min_free if min_free is not None else min_free_bytes()
    free = free_bytes(path)
    return {
        "path": str(path),
        "free_bytes": free,
        "min_free_bytes": threshold,
        "writable": free >= threshold,
    }


def assert_storage_writable(path: str | Path, *, min_free: int | None = None) -> dict[str, object]:
    """空间不足时抛 :class:`StorageFullError`；否则返回状态字典。"""
    status = storage_status(path, min_free=min_free)
    if not status["writable"]:
        raise StorageFullError(
            "磁盘可用空间不足，已拒绝本次写入（fail-closed）",
            details={k: status[k] for k in ("free_bytes", "min_free_bytes", "path")},
        )
    return status


def database_file(engine) -> Path | None:  # noqa: ANN001 - 避免与 sqlalchemy 循环导入
    raw = getattr(getattr(engine, "url", None), "database", None)
    if not raw or raw == ":memory:":
        return None
    return Path(raw)


def assert_engine_storage(
    engine, *, extra_bytes: int = 0, min_free: int | None = None
) -> dict[str, object]:  # noqa: ANN001
    """按数据库文件所在卷校验空间；``extra_bytes`` 用于备份等临时放大需求。"""
    path = database_file(engine)
    if path is None:
        return {"skipped": True, "reason": "in-memory database"}
    threshold = (min_free if min_free is not None else min_free_bytes()) + max(0, extra_bytes)
    return assert_storage_writable(path, min_free=threshold)


def unwrap_sqlite_error(exc: BaseException) -> sqlite3.Error | None:
    """取出被 SQLAlchemy 包装的 sqlite3 异常（C-01）。

    SQLAlchemy 把驱动异常包装成 ``sqlalchemy.exc.OperationalError``，它**不是**
    ``sqlite3.OperationalError`` 的子类；只判 ``isinstance(exc, sqlite3.OperationalError)``
    会让 busy/磁盘满 的专用映射全部变成死代码（最终落到 500）。这里统一解包 ``exc.orig``。
    """
    if isinstance(exc, sqlite3.Error):
        return exc
    original = getattr(exc, "orig", None)
    if isinstance(original, sqlite3.Error):
        return original
    return None


def is_disk_full_error(exc: BaseException) -> bool:
    error = unwrap_sqlite_error(exc)
    if error is None:
        return False
    message = str(error).lower()
    return "disk is full" in message or "database or disk is full" in message or "enospc" in message


def is_busy_error(exc: BaseException) -> bool:
    error = unwrap_sqlite_error(exc)
    if error is None:
        return False
    message = str(error).lower()
    return "database is locked" in message or "database is busy" in message
