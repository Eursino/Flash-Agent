"""测试 Job（TEST-001~003）：L1~L4 编排、test_session 隔离、实际计数与幂等。"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from console.api.errors import ApiError
from console.db.models import Runtime, TestRun
from shared.protocols.tests import (
    COMPARABLE_ENGINES,
    EXECUTION_PROFILES,
    LEVEL_LABELS,
    RUNTIME_EQUIVALENT_CAPABILITY,
    TEST_LEVELS,
    TOOL_POLICIES,
    TOOL_POLICY_MOCK_WRITE,
    TestLevel,
    normalize_synthetic_history,
)

TEST_TERMINAL = frozenset({"succeeded", "failed", "timed_out", "cancelled"})
TEST_OPEN = frozenset({"queued", "running"})

FA05_BUSINESS_FIELDS = (
    "task_status",
    "task_reason",
    "evaluation_basis",
    "missing_steps",
    "technical_passed",
)

#: DEF-006：非终态 TestRun 的授权宽限。控制消息落库失败/设备无回报时，
#: 截止时间按「请求的 timeout_seconds + 宽限」计算，超过即终态，不再等 2×timeout。
STALE_GRACE_SECONDS = 10.0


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
    runner_policy: dict[str, Any] | None = None,
    dry_run: bool = False,
    compare_engines: list[str] | None = None,
    execution_profile: str | None = None,
    synthetic_history: list[dict[str, Any]] | None = None,
    profile_snapshot: dict[str, Any] | None = None,
) -> tuple[TestRun, bool]:
    if level not in TEST_LEVELS:
        raise ApiError(400, "INVALID_TEST_LEVEL", f"level 必须是 {list(TEST_LEVELS)}")
    if tool_policy not in TOOL_POLICIES:
        raise ApiError(400, "INVALID_TOOL_POLICY", f"tool_policy 必须是 {list(TOOL_POLICIES)}")
    if execution_profile is not None and execution_profile not in EXECUTION_PROFILES:
        raise ApiError(
            400, "INVALID_EXECUTION_PROFILE",
            f"execution_profile 必须是 {list(EXECUTION_PROFILES)}",
        )
    if execution_profile is not None and level not in {
        TestLevel.AGENT_E2E.value, TestLevel.RELEASE_SMOKE.value
    }:
        raise ApiError(
            400, "EXECUTION_PROFILE_REQUIRES_L4",
            "execution_profile 仅适用于 agent_e2e / release_smoke",
        )
    if execution_profile == "explicit" and profile_id is not None:
        raise ApiError(
            400, "PROFILE_REQUIRES_RUNTIME_EQUIVALENT",
            "explicit 执行口径不接受 profile_id",
        )
    try:
        history = normalize_synthetic_history(
            [] if synthetic_history is None else synthetic_history
        )
    except ValueError as exc:
        raise ApiError(400, "INVALID_SYNTHETIC_HISTORY", str(exc)) from exc
    engines = _normalize_compare_engines(compare_engines)
    existing = find_idempotent_run(
        db, created_by=created_by, idempotency_key=idempotency_key
    )
    if existing is not None:
        ensure_idempotent_replay(
            existing,
            execution_profile=execution_profile,
            profile_id=profile_id,
            synthetic_history=history,
        )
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
    request = {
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
        # UI-12：发布前用候选策略试跑（运行期 test_executor 只接受策略字段覆盖）。
        "runner_policy": runner_policy or {},
        # FR-013：Dry Run 与 flash/native 对比执行随测试请求下发（契约字段）。
        "dry_run": bool(dry_run),
        "compare_engines": engines,
    }
    if execution_profile is not None:
        request["execution_profile"] = execution_profile
        request["synthetic_history"] = history
        if execution_profile == "runtime_equivalent" and profile_snapshot:
            for key in (
                "profile_version", "profile_digest", "config_version_id", "config_sha256"
            ):
                if key in profile_snapshot:
                    request[key] = profile_snapshot[key]
    run.request_json = json.dumps(request, ensure_ascii=False)
    db.add(run)
    db.flush()
    return run, False


def request_payload(run: TestRun) -> dict[str, Any]:
    try:
        return json.loads(run.request_json or "{}")
    except ValueError:
        return {}


def find_idempotent_run(
    db: Session, *, created_by: str | None, idempotency_key: str
) -> TestRun | None:
    return db.scalar(
        select(TestRun).where(
            TestRun.created_by == created_by,
            TestRun.idempotency_key == idempotency_key,
        )
    )


def ensure_idempotent_replay(
    run: TestRun,
    *,
    execution_profile: str | None,
    profile_id: str | None,
    synthetic_history: list[dict[str, Any]],
) -> None:
    """Reject reuse of an idempotency key with different FA-03 request fields."""
    try:
        history = normalize_synthetic_history(synthetic_history)
    except ValueError as exc:
        raise ApiError(400, "INVALID_SYNTHETIC_HISTORY", str(exc)) from exc
    existing_request = request_payload(run)
    requested_new_fields = {
        "execution_profile": execution_profile,
        "profile_id": profile_id,
        "synthetic_history": history if execution_profile is not None else [],
    }
    stored_new_fields = {
        "execution_profile": existing_request.get("execution_profile"),
        "profile_id": existing_request.get("profile_id"),
        "synthetic_history": existing_request.get("synthetic_history") or [],
    }
    conflicts = [
        key for key, value in requested_new_fields.items()
        if stored_new_fields[key] != value
    ]
    if conflicts:
        raise ApiError(
            409,
            "IDEMPOTENCY_CONFLICT",
            "同一 Idempotency-Key 的执行口径参数不同",
            details={"test_run_id": run.id, "conflict_fields": conflicts},
        )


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
    request = request_payload(run)
    expected_profile = request.get("execution_profile")
    profile_mismatch = (
        expected_profile is not None
        and payload.get("execution_profile") != expected_profile
    )
    succeeded = bool(payload.get("passed")) and verdict not in {"failed", "error", "timed_out"}
    if profile_mismatch:
        succeeded = False
        run.status = "failed"
    else:
        run.status = (
            "succeeded" if succeeded else ("timed_out" if verdict == "timed_out" else "failed")
        )
    metrics = _load(run.metrics_json)
    for key in (
        "model_calls", "tool_rounds", "ttft_ms", "ttfv_ms", "total_ms", "recovery_calls",
        "prompt_tokens", "completion_tokens",
    ):
        if key in payload:
            metrics[key] = payload[key]
    metrics["level"] = run.level
    metrics["test_session_id"] = request.get("test_session_id")
    # DEF-004：任务终态后 metrics.stage 不能停留在 running（前端/遥测按它判断进行中）。
    metrics["stage"] = run.status
    if profile_mismatch:
        metrics["error_code"] = "EXECUTION_PROFILE_MISMATCH"
    run.metrics_json = json.dumps(metrics, ensure_ascii=False)

    model_source = payload.get("model_source")
    if request.get("case_id") or request.get("case"):
        model_source = "fixture"
    elif model_source not in ("fixture", "runtime"):
        model_source = "runtime"
    result = {
        "passed": succeeded,
        "finish_reason": payload.get("finish_reason"),
        "state": payload.get("state"),
        "stop_reason": payload.get("stop_reason"),
        "errors": payload.get("errors") or [],
        "engine": payload.get("engine"),
        # FR-013：Dry Run / 对比执行的结果必须可辨（否则演练结论会被当成真实执行）。
        "dry_run": bool(payload.get("dry_run") or request.get("dry_run")),
        "summary": payload.get("summary") or "",
        "test_session_id": request.get("test_session_id"),
        "model_source": model_source,
    }
    for key in (*FA05_BUSINESS_FIELDS, "model_finish_reason"):
        if key in payload:
            result[key] = payload[key]
    if expected_profile is not None or "execution_profile" in payload:
        result["execution_profile"] = payload.get("execution_profile")
    for key in (
        "profile",
        "config_snapshot",
        "tool_catalog",
        "visible_tools",
        "effective_budget",
        "differences",
        "zero_tool_reason",
        "display_note",
        "conversation",
    ):
        if key in payload:
            result[key] = payload[key]
    if profile_mismatch:
        errors = result["errors"]
        if not isinstance(errors, list):
            errors = [errors]
        result["errors"] = [
            *errors,
            "EXECUTION_PROFILE_MISMATCH: "
            f"expected {expected_profile!r}, got {payload.get('execution_profile')!r}",
        ]
        result["error_code"] = "EXECUTION_PROFILE_MISMATCH"
    if result["dry_run"]:
        metrics["dry_run"] = True
    if payload.get("dry_run_summary") is not None:
        result["dry_run_summary"] = payload["dry_run_summary"]
    if payload.get("comparison") is not None:
        # 调用数/延迟/结果差异 + 降级原因（native 不可用时如实说明，不回填 flash 成绩）
        result["comparison"] = payload["comparison"]
    # DEF-PV001-01：Provider 密钥来源快照（引用名/来源类型，**不含明文**）随结果回执。
    # 401 类失败时无需抓包即可判定「密钥从哪来 / api_key_ref 是否真的生效」。
    if payload.get("provider_auth") is not None:
        result["provider_auth"] = payload["provider_auth"]
    if request_payload(run).get("save_transcript"):
        # 明确 opt-in 才保存脱敏摘要；默认不落完整输入（需求 §7.4-D）
        result["transcript"] = payload.get("transcript")
    run.result_json = json.dumps(result, ensure_ascii=False)
    run.finished_at = utc_now()
    db.add(run)
    db.flush()
    return run


def _finish(
    db: Session,
    run: TestRun,
    status: str,
    result: dict[str, Any],
    error_code: str | None = None,
) -> TestRun:
    """统一终态写入：status + metrics.stage + result + finished_at（DEF-004/006）。"""
    request = request_payload(run)
    result = dict(result)
    if request.get("execution_profile") is not None:
        result["execution_profile"] = request["execution_profile"]
        is_fixture = bool(request.get("case_id") or request.get("case"))
        result["model_source"] = "fixture" if is_fixture else "runtime"
    run.status = status
    metrics = _load(run.metrics_json)
    metrics["stage"] = status
    if error_code:
        metrics["error_code"] = error_code
    run.metrics_json = json.dumps(metrics, ensure_ascii=False)
    run.result_json = json.dumps(result, ensure_ascii=False)
    run.finished_at = utc_now()
    db.add(run)
    db.flush()
    return run


def mark_timeout(db: Session, run: TestRun, reason: str = "测试超时") -> TestRun:
    if run.status in TEST_TERMINAL:
        return run
    return _finish(
        db,
        run,
        "timed_out",
        {"passed": False, "errors": [reason], "finish_reason": "timeout"},
    )


def mark_failed(db: Session, run: TestRun, reason: str, error_code: str | None = None) -> TestRun:
    """控制消息无法落库/被拒绝时立即终态（DEF-006），不留 running 僵尸。"""
    if run.status in TEST_TERMINAL:
        return run
    return _finish(
        db,
        run,
        "failed",
        {"passed": False, "errors": [reason], "finish_reason": "dispatch_failed"},
        error_code=error_code,
    )


def _parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def sweep_expired(db: Session, *, now: datetime | None = None) -> list[TestRun]:
    """非终态 TestRun 超过「请求超时 + 宽限」立即终态并清理计数（DEF-006）。

    旧实现只在 ``created_at + 2×timeout + 10`` 后才兜底（L1 要 30s），控制消息落库
    失败时 test run 会长时间显示 running，``in_flight_tasks`` 也一直是 1。
    """
    current = now or datetime.now(timezone.utc)
    expired: list[TestRun] = []
    for run in db.query(TestRun).filter(TestRun.status.in_(TEST_OPEN)).all():
        created = _parse_ts(run.created_at)
        if created is None:
            continue
        limit = float(request_payload(run).get("timeout_seconds", 40))
        if created + timedelta(seconds=limit + STALE_GRACE_SECONDS) > current:
            continue
        expired.append(
            mark_timeout(db, run, "测试任务超时未返回结果（控制消息/结果未落库）")
        )
    return expired


def business_result_view(result: dict[str, Any]) -> dict[str, Any]:
    """Project FA-05 conclusions without mutating legacy stored result payloads."""
    view = {
        "task_status": result.get("task_status", "unknown"),
        "task_reason": result.get("task_reason", "not_evaluated"),
        "evaluation_basis": result.get("evaluation_basis", "unverified"),
        "missing_steps": result.get("missing_steps", []),
    }
    for key in ("technical_passed", "model_finish_reason"):
        if key in result:
            view[key] = result[key]
    return view


def serialize(run: TestRun) -> dict[str, Any]:
    request = request_payload(run)
    result = _load(run.result_json)
    request.pop("prompt", None) if not request.get("save_transcript") else None
    return {
        "id": run.id,
        "runtime_id": run.runtime_id,
        "level": run.level,
        "level_label": LEVEL_LABELS.get(run.level, run.level),
        "mode": run.mode,
        "status": run.status,
        "metrics": _load(run.metrics_json),
        "result": {**result, **business_result_view(result)},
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


def supports_execution_profile(runtime: Runtime | None) -> bool:
    """Return whether Runtime advertised the FA-03 execution-profile capability."""
    if runtime is None:
        return False
    try:
        capabilities = json.loads(runtime.capabilities_json or "[]")
    except (TypeError, ValueError):
        return False
    return (
        isinstance(capabilities, list)
        and RUNTIME_EQUIVALENT_CAPABILITY in capabilities
    )


def _load(raw: str) -> dict[str, Any]:
    try:
        value = json.loads(raw or "{}")
        return value if isinstance(value, dict) else {}
    except ValueError:
        return {}


def _normalize_compare_engines(raw: list[str] | None) -> list[str]:
    """FR-013 对比引擎白名单化：去重保序，未知引擎直接 400（不静默丢弃）。

    静默过滤会让调用方以为「对比了 native」，实际只跑了 flash —— 与审计
    「拿 flash 成绩冒充 native」是同一类失真，所以在 API 边界就拒绝。
    """
    if not raw:
        return []
    engines: list[str] = []
    for item in raw:
        name = str(item or "").strip().lower()
        if not name:
            continue
        if name not in COMPARABLE_ENGINES:
            raise ApiError(
                400,
                "INVALID_COMPARE_ENGINE",
                f"compare_engines 只支持 {list(COMPARABLE_ENGINES)}，收到 {name}",
            )
        if name not in engines:
            engines.append(name)
    return engines

