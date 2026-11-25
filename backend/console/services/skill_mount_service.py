"""v1.1 W2-1b：Profile × Skill 多条挂载（需求 SKILL-003）+ 技能使用面。

设计依据 ``docs/design/v1.1/02_skill_model.md``：

- §5.2 绑定策略：``latest`` ⇔ DB ``version_policy='follow_published'``（解析为最新已发布
  版本）；``pinned`` ⇔ ``pinned_version_id``（必须仍是 ``published``）。
- §5.3 唯一解析点：``skill_binding_service.resolve_*``。本模块**不另立解析口径**：
  挂载落库前用瞬态绑定跑一遍解析器（入口文档/文件 sha/manifest/归档/无已发布版本等
  全部 fail-closed），整 Profile 再跑一次 ``resolve_profile_skills`` 做交叉冲突与上限复核。
- §6 API：本卡按需求 SKILL-003 的 ``/profiles/{profile_id}/skills`` GET / PUT 实现；
  写操作权限沿用 ``profiles:write`` + 全局范围（``require_global``，路由层负责）。
- 使用面：``/skills/{id}/usage`` 覆盖 Profile 挂载 / 引用配置版本（``fa_config_skill_snapshots``）
  / 下发 Runtime 三层。

「排序合法性」口径：挂载数组的顺序就是注入顺序；``sort_order`` 可显式给出，但必须
**全部给出或全部省略**、互不重复、且与数组顺序严格递增 —— 否则 ``400
SKILL_MOUNT_ORDER_INVALID``（避免「数组顺序」与「sort_order」两套真相打架）。

本模块只做业务/数据面，不做 RBAC 与审计（路由层负责）；所有可预期失败抛
:class:`console.api.errors.ApiError`，错误码稳定可断言。
"""

from __future__ import annotations

import uuid
from typing import Any, Iterable, NoReturn

from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from console.api.errors import ApiError
from console.db.models import (
    ConfigSkillSnapshot,
    ConfigVersion,
    Profile,
    Runtime,
    Skill,
    SkillBinding,
    SkillVersion,
)
from console.services.skill_binding_service import (
    latest_published_version,
    resolve_binding,
    resolve_binding_version,
    resolve_profile_skills,
)
from console.services.skill_service import utc_now
from shared.protocols.config_schema import MAX_PROFILE_DOCUMENTS, MAX_PROFILE_SKILL_FILES

#: SKILL-003 的版本模式 ↔ 0012 的绑定策略（唯一映射，双向派生）。
VERSION_MODES: tuple[str, ...] = ("latest", "pinned")
_POLICY_BY_MODE = {"latest": "follow_published", "pinned": "pinned"}
_MODE_BY_POLICY = {policy: mode for mode, policy in _POLICY_BY_MODE.items()}

#: 省略 ``sort_order`` 时的优先级步长（10/20/30…，留手工插空余量）。
SORT_ORDER_STEP = 10

#: 单个 Profile 最多挂载的技能数（挂载上限先按文档数上限卡死，避免发布期才发现）。
MAX_PROFILE_MOUNTS = MAX_PROFILE_DOCUMENTS

__all__ = [
    "MAX_PROFILE_MOUNTS",
    "SORT_ORDER_STEP",
    "VERSION_MODES",
    "intent_summary",
    "list_profile_skills",
    "mount_snapshot",
    "replace_profile_skills",
    "require_profile",
    "skill_usage",
]


def _fail(status_code: int, code: str, message: str, **details: Any) -> NoReturn:
    raise ApiError(status_code, code, message, details=details or None)


def require_profile(db: Session, profile_id: str) -> Profile:
    """按 **profile_id** 载入 Profile（不接受 slug，口径同解析器 §5.3 / MINOR-5）。"""
    profile = db.get(Profile, profile_id)
    if profile is None:
        _fail(
            404,
            "PROFILE_NOT_FOUND",
            "Profile 不存在（形参是 profile_id，不接受 slug）",
            profile_id=profile_id,
        )
    return profile


def _mount_rows(db: Session, profile_id: str) -> list[tuple[SkillBinding, Skill]]:
    """该 Profile 的挂载（按 ``priority, name`` 排序 —— 与解析器同序）。"""
    return list(
        db.execute(
            select(SkillBinding, Skill)
            .join(Skill, Skill.id == SkillBinding.skill_id)
            .where(SkillBinding.profile_id == profile_id)
            .order_by(SkillBinding.priority.asc(), Skill.name.asc())
        ).all()
    )


