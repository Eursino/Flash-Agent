"""SQLite 文件级在线备份实现（**过渡期专属，W3-7 移出运行时模块，W4-6 整块删除**）。

v1.1 D1=A：PostgreSQL 是唯一发布目标，``console/db/backup.py`` 只保留
``pg_dump``/``pg_restore``。SQLite 的 sqlite3 Online Backup API 实现（v1.0 行为，
逐字搬移、语义不变）收敛到本模块，只由 ``console.db.dialect.sqlite.SQLiteProfile``
在**过渡期回归**里调用；SQLite 方言分支退役时本文件与 ``dialect/sqlite.py``
一起删除。

纪律（不变）：
- 在线备份用 ``Connection.backup``，WAL 下无需停机；
- 备份产物做 ``integrity_check`` + ``foreign_key_check`` + 表数校验；
- 恢复先留 ``.pre-restore`` 副本，再就地覆盖并清 WAL/SHM。
"""

from __future__ import annotations

import shutil
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import Engine

from console.db.backup import BackupError, BackupResult, _sha256_file, _utc_now

#: 打开源库的忙等（毫秒）。与 v1.0 ``console.db.base.BUSY_TIMEOUT_MS`` 同值
#: （W3-7 后该常量随写闸实现留在 ``dialect/sqlite.py``，这里独立成常量避免
#: 备份路径再反向依赖运行时门面）。
SQLITE_BACKUP_BUSY_TIMEOUT_MS = 5000


def database_path(engine: Engine) -> Path:
    """SQLite 引擎的库文件路径（内存库拒绝在线备份）。"""
    raw = engine.url.database
    if not raw or raw == ":memory:":
        raise BackupError("内存数据库不支持在线备份")
    return Path(raw)


def create_backup(engine: Engine, backup_dir: str | Path, *, label: str = "") -> BackupResult:
    """创建一致性在线备份并返回元数据（调用方负责写入 fa_backups）。"""
    source_path = database_path(engine)
    if not source_path.exists():
        raise BackupError(f"数据库文件不存在: {source_path}")

    target_dir = Path(backup_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    suffix = f"-{label}" if label else ""
    backup_id = str(uuid.uuid4())
    target_path = target_dir / f"flash_agent_console-{stamp}-{backup_id[:8]}{suffix}.db"

    started_at = _utc_now()
    try:
        with sqlite3.connect(
            str(source_path), timeout=SQLITE_BACKUP_BUSY_TIMEOUT_MS / 1000
        ) as src:
            src.execute("PRAGMA busy_timeout=5000")
            with sqlite3.connect(str(target_path)) as dst:
                src.backup(dst)
                dst.execute("PRAGMA journal_mode=DELETE")
    except sqlite3.Error as exc:  # pragma: no cover - 依赖文件系统故障
        raise BackupError(f"在线备份失败: {exc}") from exc

    verify_backup(target_path)
    return BackupResult(
        id=backup_id,
        file_path=str(target_path),
        size_bytes=target_path.stat().st_size,
        checksum=_sha256_file(target_path),
        started_at=started_at,
        completed_at=_utc_now(),
        dialect="sqlite",
        backup_format="sqlite",
    )


def verify_backup(path: str | Path, *, expected_tables: int | None = None) -> dict[str, object]:
    """校验备份可用性：integrity_check / foreign_key_check / 表数量。"""
    backup_path = Path(path)
    if not backup_path.exists():
        raise BackupError(f"备份文件不存在: {backup_path}")
    try:
        with sqlite3.connect(f"file:{backup_path}?mode=ro", uri=True) as conn:
            integrity = conn.execute("PRAGMA integrity_check").fetchone()
            if not integrity or integrity[0] != "ok":
                raise BackupError(f"integrity_check 失败: {integrity}")
            fk_violations = conn.execute("PRAGMA foreign_key_check").fetchall()
            if fk_violations:
                raise BackupError(f"foreign_key_check 发现 {len(fk_violations)} 条违规")
            tables = [
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name NOT LIKE 'sqlite_%' AND name != 'alembic_version' ORDER BY name"
                )
            ]
    except sqlite3.Error as exc:
        raise BackupError(f"备份校验失败: {exc}") from exc

    if expected_tables is not None and len(tables) != expected_tables:
        raise BackupError(f"表数量不符：期望 {expected_tables}，实际 {len(tables)}")
    return {"integrity": "ok", "foreign_key_violations": 0, "tables": tables}


def restore_backup(
    backup_path: str | Path, target_path: str | Path, *, safety_copy: bool = True
) -> dict[str, object]:
    """从备份恢复到目标库（就地恢复，不删除目标文件）。

    恢复前先把现有目标库另存为 `.pre-restore` 副本，避免恢复失败造成数据丢失。
    恢复后重新校验 integrity / foreign_key。
    """
    backup = Path(backup_path)
    target = Path(target_path)
    verify_backup(backup)

    safety_path: Path | None = None
    if safety_copy and target.exists():
        safety_path = target.with_suffix(target.suffix + ".pre-restore")
        shutil.copy2(target, safety_path)

    try:
        # 清掉目标库残留的 WAL/SHM，否则就地覆盖会出现 database is locked 或脏页
        if target.exists():
            with sqlite3.connect(str(target)) as checkpoint:
                checkpoint.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        for suffix in ("-wal", "-shm"):
            Path(f"{target}{suffix}").unlink(missing_ok=True)
        with sqlite3.connect(str(backup)) as src, sqlite3.connect(str(target)) as dst:
            src.backup(dst)
        with sqlite3.connect(str(target)) as dst:
            dst.execute("PRAGMA journal_mode=WAL")
    except sqlite3.Error as exc:
        raise BackupError(f"恢复失败: {exc}") from exc

    report = verify_backup(target)
    report["safety_copy"] = str(safety_path) if safety_path else None
    report["checksum"] = _sha256_file(target)
    return report
