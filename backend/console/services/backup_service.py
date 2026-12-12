"""备份服务：在线备份 + 校验 + 恢复，并写 fa_backups 记录。

v1.1 起**全部经 ``StorageProfile`` 契约**（不再直连 SQLite 函数）：
SQLite → 在线备份 API；PostgreSQL → ``pg_dump -Fc``。业务层不判断方言。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from console.api.errors import ApiError
from console.db.backup import BackupError
from console.db.dialect import get_profile
from console.db.models import Backup
from console.db.storage import StorageFullError


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True, slots=True)
class BackupRecord:
    id: str
    file_path: str
    status: str
    size_bytes: int | None
    checksum: str | None


def run_backup(
    db: Session, *, engine, backup_dir: str, label: str = "", min_free: int | None = None
) -> Backup:
    # C-05：备份需要与库文件大小相当的额外空间；空间不足时 fail-closed，避免写出半截备份文件。
    # PG 侧 assert_capacity 只告警不阻断（真实磁盘满由服务器 53100 → 507 兜底）。
    profile = get_profile(engine)
    db_file = profile.local_file_path(engine)
    if db_file is not None and db_file.exists():
        try:
            profile.assert_capacity(
                engine, extra_bytes=db_file.stat().st_size, min_free=min_free
            )
        except StorageFullError as exc:
            raise ApiError(
                507, "STORAGE_FULL", "磁盘空间不足，无法创建一致性备份",
                details={**exc.details, "retryable": False},
            ) from exc

    record = Backup(
        id=str(uuid.uuid4()),
        file_path="",
        status="running",
        started_at=utc_now(),
        db_dialect=profile.name,
    )
    db.add(record)
    db.flush()
    try:
        result = profile.export_backup(engine, backup_dir, label=label)
    except BackupError as exc:
        record.status = "failed"
        record.error_message = str(exc)[:500]
        record.completed_at = utc_now()
        db.add(record)
        db.flush()
        raise ApiError(500, "BACKUP_FAILED", "备份失败", details={"reason": str(exc)[:200]})
    record.file_path = result.file_path
    record.status = "succeeded"
    record.size_bytes = result.size_bytes
    record.checksum = result.checksum
    record.completed_at = result.completed_at
    # v1.1：备份元数据落库（跨方言可对账：SQLite 文件库 vs PG custom 归档）
    record.db_dialect = result.dialect
    record.backup_format = result.backup_format
    record.server_version = result.server_version
    db.add(record)
    db.flush()
    return record


def list_backups(db: Session, *, limit: int = 20) -> list[Backup]:
    return list(
        db.scalars(select(Backup).order_by(Backup.started_at.desc()).limit(limit)).all()
    )


def _profile_for(db: Session):
    """按当前会话连接返回方言 profile（备份产物属于本部署的库，方言一致）。"""
    return get_profile(db.get_bind())


def verify(backup_id: str, db: Session) -> dict[str, object]:
    record = db.get(Backup, backup_id)
    if record is None:
        raise ApiError(404, "BACKUP_NOT_FOUND", "备份记录不存在")
    if not Path(record.file_path).exists():
        raise ApiError(409, "BACKUP_FILE_MISSING", "备份文件不存在")
    try:
        return _profile_for(db).verify_backup(record.file_path)
    except BackupError as exc:
        raise ApiError(409, "BACKUP_INVALID", "备份校验失败", details={"reason": str(exc)[:200]})


def restore(backup_id: str, db: Session, *, target_path: str) -> dict[str, object]:
    """恢复备份到目标。

    - 文件级方言（SQLite）：``target_path`` 是目标库文件路径；
    - 服务端方言（PG）：``target_path`` 是目标库 DSN，必须指向**已存在的空库**
      （恢复侧同样拒绝源库/非空库，见 ``console.db.backup.restore_postgres_backup``）。
    """
    record = db.get(Backup, backup_id)
    if record is None:
        raise ApiError(404, "BACKUP_NOT_FOUND", "备份记录不存在")
    try:
        report = _profile_for(db).restore_backup(record.file_path, target_path)
    except BackupError as exc:
        raise ApiError(500, "RESTORE_FAILED", "恢复失败", details={"reason": str(exc)[:200]})
    record.status = "restored"
    db.add(record)
    db.flush()
    return report


def backup_payload(record: Backup) -> dict:
    return {
        "id": record.id,
        "file_path": record.file_path,
        "status": record.status,
        "size_bytes": record.size_bytes,
        "checksum": record.checksum,
        "started_at": record.started_at,
        "completed_at": record.completed_at,
        "error_message": record.error_message,
        # v1.1 备份元数据（设计 §5.6）；历史记录为 None
        "db_dialect": record.db_dialect,
        "backup_format": record.backup_format,
        "server_version": record.server_version,
    }
