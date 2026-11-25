"""备份服务：在线备份 + 校验 + 恢复，并写 fa_backups 记录。"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from console.api.errors import ApiError
from console.db.backup import BackupError, create_backup, restore_backup, verify_backup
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
    # C-05：备份需要与库文件大小相当的额外空间；空间不足时 fail-closed，避免写出半截备份文件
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
    )
    db.add(record)
    db.flush()
    try:
        result = create_backup(engine, backup_dir, label=label)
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
    db.add(record)
    db.flush()
    return record


def list_backups(db: Session, *, limit: int = 20) -> list[Backup]:
    return list(
        db.scalars(select(Backup).order_by(Backup.started_at.desc()).limit(limit)).all()
    )


def verify(backup_id: str, db: Session) -> dict[str, object]:
    record = db.get(Backup, backup_id)
    if record is None:
        raise ApiError(404, "BACKUP_NOT_FOUND", "备份记录不存在")
    if not Path(record.file_path).exists():
        raise ApiError(409, "BACKUP_FILE_MISSING", "备份文件不存在")
    try:
        return verify_backup(record.file_path)
    except BackupError as exc:
        raise ApiError(409, "BACKUP_INVALID", "备份校验失败", details={"reason": str(exc)[:200]})


def restore(backup_id: str, db: Session, *, target_path: str) -> dict[str, object]:
    record = db.get(Backup, backup_id)
    if record is None:
        raise ApiError(404, "BACKUP_NOT_FOUND", "备份记录不存在")
    try:
        report = restore_backup(record.file_path, target_path)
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
    }
