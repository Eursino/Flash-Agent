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

ACTIVE_CANARY_STATUSES = frozenset({"pending", "pilot_applied", "expanding"})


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
# Canary
# ---------------------------------------------------------------------------
def _require_published(db: Session, version_id: str) -> ConfigVersion:
    version = db.get(ConfigVersion, version_id)
    if version is None:
        raise ApiError(404, "VERSION_NOT_FOUND", "配置版本不存在")
    if version.status != "published":
        raise ApiError(409, "VERSION_NOT_PUBLISHED", "灰度只能使用已发布版本")
    return version


def create_canary(
    db: Session,
    *,
    group: RuntimeGroup,
    version_id: str,
    pilot_runtime_id: str | None,
    created_by: str | None,
) -> CanaryRelease:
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
        created_by=created_by,
        created_at=now,
        updated_at=now,
    )
    db.add(canary)
    db.flush()
    return canary


def _set_result(canary: CanaryRelease, runtime_id: str, **values: Any) -> None:
    results = _load(canary.results_json, {})
    entry = results.get(runtime_id) or {}
    entry.update(values)
    entry["at"] = utc_now()
    results[runtime_id] = entry
    canary.results_json = json.dumps(results, ensure_ascii=False)


def _apply_pilot_outcome(db: Session, canary: CanaryRelease) -> bool:
    runtime = db.get(Runtime, canary.pilot_runtime_id) if canary.pilot_runtime_id else None
    if runtime is None:
        canary.status = "stopped"
        canary.stop_reason = "PILOT_MISSING"
        return False
    if runtime.applied_version_id != canary.config_version_id:
        _set_result(
            canary, runtime.id, status="pilot_not_applied",
            applied_version_id=runtime.applied_version_id,
        )
        canary.status = "stopped"
        canary.stop_reason = "PILOT_NOT_APPLIED"
        return False
    _set_result(canary, runtime.id, status="applied",
                applied_version_id=runtime.applied_version_id)
    canary.status = "pilot_applied"
    canary.phase = "expand"
    return True


def advance(db: Session, canary: CanaryRelease) -> CanaryRelease:
    """推进灰度：验证试点 → 扩大到分组 → 汇总结果。可重复调用（幂等）。

    ``stopped`` 的发布默认不再推进；唯一例外是「试点尚未应用」——人工重试
    （例如试点补应用成功后再次 advance）允许重新开始试点验证。
    """
    if canary.status in {"succeeded", "failed"}:
        return canary
    if canary.status == "stopped":
        if canary.stop_reason != "PILOT_NOT_APPLIED":
            return canary
        canary.status = "pending"
        canary.stop_reason = None
    version_id = canary.config_version_id
    version = db.get(ConfigVersion, version_id)
    if version is None:
        canary.status = "failed"
        canary.stop_reason = "VERSION_MISSING"
        return canary

    if canary.status in {"pending", "pilot_applied"}:
        if not _apply_pilot_outcome(db, canary):
            canary.updated_at = utc_now()
            db.add(canary)
            db.flush()
            return canary

    if canary.status in {"pilot_applied", "expanding"}:
        member_ids_list = _load(canary.members_json, [])
        if canary.status == "pilot_applied":
            canary.status = "expanding"
            canary.phase = "expand"
            for runtime_id in member_ids_list:
                if runtime_id == canary.pilot_runtime_id:
                    continue
                runtime = db.get(Runtime, runtime_id)
                if runtime is None or runtime.status == "revoked":
                    _set_result(canary, runtime_id, status="skipped",
                                reason="RUNTIME_UNAVAILABLE")
                    continue
                report = readiness_service.evaluate(db, runtime_id)
                if not report["ready"]:
                    _set_result(canary, runtime_id, status="blocked",
                                blockers=report["blockers"])
                    # 失败停止：不再向后续成员下发，剩余成员保持原配置
                    canary.status = "stopped"
                    canary.stop_reason = f"MEMBER_NOT_READY:{runtime_id}"
                    canary.updated_at = utc_now()
                    db.add(canary)
                    db.flush()
                    return canary
                config_service.set_desired(db, runtime_id, version_id)
                _set_result(canary, runtime_id, status="desired_set",
                            desired_version_id=version_id)
            canary.updated_at = utc_now()
            db.add(canary)
            db.flush()

    # 汇总：所有成员 applied == target → succeeded；出现 failed → stopped
    results = _load(canary.results_json, {})
    all_applied = True
    failure: str | None = None
    for runtime_id in _load(canary.members_json, []):
        entry = results.get(runtime_id) or {}
        if entry.get("status") in {"blocked", "failed"}:
            failure = failure or f"MEMBER_BLOCKED:{runtime_id}"
            continue
        runtime = db.get(Runtime, runtime_id)
        if runtime is None or runtime.status == "revoked":
            continue
        if runtime.applied_version_id != version_id:
            all_applied = False
    if version.apply_status == "failed":
        failure = failure or "VERSION_APPLY_FAILED"
    if failure:
        canary.status = "stopped"
        canary.stop_reason = failure
    elif all_applied:
        canary.status = "succeeded"
        canary.phase = "done"
    canary.updated_at = utc_now()
    db.add(canary)
    db.flush()
    return canary


def canary_payload(db: Session, canary: CanaryRelease) -> dict[str, Any]:
    results = _load(canary.results_json, {})
    members_list = _load(canary.members_json, [])
    applied = sum(
        1 for runtime_id in members_list
        if (db.get(Runtime, runtime_id) and db.get(Runtime, runtime_id).applied_version_id
            == canary.config_version_id)
    )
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
        "stop_reason": canary.stop_reason,
        "created_by": canary.created_by,
        "created_at": canary.created_at,
        "updated_at": canary.updated_at,
    }
