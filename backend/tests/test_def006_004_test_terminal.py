"""DEF-004 / DEF-006 回归：测试任务及时终态 + ``metrics.stage`` 同步 + 在途计数清理。

缺陷（阶段三测试 R1）：
- DEF-006（P2）：控制消息落库失败后 test run 长时间停留 ``running``（L1 要 ~30s 才
  ``timed_out``），``in_flight_tasks`` 空闲时仍为 1。根因：兜底公式是
  ``created_at + 2×timeout + 10``（L1=30s），且 ACK 落库失败时没有任何重试/终态补偿。
- DEF-004（P3）：任务 ``succeeded`` 后 ``metrics.stage`` 仍是 ``running``。

修复：
- 兜底截止时间改为 ``created_at + timeout_seconds + STALE_GRACE_SECONDS(10)``，并覆盖
  ``queued``；终态统一走 ``_finish()`` 同步 ``metrics.stage``。
- ACK/失败结果落库失败 → 登记 ``_pending_test_failures``，下一次 tick 重试落库。
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from console.api.routes.fleet import _runtimes_payload
from console.control.plane import ControlPlane
from console.db.models import Runtime, TestRun
from console.services import test_service


def now_dt() -> datetime:
    return datetime.now(timezone.utc)


def iso(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def make_runtime(app, name: str = "rt-def006") -> str:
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
                created_at=iso(now_dt()),
                updated_at=iso(now_dt()),
            )
        )
        db.commit()
    return runtime_id


def make_run(app, runtime_id: str, *, level: str = "health", timeout_seconds: int = 10) -> str:
    with app.state.session_factory() as db:
        run, _ = test_service.create_test_run(
            db,
            runtime_id=runtime_id,
            level=level,
            mode="direct",
            prompt="health",
            tool_policy="mock_write_tools",
            timeout_seconds=timeout_seconds,
            save_transcript=False,
            idempotency_key=str(uuid.uuid4()),
            created_by=None,
        )
        db.commit()
        return run.id


def open_runs(app, runtime_id: str) -> int:
    with app.state.session_factory() as db:
        runtime = db.get(Runtime, runtime_id)
        payload = _runtimes_payload([runtime], db)[0]
        return payload["in_flight_tasks"]


# --- DEF-004 ---


def test_apply_result_syncs_terminal_stage(app) -> None:
    """succeeded 之后 metrics.stage 必须是 succeeded（DEF-004 复现点）。"""
    runtime_id = make_runtime(app)
    run_id = make_run(app, runtime_id)
    with app.state.session_factory() as db:
        run = db.get(TestRun, run_id)
        test_service.mark_running(db, run)
        test_service.apply_progress(db, run, {"stage": "running", "model_calls": 1})
        test_service.apply_result(
            db, run,
            {"status": "succeeded", "passed": True, "model_calls": 2, "finish_reason": "stop"},
        )
        db.commit()
        payload = test_service.serialize(run)
    assert payload["status"] == "succeeded"
    assert payload["metrics"]["stage"] == "succeeded", "终态后 stage 不能停留在 running"


def test_mark_timeout_and_mark_failed_sync_stage(app) -> None:
    runtime_id = make_runtime(app)
    with app.state.session_factory() as db:
        run_a = db.get(TestRun, make_run(app, runtime_id))
        test_service.mark_running(db, run_a)
        test_service.apply_progress(db, run_a, {"stage": "running"})
        test_service.mark_timeout(db, run_a, "超时")
        db.commit()
        assert test_service.serialize(run_a)["metrics"]["stage"] == "timed_out"

        run_b = db.get(TestRun, make_run(app, runtime_id))
        test_service.mark_running(db, run_b)
        test_service.apply_progress(db, run_b, {"stage": "running"})
        test_service.mark_failed(db, run_b, "ACK 落库失败", "ack_persist_failed")
        db.commit()
        payload_b = test_service.serialize(run_b)
        assert payload_b["status"] == "failed"
        assert payload_b["metrics"]["stage"] == "failed"
        assert payload_b["metrics"]["error_code"] == "ack_persist_failed"


# --- DEF-006 ---


def test_expired_running_run_is_terminated_and_count_cleared(app) -> None:
    """运行中的 run 超过「超时 + 10s」必须立刻终态，in_flight_tasks 归零。

    关键对照：L1 的 timeout=10s；旧公式 2×10+10=30s 在 25s 时**不会**终态，
    新公式 10+10=20s 会。控制消息落库失败时 run 不再长时间挂在 running。
    """
    runtime_id = make_runtime(app)
    run_id = make_run(app, runtime_id, timeout_seconds=10)
    with app.state.session_factory() as db:
        run = db.get(TestRun, run_id)
        test_service.mark_running(db, run)
        test_service.apply_progress(db, run, {"stage": "running"})
        run.created_at = iso(now_dt() - timedelta(seconds=25))
        db.add(run)
        db.commit()
    assert open_runs(app, runtime_id) == 1

    with app.state.session_factory() as db:
        expired = test_service.sweep_expired(db)
        db.commit()
        assert [item.id for item in expired] == [run_id]
        run = db.get(TestRun, run_id)
        assert run.status == "timed_out"
        assert test_service.serialize(run)["metrics"]["stage"] == "timed_out"
        assert run.finished_at is not None
    assert open_runs(app, runtime_id) == 0, "in_flight_tasks 空闲时必须为 0（DEF-006）"


def test_queued_run_expires_too(app) -> None:
    """控制消息始终没下发（queued）也要终态，否则在途计数永远挂着。"""
    runtime_id = make_runtime(app)
    run_id = make_run(app, runtime_id, timeout_seconds=10)
    with app.state.session_factory() as db:
        run = db.get(TestRun, run_id)
        run.created_at = iso(now_dt() - timedelta(seconds=25))
        db.add(run)
        db.commit()
    assert open_runs(app, runtime_id) == 1
    with app.state.session_factory() as db:
        test_service.sweep_expired(db)
        db.commit()
        assert db.get(TestRun, run_id).status == "timed_out"
    assert open_runs(app, runtime_id) == 0


def test_fresh_run_not_expired(app) -> None:
    runtime_id = make_runtime(app)
    run_id = make_run(app, runtime_id, timeout_seconds=10)
    with app.state.session_factory() as db:
        run = db.get(TestRun, run_id)
        test_service.mark_running(db, run)
        db.commit()
    with app.state.session_factory() as db:
        assert test_service.sweep_expired(db) == []
        db.commit()
        assert db.get(TestRun, run_id).status == "running"


def test_ack_persist_failure_is_retried_to_terminal(app) -> None:
    """ACK 落库失败（写锁）后：登记终态 → 下一 tick 重试落库为 failed，不留 running。"""
    runtime_id = make_runtime(app)
    run_id = make_run(app, runtime_id, timeout_seconds=40)
    with app.state.session_factory() as db:
        run = db.get(TestRun, run_id)
        test_service.mark_running(db, run)
        db.commit()

    plane = ControlPlane(app.state.session_factory, app.state.settings, hub=None)
    plane._pending_test_failures[run_id] = ("ack_persist_failed", "控制消息 ACK 落库失败")
    with app.state.session_factory() as db:
        plane._retry_pending_test_failures(db)
        db.commit()
        run = db.get(TestRun, run_id)
        assert run.status == "failed"
        assert test_service.serialize(run)["metrics"]["stage"] == "failed"
    assert run_id not in plane._pending_test_failures, "重试成功后必须清空待落库队列"
    assert open_runs(app, runtime_id) == 0
