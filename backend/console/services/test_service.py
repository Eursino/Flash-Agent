"""测试 Job（TEST-001~003）：L1~L4 编排、test_session 隔离、实际计数与幂等。"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from console.api.errors import ApiError
from console.db.models import TestRun
from shared.protocols.tests import (
    LEVEL_LABELS,
    TEST_LEVELS,
    TOOL_POLICIES,
    TOOL_POLICY_MOCK_WRITE,
    TestLevel,
)

TEST_TERMINAL = frozenset({"succeeded", "failed", "timed_out", "cancelled"})


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def create_test_run(
    db: Session,
    *,
    runtime_id: str,
    level: str,
    mode: str,
    prompt: str,
    tool_policy: str,
    timeout_seconds: int,
    save_transcript: bool,
    idempotency_key: str,
    created_by: str | None,
    tools: list[dict[str, Any]] | None = None,
    profile_id: str | None = None,
) -> tuple[TestRun, bool]:
    if level not in TEST_LEVELS:
        raise ApiError(400, "INVALID_TEST_LEVEL", f"level 必须是 {list(TEST_LEVELS)}")
    if tool_policy not in TOOL_POLICIES:
        raise ApiError(400, "INVALID_TOOL_POLICY", f"tool_policy 必须是 {list(TOOL_POLICIES)}")
    existing = db.scalar(
        select(TestRun).where(
            TestRun.created_by == created_by,
            TestRun.idempotency_key == idempotency_key,
        )
    )
    if existing is not None:
        return existing, True

    run = TestRun(
        id=str(uuid.uuid4()),
        runtime_id=runtime_id,
        level=level,
        mode=mode,
        status="queued",
        idempotency_key=idempotency_key[:128],
        request_json="{}",
        metrics_json="{}",
        result_json="{}",
        created_by=created_by,
        created_at=utc_now(),
    )
    # test_session_id 与生产 session 完全隔离（TEST-001）
    test_session = f"test:{runtime_id}:{run.id}"
    run.request_json = json.dumps(
        {
            "level": level,
            "level_label": LEVEL_LABELS.get(level, level),
            "mode": mode,
            "prompt": prompt,
            "tool_policy": tool_policy,
            "timeout_seconds": timeout_seconds,
            "save_transcript": save_transcript,
            "profile_id": profile_id,
            "test_session_id": test_session,
            "tools": tools or [],
        },
        ensure_ascii=False,
    )
    db.add(run)
    db.flush()
    return run, False


def request_payload(run: TestRun) -> dict[str, Any]:
    try:
        return json.loads(run.request_json or "{}")
    except ValueError:
        return {}


def mark_running(db: Session, run: TestRun) -> TestRun:
    if run.status == "queued":
        run.status = "running"
        db.add(run)
        db.flush()
    return run


def apply_progress(db: Session, run: TestRun, payload: dict[str, Any]) -> TestRun:
    if run.status in TEST_TERMINAL:
        return run
    run.status = "running"
    metrics = _load(run.metrics_json)
    metrics.update({k: v for k, v in payload.items() if k in
                    {"stage", "model_calls", "tool_rounds", "ttft_ms", "ttfv_ms"}})
    run.metrics_json = json.dumps(metrics, ensure_ascii=False)
    db.add(run)
    db.flush()
    return run


def apply_result(db: Session, run: TestRun, payload: dict[str, Any]) -> TestRun:
    """写入真实计数与结论；``passed`` 由 Runtime 依据等级判据计算。"""
    if run.status in TEST_TERMINAL:
        return run
    verdict = str(payload.get("status") or "").lower()
    succeeded = bool(payload.get("passed")) and verdict not in {"failed", "error", "timed_out"}
    run.status = "succeeded" if succeeded else ("timed_out" if verdict == "timed_out" else "failed")
    metrics = _load(run.metrics_json)
    for key in (
        "model_calls", "tool_rounds", "ttft_ms", "ttfv_ms", "total_ms", "recovery_calls",
        "prompt_tokens", "completion_tokens",
    ):
        if key in payload:
            metrics[key] = payload[key]
    metrics["level"] = run.level
    metrics["test_session_id"] = request_payload(run).get("test_session_id")
    run.metrics_json = json.dumps(metrics, ensure_ascii=False)

    result = {
        "passed": succeeded,
        "finish_reason": payload.get("finish_reason"),
        "state": payload.get("state"),
        "stop_reason": payload.get("stop_reason"),
        "errors": payload.get("errors") or [],
        "engine": payload.get("engine"),
        "summary": payload.get("summary") or "",
        "test_session_id": request_payload(run).get("test_session_id"),
    }
    if request_payload(run).get("save_transcript"):
        # 明确 opt-in 才保存脱敏摘要；默认不落完整输入（需求 §7.4-D）
        result["transcript"] = payload.get("transcript")
    run.result_json = json.dumps(result, ensure_ascii=False)
    run.finished_at = utc_now()
    db.add(run)
    db.flush()
    return run


def mark_timeout(db: Session, run: TestRun, reason: str = "测试超时") -> TestRun:
    if run.status in TEST_TERMINAL:
        return run
    run.status = "timed_out"
    run.result_json = json.dumps(
        {"passed": False, "errors": [reason], "finish_reason": "timeout"}, ensure_ascii=False
    )
    run.finished_at = utc_now()
    db.add(run)
    db.flush()
    return run


def serialize(run: TestRun) -> dict[str, Any]:
    request = request_payload(run)
    request.pop("prompt", None) if not request.get("save_transcript") else None
    return {
        "id": run.id,
        "runtime_id": run.runtime_id,
        "level": run.level,
        "level_label": LEVEL_LABELS.get(run.level, run.level),
        "mode": run.mode,
        "status": run.status,
        "metrics": _load(run.metrics_json),
        "result": _load(run.result_json),
        "test_session_id": request.get("test_session_id"),
        "request": {k: v for k, v in request.items() if k != "prompt"}
        if not request.get("save_transcript")
        else request,
        "created_by": run.created_by,
        "created_at": run.created_at,
        "finished_at": run.finished_at,
    }


def level_defaults(level: str) -> dict[str, Any]:
    if level == TestLevel.HEALTH.value:
        return {"mode": "direct", "timeout_seconds": 10}
    if level == TestLevel.PROVIDER.value:
        return {"mode": "direct", "timeout_seconds": 20}
    if level == TestLevel.MCP.value:
        return {"mode": "direct", "timeout_seconds": 20}
    return {"mode": "fast_tool", "timeout_seconds": 40}


def default_tool_policy() -> str:
    return TOOL_POLICY_MOCK_WRITE


def _load(raw: str) -> dict[str, Any]:
    try:
        value = json.loads(raw or "{}")
        return value if isinstance(value, dict) else {}
    except ValueError:
        return {}
