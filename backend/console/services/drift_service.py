"""配置 Drift 检测与人工校正（CFG-010 / SEC-004）。

Drift 定义（全部以服务端权威数据计算，不信任设备自报为「已同步」）：

1. ``desired_not_applied``：存在 desired 版本但 applied 不同；
2. ``applied_hash_mismatch``：设备上报的 effective_config_sha256 与期望有效配置哈希不一致；
3. ``effective_changed_since_apply``：模板/继承层变化导致当前有效配置哈希与已应用哈希不同
   （即「配置漂移」：期望值已经变了，但没人发布）；
4. ``reconcile_status:<status>``：assignment 处于 drift/failed/unknown。

校正入口（``correct``）：

- ``reapply``：把当前 desired 重新置为 pending，由控制面重新下发；
- ``accept_applied``：以设备实际 applied 版本为期望（人工确认「就按现状」）；
- ``rollback``：回滚到 last_good / 指定已发布版本。
"""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy.orm import Session

from console.api.errors import ApiError
from console.db.models import ConfigAssignment, Runtime
from console.services import config_service, revocation_guard


def _assignment(db: Session, runtime_id: str) -> ConfigAssignment | None:
    """只读查找分配记录（GET 路径：绝不因读取而 INSERT，见 C-02）。"""
    return config_service.find_assignment(db, runtime_id)


def inspect_runtime(db: Session, runtime: Runtime) -> dict[str, Any]:
    view = config_service.reconcile_view(db, runtime.id)
    assignment = _assignment(db, runtime.id)
    reconcile_status = assignment.reconcile_status if assignment is not None else "pending"
    reasons: list[str] = []
    if runtime.desired_version_id and runtime.applied_version_id != runtime.desired_version_id:
        reasons.append("desired_not_applied")
    manifest = view.get("desired_manifest") or {}
    desired_sha = manifest.get("sha256")
    reported_sha = runtime.effective_config_sha256
    if reported_sha and desired_sha and reported_sha != desired_sha:
        reasons.append("applied_hash_mismatch")
    evaluated_sha = view.get("evaluated_sha256")
    if reported_sha and evaluated_sha and reported_sha != evaluated_sha:
        reasons.append("effective_changed_since_apply")
    if reconcile_status in {"drift", "failed", "unknown"}:
        reasons.append(f"reconcile_status:{reconcile_status}")
    return {
        "runtime_id": runtime.id,
        "runtime_name": runtime.name,
        "status": runtime.status,
        "desired_version_id": runtime.desired_version_id,
        "applied_version_id": runtime.applied_version_id,
        "last_good_version_id": runtime.last_good_version_id,
        "reported_effective_sha256": reported_sha,
        "desired_sha256": desired_sha,
        "evaluated_sha256": evaluated_sha,
        "reconcile_status": reconcile_status,
        "last_error_code": assignment.last_error_code if assignment is not None else None,
        "last_reconciled_at": assignment.last_reconciled_at if assignment is not None else None,
        "has_drift": bool(reasons),
        "reasons": reasons,
    }


def scan(db: Session, *, include_in_sync: bool = False) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    for runtime in db.query(Runtime).filter(Runtime.status != "revoked").order_by(
        Runtime.created_at
    ).all():
        report = inspect_runtime(db, runtime)
        if report["has_drift"] or include_in_sync:
            rows.append(report)
    return {
        "items": rows,
        "drift_count": sum(1 for row in rows if row["has_drift"]),
        "scanned": len(rows),
    }


def correct(
    db: Session, runtime_id: str, *, action: str, target_version_id: str | None = None
) -> dict[str, Any]:
    # 锁序（v1.2 W4-R2-FIX-BE7，沿用 BE5 口径）：本函数写 A（对账账本）与 R（desired /
    # applied 指针），flush 顺序是 A→R，与回执的 R→A 反向 ⇒ 成环。先取 R 行**写锁**
    # （条件 UPDATE，不是 SELECT ... FOR UPDATE），顺带把「读 status → 判 revoked → 写库」
    # 收成锁下读取。
    runtime = revocation_guard.guard_runtime_row(db, runtime_id)
    if runtime is None:
        raise ApiError(404, "RUNTIME_NOT_FOUND", "Runtime 不存在")
    if runtime.status == "revoked":
        raise ApiError(409, "RUNTIME_REVOKED", "已注销 Runtime 不能校正配置")
    # 校正本身是写操作 → 允许按需创建分配记录（GET 路径不可用 ensure_*）。
    assignment = config_service.ensure_assignment(db, runtime_id)
    before = inspect_runtime(db, runtime)

    if action == "reapply":
        if not runtime.desired_version_id:
            raise ApiError(409, "NO_DESIRED_VERSION", "没有可重新下发的期望版本")
        version = db.get(config_service.ConfigVersion, runtime.desired_version_id)
        if version is None:
            raise ApiError(404, "VERSION_NOT_FOUND", "期望版本不存在")
        config_service.set_desired(db, runtime_id, runtime.desired_version_id)
        assignment.reconcile_status = "pending"
        assignment.last_error_code = None
        assignment.updated_at = config_service.utc_now()
        db.add(assignment)
        db.flush()
        detail = {"action": action, "desired_version_id": runtime.desired_version_id}
    elif action == "accept_applied":
        if not runtime.applied_version_id:
            raise ApiError(409, "NO_APPLIED_VERSION", "Runtime 尚未应用任何版本")
        runtime.desired_version_id = runtime.applied_version_id
        runtime.effective_config_sha256 = before["evaluated_sha256"] or runtime.effective_config_sha256
        assignment.desired_version_id = runtime.applied_version_id
        assignment.applied_version_id = runtime.applied_version_id
        assignment.reconcile_status = "in_sync"
        assignment.last_error_code = None
        assignment.updated_at = config_service.utc_now()
        runtime.updated_at = config_service.utc_now()
        db.add(runtime)
        db.add(assignment)
        db.flush()
        detail = {"action": action, "accepted_version_id": runtime.applied_version_id}
    elif action == "rollback":
        result = config_service.rollback_runtime(db, runtime_id, target_version_id)
        detail = {"action": action, **result}
    else:
        raise ApiError(400, "INVALID_CORRECTION", "action 必须是 reapply/accept_applied/rollback")

    after = inspect_runtime(db, runtime)
    return {"runtime_id": runtime_id, "before": before, "after": after, "detail": detail}


def drift_summary_json(report: dict[str, Any]) -> str:
    return json.dumps(report, ensure_ascii=False, default=str)
