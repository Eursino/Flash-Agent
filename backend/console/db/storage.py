"""存储守卫：磁盘空间 fail-closed（需求 §8.1、C-05）。

设计原则
--------
- **写入前预检**：所有写请求（POST/PUT/PATCH/DELETE）在进入业务逻辑前，由方言 profile
  的 ``assert_capacity`` 检查可用空间（PG 模式看数据库卷/服务端容量），低于阈值直接
  507 拒绝，不产生半截事务；
- **运行期兜底**：PG 在写入瞬间返回 ``53100 disk_full`` 时，由
  ``console/db/errors.classify`` 映射为 507 ``STORAGE_FULL``，并明确「本次操作未生效」
  ——绝不重试、绝不吞掉错误；
- **只读可用**：磁盘满时读接口与健康检查仍可工作，便于人工导出与排障。

阈值：``FA_MIN_FREE_DISK_MB``（默认 50 MiB）。备份需要约等于库大小的额外空间，
``backup_service`` 会按库大小抬高本次阈值。

v1.1 W4-6：SQLite 退役，本模块不再包含 sqlite3 异常解包/文件级库探测
（``unwrap_sqlite_error`` / ``database_file`` / ``assert_engine_storage`` 已删除）；
PG 侧容量语义由 ``console/db/dialect/postgres.py`` 承担。
"""

from __future__ import annotations

import os
import shutil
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

