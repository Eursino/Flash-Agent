"""遥测批量上报落库（需求 §8.4：按分钟/5 分钟聚合，保留策略可配置）。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from console.db.models import MetricSample

MAX_BATCH_SAMPLES = 500


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _bucket(value: str | None, bucket_seconds: int) -> str:
    if value:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
        except ValueError:
            parsed = datetime.now(timezone.utc)
    else:
        parsed = datetime.now(timezone.utc)
    epoch = int(parsed.timestamp())
    start = epoch - (epoch % max(1, bucket_seconds))
    return datetime.fromtimestamp(start, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def ingest_batch(
    db: Session,
    *,
    runtime_id: str,
    samples: list[dict[str, Any]],
    bucket_seconds: int = 60,
) -> dict[str, Any]:
    """把 Runtime 的批量样本按桶累加；返回接收数量与被拒绝数量。"""
    accepted = 0
    rejected = 0
    for sample in samples[:MAX_BATCH_SAMPLES]:
        try:
            bucket = _bucket(sample.get("bucket_start"), bucket_seconds)
            row = db.scalar(
                select(MetricSample).where(
                    MetricSample.runtime_id == runtime_id,
                    MetricSample.bucket_start == bucket,
                )
            )
            count = max(0, int(sample.get("sample_count", 0)))
            success = max(0, int(sample.get("success_count", 0)))
            errors = max(0, int(sample.get("error_count", 0)))
            if row is None:
                row = MetricSample(
                    runtime_id=runtime_id,
                    bucket_start=bucket,
                    sample_count=0,
                    success_count=0,
                    error_count=0,
                    created_at=utc_now(),
                )
                db.add(row)
            row.sample_count += count
            row.success_count += success
            row.error_count += errors
            row.ttft_p95_ms = _max_opt(row.ttft_p95_ms, sample.get("ttft_p95_ms"))
            row.ttfv_p95_ms = _max_opt(row.ttfv_p95_ms, sample.get("ttfv_p95_ms"))
            row.total_p95_ms = _max_opt(row.total_p95_ms, sample.get("total_p95_ms"))
            avg = sample.get("model_calls_avg")
            if avg is not None:
                row.model_calls_avg = float(avg)
            db.add(row)
            accepted += 1
        except (TypeError, ValueError):
            rejected += 1
    db.flush()
    return {
        "accepted": accepted,
        "rejected": rejected,
        "bucket_seconds": bucket_seconds,
        "received_at": utc_now(),
    }


def _max_opt(current: int | None, value: Any) -> int | None:
    if value is None:
        return current
    try:
        candidate = int(value)
    except (TypeError, ValueError):
        return current
    return candidate if current is None else max(current, candidate)


def purge_expired(
    db: Session, *, retention_days: int = 30, now: datetime | None = None
) -> dict[str, Any]:
    """按保留策略清理指标桶（B-07：容量受控，默认 30 天）。

    返回删除数量与截止时间，便于审计与运维核对；保留期不允许小于 1 天，
    防止误配置把刚写入的指标删光。
    """
    if retention_days < 1:
        raise ValueError("retention_days 必须 >= 1")
    reference = now or datetime.now(timezone.utc)
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=timezone.utc)
    cutoff = reference - timedelta(days=retention_days)
    cutoff_text = cutoff.isoformat().replace("+00:00", "Z")
    deleted = (
        db.query(MetricSample)
        .filter(MetricSample.bucket_start < cutoff_text)
        .delete(synchronize_session=False)
    )
    db.flush()
    return {
        "deleted": int(deleted or 0),
        "cutoff": cutoff_text,
        "retention_days": retention_days,
        "purged_at": reference.isoformat().replace("+00:00", "Z"),
    }


def retention_stats(db: Session) -> dict[str, Any]:
    total = db.query(MetricSample).count()
    oldest = db.scalar(select(MetricSample.bucket_start).order_by(MetricSample.bucket_start))
    newest = db.scalar(
        select(MetricSample.bucket_start).order_by(MetricSample.bucket_start.desc())
    )
    return {"samples": total, "oldest_bucket": oldest, "newest_bucket": newest}