def _pinned_version_number(db: Session, binding: SkillBinding) -> int | None:
    if not binding.pinned_version_id:
        return None
    row = db.get(SkillVersion, binding.pinned_version_id)
    return int(row.version) if row is not None else None


def mount_item(
    db: Session, binding: SkillBinding, skill: Skill, *, deep: bool = True
) -> dict[str, Any]:
    """一个挂载的对外载荷。

    ``deep=True`` 时用**完整解析器**（``resolve_binding``）判断 ``resolvable``，因此
    「入口文档缺失 / 文件 sha 不符 / 版本下架」等发布期会炸的情况在这里就能看见；
    ``deep=False`` 只解析版本号（审计快照用，少一次全文哈希）。
    """
    mode = _MODE_BY_POLICY.get(str(binding.version_policy or ""), "latest")
    resolved_version: int | None = None
    resolved_version_id: str | None = None
    error: dict[str, str] | None = None
    try:
        if deep:
            resolved = resolve_binding(db, binding, skill=skill)
            resolved_version = resolved.version
            resolved_version_id = resolved.skill_version_id
        else:
            version = resolve_binding_version(db, binding)
            resolved_version = int(version.version)
            resolved_version_id = version.id
    except ApiError as exc:
        error = {"code": exc.code, "message": exc.message}
    return {
        "binding_id": binding.id,
        "skill_id": skill.id,
        "slug": skill.name,
        "name": skill.display_name or skill.name,
        "display_name": skill.display_name,
        "description": skill.description,
        "risk_level": skill.risk_level,
        "skill_status": skill.status,
        "version_mode": mode,
        "pinned_version": _pinned_version_number(db, binding),
        "pinned_version_id": binding.pinned_version_id,
        "sort_order": int(binding.priority or 0),
        "enabled": bool(binding.enabled),
        "resolved_version": resolved_version,
        "resolved_version_id": resolved_version_id,
        "resolvable": error is None,
        "resolution_error": error,
    }


def list_profile_skills(db: Session, profile_id: str) -> dict[str, Any]:
    """GET ``/profiles/{profile_id}/skills``：按 ``sort_order`` 排序 + 生效版本号。"""
    profile = require_profile(db, profile_id)
    items = [mount_item(db, binding, skill) for binding, skill in _mount_rows(db, profile.id)]
    return {
        "profile_id": profile.id,
        "profile_slug": profile.slug,
        "skills": items,
        "resolvable": all(item["resolvable"] for item in items),
    }


def mount_snapshot(db: Session, profile_id: str) -> dict[str, Any]:
    """审计用挂载快照（不含正文；版本号解析失败不影响快照）。"""
    profile = require_profile(db, profile_id)
    mounts = [
        mount_item(db, binding, skill, deep=False)
        for binding, skill in _mount_rows(db, profile.id)
    ]
    return {
        "profile_id": profile.id,
        "profile_slug": profile.slug,
        "mounts": mounts,
    }


def intent_summary(
    db: Session, profile_id: str, items: Iterable[dict[str, Any]]
) -> dict[str, list[str]]:
    """把 PUT 意图拆成 mount / unmount / reorder 三类（失败审计按意图归类）。

    只读、不校验载荷合法性：用于「请求失败时仍能按意图写失败审计」。真实校验在
    :func:`replace_profile_skills`。重复 skill_id 在审计里按出现顺序保留（去重）。
    """
    profile = require_profile(db, profile_id)
    current_ids = [binding.skill_id for binding, _skill in _mount_rows(db, profile.id)]
    current_set = set(current_ids)
    payload_ids: list[str] = []
    for item in items:
        skill_id = str(item.get("skill_id") or "").strip()
        if skill_id and skill_id not in payload_ids:
            payload_ids.append(skill_id)
    payload_set = set(payload_ids)
    return {
        "mount": [skill_id for skill_id in payload_ids if skill_id not in current_set],
        "unmount": [skill_id for skill_id in current_ids if skill_id not in payload_set],
        "reorder": [skill_id for skill_id in payload_ids if skill_id in current_set],
    }


