"""DEF-004 / DEF-006 取证探针（修复前 / 修复后跑同一脚本对照）。

场景复刻 tester 的观测（报告 §8.1 / §2.6）：
1. 一个 TestRun 已被下发（``running``）但结果/ACK 始终没落库；距创建 25s（L1 timeout=10s）。
   - 修复前：兜底阈值 2×10+10=30s，25s 时仍是 ``running``，``in_flight_tasks=1``。
   - 修复后：阈值 10+10=20s，立即 ``timed_out``，``in_flight_tasks=0``。
2. 任务 ``succeeded`` 后 ``metrics.stage`` 的值（修复前停留 ``running``）。

用法（修复前用独立 worktree + PYTHONPATH 跑同一脚本）：
    python scripts/probes/probe_def006_def004.py --out /tmp/xx.json
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def migrate(db_url: str) -> None:
    from alembic import command
    from alembic.config import Config

    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "console" / "migrations"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    command.upgrade(cfg, "head")


def build_app(db_url: str, backup_dir: str):
    from console.config import Settings
    from console.main import create_app

    settings = Settings(
        env="test",
        database_url=db_url,
        backup_dir=backup_dir,
        session_secret="def006-def004-probe-secret-32-chars!!",
        session_ttl_seconds=3600,
        cookie_secure=False,
        allowed_origins="http://localhost:5173",
        db_fs_guard_enabled=False,
    )
    return create_app(settings)


def iso(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def make_runtime(app, name: str) -> str:
    from console.db.models import Runtime

    runtime_id = str(uuid.uuid4())
    with app.state.session_factory() as db:
        db.add(
            Runtime(
                id=runtime_id,
                node_id=None,
                name=name,
                status="online",
                runtime_version="0.1.0",
                protocol_version="1.0",
                capabilities_json="[]",
                created_at=iso(datetime.now(timezone.utc)),
                updated_at=iso(datetime.now(timezone.utc)),
            )
        )
        db.commit()
    return runtime_id


def make_run(app, runtime_id: str, timeout_seconds: int = 10) -> str:
    from console.services import test_service

    with app.state.session_factory() as db:
        run, _ = test_service.create_test_run(
            db,
            runtime_id=runtime_id,
            level="health",
            mode="direct",
            prompt="probe",
            tool_policy="mock_write_tools",
            timeout_seconds=timeout_seconds,
            save_transcript=False,
            idempotency_key=str(uuid.uuid4()),
            created_by=None,
        )
        db.commit()
        return run.id


def in_flight(app, runtime_id: str) -> int:
    from console.api.routes.fleet import _runtimes_payload
    from console.db.models import Runtime

    with app.state.session_factory() as db:
        return _runtimes_payload([db.get(Runtime, runtime_id)], db)[0]["in_flight_tasks"]


def scenario_def006(app) -> dict:
    from console.control.hub import ControlHub
    from console.control.plane import ControlPlane
    from console.db.base import begin_immediate
    from console.db.models import TestRun
    from console.services import test_service

    runtime_id = make_runtime(app, "probe-def006")
    run_id = make_run(app, runtime_id, timeout_seconds=10)
    with app.state.session_factory() as db:
        run = db.get(TestRun, run_id)
        test_service.mark_running(db, run)
        test_service.apply_progress(db, run, {"stage": "running"})
        db.commit()
        run = db.get(TestRun, run_id)
        run.created_at = iso(datetime.now(timezone.utc) - timedelta(seconds=25))
        db.add(run)
        db.commit()

    before_count = in_flight(app, runtime_id)
    plane = ControlPlane(
        app.state.session_factory,
        app.state.settings,
        hub=ControlHub(app.state.session_factory, app.state.settings),
    )
    with app.state.session_factory() as db:
        begin_immediate(db)
        plane._sweep_stale_operations(db)
        db.commit()
        run = db.get(TestRun, run_id)
        status_after_sweep = run.status
        metrics_after_sweep = json.loads(run.metrics_json or "{}")
    after_count = in_flight(app, runtime_id)
    return {
        "age_seconds": 25,
        "request_timeout_seconds": 10,
        "status_after_sweep": status_after_sweep,
        "metrics_stage": metrics_after_sweep.get("stage"),
        "in_flight_before_sweep": before_count,
        "in_flight_after_sweep": after_count,
        "defect_reproduced": status_after_sweep == "running" and after_count == 1,
    }


def scenario_def004(app) -> dict:
    from console.db.models import TestRun
    from console.services import test_service

    runtime_id = make_runtime(app, "probe-def004")
    run_id = make_run(app, runtime_id, timeout_seconds=10)
    with app.state.session_factory() as db:
        run = db.get(TestRun, run_id)
        test_service.mark_running(db, run)
        test_service.apply_progress(db, run, {"stage": "running"})
        test_service.apply_result(
            db,
            run,
            {"status": "succeeded", "passed": True, "model_calls": 2, "finish_reason": "stop"},
        )
        db.commit()
        run = db.get(TestRun, run_id)
        metrics = json.loads(run.metrics_json or "{}")
        return {
            "status": run.status,
            "metrics_stage": metrics.get("stage"),
            "defect_reproduced": run.status == "succeeded" and metrics.get("stage") == "running",
        }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    parser.add_argument("--label", default="")
    args = parser.parse_args()

    os.environ.pop("FA_LAST_GOOD_PROBE", None)
    os.environ.setdefault("FA_MASTER_KEY", "def006-def004-probe-master-key-32ch!")
    workdir = Path(tempfile.mkdtemp(prefix="fa-def006-", dir="/dev/shm"))
    db_url = f"sqlite:///{workdir / 'console.db'}"
    migrate(db_url)
    app = build_app(db_url, str(workdir / "backups"))
    payload = {"label": args.label, "root": str(ROOT)}
    try:
        payload["def006"] = scenario_def006(app)
        payload["def004"] = scenario_def004(app)
    finally:
        engine = getattr(app.state, "engine", None)
        if engine is not None:
            engine.dispose()
    Path(args.out).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(payload, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
