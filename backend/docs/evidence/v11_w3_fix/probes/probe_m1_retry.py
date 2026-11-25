"""M-1 证据（重试侧）：``run_with_retry`` 的生产调用点 + 真实 40001 在请求链路内被消化。

baseline（036dbb8）：``run_with_retry`` 只有定义与单测，生产代码 0 调用点（死代码）。
fix：``telemetry_service.ingest_batch``（幂等 upsert + SAVEPOINT）是生产调用点；
     探针把一个**服务端真实产生**的 40001 注入该调用点的执行单元，首次失败、第二次成功，
     断言 accepted=1 且落库 1 行（重试在业务链路内被消化，不冒泡成 500/503）。
"""

from __future__ import annotations

import ast
import os
from pathlib import Path
from typing import Any

from _probe_common import TREE, capture_logger, isolated_schema, migrate, schema_url, write_json

LABEL = os.environ.get("PROBE_LABEL", "unknown")
os.environ.setdefault("FA_ALLOW_INSECURE_PG", "1")

CASE = "m1_retry"
SKIP_DIRS = {"tests", "migrations", ".venv", "var", "docs", "deploy"}


def _production_call_sites(name: str) -> list[str]:
    sites: list[str] = []
    for path in sorted(TREE.glob("**/*.py")):
        if set(path.relative_to(TREE).parts) & SKIP_DIRS:
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:  # pragma: no cover
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                called = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
                if called == name:
                    sites.append(f"{path.relative_to(TREE)}:{node.lineno}")
    return sites


def _real_40001(engine) -> BaseException:
    """制造并捕获一个**服务端真实产生**的 40001（返回 SQLAlchemy 包装异常）。"""
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE IF NOT EXISTS conflict_probe (id int PRIMARY KEY)")
        conn.exec_driver_sql("INSERT INTO conflict_probe (id) VALUES (1) ON CONFLICT DO NOTHING")
    left = engine.connect().execution_options(isolation_level="REPEATABLE READ")
    right = engine.connect().execution_options(isolation_level="REPEATABLE READ")
    left_tx = left.begin()
    right_tx = right.begin()
    try:
        left.exec_driver_sql("SELECT id FROM conflict_probe WHERE id = 1").all()
        right.exec_driver_sql("SELECT id FROM conflict_probe WHERE id = 1").all()
        left.exec_driver_sql("UPDATE conflict_probe SET id = id WHERE id = 1")
        left_tx.commit()
        try:
            right.exec_driver_sql("UPDATE conflict_probe SET id = id WHERE id = 1")
        except Exception as exc:  # noqa: BLE001 - 这就是要找的真实 40001
            assert str(exc.orig.sqlstate) == "40001", exc
            return exc
        raise AssertionError("预期服务端返回 40001")
    finally:
        right_tx.rollback()
        left.close()
        right.close()


def _behavior() -> dict[str, Any]:
    import importlib

    from console.db.base import create_db_engine, create_session_factory
    from console.db.models import MetricSample, Runtime

    telemetry = importlib.import_module("console.services.telemetry_service")
    seam = getattr(telemetry, "_execute_upsert", None)
    if seam is None:
        return {
            "behavior": "not_applicable",
            "reason": "baseline 没有生产调用点：ingest_batch 内联拼 upsert，未接 run_with_retry",
        }

    with isolated_schema("w3fix_m1r") as schema:
        url = schema_url(schema)
        migrate(url, "head")
        engine = create_db_engine(url)
        factory = create_session_factory(engine)
        try:
            conflict = _real_40001(engine)
            attempts: list[int] = []
            real_seam = telemetry._execute_upsert

            def flaky(db, statement):  # noqa: ANN001, ANN202 - 注入一次真实 40001
                attempts.append(1)
                if len(attempts) == 1:
                    raise conflict
                return real_seam(db, statement)

            telemetry._execute_upsert = flaky
            try:
                with factory() as db:
                    db.add(
                        Runtime(
                            id="rt-retry-probe",
                            name="rt-retry-probe",
                            status="online",
                            created_at="2026-11-25T00:00:00Z",
                            updated_at="2026-11-25T00:00:00Z",
                        )
                    )
                    db.commit()
                    with capture_logger("flashagent.console.db.retry") as retry_logs:
                        result = telemetry.ingest_batch(
                            db,
                            runtime_id="rt-retry-probe",
                            samples=[
                                {
                                    "bucket_start": "2026-11-25T02:00:11Z",
                                    "sample_count": 4,
                                    "success_count": 4,
                                    "error_count": 0,
                                    "ttft_p95_ms": 100,
                                }
                            ],
                        )
                    db.commit()
                    rows = db.query(MetricSample).count()
                    sample_count = db.query(MetricSample).one().sample_count
            finally:
                telemetry._execute_upsert = real_seam
        finally:
            engine.dispose()

    return {
        "behavior": "retried_in_request_path",
        "injected_sqlstate": str(conflict.orig.sqlstate),
        "attempts": len(attempts),
        "accepted": result["accepted"],
        "rows_written": rows,
        "sample_count": sample_count,
        "retry_log_lines": [line for line in retry_logs.messages][:5],
    }


def main() -> dict[str, Any]:
    payload: dict[str, Any] = {
        "case": CASE,
        "label": LABEL,
        "tree": str(TREE),
        "run_with_retry_production_call_sites": _production_call_sites("run_with_retry"),
        "map_db_error_production_call_sites": _production_call_sites("map_db_error"),
        "classify_production_call_sites": _production_call_sites("classify"),
    }
    payload.update(_behavior())
    return payload


if __name__ == "__main__":
    data = main()
    path = write_json(f"{CASE}_{LABEL}.json", data)
    print(f"[probe] {CASE} {LABEL}: sites={len(data['run_with_retry_production_call_sites'])} "
          f"behavior={data['behavior']} attempts={data.get('attempts')} -> {path}")
