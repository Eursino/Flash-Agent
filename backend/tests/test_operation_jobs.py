"""B-05：Operation 状态机 / Idempotency-Key / Test Job 隔离与真实计数 / 遥测聚合。"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone

import pytest

from console.api.errors import ApiError
from console.db.models import Operation, Runtime, TestRun
from console.services import operation_service, telemetry_service, test_service


def now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def make_runtime(app, name: str = "rt-ops") -> str:
    runtime_id = str(uuid.uuid4())
    with app.state.session_factory() as db:
        db.add(
            Runtime(
                id=runtime_id, node_id=None, name=name, status="online",
                runtime_version="0.1.0", protocol_version="1.0", capabilities_json="[]",
                created_at=now(), updated_at=now(),
            )
        )
        db.commit()
    return runtime_id


def test_idempotency_key_returns_existing_operation(app) -> None:
    runtime_id = make_runtime(app)
    with app.state.session_factory() as db:
        first, replayed = operation_service.create_operation(
            db, runtime_id=runtime_id, node_id=None, operation_type="restart",
            idempotency_key="key-1", requested_by=None, params={"reason": "test"},
        )
        second, replayed_again = operation_service.create_operation(
            db, runtime_id=runtime_id, node_id=None, operation_type="restart",
            idempotency_key="key-1", requested_by=None, params={"reason": "test"},
        )
        db.commit()
        assert replayed is False
        assert replayed_again is True
        assert first.id == second.id
        assert db.query(Operation).count() == 1


def test_operation_state_machine_and_events(app) -> None:
    runtime_id = make_runtime(app)
    with app.state.session_factory() as db:
        operation, _ = operation_service.create_operation(
            db, runtime_id=runtime_id, node_id=None, operation_type="restart",
            idempotency_key="key-2", requested_by=None, params={},
        )
        operation_service.transition(db, operation, "accepted", phase="dispatched")
        operation_service.transition(db, operation, "running", phase="draining")
        operation_service.record_progress(
            db, operation, phase="starting", status="running", message="启动中"
        )
        operation_service.record_progress(
            db, operation, phase="online", status="succeeded", message="已上线"
        )
        db.commit()
        assert operation.status == "succeeded"
        assert operation.finished_at is not None
        payload = operation_service.serialize(db, operation)
    phases = [event["phase"] for event in payload["events"]]
    assert phases[0] == "queued"
    assert "draining" in phases and "starting" in phases and "online" in phases
    sequences = [event["sequence"] for event in payload["events"]]
    assert sequences == sorted(sequences)
    assert len(set(sequences)) == len(sequences)


def test_terminal_operation_ignores_late_progress(app) -> None:
    runtime_id = make_runtime(app)
    with app.state.session_factory() as db:
        operation, _ = operation_service.create_operation(
            db, runtime_id=runtime_id, node_id=None, operation_type="restart",
            idempotency_key="key-3", requested_by=None, params={},
        )
        operation_service.record_progress(
            db, operation, phase="online", status="succeeded"
        )
        operation_service.record_progress(
            db, operation, phase="late", status="running", message="late"
        )
        db.commit()
        assert operation.status == "succeeded"
        last_event = db.query(
            operation_service.OperationEvent
        ).order_by(operation_service.OperationEvent.sequence.desc()).first()
    assert "ignored-after-terminal" in last_event.message


def test_unknown_then_reconcile_required(app) -> None:
    runtime_id = make_runtime(app)
    with app.state.session_factory() as db:
        operation, _ = operation_service.create_operation(
            db, runtime_id=runtime_id, node_id=None, operation_type="restart",
            idempotency_key="key-4", requested_by=None, params={},
        )
        operation_service.mark_unknown(db, operation, "Node 断连")
        assert operation.status == "unknown"
        operation_service.mark_reconcile_required(db, operation, "超过重试上限")
        db.commit()
        assert operation.status == "reconcile_required"
        assert operation.error_code == "RECONCILE_REQUIRED"


def test_invalid_transition_rejected(app) -> None:
    runtime_id = make_runtime(app)
    with app.state.session_factory() as db:
        operation, _ = operation_service.create_operation(
            db, runtime_id=runtime_id, node_id=None, operation_type="restart",
            idempotency_key="key-5", requested_by=None, params={},
        )
        operation_service.record_progress(
            db, operation, phase="online", status="succeeded"
        )
        with pytest.raises(operation_service.InvalidTransition):
            operation_service.transition(db, operation, "running")
        db.rollback()


def test_test_run_idempotent_and_session_isolation(app) -> None:
    runtime_id = make_runtime(app)
    with app.state.session_factory() as db:
        run, replayed = test_service.create_test_run(
            db, runtime_id=runtime_id, level="agent_e2e", mode="fast_tool",
            prompt="查询测试合同", tool_policy="mock_write_tools", timeout_seconds=30,
            save_transcript=False, idempotency_key="t-key-1", created_by=None,
            tools=[{"name": "search_docs", "read_only": True}],
        )
        again, replayed_again = test_service.create_test_run(
            db, runtime_id=runtime_id, level="agent_e2e", mode="fast_tool",
            prompt="查询测试合同", tool_policy="mock_write_tools", timeout_seconds=30,
            save_transcript=False, idempotency_key="t-key-1", created_by=None,
        )
        db.commit()
        assert replayed is False and replayed_again is True
        assert run.id == again.id
        request = test_service.request_payload(run)
        assert request["test_session_id"] == f"test:{runtime_id}:{run.id}"
        assert request["test_session_id"].startswith("test:")
        assert db.query(TestRun).count() == 1


def test_test_result_records_real_counts_and_hides_prompt(app) -> None:
    runtime_id = make_runtime(app)
    with app.state.session_factory() as db:
        run, _ = test_service.create_test_run(
            db, runtime_id=runtime_id, level="agent_e2e", mode="fast_tool",
            prompt="机密提示词", tool_policy="mock_write_tools", timeout_seconds=30,
            save_transcript=False, idempotency_key="t-key-2", created_by=None,
        )
        test_service.apply_progress(db, run, {"stage": "running"})
        test_service.apply_result(
            db, run,
            {
                "status": "succeeded", "passed": True, "model_calls": 2, "tool_rounds": 1,
                "ttft_ms": 12, "ttfv_ms": 20, "total_ms": 40, "finish_reason": "stop",
                "errors": [], "summary": "ok",
            },
        )
        db.commit()
        payload = test_service.serialize(run)
        assert run.status == "succeeded"
        assert payload["metrics"]["model_calls"] == 2
        assert payload["metrics"]["tool_rounds"] == 1
        assert payload["result"]["passed"] is True
        assert "机密提示词" not in json.dumps(payload, ensure_ascii=False)


def test_invalid_test_level_rejected(app) -> None:
    runtime_id = make_runtime(app)
    with app.state.session_factory() as db:
        with pytest.raises(ApiError):
            test_service.create_test_run(
                db, runtime_id=runtime_id, level="L9", mode="fast_tool", prompt="x",
                tool_policy="mock_write_tools", timeout_seconds=10, save_transcript=False,
                idempotency_key="bad", created_by=None,
            )


def test_telemetry_batches_are_aggregated_per_bucket(app) -> None:
    runtime_id = make_runtime(app)
    with app.state.session_factory() as db:
        first = telemetry_service.ingest_batch(
            db, runtime_id=runtime_id,
            samples=[{"bucket_start": "2026-11-19T10:00:30Z", "sample_count": 2,
                      "success_count": 2, "error_count": 0, "ttft_ms": 5,
                      "ttft_p95_ms": 30, "model_calls_avg": 1.5}],
            bucket_seconds=60,
        )
        second = telemetry_service.ingest_batch(
            db, runtime_id=runtime_id,
            samples=[{"bucket_start": "2026-11-19T10:00:50Z", "sample_count": 3,
                      "success_count": 2, "error_count": 1, "ttft_p95_ms": 50,
                      "model_calls_avg": 2.0}],
            bucket_seconds=60,
        )
        db.commit()
        from console.db.models import MetricSample

        rows = db.query(MetricSample).filter(MetricSample.runtime_id == runtime_id).all()
        assert first["accepted"] == 1 and second["accepted"] == 1
        assert len(rows) == 1
        assert rows[0].sample_count == 5
        assert rows[0].success_count == 4
        assert rows[0].error_count == 1
        assert rows[0].ttft_p95_ms == 50
        assert rows[0].model_calls_avg == 2.0
