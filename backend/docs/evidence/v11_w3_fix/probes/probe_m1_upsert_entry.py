"""m-1 证据：``upsert_statement()`` 是否被生产代码调用（baseline 死代码 vs fix 唯一入口）。

1. AST：``upsert_statement`` 在业务代码里的调用点（baseline 应为 0）；
2. 源码：``telemetry_service`` 是否还内联拼 ``on_conflict_do_update``（baseline 是）；
3. 行为：SQLite 上两批同桶样本仍累加为一行（重构未改变语义）。
"""

from __future__ import annotations

import ast
import os
import sqlite3
import tempfile
from pathlib import Path
from typing import Any

from _probe_common import TREE, migrate, write_json

LABEL = os.environ.get("PROBE_LABEL", "unknown")
CASE = "m1_upsert_entry"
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


def _behavior() -> dict[str, Any]:
    from console.db.base import create_db_engine, create_session_factory
    from console.db.models import MetricSample, Runtime
    from console.services import telemetry_service

    tmp = Path(tempfile.mkdtemp())
    db_path = tmp / "probe.db"
    url = f"sqlite:///{db_path}"
    migrate(url, "head")
    engine = create_db_engine(url)
    factory = create_session_factory(engine)
    try:
        with factory() as db:
            db.add(
                Runtime(
                    id="rt-m1-probe",
                    name="rt-m1-probe",
                    status="online",
                    created_at="2026-11-25T00:00:00Z",
                    updated_at="2026-11-25T00:00:00Z",
                )
            )
            db.commit()
            base = {
                "bucket_start": "2026-11-25T03:00:05Z",
                "success_count": 2,
                "error_count": 0,
                "ttft_p95_ms": 90,
            }
            first = telemetry_service.ingest_batch(
                db, runtime_id="rt-m1-probe", samples=[{**base, "sample_count": 2}]
            )
            second = telemetry_service.ingest_batch(
                db, runtime_id="rt-m1-probe", samples=[{**base, "sample_count": 3}]
            )
            db.commit()
            rows = db.query(MetricSample).all()
            result = {
                "accepted": [first["accepted"], second["accepted"]],
                "rows": len(rows),
                "sample_count": rows[0].sample_count if rows else None,
                "upsert_accumulated": len(rows) == 1 and rows[0].sample_count == 5,
            }
    finally:
        engine.dispose()

    # 直读库文件确认（绕开 ORM 身份映射）
    with sqlite3.connect(db_path) as conn:
        result["sqlite_rows"] = conn.execute(
            "SELECT runtime_id, bucket_start, sample_count FROM fa_metric_samples"
        ).fetchall()
    return result


def _call_counts(path: Path, names: set[str]) -> dict[str, int]:
    """按 AST 统计调用次数（不进注释/docstring，避免误判）。"""
    counts = {name: 0 for name in names}
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except SyntaxError:  # pragma: no cover
        return counts
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            called = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
            if called in counts:
                counts[called] += 1
    return counts


def main() -> dict[str, Any]:
    telemetry_path = TREE / "console" / "services" / "telemetry_service.py"
    counted = _call_counts(telemetry_path, {"upsert_statement", "on_conflict_do_update", "insert_statement"})
    return {
        "case": CASE,
        "label": LABEL,
        "tree": str(TREE),
        "upsert_statement_production_call_sites": _production_call_sites("upsert_statement"),
        "telemetry_call_counts": counted,
        "behavior": _behavior(),
    }


if __name__ == "__main__":
    payload = main()
    path = write_json(f"{CASE}_{LABEL}.json", payload)
    print(
        f"[probe] {CASE} {LABEL}: entry_sites={len(payload['upsert_statement_production_call_sites'])} "
        f"counts={payload['telemetry_call_counts']} "
        f"accumulated={payload['behavior']['upsert_accumulated']} -> {path}"
    )
