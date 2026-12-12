"""遥测批量上报落库（需求 §8.4：按分钟/5 分钟聚合，保留策略可配置）。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from console.db.dialect import get_profile
from console.db.models import MetricSample
from console.db.retry import run_with_retry
from console.db.upsert import upsert_statement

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


def _execute_upsert(db: Session, statement: Any) -> None:
    """执行单条 upsert（一个 SAVEPOINT 的范围）。

    为什么要 SAVEPOINT（M-1 / 40001 有界重试）：PG 上一条语句因 ``40001`` 失败后整个事务
    进入 aborted 状态，直接重试只会拿到 ``25P02``；用 SAVEPOINT 把失败**只**回滚到本条语句
    之前，``run_with_retry`` 才能在同一次请求事务里重试（SQLite 侧 savepoint 是内存操作，无成本）。
    """
    with db.begin_nested():
        db.execute(statement)


def ingest_batch(
    db: Session,
    *,
    runtime_id: str,
    samples: list[dict[str, Any]],
    bucket_seconds: int = 60,
) -> dict[str, Any]:
    """把 Runtime 的批量样本按桶累加；返回接收数量与被拒绝数量。

    C-03：落库为**原子 upsert**（``INSERT ... ON CONFLICT(runtime_id, bucket_start)
    DO UPDATE``）。旧实现是「先 SELECT 未命中再 INSERT」，并发下两个批次会同时判定
    未命中，后写者触发 ``UNIQUE constraint failed`` → ``IntegrityError`` → 紧随其后的
    ``PendingRollbackError`` 让整批遥测 NACK（样本静默丢失）。

    m-1（W3-6 R1）：语句构造统一走 :func:`console.db.upsert.upsert_statement`（设计 §5.2
    的唯一入口），不再就地拼 ``profile.insert_statement(...).on_conflict_do_update(...)``，
    避免两套 upsert 语义长期分叉。

    M-1（W3-6 R1）：本语句是**幂等** upsert（冲突即累加，重放不会多算），因此作为
    ``run_with_retry`` 的生产调用点：``40001/40P01`` 在请求链路内被有界重试消化，
    重试耗尽才向上抛（API 层映射 503）。
    """
    accepted = 0
    rejected = 0
    profile = get_profile(db.get_bind())
    for sample in samples[:MAX_BATCH_SAMPLES]:
        try:
            bucket = _bucket(sample.get("bucket_start"), bucket_seconds)
            count = max(0, int(sample.get("sample_count", 0)))
            success = max(0, int(sample.get("success_count", 0)))
            errors = max(0, int(sample.get("error_count", 0)))
            avg = sample.get("model_calls_avg")
            statement = upsert_statement(
                db,
                MetricSample,
                {
                    "runtime_id": runtime_id,
                    "bucket_start": bucket,
                    "sample_count": count,
                    "success_count": success,
                    "error_count": errors,
                    "ttft_p95_ms": _int_opt(sample.get("ttft_p95_ms")),
                    "ttfv_p95_ms": _int_opt(sample.get("ttfv_p95_ms")),
                    "total_p95_ms": _int_opt(sample.get("total_p95_ms")),
                    "model_calls_avg": float(avg) if avg is not None else None,
                    "created_at": utc_now(),
                },
                index_elements=[MetricSample.runtime_id, MetricSample.bucket_start],
                update=lambda excluded: {
                    "sample_count": MetricSample.sample_count + excluded.sample_count,
                    "success_count": MetricSample.success_count + excluded.success_count,
                    "error_count": MetricSample.error_count + excluded.error_count,
                    "ttft_p95_ms": _max_nullable(
                        profile, MetricSample.ttft_p95_ms, excluded.ttft_p95_ms
                    ),
                    "ttfv_p95_ms": _max_nullable(
                        profile, MetricSample.ttfv_p95_ms, excluded.ttfv_p95_ms
                    ),
                    "total_p95_ms": _max_nullable(
                        profile, MetricSample.total_p95_ms, excluded.total_p95_ms
                    ),
                    "model_calls_avg": func.coalesce(
                        excluded.model_calls_avg, MetricSample.model_calls_avg
                    ),
                },
            )
            run_with_retry(db.get_bind(), lambda: _execute_upsert(db, statement))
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


def _int_opt(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _max_nullable(profile: Any, current: Any, candidate: Any) -> Any:
    """``max(a, b)`` 且忽略 NULL：``NULLIF(MAX(COALESCE(a,-1), COALESCE(b,-1)), -1)``。

    「逐行最大值」两方言函数名不同（SQLite 标量 ``max()`` / PG ``greatest()``），
    统一走方言 profile，业务层不判断方言（v1.1 §5.2）。
    """
    return func.nullif(
        profile.greatest(func.coalesce(current, -1), func.coalesce(candidate, -1)), -1
    )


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