# ---------------------------------------------------------------------------
# PUT：批量替换挂载集
# ---------------------------------------------------------------------------
def _normalize_items(items: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """载荷归一化 + 形状校验（重复挂载 / 版本模式 / sort_order 合法性）。"""
    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in items:
        skill_id = str(raw.get("skill_id") or "").strip()
        if not skill_id:
            _fail(400, "SKILL_MOUNT_SKILL_ID_REQUIRED", "skill_id 不能为空")
        if skill_id in seen:
            _fail(
                409,
                "SKILL_DUPLICATE_MOUNT",
                "同一 Profile 内重复挂载同一技能（(profile_id, skill_id) 唯一）",
                skill_id=skill_id,
            )
        seen.add(skill_id)
        mode = str(raw.get("version_mode") or "latest").strip()
        if mode not in VERSION_MODES:
            _fail(
                400,
                "SKILL_VERSION_MODE_INVALID",
                f"version_mode 必须是 {list(VERSION_MODES)} 之一",
                skill_id=skill_id,
                version_mode=mode,
            )
        pinned = raw.get("pinned_version")
        if mode == "pinned":
            if pinned is None:
                _fail(
                    400,
                    "SKILL_PINNED_VERSION_REQUIRED",
                    "version_mode=pinned 必须指定 pinned_version（已发布版本号）",
                    skill_id=skill_id,
                )
        elif pinned is not None:
            _fail(
                400,
                "SKILL_PINNED_VERSION_NOT_APPLICABLE",
                "version_mode=latest 不能指定 pinned_version（锁定版本请用 pinned）",
                skill_id=skill_id,
                pinned_version=pinned,
            )
        normalized.append(
            {
                "skill_id": skill_id,
                "version_mode": mode,
                "pinned_version": int(pinned) if pinned is not None else None,
                "enabled": bool(raw.get("enabled", True)),
                "sort_order": raw.get("sort_order"),
            }
        )
    if len(normalized) > MAX_PROFILE_MOUNTS:
        _fail(
            400,
            "PROFILE_TOO_MANY_MOUNTS",
            f"挂载技能数 {len(normalized)} 超过上限 {MAX_PROFILE_MOUNTS}",
            count=len(normalized),
            limit=MAX_PROFILE_MOUNTS,
        )
    orders = [item["sort_order"] for item in normalized]
    if any(order is not None for order in orders):
        if any(order is None for order in orders):
            _fail(
                400,
                "SKILL_MOUNT_ORDER_INVALID",
                "sort_order 必须全部提供或全部省略",
                sort_orders=orders,
            )
        if len(set(orders)) != len(orders):
            _fail(
                400, "SKILL_MOUNT_ORDER_INVALID", "sort_order 不能重复", sort_orders=orders
            )
        if any(later <= earlier for earlier, later in zip(orders, orders[1:])):
            _fail(
                400,
                "SKILL_MOUNT_ORDER_INVALID",
                "sort_order 必须与挂载数组顺序一致且严格递增",
                sort_orders=orders,
            )
    for index, item in enumerate(normalized):
        item["order"] = (
            int(item["sort_order"])
            if item["sort_order"] is not None
            else (index + 1) * SORT_ORDER_STEP
        )
    return normalized


def _validate_mount_targets(
    db: Session, profile: Profile, desired: list[dict[str, Any]]
) -> None:
    """落库前的 fail-closed 校验（复用解析器错误码/口径）。

    - 技能不存在 → ``404 SKILL_NOT_FOUND``；
    - 技能归档 → ``409 SKILL_ARCHIVED``（设计 §5.1 不可再绑定）；
    - ``pinned`` 指向未发布/已下架/不存在 → ``400``（SKILL-003 口径）：
      ``SKILL_VERSION_NOT_PUBLISHED`` / ``SKILL_VERSION_REVOKED`` / ``SKILL_VERSION_NOT_FOUND``；
    - ``latest`` 但技能没有任何已发布版本 → ``409 SKILL_NO_PUBLISHED_VERSION``（解析器同码，
      避免「挂上去发布期才炸」的静默失效）；
    - 其余解析失败（缺 ``SKILL.md`` / 文件 sha 不符 / manifest 不符…）由
      ``resolve_binding`` 抛同码 409；
    - 文档/技能文件数超限 → ``400 PROFILE_TOO_MANY_*``（与 ``resolve_profile_skills`` 同码）。
    """
    now = utc_now()
    documents = 0
    skill_files = 0
    for item in desired:
        skill = db.get(Skill, item["skill_id"])
        if skill is None:
            _fail(
                404,
                "SKILL_NOT_FOUND",
                "技能不存在",
                skill_id=item["skill_id"],
                profile_id=profile.id,
            )
        if skill.status == "archived":
            _fail(
                409,
                "SKILL_ARCHIVED",
                f"技能「{skill.name}」已归档，不可挂载",
                skill_id=skill.id,
                slug=skill.name,
            )
        if item["version_mode"] == "pinned":
            version = db.scalar(
                select(SkillVersion).where(
                    SkillVersion.skill_id == skill.id,
                    SkillVersion.version == item["pinned_version"],
                )
            )
            if version is None:
                _fail(
                    400,
                    "SKILL_VERSION_NOT_FOUND",
                    "锁定的技能版本不存在",
                    skill_id=skill.id,
                    version=item["pinned_version"],
                )
            if version.status == "revoked":
                _fail(
                    400,
                    "SKILL_VERSION_REVOKED",
                    f"锁定的技能版本 v{version.version} 已下架（revoked）",
                    skill_id=skill.id,
                    version=version.version,
                )
            if version.status != "published":
                _fail(
                    400,
                    "SKILL_VERSION_NOT_PUBLISHED",
                    f"锁定到未发布版本 v{version.version}（status={version.status}）不被允许",
                    skill_id=skill.id,
                    version=version.version,
                    status=version.status,
                )
            item["pinned_version_id"] = version.id
            if not item["enabled"]:
                # 禁用挂载不参与发布期解析：只校验技能/版本存在性
                continue
            binding = SkillBinding(
                id="pending",
                profile_id=profile.id,
                skill_id=skill.id,
                version_policy="pinned",
                pinned_version_id=version.id,
                priority=item["order"],
                enabled=1,
                created_at=now,
                updated_at=now,
            )
        else:
            latest = latest_published_version(db, skill.id)
            item["pinned_version_id"] = None
            if latest is None:
                if not item["enabled"]:
                    continue
                _fail(
                    409,
                    "SKILL_NO_PUBLISHED_VERSION",
                    f"技能「{skill.name}」没有任何已发布版本（latest 模式拒绝挂载，"
                    "不会在发布期静默失效）",
                    skill_id=skill.id,
                    slug=skill.name,
                )
            binding = SkillBinding(
                id="pending",
                profile_id=profile.id,
                skill_id=skill.id,
                version_policy="follow_published",
                pinned_version_id=None,
                priority=item["order"],
                enabled=1,
                created_at=now,
                updated_at=now,
            )
        resolved = resolve_binding(db, binding, skill=skill)
        item["resolved"] = resolved
        documents += 1
        skill_files += len(resolved.files)
    if documents > MAX_PROFILE_DOCUMENTS:
        _fail(
            400,
            "PROFILE_TOO_MANY_DOCUMENTS",
            f"挂载解析出 {documents} 篇技能文档，超过上限 {MAX_PROFILE_DOCUMENTS}",
            profile_id=profile.id,
            count=documents,
        )
    if skill_files > MAX_PROFILE_SKILL_FILES:
        _fail(
            400,
            "PROFILE_TOO_MANY_SKILL_FILES",
            f"挂载解析出 {skill_files} 个技能文件，超过上限 {MAX_PROFILE_SKILL_FILES}",
            profile_id=profile.id,
            count=skill_files,
        )


def replace_profile_skills(
    db: Session,
    profile_id: str,
    items: Iterable[dict[str, Any]],
    *,
    created_by: str | None = None,
) -> dict[str, Any]:
    """PUT ``/profiles/{profile_id}/skills``：整体替换挂载集（挂载/卸载/排序/版本模式）。

    单事务语义：全部校验通过才写库；写后用 ``resolve_profile_skills`` 再做一次整
    Profile 解析（交叉路径冲突 / 上限 / 完整性），失败则 **rollback 后原样抛出**，
    保证「校验失败 = 零变更」。
    """
    profile = require_profile(db, profile_id)
    current = {binding.skill_id: binding for binding, _skill in _mount_rows(db, profile.id)}
    desired = _normalize_items(items)
    _validate_mount_targets(db, profile, desired)

    now = utc_now()
    added: list[str] = []
    removed: list[str] = []
    updated: list[str] = []
    desired_ids = {item["skill_id"] for item in desired}
    for skill_id, binding in current.items():
        if skill_id not in desired_ids:
            db.delete(binding)
            removed.append(skill_id)
    for item in desired:
        policy = _POLICY_BY_MODE[item["version_mode"]]
        enabled = 1 if item["enabled"] else 0
        binding = current.get(item["skill_id"])
        if binding is None:
            db.add(
                SkillBinding(
                    id=str(uuid.uuid4()),
                    profile_id=profile.id,
                    skill_id=item["skill_id"],
                    version_policy=policy,
                    pinned_version_id=item["pinned_version_id"],
                    priority=item["order"],
                    enabled=enabled,
                    created_by=created_by,
                    created_at=now,
                    updated_at=now,
                )
            )
            added.append(item["skill_id"])
            continue
        changed: list[str] = []
        if int(binding.priority or 0) != item["order"]:
            binding.priority = item["order"]
            changed.append("sort_order")
        if str(binding.version_policy or "") != policy:
            binding.version_policy = policy
            changed.append("version_mode")
        if binding.pinned_version_id != item["pinned_version_id"]:
            binding.pinned_version_id = item["pinned_version_id"]
            changed.append("pinned_version")
        if int(binding.enabled or 0) != enabled:
            binding.enabled = enabled
            changed.append("enabled")
        if changed:
            binding.updated_at = now
            db.add(binding)
            updated.append(item["skill_id"])
    try:
        db.flush()
    except IntegrityError as exc:  # 并发 PUT：预检查读到的现状已过期（MINOR-4）
        db.rollback()
        raise ApiError(
            409,
            "SKILL_DUPLICATE_MOUNT",
            "同一 Profile 内重复挂载同一技能（并发写入冲突，请重新读取挂载集后重试）",
            details={
                "profile_id": profile.id,
                "reason": "concurrent_write",
                "constraint": "uq_fa_skill_bindings_profile_skill",
            },
        ) from exc
    try:
        # 防御性复核：整 Profile 解析（交叉冲突 / 上限 / 文件完整性）——唯一解析点口径
        resolve_profile_skills(db, profile)
    except ApiError:
        db.rollback()
        raise
    result = list_profile_skills(db, profile.id)
    result.update({"added": added, "removed": removed, "updated": updated})
    return result


# ---------------------------------------------------------------------------
# 使用面：/skills/{id}/usage
# ---------------------------------------------------------------------------
def skill_usage(db: Session, skill: Skill, *, config_limit: int = 50) -> dict[str, Any]:
    """引用该技能的三层使用面（design 02 §6）。

    - ``profiles``：所有挂载（含禁用），带 ``version_mode`` / 锁定版本 / 当前解析版本；
    - ``config_versions``：``fa_config_skill_snapshots`` 里固化过该技能的配置版本；
    - ``runtimes``：desired/applied 指向上述配置版本的 Runtime（影响面）。
    """
    profiles: list[dict[str, Any]] = []
    rows = db.execute(
        select(SkillBinding, Profile)
        .join(Profile, Profile.id == SkillBinding.profile_id)
        .where(SkillBinding.skill_id == skill.id)
        .order_by(Profile.name.asc(), SkillBinding.priority.asc())
    ).all()
    for binding, profile in rows:
        resolved_version: int | None = None
        try:
            resolved_version = int(resolve_binding_version(db, binding).version)
        except ApiError:
            resolved_version = None
        profiles.append(
            {
                "binding_id": binding.id,
                "profile_id": profile.id,
                "profile_name": profile.name,
                "profile_slug": profile.slug,
                "version_mode": _MODE_BY_POLICY.get(
                    str(binding.version_policy or ""), "latest"
                ),
                "pinned_version": _pinned_version_number(db, binding),
                "resolved_version": resolved_version,
                "enabled": bool(binding.enabled),
                "sort_order": int(binding.priority or 0),
            }
        )

    config_rows = db.execute(
        select(ConfigSkillSnapshot, ConfigVersion)
        .join(ConfigVersion, ConfigVersion.id == ConfigSkillSnapshot.config_version_id)
        .where(ConfigSkillSnapshot.skill_id == skill.id)
        .order_by(ConfigVersion.created_at.desc())
        .limit(config_limit)
    ).all()
    config_versions = [
        {
            "config_version_id": version.id,
            "template_id": version.template_id,
            "version_no": int(version.version_no),
            "status": version.status,
            "skill_version_id": snapshot.skill_version_id,
            "resolved_at": snapshot.resolved_at,
        }
        for snapshot, version in config_rows
    ]

    runtimes: list[dict[str, Any]] = []
    version_ids = [item["config_version_id"] for item in config_versions]
    if version_ids:
        rt_rows = list(
            db.scalars(
                select(Runtime)
                .where(
                    or_(
                        Runtime.desired_version_id.in_(version_ids),
                        Runtime.applied_version_id.in_(version_ids),
                    )
                )
                .order_by(Runtime.name.asc())
            ).all()
        )
        runtimes = [
            {
                "runtime_id": rt.id,
                "name": rt.name,
                "status": rt.status,
                "desired_version_id": rt.desired_version_id,
                "applied_version_id": rt.applied_version_id,
            }
            for rt in rt_rows
        ]

    return {
        "skill_id": skill.id,
        "slug": skill.name,
        "name": skill.display_name or skill.name,
        "profile_count": len(profiles),
        "config_version_count": len(config_versions),
        "runtime_count": len(runtimes),
        "profiles": profiles,
        "config_versions": config_versions,
        "runtimes": runtimes,
    }
