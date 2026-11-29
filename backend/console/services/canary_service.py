"""Runtime 分组、批量发布与灰度发布（CM-006 / CFG-008）。

灰度状态机（**下发面按批次门控**，见 ``dispatch_confinement``）：

    pending → (advance: 试点已应用 + 健康) → pilot_applied
            → (advance: 结算上一批 + 下发下一批) → expanding → … → succeeded
            ↘ (试点/扩大阶段任一环节异常) → stopped
            ↘ (人工 cancel) → stopped / ABORTED

- ``pending``：已创建，**只有试点**被置 desired；其余成员退回「当前已应用版本」，
  不进入控制面下发面（B-1）；
- ``pilot_applied``：试点已回报 applied 且健康观察通过；
- ``expanding``：正在按 ``batch_size`` 逐批向其余成员下发；
- ``succeeded``：**全部成员** applied 均等于目标版本（100%，不接受 skipped 充数）；
- ``stopped``：试点/扩大阶段失败或人工取消，**剩余成员保持原配置不变**，
  results 记录每台结果与差异。

``_collect_config_pushes`` 通过 ``dispatch_confinement()`` 读活跃灰度的下发面：
门控按**成员**（不是按版本）—— 灰度成员只要不在「试点 + 已确认批次」里，desired 指向
哪个版本都不下发；配合 ``guard_publish_targets()`` 在发布入口直接 409
（``CANARY_ACTIVE_FOR_GROUP``：活跃灰度期不得向灰度成员发布另一个版本），
「灰度观察期内发布新版本把配置扇出全机队」这条路被两头堵死（R2 MAJOR-N1）。

批量发布（``batch_publish``）逐台记录结果，不用一个失败掩盖整批。
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import Any, Iterable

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
from console.services import config_service, readiness_service, revocation_guard
from console.services.audit_service import record_audit

ACTIVE_CANARY_STATUSES = frozenset({"pending", "pilot_applied", "expanding"})
#: 扩大阶段每批成员数的上限（超过就没有「灰度」意义了，直接全量即可）。
CANARY_BATCH_SIZE_MAX = 100
#: Idempotency-Key 落库长度上限（与 Operation / TestRun 同口径）。
IDEMPOTENCY_KEY_MAX_LENGTH = 128
#: 批次「应用观察窗口」默认值；路由层用 ``Settings.canary_apply_timeout_seconds`` 覆盖。
DEFAULT_CANARY_APPLY_TIMEOUT_SECONDS = 1800
#: 可人工重试的停止原因：试点侧问题（未应用/不健康）修好后允许重新推进；
#: 扩大阶段停止不可重试 —— 已向成员下发的批次无法「撤回」，要新开灰度。
RETRYABLE_STOP_REASONS = frozenset({
    "PILOT_NOT_APPLIED", "PILOT_UNHEALTHY",
    # R6-BE-fix MINOR-5：组织级段在灰度期间变化 —— 重新应用同一版本即可继续，可重试。
    "PILOT_ORG_SECTION_CHANGED",
})
#: 试点记录丢失（``pilot_runtime_id`` 为空）时 results 里的显式占位键。
PILOT_RESULT_KEY = "__pilot__"
#: results 中表示「该成员已被本灰度覆盖过」的状态（用于计算下一批）。
TARGETED_STATUSES = frozenset({"desired_set", "applied"})
#: results 中表示「失败/阻塞」的状态（用于展示失败 Runtime 与差异）。
FAILURE_STATUSES = frozenset({
    "pilot_missing", "pilot_not_applied", "pilot_unhealthy", "blocked", "failed",
    # 修复轮新增：成员注销/丢失、应用后不健康、应用超时都必须如实失败，不得静默吸收
    "unavailable", "unhealthy", "apply_timeout",
})
#: 灰度**终态**：到达后状态机不再推进，读模型里的计数/进度必须冻结在完成时刻
#: （BUG-002：成员事后回滚是正常运维动作，不该把已完成灰度的 applied_count 打回 0）。
TERMINAL_CANARY_STATUSES = frozenset({"succeeded", "stopped", "failed"})



def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_ts(value: Any) -> datetime | None:
    """解析批次流水里的 RFC3339 时间戳（坏值返回 None，不抛）。"""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)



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
    member_rows = members(db, group.id)
    # 锁序（v1.2 W4-R2-FIX-BE7）：本事务逐台写 A/R，属多 R 写路径 ⇒ 第一次写之前按
    # ``runtime_id`` 升序取全成员 R 行**写锁**（条件 UPDATE，与 publish_version 同一全序）。
    # 不预锁就是「按成员顺序逐台取 R」，与发布的 id 升序相反 ⇒ R↔R 死锁环。
    revocation_guard.guard_runtime_rows(db, [runtime.id for runtime in member_rows])
    for runtime in member_rows:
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
    # v1.3 B3：分组发布的下发口径。活跃灰度期间控制面按批次收敛下发，``desired_set``
    # 不等于「已下发到设备」；另外「一台都没下发」时旧的「影响 0 个 Runtime」会被误读成
    # 「配置没生效」，这里改成逐项原因的如实文案（results 里仍有逐台详情）。
    desired_ids = [r["runtime_id"] for r in results if r["status"] == "desired_set"]
    delivery = config_service.publish_delivery(db, version, desired_ids)
    affected_summary = delivery["summary"]
    if delivery["mode"] == "direct" and not desired_ids:
        affected_summary = (
            f"本次发布未下发到任何 Runtime（未就绪 {summary['blocked']} 台 / "
            f"已撤销 {summary['skipped']} 台 / 失败 {summary['failed']} 台），"
            "见 results 逐台原因"
        )
    return {
        "group_id": group.id,
        "config_version_id": version.id,
        "config_version_no": version.version_no,
        "results": results,
        "summary": summary,
        "completed": summary["failed"] == 0 and summary["blocked"] == 0,
        # v1.3 B3：下发口径（direct=直发 / canary=灰度批次收敛）+ 同源文案
        "distribution_mode": delivery["mode"],
        "affected_summary": affected_summary,
        "confirmed_runtime_count": delivery["confirmed_runtime_count"],
        "pending_runtime_count": delivery["pending_runtime_count"],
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
    canary: CanaryRelease,
    *,
    phase: str,
    runtime_ids: list[str],
    status: str = "running",
    advance_key: str | None = None,
) -> int:
    """追加一条批次流水，返回其 ``seq``（只追加，不回改历史）。

    ``advance_key`` 记录「是哪一次人工确认放出这一批」的 Idempotency-Key：
    同一个 key 重放时 ``advance`` 直接返回、不再新开批次（M3 幂等）。
    """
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
        "advance_key": advance_key,
    })
    _save_batches(canary, batches)
    return seq


def _annotate_batch(canary: CanaryRelease, seq: int, *, advance_key: str | None) -> None:
    batches = _batch_list(canary)
    for entry in batches:
        if entry.get("seq") == seq:
            entry["advance_key"] = advance_key
    _save_batches(canary, batches)


def _advance_key_seen(canary: CanaryRelease, advance_key: str | None) -> bool:
    if not advance_key:
        return False
    return any(entry.get("advance_key") == advance_key for entry in _batch_list(canary))


def targeted_runtime_ids(canary: CanaryRelease) -> set[str]:
    """本次灰度**已确认下发**的 Runtime 集合：试点 + 已结算批次的实际下发面。

    这是「灰度允许的下发面」的权威来源：``dispatch_confinement`` 用它裁剪控制面，
    ``_intercept_unhealthy`` 用它决定每批要复核哪些成员。
    """
    targeted: set[str] = set()
    if canary.pilot_runtime_id:
        targeted.add(canary.pilot_runtime_id)
    for entry in _batch_list(canary):
        if entry.get("status") == "running":
            continue
        for runtime_id in (
            entry.get("dispatched_runtime_ids") or entry.get("runtime_ids") or []
        ):
            targeted.add(runtime_id)
    return targeted


def dispatch_confinement(db: Session) -> list[dict[str, Any]]:
    """活跃灰度的**下发面收敛表**（B-1 + MAJOR-N1：只把 desired 下发到已确认批次）。

    控制面每 tick 调一次：**活跃灰度的成员**只要还没被任何已确认批次覆盖，就**不许下发**，
    与它的 desired 指向哪个版本无关（R2 MAJOR-N1：按版本匹配时，活跃灰度期间发布
    另一个版本会让版本号对不上，未确认成员被整体放行、配置扇出全机队）。
    这样即使有人在中途再次「发布」/ 单台 ``config:apply`` 把 desired 改写成别的版本，
    灰度未确认的成员也不会提前拿到新配置 —— 爆炸半径由灰度批次决定，而不是发布。
    """
    rows = db.scalars(
        select(CanaryRelease).where(CanaryRelease.status.in_(ACTIVE_CANARY_STATUSES))
    ).all()
    return [
        {
            "canary_id": canary.id,
            "group_id": canary.group_id,
            "status": canary.status,
            "config_version_id": canary.config_version_id,
            "members": set(_load(canary.members_json, [])),
            "allowed": targeted_runtime_ids(canary),
        }
        for canary in rows
    ]


def guard_publish_targets(
    db: Session, runtime_ids: Iterable[str], *, target_version_id: str
) -> None:
    """MAJOR-N1 语义（择一落地）：**活跃灰度期间，拒绝向灰度成员发布另一个版本**。

    与 ``create_canary`` 的「同组活跃灰度唯一」同口径：灰度观察期内对同一批 Runtime
    发布**另一个**版本，会让灰度目标与成员实际 desired 分叉（爆炸半径失去意义，
    后续 ``advance`` 还会一直等到 ``MEMBER_APPLY_TIMEOUT``）。因此直接 409，要求
    先推进完成或 ``abort`` 灰度 —— 不做静默部分发布，也不自动取消他人的灰度。

    同一目标版本（``target_version_id == 灰度目标版本``）的重复下发不算绕过：
    下发面本来就由批次门控收敛到「已确认批次」，放行。

    ``runtime_ids`` = 本次发布**实际会影响**的 Runtime 集合（由调用方按模板范围计算）。
    """
    ids = set(runtime_ids)
    if not ids:
        return
    for entry in dispatch_confinement(db):
        if entry["config_version_id"] == target_version_id:
            continue
        overlap = sorted(ids & entry["members"])
        if not overlap:
            continue
        raise ApiError(
            409,
            "CANARY_ACTIVE_FOR_GROUP",
            "该灰度正在活跃期，不能向灰度成员发布另一个版本；请先推进完成或取消灰度",
            details={
                "canary_id": entry["canary_id"],
                "group_id": entry["group_id"],
                "canary_status": entry["status"],
                "canary_config_version_id": entry["config_version_id"],
                "publish_config_version_id": target_version_id,
                "runtime_ids": overlap[:20],
                "runtime_count": len(overlap),
            },
        )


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
    """灰度批次审计：每批一条（试点批 seq=0 也在内），供审计页追溯「哪一批、哪些台」。

    SEC-005：批次审计是一次状态迁移（``running`` → 终态），
    ``before`` = 下发瞬间的计划面，``after`` = 结算后的实际下发面/终态。
    """
    seq = batch.get("seq")
    record_audit(
        db,
        action="config.canary.batch",
        target_type="canary_release",
        target_id=canary.id,
        outcome=outcome,
        actor_id=actor_id,
        request_id=request_id,
        ip_address=ip_address,
        before={
            "batch_seq": seq,
            "status": "running",
            "runtime_ids": batch.get("runtime_ids") or [],
            "config_version_id": canary.config_version_id,
        },
        after={
            "batch_seq": seq,
            "phase": batch.get("phase"),
            "status": batch.get("status"),
            "runtime_ids": batch.get("runtime_ids"),
            "dispatched_runtime_ids": batch.get("dispatched_runtime_ids") or [],
            "stop_reason": batch.get("stop_reason"),
            "config_version_id": canary.config_version_id,
        },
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
    before: dict[str, Any],
    after: dict[str, Any],
    detail: dict[str, Any] | None = None,
) -> None:
    """灰度级审计（创建/停止/成功/取消）：SEC-005 要求显式前后态。"""
    record_audit(
        db,
        action=action,
        target_type="canary_release",
        target_id=canary.id,
        outcome=outcome,
        actor_id=actor_id,
        request_id=request_id,
        ip_address=ip_address,
        before=before,
        after=after,
        detail=detail or {},
    )


def _canary_snapshot(canary: CanaryRelease) -> dict[str, Any]:
    """审计用的灰度状态快照（不含 results 细节，避免把配置内容写进审计）。"""
    return {
        "status": canary.status,
        "phase": canary.phase,
        "stop_reason": canary.stop_reason,
        "pilot_runtime_id": canary.pilot_runtime_id,
        "member_count": len(_load(canary.members_json, [])),
        "completed_batches": sum(
            1 for entry in _batch_list(canary) if entry.get("status") != "running"
        ),
    }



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
    # R6-BE-fix MINOR-1：左侧同用**生效口径**（设备回报优先；没有回报时用「已应用版本 +
    # 当前组织级段」重建）。裸版本 body 会在存量未回报 ``applied_config_json`` 时造出
    # ``channels`` 伪差异，与 DryRun/manifest 口径分叉。
    applied_body = config_service.applied_effective_body(db, runtime.id)
    try:
        # R6-P1-1：与健康观察同口径（完整生效配置），失败差异里不再出现
        # ``channels: applied=[...], desired=null`` 这种伪差异 —— 除非设备确实应用在
        # 一个与当前组织级段不同的配置上（那正是要展示的真实差异）。
        desired_body = config_service.effective_config_for_version(db, runtime.id, version.id)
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


def _org_section_change(
    db: Session,
    runtime: Runtime,
    desired_body: dict[str, Any],
    reported_sha: str,
) -> dict[str, Any] | None:
    """哈希不符是否**只因**组织级段（``profile`` / ``channels``）变化（R6-BE-fix MINOR-5）。

    灰度期间给试点新挂一个通道（或改了 profile）→ 期望哈希移动，但设备如实跑着
    「应用那一刻的配置」→ 旧实现只报 ``sha_mismatch`` + ``PILOT_UNHEALTHY``，运维会误读成
    「这台机器不健康」。判据必须基于事实而不是猜测：

    1. 设备上报值 == 它**已应用版本**的生效哈希（设备忠实执行，没有跑偏）；
    2. 目标配置与该已应用版本生效配置的差异**只有一个/多个组织级段**。

    两条同时成立才归因为 ``org_section_changed``（并给出真实变化路径）；否则仍是
    ``sha_mismatch``（设备跑的既不是应用版本也不是目标 → 真不健康）。
    """
    applied_version_id = runtime.applied_version_id or runtime.last_good_version_id
    if not applied_version_id:
        return None
    # 优先用**应用时的生效配置快照**（``mark_applied`` 落库的 ``applied_config_json``）：
    # 组织级段（channels）会随库表变化，事后再用当前通道重建「已应用配置」已经不是
    # 设备当时跑的那份了（这正是本 MINOR 的根因）。
    applied_snapshot = config_service.applied_body(db, runtime.id)
    if applied_snapshot is None:
        try:
            applied_snapshot = config_service.effective_config_for_version(
                db, runtime.id, applied_version_id
            )
        except Exception:  # 层级损坏 → 无法归因，保守按 sha_mismatch
            return None
    if applied_snapshot is None:
        return None
    if config_service.body_sha256(applied_snapshot) != reported_sha:
        return None
    changes = config_service.diff_bodies(applied_snapshot, desired_body)
    if not changes:
        return None
    sections = {path.split(".", 1)[0] for path in changes}
    if sections - {"profile", "channels"}:
        return None
    return {"applied_version_id": applied_version_id, "applied_sha256": reported_sha,
            "changed_paths": sorted(changes)}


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
    desired_body: dict[str, Any] | None = None
    try:
        # R6-P1-1：期望值必须是**完整生效配置**（含 profile / 按归属注入的 channels）的
        # 哈希 —— 与设备上报、``desired_manifest.sha256``、``config:reconcile`` 同源。
        # 旧实现用 ``config_for_version``（纯配置层，不含 channels）取 sha256，导致任何
        # 已挂通道的 Runtime 灰度必然 ``sha_mismatch`` → ``PILOT_UNHEALTHY`` 停车。
        desired_body = config_service.effective_config_for_version(db, runtime.id, version.id) or {}
        desired_sha = config_service.body_sha256(desired_body)
    except Exception:  # 配置层级损坏 → 无法确认生效，按不健康处理
        desired_sha = None
    # fail-closed（复审 MINOR-1）：设备没上报 ``effective_config_sha256`` 时**不能**默认放行，
    # 否则「门禁可绕过」：设备应用了别的配置（或根本没应用）也能被判健康并继续扩大。
    reported_sha = runtime.effective_config_sha256 or ""
    sha_ok = bool(desired_sha) and bool(reported_sha) and reported_sha == desired_sha
    # R6-BE-fix MINOR-5：区分「组织级段变了」与「设备不健康」。见 :func:`_org_section_change`。
    sha_reason: str | None = None
    org_change: dict[str, Any] | None = None
    if not sha_ok:
        if not reported_sha:
            sha_reason = "sha_unreported"
        else:
            org_change = (
                _org_section_change(db, runtime, desired_body, reported_sha)
                if desired_body is not None else None
            )
            sha_reason = "org_section_changed" if org_change is not None else "sha_mismatch"
    checks.append({
        "check": "effective_config_sha256", "ok": sha_ok,
        "value": runtime.effective_config_sha256, "expected": desired_sha,
        "reason": sha_reason,
        # 归因详情（仅当确实只因组织级段变化时给出）：
        "org_section_changed": org_change,
    })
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
        # 组织级段变化归因（R6-BE-fix MINOR-5）：仅在哈希不符且归因成立时非空。
        "org_section_changed": org_change,
        "checks": checks,
    }


def _find_by_idempotency_key(
    db: Session, created_by: str | None, key: str
) -> CanaryRelease | None:
    query = select(CanaryRelease).where(CanaryRelease.idempotency_key == key)
    if created_by is None:
        query = query.where(CanaryRelease.created_by.is_(None))
    else:
        query = query.where(CanaryRelease.created_by == created_by)
    return db.scalar(query)


def create_canary(
    db: Session,
    *,
    group: RuntimeGroup,
    version_id: str,
    pilot_runtime_id: str | None,
    created_by: str | None,
    batch_size: int = 1,
    idempotency_key: str = "",
) -> tuple[CanaryRelease, bool]:
    """创建灰度：**只给试点置 desired**，其余成员退回「当前已应用版本」。

    返回 ``(灰度, 是否幂等重放)``。

    爆炸半径（B-1）：``publish_version`` 会把 desired 扇出到模板范围内的全部 Runtime，
    因此这里必须把非试点成员收敛回去 —— 否则「先 1 台」只是事后观察。
    收敛目标只取成员自己的 ``applied_version_id``（没应用过就置空）：
    不猜、不复制别人的指针，也不假装它们已经升级。

    幂等（M3）：``(created_by, idempotency_key)`` 唯一，同键重放返回原灰度；
    同键但目标（分组/版本）不同 → 409，绝不把旧灰度当本次结果静默返回。
    同组活跃灰度唯一：已有 pending/pilot_applied/expanding 的灰度 → 409。
    """
    if isinstance(batch_size, bool) or not isinstance(batch_size, int) \
            or not 1 <= batch_size <= CANARY_BATCH_SIZE_MAX:
        raise ApiError(
            400, "INVALID_BATCH_SIZE",
            f"batch_size 必须在 1~{CANARY_BATCH_SIZE_MAX} 之间（1 = 逐台扩大）",
        )
    key = (idempotency_key or "")[:IDEMPOTENCY_KEY_MAX_LENGTH]
    if key:
        existing = _find_by_idempotency_key(db, created_by, key)
        if existing is not None:
            if existing.group_id != group.id or existing.config_version_id != version_id:
                raise ApiError(
                    409, "IDEMPOTENCY_KEY_CONFLICT",
                    "该 Idempotency-Key 已用于另一个灰度（分组或版本不同）",
                    details={"canary_id": existing.id, "group_id": existing.group_id,
                             "config_version_id": existing.config_version_id},
                )
            return existing, True
    version = _require_published(db, version_id)
    active = db.scalar(
        select(CanaryRelease).where(
            CanaryRelease.group_id == group.id,
            CanaryRelease.status.in_(ACTIVE_CANARY_STATUSES),
        )
    )
    if active is not None:
        raise ApiError(
            409, "CANARY_ALREADY_ACTIVE",
            "该分组已有进行中的灰度发布，请先推进完成或取消后再新建",
            details={"canary_id": active.id, "status": active.status},
        )
    member_rows = members(db, group.id)
    if not member_rows:
        raise ApiError(409, "GROUP_EMPTY", "分组没有 Runtime，无法灰度")
    # 锁序（v1.2 W4-R2-FIX-BE7）：本事务会给**全部成员**写 A/R（非试点 hold_desired +
    # 试点 set_desired），属多 R 写路径 ⇒ 第一次写之前按 ``runtime_id`` 升序取全成员 R
    # 行**写锁**（条件 UPDATE）。只靠 ``hold_desired`` 逐台取锁，顺序就是成员顺序，
    # 与发布的 id 升序反向 ⇒ 与 publish_version 互为 R↔R 死锁环。
    revocation_guard.guard_runtime_rows(db, [runtime.id for runtime in member_rows])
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

    # B-1：收敛爆炸半径 —— 先把非试点成员退回当前已应用版本，再给试点置 desired。
    reverted: list[dict[str, Any]] = []
    for runtime in member_rows:
        if runtime.id == pilot.id:
            continue
        held, prior = config_service.hold_desired(db, runtime.id)
        reverted.append({
            "runtime_id": runtime.id,
            "previous_desired_version_id": prior,
            "desired_version_id": held,
            "applied_version_id": runtime.applied_version_id,
        })
    config_service.set_desired(db, pilot.id, version.id)
    now = utc_now()
    canary = CanaryRelease(
        id=str(uuid.uuid4()),
        group_id=group.id,
        config_version_id=version.id,
        # v1.3 方案甲：版本号快照 —— 版本退役删除后，终态流水仍能说明「灰度的是第几版」。
        config_version_no=version.version_no,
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
        idempotency_key=key,
        created_by=created_by,
        created_at=now,
        updated_at=now,
    )
    db.add(canary)
    db.flush()
    _append_batch(canary, phase="pilot", runtime_ids=[pilot.id])
    db.add(canary)
    db.flush()
    return canary, False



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
    prior = _canary_snapshot(canary)
    canary.status = "stopped"
    canary.stop_reason = reason
    canary.updated_at = utc_now()
    db.add(canary)
    db.flush()
    _audit_canary(
        db, canary, action="config.canary.stop", outcome="failure",
        actor_id=actor_id, request_id=request_id, ip_address=ip_address,
        before=prior, after=_canary_snapshot(canary),
        detail={**(detail or {}), "stop_reason": reason},
    )


def _verify_pilot(
    db: Session, canary: CanaryRelease, version: ConfigVersion
) -> tuple[bool, str | None]:
    """试点阶段：应用 + 健康观察。返回 ``(是否通过, 停止原因)``。"""
    runtime = db.get(Runtime, canary.pilot_runtime_id) if canary.pilot_runtime_id else None
    if runtime is None:
        # 用显式的非成员键记录失败：payload 会扫非成员键，不再留「有结果但看不到」的幽灵记录
        _set_result(canary, canary.pilot_runtime_id or PILOT_RESULT_KEY, status="pilot_missing")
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
        # R6-BE-fix MINOR-5：只因组织级段（profile/channels）变化导致的哈希移动，
        # 不是「设备不健康」—— 给独立的 stop 原因，避免运维误判去重启/换机。
        org_change = health.get("org_section_changed")
        stop_reason = "PILOT_ORG_SECTION_CHANGED" if org_change else "PILOT_UNHEALTHY"
        message = (
            "试点 Runtime 运行正常，但灰度期间组织级段（profile/channels）发生变化，"
            "需要重新应用同一版本后再推进"
            if org_change
            else "试点 Runtime 应用后健康观察未通过"
        )
        error: dict[str, Any] = {"code": stop_reason, "message": message}
        if org_change:
            error["changed_paths"] = org_change["changed_paths"]
            error["applied_version_id"] = org_change["applied_version_id"]
        _set_result(
            canary, runtime.id,
            _diff_record(
                db, runtime, version, status="pilot_unhealthy",
                error=error,
                health=health,
            ),
        )
        return False, stop_reason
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
    advance_key: str | None = None,
    actor_id: str | None = None,
    request_id: str | None = None,
    ip_address: str | None = None,
) -> str:
    """向**下一批**成员下发目标版本；批次内任一失败即停止，后续成员一台都不下发。

    返回下发结果（v1.1.2 D11 的显式契约，调用方据此决定是否做完成判定）：

    - ``"dispatched"``：新开了一批并完成下发；
    - ``"exhausted"``：扩容队列已空 —— **没有下一批可扩**（单成员组 = pilot 即全部成员）。
      此时调用方必须继续做「全部成员 applied==目标 100%」判定，不能把灰度永久留在
      ``pilot_applied``；
    - ``"stopped"``：批次内成员不可用/未就绪/下发失败，已 ``_stop`` 收口。
    """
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
        return "exhausted"
    # 锁序（v1.2 W4-R2-FIX-BE7）：扩容要给本批成员逐台写 A/R，属多 R 写路径 ⇒ 在
    # **任何写之前**按 ``runtime_id`` 升序取本批 R 行**写锁**（条件 UPDATE）。``batch``
    # 来自 ``members_json``（历史上按 name 序落库），不预锁就仍是 name 序 ⇒ 与发布的
    # id 升序互为 R↔R 死锁环。
    revocation_guard.guard_runtime_rows(db, list(batch))
    canary.status = "expanding"
    canary.phase = "expand"
    seq = _append_batch(canary, phase="expand", runtime_ids=batch, advance_key=advance_key)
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
            # M2：被注销/丢失的成员**不得静默吸收**。本批如实判失败并停止；
            # succeeded 只允许 100% 应用，绝不用 skipped 充数。
            reason = f"MEMBER_UNAVAILABLE:{runtime_id}"
            _set_result(
                canary, runtime_id,
                {"status": "unavailable", "runtime_id": runtime_id,
                 "version_id": version.id, "dispatched": runtime_id in dispatched,
                 "error": {"code": "RUNTIME_UNAVAILABLE",
                           "message": "成员已被注销或已从控制面丢失"}},
            )
            _stop_batch(reason, {"runtime_id": runtime_id, "status": "unavailable"})
            return "stopped"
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
            return "stopped"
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
            return "stopped"
        _set_result(canary, runtime_id, status="desired_set", desired_version_id=version.id)
        dispatched.append(runtime_id)

    _finish_batch(canary, seq, status="desired_set", dispatched=dispatched)
    # 本批的 config.canary.batch 审计在「结算」时写（applied / timeout / unavailable），
    # 一批一条、终态为准；下发瞬间的权威记录是 batches_json（status=desired_set + dispatched）。
    return "dispatched"


def _intercept_unhealthy(
    db: Session,
    canary: CanaryRelease,
    version: ConfigVersion,
    *,
    actor_id: str | None = None,
    request_id: str | None = None,
    ip_address: str | None = None,
) -> bool:
    """扩大阶段的健康拦截（M1）：**每批都复核**已下发成员，不只试点。

    进入扩大阶段后，试点或任何一个已确认批次的成员转 ``degraded`` / 应用后哈希不符 /
    版本报错，都必须立刻停止后续下发 —— 这正是灰度要防的场景（原实现只在试点阶段
    检查一次，试点中途退化后下一批照常外扩）。

    只复核「已 applied 的成员」：还没应用完的成员由 ``_settle_open_batch`` 判
    「等待 / 超时」。

    返回 True 表示已因健康异常停止。
    """
    results = _load(canary.results_json, {})
    for runtime_id in sorted(targeted_runtime_ids(canary)):
        entry = results.get(runtime_id) or {}
        if entry.get("status") in FAILURE_STATUSES:
            continue  # 已有失败结论，交给 _settle_open_batch / _finalize
        runtime = db.get(Runtime, runtime_id)
        if runtime is None or runtime.status == "revoked":
            continue  # 成员消失/注销 → _settle_open_batch 如实判失败
        if runtime.applied_version_id != version.id:
            continue  # 尚未应用 → 由 _settle_open_batch 判等待/超时
        health = _health_observation(db, runtime, version)
        if health["ok"]:
            continue
        is_pilot = runtime_id == canary.pilot_runtime_id
        reason = "PILOT_DEGRADED_MIDWAY" if is_pilot else f"MEMBER_UNHEALTHY:{runtime_id}"
        _set_result(
            canary, runtime_id,
            _diff_record(
                db, runtime, version, status="unhealthy",
                error={"code": reason,
                       "message": ("试点在扩大阶段转为不健康" if is_pilot
                                   else "已下发成员在观测窗口内转为不健康")},
                health=health,
            ),
        )
        _stop(db, canary, reason, actor_id=actor_id, request_id=request_id,
              ip_address=ip_address,
              detail={"stage": "expand", "runtime_id": runtime_id, "health": health})
        return True
    return False


def _settle_open_batch(
    db: Session,
    canary: CanaryRelease,
    version: ConfigVersion,
    *,
    apply_timeout_seconds: float,
    actor_id: str | None = None,
    request_id: str | None = None,
    ip_address: str | None = None,
) -> str:
    """结算最后一个**未结算**批次，返回 ``settled`` / ``waiting`` / ``stopped``。

    - 成员已注销/丢失 → M2 如实失败（``MEMBER_UNAVAILABLE:<id>``），不静默吸收；
    - 成员迟迟不 applied 且超过观察窗口 → M4 判失败（``MEMBER_APPLY_TIMEOUT:<id>``），
      灰度不会永驻 ``expanding``；窗口内则 ``waiting``，本次推进不新开批次
      （这就是「一次确认扩一批」的幂等门禁：上一批没应用完，绝不放到下一批）；
    - 全部 applied → 批次状态 ``desired_set → applied``，可以继续扩批。
    """
    batches = _batch_list(canary)
    if not batches:
        return "settled"
    last = batches[-1]
    if last.get("status") not in {"running", "desired_set"}:
        return "settled"
    seq = int(last.get("seq", -1))
    dispatched = list(last.get("dispatched_runtime_ids") or last.get("runtime_ids") or [])
    not_applied: list[str] = []

    def _fail_batch(reason: str, detail: dict[str, Any]) -> str:
        _finish_batch(canary, seq, status="stopped", stop_reason=reason, dispatched=dispatched)
        current = _batch_list(canary)
        if 0 <= seq < len(current):
            _audit_batch(db, canary, batch=current[seq], outcome="failure",
                         actor_id=actor_id, request_id=request_id, ip_address=ip_address)
        _stop(db, canary, reason, actor_id=actor_id, request_id=request_id,
              ip_address=ip_address, detail={"batch_seq": seq, **detail})
        return "stopped"

    for runtime_id in dispatched:
        runtime = db.get(Runtime, runtime_id)
        if runtime is None or runtime.status == "revoked":
            _set_result(
                canary, runtime_id,
                {"status": "unavailable", "runtime_id": runtime_id,
                 "version_id": version.id,
                 "error": {"code": "RUNTIME_UNAVAILABLE",
                           "message": "批次成员已被注销或已从控制面丢失"}},
            )
            return _fail_batch(f"MEMBER_UNAVAILABLE:{runtime_id}",
                               {"runtime_id": runtime_id, "status": "unavailable"})
        if runtime.applied_version_id != version.id:
            not_applied.append(runtime_id)

    if not_applied:
        started = _parse_ts(last.get("started_at"))
        now = datetime.now(timezone.utc)
        waited = max(0.0, (now - started).total_seconds()) if started else 0.0
        if apply_timeout_seconds > 0 and waited < apply_timeout_seconds:
            return "waiting"
        for runtime_id in not_applied:
            runtime = db.get(Runtime, runtime_id)
            _set_result(
                canary, runtime_id,
                _diff_record(
                    db, runtime, version, status="apply_timeout",
                    error={"code": "MEMBER_APPLY_TIMEOUT",
                           "message": (f"批次下发后 {int(waited)}s 仍未应用目标版本"
                                       f"（观察窗口 {int(apply_timeout_seconds)}s）")},
                ) if runtime is not None else {
                    "status": "apply_timeout", "runtime_id": runtime_id,
                    "version_id": version.id,
                    "error": {"code": "MEMBER_APPLY_TIMEOUT",
                              "message": "Runtime 已丢失，无法确认应用结果"},
                },
            )
        return _fail_batch(
            f"MEMBER_APPLY_TIMEOUT:{not_applied[0]}",
            {"runtime_ids": not_applied, "waited_seconds": int(waited),
             "apply_timeout_seconds": int(apply_timeout_seconds)},
        )

    for runtime_id in dispatched:
        _set_result(
            canary, runtime_id, status="applied", desired_version_id=version.id,
            applied_version_id=version.id, error=None,
        )
    _finish_batch(canary, seq, status="applied", dispatched=dispatched)
    current = _batch_list(canary)
    if 0 <= seq < len(current):
        _audit_batch(db, canary, batch=current[seq], outcome="success",
                     actor_id=actor_id, request_id=request_id, ip_address=ip_address)
    return "settled"


def _member_counts(db: Session, canary: CanaryRelease, version: ConfigVersion) -> dict[str, int]:
    """逐台统计（以真实落库的 applied 为准，不看状态字符串）。

    **只用于非终态**（以及 ``_finalize`` 的完成判定）：终态读模型必须走
    :func:`_snapshot_counts`，否则成员回滚会把已完成的灰度算成 0 台应用（BUG-002）。
    """
    results = _load(canary.results_json, {})
    members_list = _load(canary.members_json, [])
    counts = {"member_count": len(members_list), "applied_count": 0,
              "not_applied_count": 0, "skipped_count": 0, "failed_count": 0}
    for runtime_id in members_list:
        entry = results.get(runtime_id) or {}
        status = entry.get("status")
        runtime = db.get(Runtime, runtime_id)
        if runtime is not None and runtime.applied_version_id == version.id:
            counts["applied_count"] += 1
            continue
        counts["not_applied_count"] += 1
        if status == "skipped":
            counts["skipped_count"] += 1
        elif status in FAILURE_STATUSES:
            counts["failed_count"] += 1
    return counts


def _snapshot_counts(canary: CanaryRelease) -> dict[str, int]:
    """终态计数的**完成时刻快照**（BUG-002）：只读 append-only 的 ``results_json``。

    灰度到达 ``succeeded`` / ``stopped`` / ``failed`` 后，状态机不再推进
    （``advance`` 对 succeeded/failed 直接返回，``abort`` 对终态 409），
    ``results_json`` 就是完成时刻的每台结论。**不得**再用 Runtime 当前的
    ``applied_version_id`` 回算：成员事后回滚/换版是正常运维动作，实时回算会让
    ``status=succeeded`` 的灰度返回 ``applied_count=0 / complete=false``，
    与终态自相矛盾，也会让轮询 ``progress.complete`` 的集成方误判。

    计数口径与非终态一致：``applied`` 只数 ``results`` 里状态为 ``applied`` 的成员，
    ``skipped`` / 失败态分别单独计数，其余（未下发/等待中）计入 ``not_applied``。
    """
    results = _load(canary.results_json, {})
    members_list = _load(canary.members_json, [])
    counts = {"member_count": len(members_list), "applied_count": 0,
              "not_applied_count": 0, "skipped_count": 0, "failed_count": 0}
    for runtime_id in members_list:
        entry = results.get(runtime_id)
        status = entry.get("status") if isinstance(entry, dict) else None
        if status == "applied":
            counts["applied_count"] += 1
            continue
        counts["not_applied_count"] += 1
        if status == "skipped":
            counts["skipped_count"] += 1
        elif status in FAILURE_STATUSES:
            counts["failed_count"] += 1
    return counts


def _settle_applied_results(
    db: Session,
    canary: CanaryRelease,
    version: ConfigVersion,
    members_list: list[str],
) -> None:
    """成功收口时把「实际已应用、results 仍停在 desired_set」的成员补记为 ``applied``。

    BUG-002 的终态计数只读 ``results_json``（完成时刻快照）。真实链路里设备可能在
    批次结算之前就回报了 CONFIG_APPLIED（回执先于下一次 advance 的 settle），因此
    succeeded 的判定（按 Runtime 实际 applied）成立时 results 可能还没追上 ——
    若不在此刻补记，终态快照会给出 ``applied_count < member_count``，与
    ``status=succeeded`` 再次自相矛盾。这里只对**确实已应用目标版本**的成员补记，
    不伪造任何未应用成员的结论。
    """
    results = _load(canary.results_json, {})
    for runtime_id in members_list:
        entry = results.get(runtime_id) or {}
        if isinstance(entry, dict) and entry.get("status") == "applied":
            continue
        runtime = db.get(Runtime, runtime_id)
        if runtime is None or runtime.applied_version_id != version.id:
            continue
        _set_result(
            canary, runtime_id,
            status="applied",
            desired_version_id=version.id,
            applied_version_id=version.id,
            error=None,
        )


def _finalize(
    db: Session,
    canary: CanaryRelease,
    version: ConfigVersion,
    *,
    actor_id: str | None = None,
    request_id: str | None = None,
    ip_address: str | None = None,
) -> None:
    """汇总：**100% 应用** → succeeded；出现失败 → stopped；仍未覆盖完 → 继续等待。

    M2：``succeeded`` 只允许「全部成员 applied」这一种情况。被注销/丢失/应用超时
    的成员一律进 ``failure`` 并停止并发 ``config.canary.succeed``，绝不出现
    「status=succeeded 而 percent=66.7」的假成功。
    """
    results = _load(canary.results_json, {})
    members_list = _load(canary.members_json, [])
    failure_reason: str | None = None
    awaiting_dispatch = False
    for runtime_id in members_list:
        entry = results.get(runtime_id) or {}
        status = entry.get("status")
        if status in FAILURE_STATUSES:
            failure_reason = failure_reason or canary.stop_reason or f"MEMBER_FAILED:{runtime_id}"
            continue
        if status not in COVERED_STATUSES:
            awaiting_dispatch = True
    if version.apply_status == "failed":
        failure_reason = failure_reason or "VERSION_APPLY_FAILED"
    counts = _member_counts(db, canary, version)
    if failure_reason:
        _stop(db, canary, failure_reason, actor_id=actor_id, request_id=request_id,
              ip_address=ip_address, detail={"stage": "finalize", **counts})
        return
    complete = counts["applied_count"] == counts["member_count"] > 0
    if complete and not awaiting_dispatch:
        # BUG-002：终态计数以 results_json 快照为准 —— 成功收口时把实际已应用
        # 但 results 还没结算的成员补记（回执先于批次结算 / 快速应用），
        # 保证 succeeded 的快照 applied_count == member_count。
        _settle_applied_results(db, canary, version, members_list)
        prior = _canary_snapshot(canary)
        canary.status = "succeeded"
        canary.phase = "done"
        canary.updated_at = utc_now()
        db.add(canary)
        db.flush()
        _audit_canary(
            db, canary, action="config.canary.succeed", outcome="success",
            actor_id=actor_id, request_id=request_id, ip_address=ip_address,
            before=prior, after=_canary_snapshot(canary),
            detail={"config_version_id": version.id, **counts},
        )
        return
    canary.updated_at = utc_now()
    db.add(canary)
    db.flush()


def advance(
    db: Session,
    canary: CanaryRelease,
    *,
    idempotency_key: str | None = None,
    apply_timeout_seconds: float = DEFAULT_CANARY_APPLY_TIMEOUT_SECONDS,
    actor_id: str | None = None,
    request_id: str | None = None,
    ip_address: str | None = None,
) -> CanaryRelease:
    """推进灰度：一次调用 = 一次人工确认，**每批都要重新健康检查与结算**。

    阶段语义：

    1. ``pending`` → 校验试点**已应用且健康观察通过**；不通过即停止（后续 0 下发）。
       试点问题（未应用/不健康）修好后允许再次 advance 重试；
    2. ``pilot_applied``/``expanding`` →
       a. **健康拦截**（M1）：试点 + 每个已确认批次的成员逐台复核，异常即停；
       b. **结算上一批**（M3/M4）：上一批还有成员未 applied → 本次推进不新开批次
          （等待中），超过观察窗口 → 判 ``MEMBER_APPLY_TIMEOUT`` 失败；
       c. 结算通过 → 只下发**下一批**（``batch_size`` 台）；批次内任一成员不 ready /
          下发失败 / 已注销 → 停止，剩余成员一台都不下发；
    3. 全量应用 → ``succeeded``（phase=done）。

    幂等（M3）：带 ``Idempotency-Key`` 且该 key 已放出过某一批 → 直接返回，不重复扩批；
    无 key 时靠「上一批未应用完不放下一批」兜住客户端重试。

    ``stopped`` 默认不再推进：扩大阶段已下发的批次无法撤回，要重新灰度请新建；
    人工取消请用 ``abort``。
    """
    key = (idempotency_key or "").strip()[:IDEMPOTENCY_KEY_MAX_LENGTH] or None
    if canary.status in {"succeeded", "failed"}:
        return canary
    if _advance_key_seen(canary, key):
        return canary  # 幂等重放：同一 key 已经推进过一次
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
            # 0009 之前创建的灰度没有批次流水：补一条试点批，不伪造历史扩大批次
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
        _annotate_batch(canary, 0, advance_key=key)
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
        # a. 扩大阶段同样健康检查 + 异常拦截（M1）
        if _intercept_unhealthy(db, canary, version, actor_id=actor_id,
                                request_id=request_id, ip_address=ip_address):
            return canary
        # b. 结算上一批：未应用完不放下一批；超时判失败（M3/M4）
        outcome = _settle_open_batch(
            db, canary, version, apply_timeout_seconds=apply_timeout_seconds,
            actor_id=actor_id, request_id=request_id, ip_address=ip_address,
        )
        if outcome == "stopped":
            return canary
        if outcome == "waiting":
            # 上一次确认放出的批次还没应用完 → 本次推进不扩批（幂等的「确认」语义）
            _finalize(db, canary, version, actor_id=actor_id,
                      request_id=request_id, ip_address=ip_address)
            return canary
        # c. 只下发下一批
        expansion = _expand_next_batch(
            db, canary, version, advance_key=key, actor_id=actor_id,
            request_id=request_id, ip_address=ip_address,
        )
        if canary.status == "stopped" or expansion == "stopped":
            return canary
        if expansion == "exhausted":
            # v1.1.2 D11：扩容队列已空（**单成员组 = pilot 即全部成员**）时，
            # 「全部成员 applied==目标 100%」的完成判定必须照做 —— 不能因为
            # 「没有下一批可发」就直接返回，把灰度永久留在 pilot_applied。
            _finalize(db, canary, version, actor_id=actor_id,
                      request_id=request_id, ip_address=ip_address)
            return canary

    _finalize(db, canary, version, actor_id=actor_id, request_id=request_id,
              ip_address=ip_address)
    return canary


def abort(
    db: Session,
    canary: CanaryRelease,
    *,
    reason: str = "ABORTED",
    actor_id: str | None = None,
    request_id: str | None = None,
    ip_address: str | None = None,
) -> CanaryRelease:
    """人工取消进行中的灰度（M4：不必改库就能收尾）。

    已下发批次的命令无法撤回，但可以把状态机收口：``stopped`` + ``stop_reason``
    （默认 ``ABORTED``），未下发的成员保持原配置；写 ``config.canary.abort`` 审计，
    不做无声终止。非活跃状态 → 409（不让运维误以为取消成功）。
    """
    if canary.status not in ACTIVE_CANARY_STATUSES:
        raise ApiError(
            409, "CANARY_NOT_ACTIVE",
            f"灰度当前状态为 {canary.status}，无需取消",
            details={"status": canary.status, "stop_reason": canary.stop_reason},
        )
    prior = _canary_snapshot(canary)
    batches = _batch_list(canary)
    open_batch = batches[-1] if batches and batches[-1].get("status") in {
        "running", "desired_set",
    } else None
    if open_batch is not None:
        _finish_batch(
            canary, int(open_batch.get("seq", -1)), status="stopped",
            stop_reason=reason,
            dispatched=open_batch.get("dispatched_runtime_ids") or [],
        )
        current = _batch_list(canary)
        seq = int(open_batch.get("seq", -1))
        if 0 <= seq < len(current):
            _audit_batch(db, canary, batch=current[seq], outcome="failure",
                         actor_id=actor_id, request_id=request_id, ip_address=ip_address)
    canary.status = "stopped"
    canary.stop_reason = reason
    canary.updated_at = utc_now()
    db.add(canary)
    db.flush()
    _audit_canary(
        db, canary, action="config.canary.abort", outcome="success",
        actor_id=actor_id, request_id=request_id, ip_address=ip_address,
        before=prior, after=_canary_snapshot(canary),
        detail={"stop_reason": reason,
                "batch_seq": (open_batch or {}).get("seq"),
                "targeted_runtime_ids": sorted(targeted_runtime_ids(canary))},
    )
    return canary



def canary_payload(db: Session, canary: CanaryRelease) -> dict[str, Any]:
    results = _load(canary.results_json, {})
    members_list = _load(canary.members_json, [])
    # v1.3 方案甲：退役删除后的历史灰度 ``config_version_id`` 为 NULL（外键 SET NULL），
    # ``config_version_no`` 快照仍在 —— 流水照常可读，不再抛/不再假装版本还在。
    version = (
        db.get(ConfigVersion, canary.config_version_id)
        if canary.config_version_id
        else None
    )
    terminal = canary.status in TERMINAL_CANARY_STATUSES
    if terminal:
        # BUG-002：终态计数使用完成时刻快照（results_json），不再拿成员当前
        # applied_version_id 实时回算 —— 否则 succeeded 灰度成员回滚后
        # applied_count 会归零，与 status 自相矛盾。
        counts = _snapshot_counts(canary)
    elif version is not None:
        # 非终态：保持实时口径（成员应用进度就是当前事实）。
        counts = _member_counts(db, canary, version)
    else:
        counts = {"member_count": len(members_list), "applied_count": 0,
                  "not_applied_count": len(members_list), "skipped_count": 0,
                  "failed_count": 0}
    applied = counts["applied_count"]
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
    if failure is None:
        # 试点记录丢失等「非成员键」的失败也要能看到（MINOR-2：不再出现幽灵键无展示）
        for runtime_id, entry in results.items():
            if runtime_id in members_list or not isinstance(entry, dict):
                continue
            if entry.get("status") in FAILURE_STATUSES:
                failure = entry
                break
    pilot_entry = (results.get(canary.pilot_runtime_id) or {}) if canary.pilot_runtime_id else {}
    return {
        "id": canary.id,
        "group_id": canary.group_id,
        "config_version_id": canary.config_version_id,
        # v1.3 方案甲：版本号快照（版本被删后仍可展示「灰度的是哪一版」）。
        "config_version_no": (
            canary.config_version_no
            if canary.config_version_no is not None
            else (version.version_no if version is not None else None)
        ),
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
            "member_count": counts["member_count"],
            "applied_count": applied,
            # M2：失败/跳过必须显式计数，succeeded 只在 applied==member_count 时成立
            "not_applied_count": counts["not_applied_count"],
            "skipped_count": counts["skipped_count"],
            "failed_count": counts["failed_count"],
            # BUG-002：终态 complete 与 status 一致 —— succeeded（100% 应用）为 true；
            # stopped/failed 已收口但未成功完成，为 false（不因成员回滚而漂移）。
            # 非终态保持原有实时口径不变。
            "complete": (canary.status == "succeeded") if terminal
            else applied == counts["member_count"] > 0,
            "percent": round(applied * 100 / len(members_list), 1) if members_list else 0.0,
        },
        "pilot_health": pilot_entry.get("health"),
        "failure": failure,
        "stop_reason": canary.stop_reason,
        "created_by": canary.created_by,
        "created_at": canary.created_at,
        "updated_at": canary.updated_at,
    }
