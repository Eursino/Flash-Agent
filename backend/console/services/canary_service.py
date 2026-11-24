"""Runtime 分组、批量发布与灰度发布（CM-006 / CFG-008）。

灰度状态机：

    pending / pilot_applied → (advance: 试点已应用) → expanding → succeeded
                            ↘ (试点未应用 / 扩大会员不 ready) → stopped

- ``pending``：已创建，试点期望版本已设置；
- ``pilot_applied``：试点已回报 applied（advance 时检测）；
- ``expanding``：正在向分组其余成员下发；
- ``succeeded``：所有成员 applied 均等于目标版本；
- ``stopped``：试点/扩大阶段失败，**剩余成员保持原配置不变**，results 记录每台结果。

批量发布（``batch_publish``）逐台记录结果，不用一个失败掩盖整批。
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from console.api.errors import ApiError
from console.db.models import (
    CanaryRelease,
    ConfigVersion,
    Runtime,
    RuntimeGroup,
    RuntimeGroupMember,
)
from console.services import config_service, readiness_service
from console.services.audit_service import record_audit

ACTIVE_CANARY_STATUSES = frozenset({"pending", "pilot_applied", "expanding"})
#: 扩大阶段每批成员数的上限（超过就没有「灰度」意义了，直接全量即可）。
CANARY_BATCH_SIZE_MAX = 100
#: 可人工重试的停止原因：试点侧问题（未应用/不健康）修好后允许重新推进；
#: 扩大阶段停止不可重试 —— 已向成员下发的批次无法「撤回」，要新开灰度。
RETRYABLE_STOP_REASONS = frozenset({"PILOT_NOT_APPLIED", "PILOT_UNHEALTHY"})
#: results 中表示「该成员已被本灰度覆盖过」的状态（用于计算下一批）。
TARGETED_STATUSES = frozenset({"desired_set", "applied"})
#: results 中表示「失败/阻塞」的状态（用于展示失败 Runtime 与差异）。
FAILURE_STATUSES = frozenset({"pilot_missing", "pilot_not_applied", "pilot_unhealthy",
                              "blocked", "failed"})



def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _load(value: str | None, default: Any) -> Any:
    try:
        parsed = json.loads(value or "")
    except (TypeError, ValueError):
        return default
    return parsed if isinstance(parsed, type(default)) else default


# ---------------------------------------------------------------------------
# Group
# ---------------------------------------------------------------------------
def create_group(db: Session, *, name: str, description: str) -> RuntimeGroup:
    if db.scalar(select(RuntimeGroup).where(RuntimeGroup.name == name)) is not None:
        raise ApiError(409, "GROUP_NAME_TAKEN", "分组名称已存在")
    group = RuntimeGroup(
        id=str(uuid.uuid4()), name=name, description=description, created_at=utc_now()
    )
    db.add(group)
    db.flush()
    return group


def member_ids(db: Session, group_id: str) -> list[str]:
    return list(
        db.scalars(
            select(RuntimeGroupMember.runtime_id).where(
                RuntimeGroupMember.group_id == group_id
            )
        ).all()
    )


def members(db: Session, group_id: str) -> list[Runtime]:
    ids = member_ids(db, group_id)
    if not ids:
        return []
    return list(db.scalars(select(Runtime).where(Runtime.id.in_(ids)).order_by(Runtime.name)).all())


def add_members(db: Session, group: RuntimeGroup, runtime_ids: list[str]) -> dict[str, Any]:
    existing = set(member_ids(db, group.id))
    added: list[str] = []
    missing: list[str] = []
    for runtime_id in runtime_ids:
        if runtime_id in existing:
            continue
        if db.get(Runtime, runtime_id) is None:
            missing.append(runtime_id)
            continue
        db.add(RuntimeGroupMember(group_id=group.id, runtime_id=runtime_id))
        added.append(runtime_id)
    db.flush()
    return {"added": added, "already_member": sorted(existing & set(runtime_ids)),
            "missing": missing}


def remove_members(db: Session, group_id: str, runtime_ids: list[str]) -> int:
    deleted = (
        db.query(RuntimeGroupMember)
        .filter(
            RuntimeGroupMember.group_id == group_id,
            RuntimeGroupMember.runtime_id.in_(runtime_ids or ["__none__"]),
        )
        .delete(synchronize_session=False)
    )
    db.flush()
    return int(deleted or 0)


def group_payload(db: Session, group: RuntimeGroup) -> dict[str, Any]:
    member_rows = members(db, group.id)
    return {
        "id": group.id,
        "name": group.name,
        "description": group.description,
        "member_count": len(member_rows),
        "member_ids": [runtime.id for runtime in member_rows],
        "created_at": group.created_at,
    }


# ---------------------------------------------------------------------------
# Batch publish
# ---------------------------------------------------------------------------
def batch_publish(
    db: Session, group: RuntimeGroup, version: ConfigVersion, *, require_ready: bool = True
) -> dict[str, Any]:
    results: list[dict[str, Any]] = []
    for runtime in members(db, group.id):
        entry: dict[str, Any] = {
            "runtime_id": runtime.id,
            "runtime_name": runtime.name,
            "previous_desired_version_id": runtime.desired_version_id,
        }
        if runtime.status == "revoked":
            entry.update(status="skipped", reason="RUNTIME_REVOKED")
            results.append(entry)
            continue
        report = readiness_service.evaluate(db, runtime.id)
        if require_ready and not report["ready"]:
            entry.update(status="blocked", blockers=report["blockers"],
                         reason="RUNTIME_NOT_READY")
            results.append(entry)
            continue
        try:
            config_service.set_desired(db, runtime.id, version.id)
        except ApiError as exc:
            entry.update(status="failed", reason=exc.code, message=exc.message)
            results.append(entry)
            continue
        entry.update(status="desired_set", desired_version_id=version.id)
        results.append(entry)
    summary = {
        "desired_set": sum(1 for r in results if r["status"] == "desired_set"),
        "blocked": sum(1 for r in results if r["status"] == "blocked"),
        "skipped": sum(1 for r in results if r["status"] == "skipped"),
        "failed": sum(1 for r in results if r["status"] == "failed"),
    }
    return {
        "group_id": group.id,
        "config_version_id": version.id,
        "config_version_no": version.version_no,
        "results": results,
        "summary": summary,
        "completed": summary["failed"] == 0 and summary["blocked"] == 0,
    }


# ---------------------------------------------------------------------------
# Canary（CFG-008：1 台试点 → 应用+健康观察 → 确认扩大 → 分组分批 → 全量）
# ---------------------------------------------------------------------------
COVERED_STATUSES = frozenset(
    {"desired_set", "applied", "blocked", "failed", "skipped",
     "pilot_missing", "pilot_not_applied", "pilot_unhealthy"}
)


def _require_published(db: Session, version_id: str) -> ConfigVersion:
    version = db.get(ConfigVersion, version_id)
    if version is None:
        raise ApiError(404, "VERSION_NOT_FOUND", "配置版本不存在")
    if version.status != "published":
        raise ApiError(409, "VERSION_NOT_PUBLISHED", "灰度只能使用已发布版本")
    return version


# --- 批次流水（0007 batches_json）-------------------------------------------
def _batch_list(canary: CanaryRelease) -> list[dict[str, Any]]:
    return _load(canary.batches_json, [])


def _save_batches(canary: CanaryRelease, batches: list[dict[str, Any]]) -> None:
    canary.batches_json = json.dumps(batches, ensure_ascii=False)


def _append_batch(
    canary: CanaryRelease, *, phase: str, runtime_ids: list[str], status: str = "running"
) -> int:
    """追加一条批次流水，返回其 ``seq``（只追加，不回改历史）。"""
    batches = _batch_list(canary)
    seq = len(batches)
    now = utc_now()
    batches.append({
        "seq": seq,
        "phase": phase,
        "runtime_ids": list(runtime_ids),
        "status": status,
        "dispatched_runtime_ids": [],
        "stop_reason": None,
        "started_at": now,
        "finished_at": None if status == "running" else now,
    })
    _save_batches(canary, batches)
    return seq


def _finish_batch(
    canary: CanaryRelease,
    seq: int,
    *,
    status: str,
    stop_reason: str | None = None,
    dispatched: list[str] | None = None,
) -> None:
    batches = _batch_list(canary)
    for entry in batches:
        if entry.get("seq") == seq:
            entry.update(
                status=status,
                stop_reason=stop_reason,
                finished_at=utc_now(),
                dispatched_runtime_ids=list(dispatched or []),
            )
    _save_batches(canary, batches)


def _audit_batch(
    db: Session,
    canary: CanaryRelease,
    *,
    batch: dict[str, Any],
    outcome: str,
    actor_id: str | None,
    request_id: str | None,
    ip_address: str | None,
) -> None:
    """灰度批次审计：每批一条（试点批 seq=0 也在内），供审计页追溯「哪一批、哪些台」。"""
    record_audit(
        db,
        action="config.canary.batch",
        target_type="canary_release",
        target_id=canary.id,
        outcome=outcome,
        actor_id=actor_id,
        request_id=request_id,
        ip_address=ip_address,
        detail={
            "batch_seq": batch.get("seq"),
            "phase": batch.get("phase"),
            "status": batch.get("status"),
            "runtime_ids": batch.get("runtime_ids"),
            "dispatched_runtime_ids": batch.get("dispatched_runtime_ids") or [],
            "stop_reason": batch.get("stop_reason"),
            "config_version_id": canary.config_version_id,
        },
    )


def _audit_canary(
    db: Session,
    canary: CanaryRelease,
    *,
    action: str,
    outcome: str,
    actor_id: str | None,
    request_id: str | None,
    ip_address: str | None,
    detail: dict[str, Any] | None = None,
) -> None:
    record_audit(
        db,
        action=action,
        target_type="canary_release",
        target_id=canary.id,
        outcome=outcome,
        actor_id=actor_id,
        request_id=request_id,
        ip_address=ip_address,
        detail=detail or {},
    )


# --- 失败差异（desired / applied / error / config_diff）---------------------
def _diff_record(
    db: Session,
    runtime: Runtime,
    version: ConfigVersion,
    *,
    status: str,
    error: dict[str, str] | None = None,
    blockers: list[dict[str, str]] | None = None,
    health: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """失败 Runtime 的完整差异快照。

    需求要的是「展示失败 Runtime 与差异（desired/applied/错误）」：这里同时给出
    版本指针（desired/applied 的 id、版本号、哈希）与**有效配置的逐路径差异**，
    运维看到的不只是「失败了」，而是「哪几个键没生效」。
    """
    applied_body = config_service.applied_body(db, runtime.id)
    try:
        desired_body = config_service.config_for_version(db, runtime.id, version.id)
    except Exception:  # 配置层级损坏不应掩盖失败本身
        desired_body = None
    changes: dict[str, Any] = {}
    if applied_body is not None and desired_body is not None:
        for path, change in config_service.diff_bodies(applied_body, desired_body).items():
            changes[path] = {
                "applied": change.get("before"),
                "desired": change.get("after"),
            }
    applied_version = (
        db.get(ConfigVersion, runtime.applied_version_id)
        if runtime.applied_version_id else None
    )
    record: dict[str, Any] = {
        "status": status,
        "runtime_id": runtime.id,
        "runtime_name": runtime.name,
        "desired_version_id": version.id,
        "desired_version_no": version.version_no,
        "desired_sha256": (
            config_service.body_sha256(desired_body) if desired_body is not None else None
        ),
        "applied_version_id": runtime.applied_version_id,
        "applied_version_no": applied_version.version_no if applied_version else None,
        "applied_sha256": runtime.effective_config_sha256,
        "error": error,
        "blockers": blockers or [],
        "config_diff": changes,
        "diff_count": len(changes),
    }
    if health is not None:
        record["health"] = health
    return record


def _health_observation(db: Session, runtime: Runtime, version: ConfigVersion) -> dict[str, Any]:
    """试点「应用后健康观察」：只信服务端可观测事实，不猜设备状态。

    required 检查项（任一不过 → 停止扩大）：

    - **健康状态**不是 ``degraded``/``revoked``/``pending``。``degraded`` 是设备心跳
      （``runtime_service`` 组件级异常映射）或应用失败上报（``mark_failed``）给出的
      **健康异常**信号 —— 正是需求「健康异常即停止」要拦的情况；
    - ``applied_version_id`` 已是目标版本（真应用了，不只是 desired）；
    - 版本聚合 ``apply_status`` 不是 ``failed``（有目标报过错）；
    - 设备上报的 ``effective_config_sha256`` 与目标有效配置一致（内容真的生效）。

    ``offline`` 单列在 ``connectivity`` 里：它是**连接不可达**，不是健康结论 ——
    控制面的下发门禁（``_collect_config_pushes`` 只对 online/degraded 下发）已经兜住，
    而连接抖动不该让运维正在观察的灰度无谓停下（推进前 payload 会把该信号原样展示）。

    ``last_good`` 是观察窗口后 Console 才推进的指针（DEF-003/M-06），单列为参考项：
    它没推进不代表试点不健康，只是观察窗口还没结束。
    """
    checks: list[dict[str, Any]] = []
    unhealthy_statuses = {"degraded", "revoked", "pending"}
    status_ok = runtime.status not in unhealthy_statuses
    checks.append({"check": "runtime_health_status", "ok": status_ok,
                   "value": runtime.status, "expected": "not degraded/revoked/pending"})
    applied_ok = runtime.applied_version_id == version.id
    checks.append({"check": "applied_version", "ok": applied_ok,
                   "value": runtime.applied_version_id, "expected": version.id})
    apply_ok = version.apply_status != "failed"
    checks.append({"check": "version_apply_status", "ok": apply_ok,
                   "value": version.apply_status or "", "expected": "!= failed"})
    try:
        desired_body = config_service.config_for_version(db, runtime.id, version.id) or {}
        desired_sha = config_service.body_sha256(desired_body)
    except Exception:  # 配置层级损坏 → 无法确认生效，按不健康处理
        desired_sha = None
    sha_ok = True
    if runtime.effective_config_sha256 and desired_sha:
        sha_ok = runtime.effective_config_sha256 == desired_sha
    checks.append({"check": "effective_config_sha256", "ok": sha_ok,
                   "value": runtime.effective_config_sha256, "expected": desired_sha})
    last_good_ok = runtime.last_good_version_id == version.id
    checks.append({"check": "last_good_confirmed", "ok": last_good_ok, "required": False,
                   "value": runtime.last_good_version_id, "expected": version.id})
    return {
        "ok": all(check["ok"] for check in checks if check.get("required", True)),
        "observed_at": utc_now(),
        "runtime_id": runtime.id,
        "runtime_status": runtime.status,
        "connectivity": "reachable" if runtime.status in {"online", "degraded"} else "unreachable",
        "applied_version_id": runtime.applied_version_id,
        "last_good_confirmed": last_good_ok,
        "checks": checks,
    }


def create_canary(
    db: Session,
    *,
    group: RuntimeGroup,
    version_id: str,
    pilot_runtime_id: str | None,
    created_by: str | None,
    batch_size: int = 1,
) -> CanaryRelease:
    if not isinstance(batch_size, int) or not 1 <= batch_size <= CANARY_BATCH_SIZE_MAX:
        raise ApiError(
            400, "INVALID_BATCH_SIZE",
            f"batch_size 必须在 1~{CANARY_BATCH_SIZE_MAX} 之间（1 = 逐台扩大）",
        )
    version = _require_published(db, version_id)
    member_rows = members(db, group.id)
    if not member_rows:
        raise ApiError(409, "GROUP_EMPTY", "分组没有 Runtime，无法灰度")
    member_map = {runtime.id: runtime for runtime in member_rows}
    if pilot_runtime_id:
        if pilot_runtime_id not in member_map:
            raise ApiError(400, "PILOT_NOT_IN_GROUP", "试点 Runtime 不属于该分组")
        pilot = member_map[pilot_runtime_id]
    else:
        pilot = next((r for r in member_rows if r.status != "revoked"), None)
        if pilot is None:
            raise ApiError(409, "NO_ELIGIBLE_PILOT", "分组内没有可用 Runtime")

    report = readiness_service.evaluate(db, pilot.id)
    if not report["ready"]:
        raise ApiError(
            409, "PILOT_NOT_READY", "试点 Runtime 未满足升级条件",
            details={"blockers": report["blockers"]},
        )
    config_service.set_desired(db, pilot.id, version.id)
    now = utc_now()
    canary = CanaryRelease(
        id=str(uuid.uuid4()),
        group_id=group.id,
        config_version_id=version.id,
        status="pending",
        phase="pilot",
        pilot_runtime_id=pilot.id,
        members_json=json.dumps([r.id for r in member_rows], ensure_ascii=False),
        results_json=json.dumps(
            {pilot.id: {"status": "desired_set", "desired_version_id": version.id,
                        "at": now}},
            ensure_ascii=False,
        ),
        batch_size=batch_size,
        batches_json="[]",
        created_by=created_by,
        created_at=now,
        updated_at=now,
    )
    db.add(canary)
    db.flush()
    _append_batch(canary, phase="pilot", runtime_ids=[pilot.id])
    db.add(canary)
    db.flush()
    return canary


def _set_result(
    canary: CanaryRelease,
    runtime_id: str,
    values: dict[str, Any] | None = None,
    **extra: Any,
) -> None:
    results = _load(canary.results_json, {})
    entry = results.get(runtime_id) or {}
    entry.update(values or {})
    entry.update(extra)
    entry["at"] = utc_now()
    results[runtime_id] = entry
    canary.results_json = json.dumps(results, ensure_ascii=False)


def _stop(
    db: Session,
    canary: CanaryRelease,
    reason: str,
    *,
    actor_id: str | None = None,
    request_id: str | None = None,
    ip_address: str | None = None,
    detail: dict[str, Any] | None = None,
) -> None:
    canary.status = "stopped"
    canary.stop_reason = reason
    canary.updated_at = utc_now()
    db.add(canary)
    db.flush()
    _audit_canary(
        db, canary, action="config.canary.stop", outcome="failure",
        actor_id=actor_id, request_id=request_id, ip_address=ip_address,
        detail={**(detail or {}), "stop_reason": reason},
    )


def _verify_pilot(
    db: Session, canary: CanaryRelease, version: ConfigVersion
) -> tuple[bool, str | None]:
    """试点阶段：应用 + 健康观察。返回 ``(是否通过, 停止原因)``。"""
    runtime = db.get(Runtime, canary.pilot_runtime_id) if canary.pilot_runtime_id else None
    if runtime is None:
        _set_result(canary, canary.pilot_runtime_id or "pilot", status="pilot_missing")
        return False, "PILOT_MISSING"
    if runtime.applied_version_id != version.id:
        _set_result(
            canary, runtime.id,
            _diff_record(
                db, runtime, version, status="pilot_not_applied",
                error={"code": "PILOT_NOT_APPLIED", "message": "试点 Runtime 尚未应用目标版本"},
            ),
        )
        return False, "PILOT_NOT_APPLIED"
    health = _health_observation(db, runtime, version)
    if not health["ok"]:
        _set_result(
            canary, runtime.id,
            _diff_record(
                db, runtime, version, status="pilot_unhealthy",
                error={"code": "PILOT_UNHEALTHY",
                       "message": "试点 Runtime 应用后健康观察未通过"},
                health=health,
            ),
        )
        return False, "PILOT_UNHEALTHY"
    _set_result(
        canary, runtime.id,
        status="applied",
        desired_version_id=version.id,
        applied_version_id=runtime.applied_version_id,
        error=None,
        health=health,
    )
    return True, None


def _expand_next_batch(
    db: Session,
    canary: CanaryRelease,
    version: ConfigVersion,
    *,
    actor_id: str | None = None,
    request_id: str | None = None,
    ip_address: str | None = None,
) -> None:
    """向**下一批**成员下发目标版本；批次内任一失败即停止，后续成员一台都不下发。"""
    members_list = _load(canary.members_json, [])
    results = _load(canary.results_json, {})
    queue = [rid for rid in members_list if rid != canary.pilot_runtime_id]
    remaining = [
        rid for rid in queue
        if (results.get(rid) or {}).get("status") not in COVERED_STATUSES
    ]
    batch_size = max(1, int(canary.batch_size or 1))
    batch = remaining[:batch_size]
    if not batch:
        return
    canary.status = "expanding"
    canary.phase = "expand"
    seq = _append_batch(canary, phase="expand", runtime_ids=batch)
    dispatched: list[str] = []

    def _stop_batch(reason: str, detail: dict[str, Any]) -> None:
        _finish_batch(canary, seq, status="stopped", stop_reason=reason, dispatched=dispatched)
        batches = _batch_list(canary)
        _audit_batch(db, canary, batch=batches[seq], outcome="failure",
                     actor_id=actor_id, request_id=request_id, ip_address=ip_address)
        _stop(db, canary, reason, actor_id=actor_id, request_id=request_id,
              ip_address=ip_address, detail={"batch_seq": seq, **detail})

    for runtime_id in batch:
        runtime = db.get(Runtime, runtime_id)
        if runtime is None or runtime.status == "revoked":
            _set_result(canary, runtime_id, status="skipped", reason="RUNTIME_UNAVAILABLE")
            continue
        report = readiness_service.evaluate(db, runtime_id)
        if not report["ready"]:
            _set_result(
                canary, runtime_id,
                _diff_record(
                    db, runtime, version, status="blocked",
                    error={"code": "RUNTIME_NOT_READY",
                           "message": "Runtime 未满足下发条件"},
                    blockers=report["blockers"],
                ),
            )
            _stop_batch(
                f"MEMBER_NOT_READY:{runtime_id}",
                {"runtime_id": runtime_id, "blockers": report["blockers"]},
            )
            return
        try:
            config_service.set_desired(db, runtime_id, version.id)
        except ApiError as exc:
            _set_result(
                canary, runtime_id,
                _diff_record(
                    db, runtime, version, status="failed",
                    error={"code": exc.code, "message": exc.message},
                ),
            )
            _stop_batch(
                f"MEMBER_APPLY_FAILED:{runtime_id}",
                {"runtime_id": runtime_id, "error": exc.code},
            )
            return
        _set_result(canary, runtime_id, status="desired_set", desired_version_id=version.id)
        dispatched.append(runtime_id)

    _finish_batch(canary, seq, status="desired_set", dispatched=dispatched)
    batches = _batch_list(canary)
    _audit_batch(db, canary, batch=batches[seq], outcome="success",
                 actor_id=actor_id, request_id=request_id, ip_address=ip_address)


def _finalize(
    db: Session,
    canary: CanaryRelease,
    version: ConfigVersion,
    *,
    actor_id: str | None = None,
    request_id: str | None = None,
    ip_address: str | None = None,
) -> None:
    """汇总：全量应用 → succeeded；出现失败 → stopped；仍未覆盖完 → 继续等待。"""
    members_list = _load(canary.members_json, [])
    results = _load(canary.results_json, {})
    failure_reason: str | None = None
    awaiting_dispatch = False
    all_applied = True
    for runtime_id in members_list:
        entry = results.get(runtime_id) or {}
        status = entry.get("status")
        if status in FAILURE_STATUSES:
            failure_reason = failure_reason or canary.stop_reason or f"MEMBER_FAILED:{runtime_id}"
            continue
        if status == "skipped":
            continue
        if status not in COVERED_STATUSES:
            awaiting_dispatch = True
        runtime = db.get(Runtime, runtime_id)
        if runtime is None or runtime.status == "revoked":
            continue
        if runtime.applied_version_id != version.id:
            all_applied = False
    if version.apply_status == "failed":
        failure_reason = failure_reason or "VERSION_APPLY_FAILED"
    if failure_reason:
        _stop(db, canary, failure_reason, actor_id=actor_id, request_id=request_id,
              ip_address=ip_address, detail={"stage": "finalize"})
        return
    if all_applied and not awaiting_dispatch:
        canary.status = "succeeded"
        canary.phase = "done"
        canary.updated_at = utc_now()
        db.add(canary)
        db.flush()
        _audit_canary(
            db, canary, action="config.canary.succeed", outcome="success",
            actor_id=actor_id, request_id=request_id, ip_address=ip_address,
            detail={"config_version_id": version.id,
                    "member_count": len(members_list)},
        )
        return
    canary.updated_at = utc_now()
    db.add(canary)
    db.flush()


def advance(
    db: Session,
    canary: CanaryRelease,
    *,
    actor_id: str | None = None,
    request_id: str | None = None,
    ip_address: str | None = None,
) -> CanaryRelease:
    """推进灰度：一次调用 = 一次人工确认。可重复调用（幂等）。

    阶段语义：

    1. ``pending`` → 校验试点**已应用且健康观察通过**；不通过即停止（后续 0 下发）。
       试点问题（未应用/不健康）修好后允许再次 advance 重试；
    2. ``pilot_applied``/``expanding`` → 只下发**下一批**（``batch_size`` 台）；
       批次内任一成员不 ready / 下发失败 → 停止，剩余成员一台都不下发；
    3. 全量应用 → ``succeeded``（phase=done）。

    ``stopped`` 默认不再推进：扩大阶段已下发的批次无法撤回，要重新灰度请新建。
    """
    if canary.status in {"succeeded", "failed"}:
        return canary
    if canary.status == "stopped":
        if canary.stop_reason not in RETRYABLE_STOP_REASONS:
            return canary
        canary.status = "pending"
        canary.stop_reason = None
    version = db.get(ConfigVersion, canary.config_version_id)
    if version is None:
        _stop(db, canary, "VERSION_MISSING", actor_id=actor_id,
              request_id=request_id, ip_address=ip_address)
        return canary

    if canary.status == "pending":
        if not _batch_list(canary):
            # 0007 之前创建的灰度没有批次流水：补一条试点批，不伪造历史扩大批次
            _append_batch(
                canary, phase="pilot",
                runtime_ids=[canary.pilot_runtime_id] if canary.pilot_runtime_id else [],
            )
        ok, stop_reason = _verify_pilot(db, canary, version)
        _finish_batch(
            canary, 0,
            status="applied" if ok else "stopped",
            stop_reason=stop_reason,
            dispatched=[canary.pilot_runtime_id] if canary.pilot_runtime_id else [],
        )
        batches = _batch_list(canary)
        _audit_batch(db, canary, batch=batches[0],
                     outcome="success" if ok else "failure",
                     actor_id=actor_id, request_id=request_id, ip_address=ip_address)
        if not ok:
            _stop(db, canary, stop_reason or "PILOT_FAILED", actor_id=actor_id,
                  request_id=request_id, ip_address=ip_address,
                  detail={"stage": "pilot", "stop_reason": stop_reason})
            return canary
        canary.status = "pilot_applied"
        canary.phase = "expand"

    if canary.status in {"pilot_applied", "expanding"} and canary.phase != "done":
        _expand_next_batch(db, canary, version, actor_id=actor_id,
                           request_id=request_id, ip_address=ip_address)
        if canary.status == "stopped":
            return canary

    _finalize(db, canary, version, actor_id=actor_id, request_id=request_id,
              ip_address=ip_address)
    return canary


def canary_payload(db: Session, canary: CanaryRelease) -> dict[str, Any]:
    results = _load(canary.results_json, {})
    members_list = _load(canary.members_json, [])
    applied = sum(
        1 for runtime_id in members_list
        if (db.get(Runtime, runtime_id) and db.get(Runtime, runtime_id).applied_version_id
            == canary.config_version_id)
    )
    batches = _batch_list(canary)
    batch_size = max(1, int(canary.batch_size or 1))
    eligible = [rid for rid in members_list if rid != canary.pilot_runtime_id]
    planned = 1 + ((len(eligible) + batch_size - 1) // batch_size) if eligible else 1
    completed = sum(1 for entry in batches if entry.get("status") != "running")
    failure: dict[str, Any] | None = None
    for runtime_id in members_list:
        entry = results.get(runtime_id) or {}
        if entry.get("status") in FAILURE_STATUSES:
            failure = entry
            break
    pilot_entry = (results.get(canary.pilot_runtime_id) or {}) if canary.pilot_runtime_id else {}
    return {
        "id": canary.id,
        "group_id": canary.group_id,
        "config_version_id": canary.config_version_id,
        "status": canary.status,
        "phase": canary.phase,
        "pilot_runtime_id": canary.pilot_runtime_id,
        "members": members_list,
        "results": results,
        "applied_count": applied,
        "member_count": len(members_list),
        "batch_size": batch_size,
        "batches": batches,
        "progress": {
            "batch_size": batch_size,
            "planned_batches": planned,
            "completed_batches": completed,
            "member_count": len(members_list),
            "applied_count": applied,
            "percent": round(applied * 100 / len(members_list), 1) if members_list else 0.0,
        },
        "pilot_health": pilot_entry.get("health"),
        "failure": failure,
        "stop_reason": canary.stop_reason,
        "created_by": canary.created_by,
        "created_at": canary.created_at,
        "updated_at": canary.updated_at,
    }
