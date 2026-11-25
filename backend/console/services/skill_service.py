"""v1.1 W2-1a：Skill 独立资源服务（CRUD / 版本 / 发布 / 删除守卫）。

设计依据 ``docs/design/v1.1/02_skill_model.md``：

- §4.2 不变量：``name`` 全局唯一且首次发布后不可改名；版本不可变；入口文档
  ``SKILL.md`` 必须存在且非空；文件数 ≤64 / 单文件 ≤256KB / 版本总量 ≤2MiB；
  ``manifest_sha256 = sha256(按 rel_path 排序的 "rel_path\\0sha256\\n")``；
  版本含脚本时技能 ``risk_level`` 必须为 ``privileged``。
- §5.1 生命周期：版本 ``draft → published → revoked``，发布后只能新建 ``version+1``。
- §6 权限：复用 ``profiles:read`` / ``profiles:write``（v1.1 不新增权限码）。

本模块只做业务与数据面，不做 RBAC/审计（路由层负责）。所有可预期失败都抛
:class:`console.api.errors.ApiError`，错误码稳定可断言。

**路径口径**：``fa_skill_files.rel_path`` 相对**技能根**（``SKILL.md``、``scripts/x.py``），
不含 ``skills/<name>/`` 前缀（下发时由 ``skills/<name>/`` 派生）。为兼容前端直接回传
legacy 形态路径，服务端接受 ``skills/<name>/...`` 前缀并归一化成技能相对路径；归一化
之后统一走 ``shared.protocols.skill_artifacts`` 的白名单/体积/sha256 校验，不另立口径。
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Iterable

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from console.api.errors import ApiError
from console.db.base import text_order
from console.db.models import (
    ConfigSkillSnapshot,
    ConfigVersion,
    Profile,
    Skill,
    SkillBinding,
    SkillDependency,
    SkillFile,
    SkillVersion,
)
from console.services import skill_dependency_service
from shared.protocols.skill_artifacts import (
    MAX_SKILL_FILES,
    MAX_SKILL_FILE_BYTES,
    SKILL_DIR_NAME,
    SKILL_FILE_NAME,
    SkillPathError,
    is_allowed_skill_script,
    sha256_text,
    validate_skill_file_body,
    validate_skill_file_path,
)

UTC = timezone.utc

#: 技能名（slug）正则与需求 SKILL-001 逐字一致：全局唯一、2~63 字符。
SKILL_NAME_PATTERN = r"^[a-z0-9][a-z0-9_-]{1,62}$"
_SKILL_NAME = re.compile(SKILL_NAME_PATTERN)

RISK_LEVELS: tuple[str, ...] = ("read_only", "business_write", "privileged")
SKILL_STATUSES: tuple[str, ...] = ("active", "deprecated", "archived")

#: 版本总量上限（§4.2 不变量 4；单文件上限沿用 256KB 共享常量）。
MAX_SKILL_VERSION_BYTES = 2 * 1024 * 1024

#: 入口文档在版本内的固定相对路径。
ENTRY_REL_PATH = SKILL_FILE_NAME


def utc_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


# ---------------------------------------------------------------------------
# 纯函数：名称 / manifest / 载荷
# ---------------------------------------------------------------------------
def validate_skill_name(name: str | None) -> str:
    candidate = str(name or "").strip()
    if not _SKILL_NAME.match(candidate):
        raise ApiError(
            400,
            "SKILL_NAME_INVALID",
            "技能名称必须是小写字母/数字/下划线/连字符，2~63 字符且以字母数字开头",
            details={"name": candidate, "pattern": SKILL_NAME_PATTERN},
        )
    return candidate


def manifest_sha256(files: Iterable[tuple[str, str]]) -> str:
    """``sha256(按 rel_path 排序的 "rel_path\\0sha256\\n")``（设计 §4.2 不变量 5）。

    口径与 ``skill_backfill_service.manifest_sha256`` 逐字一致：同一文件集在任何入口
    （回填 / API 新建 / 发布校验）必然算出同一值。
    """
    import hashlib

    payload = "".join(f"{rel}\0{digest}\n" for rel, digest in sorted(files))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _labels_of(skill: Skill) -> list[str]:
    try:
        value = json.loads(skill.labels_json or "[]")
    except ValueError:
        return []
    return [str(item) for item in value] if isinstance(value, list) else []


def skill_payload(
    skill: Skill,
    *,
    latest_version: int | None = None,
    latest_published_version: int | None = None,
    binding_count: int = 0,
    references: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": skill.id,
        "name": skill.name,
        "display_name": skill.display_name,
        "description": skill.description,
        "risk_level": skill.risk_level,
        "status": skill.status,
        "labels": _labels_of(skill),
        "owner_id": skill.owner_id,
        "created_at": skill.created_at,
        "updated_at": skill.updated_at,
        "latest_version": latest_version,
        "latest_published_version": latest_published_version,
        "binding_count": binding_count,
        "references": references,
    }
    return payload


def file_payload(row: SkillFile, *, include_body: bool = False) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "rel_path": row.rel_path,
        "sha256": row.sha256,
        "size_bytes": row.size_bytes,
        "content_kind": row.content_kind,
    }
    if include_body:
        payload["body"] = row.body
    return payload


def version_payload(
    db: Session,
    version: SkillVersion,
    *,
    include_body: bool = False,
    published_by: str | None = None,
) -> dict[str, Any]:
    """版本载荷（含文件清单，不含正文，除非显式 ``include_body``）。

    ``published_by``：0012 schema 的 ``fa_skill_versions`` **没有** ``published_by`` 列
    （设计 §4.3 DDL 同样没有），发布者由审计事件 ``skill.version.publish`` 的
    ``actor_id`` 承载；响应里回显的是本次请求主体，仅作即时反馈，不是持久列。
    """
    files = list(
        db.scalars(
            select(SkillFile)
            .where(SkillFile.skill_version_id == version.id)
            .order_by(text_order(db, SkillFile.rel_path))
        ).all()
    )
    return {
        "id": version.id,
        "skill_id": version.skill_id,
        "version": version.version,
        "status": version.status,
        "entry_rel_path": version.entry_rel_path,
        "manifest_sha256": version.manifest_sha256,
        "file_count": version.file_count,
        "total_bytes": version.total_bytes,
        "changelog": version.changelog,
        "based_on_version": version.based_on_version,
        "created_by": version.created_by,
        "created_at": version.created_at,
        "published_at": version.published_at,
        "published_by": published_by if version.status == "published" else None,
        "revoked_at": version.revoked_at,
        "files": [file_payload(row, include_body=include_body) for row in files],
    }


# ---------------------------------------------------------------------------
# 技能 CRUD
# ---------------------------------------------------------------------------
def require_skill(db: Session, skill_id: str) -> Skill:
    skill = db.get(Skill, skill_id)
    if skill is None:
        raise ApiError(404, "SKILL_NOT_FOUND", "技能不存在")
    return skill


def _validate_risk_level(risk_level: str) -> str:
    if risk_level not in RISK_LEVELS:
        raise ApiError(
            400,
            "SKILL_RISK_LEVEL_INVALID",
            f"风险级别必须是 {list(RISK_LEVELS)} 之一",
            details={"risk_level": risk_level},
        )
    return risk_level


def _validate_status(status: str) -> str:
    if status not in SKILL_STATUSES:
        raise ApiError(
            400,
            "SKILL_STATUS_INVALID",
            f"技能状态必须是 {list(SKILL_STATUSES)} 之一",
            details={"status": status},
        )
    return status


def latest_versions(db: Session, skill_id: str) -> tuple[int | None, int | None]:
    """(最新版本号, 最新已发布版本号)；无版本时返回 ``(None, None)``。"""
    latest = db.scalar(
        select(func.max(SkillVersion.version)).where(SkillVersion.skill_id == skill_id)
    )
    published = db.scalar(
        select(func.max(SkillVersion.version)).where(
            SkillVersion.skill_id == skill_id, SkillVersion.status == "published"
        )
    )
    return (int(latest) if latest is not None else None,
            int(published) if published is not None else None)


def _version_summary_map(
    db: Session, skill_ids: list[str]
) -> tuple[dict[str, int], dict[str, int]]:
    """批量取 ``{skill_id: 最新版本号}`` / ``{skill_id: 最新已发布版本号}``（列表页防 N+1）。"""
    latest: dict[str, int] = {}
    published: dict[str, int] = {}
    if not skill_ids:
        return latest, published
    for skill_id, value in db.execute(
        select(SkillVersion.skill_id, func.max(SkillVersion.version))
        .where(SkillVersion.skill_id.in_(skill_ids))
        .group_by(SkillVersion.skill_id)
    ).all():
        latest[skill_id] = int(value)
    for skill_id, value in db.execute(
        select(SkillVersion.skill_id, func.max(SkillVersion.version))
        .where(
            SkillVersion.skill_id.in_(skill_ids),
            SkillVersion.status == "published",
        )
        .group_by(SkillVersion.skill_id)
    ).all():
        published[skill_id] = int(value)
    return latest, published


def binding_count_map(db: Session, skill_ids: list[str]) -> dict[str, int]:
    counts: dict[str, int] = {}
    if not skill_ids:
        return counts
    for skill_id, value in db.execute(
        select(SkillBinding.skill_id, func.count())
        .where(SkillBinding.skill_id.in_(skill_ids))
        .group_by(SkillBinding.skill_id)
    ).all():
        counts[skill_id] = int(value)
    return counts


def _like_escape(value: str) -> str:
    """LIKE 通配符转义（``q`` 里的 ``%``/``_`` 按字面匹配，不放大成全表扫描）。"""
    return (
        value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    )


def create_skill(
    db: Session,
    *,
    name: str,
    display_name: str = "",
    description: str = "",
    labels: list[str] | None = None,
    risk_level: str = "read_only",
    owner_id: str | None = None,
) -> Skill:
    normalized = validate_skill_name(name)
    _validate_risk_level(risk_level)
    if db.scalar(select(Skill).where(Skill.name == normalized)) is not None:
        raise ApiError(409, "SKILL_NAME_TAKEN", "技能名称已存在（全局唯一）",
                       details={"name": normalized})
    now = utc_now()
    skill = Skill(
        id=str(uuid.uuid4()),
        name=normalized,
        display_name=display_name or "",
        description=description or "",
        risk_level=risk_level,
        status="active",
        labels_json=json.dumps(list(labels or []), ensure_ascii=False),
        owner_id=owner_id,
        created_at=now,
        updated_at=now,
    )
    try:
        db.add(skill)
        db.flush()
    except IntegrityError as exc:  # 并发创建同名技能（唯一索引兜底）
        db.rollback()
        raise ApiError(409, "SKILL_NAME_TAKEN", "技能名称已存在（全局唯一）",
                       details={"name": normalized}) from exc
    return skill


def list_skills(
    db: Session,
    *,
    q: str | None = None,
    status: str | None = None,
    risk_level: str | None = None,
    page_no: int = 1,
    page_size: int = 20,
) -> tuple[list[dict[str, Any]], int]:
    query = select(Skill)
    if q:
        keyword = f"%{_like_escape(q.strip().lower())}%"
        query = query.where(
            or_(
                func.lower(Skill.name).like(keyword, escape="\\"),
                func.lower(Skill.display_name).like(keyword, escape="\\"),
                func.lower(Skill.description).like(keyword, escape="\\"),
            )
        )
    if status:
        query = query.where(Skill.status == _validate_status(status))
    if risk_level:
        query = query.where(Skill.risk_level == _validate_risk_level(risk_level))
    total = int(db.scalar(select(func.count()).select_from(query.subquery())) or 0)
    rows = list(
        db.scalars(
            query.order_by(Skill.name)
            .offset((page_no - 1) * page_size)
            .limit(page_size)
        ).all()
    )
    ids = [row.id for row in rows]
    latest, published = _version_summary_map(db, ids)
    counts = binding_count_map(db, ids)
    items = [
        skill_payload(
            row,
            latest_version=latest.get(row.id),
            latest_published_version=published.get(row.id),
            binding_count=counts.get(row.id, 0),
        )
        for row in rows
    ]
    return items, total


def skill_references(db: Session, skill_id: str) -> list[dict[str, Any]]:
    """挂载该技能的 Profile 引用摘要（删除守卫 / 详情页共用）。"""
    rows = db.execute(
        select(SkillBinding, Profile)
        .join(Profile, Profile.id == SkillBinding.profile_id)
        .where(SkillBinding.skill_id == skill_id)
        .order_by(SkillBinding.priority, Profile.name)
    ).all()
    return [
        {
            "binding_id": binding.id,
            "profile_id": profile.id,
            "profile_name": profile.name,
            "profile_slug": profile.slug,
            "version_policy": binding.version_policy,
            "pinned_version_id": binding.pinned_version_id,
            "priority": binding.priority,
            "enabled": bool(binding.enabled),
        }
        for binding, profile in rows
    ]


def dependency_references(db: Session, skill_id: str) -> list[dict[str, Any]]:
    """依赖该技能的其他技能（``fa_skill_dependencies``，删除守卫第二类引用方）。"""
    rows = db.execute(
        select(SkillDependency, Skill, SkillVersion)
        .join(SkillVersion, SkillVersion.id == SkillDependency.skill_version_id)
        .join(Skill, Skill.id == SkillVersion.skill_id)
        .where(SkillDependency.depends_on_skill_id == skill_id)
    ).all()
    return [
        {
            "skill_id": owner.id,
            "skill_name": owner.name,
            "skill_version_id": version.id,
            "version": version.version,
            "version_constraint": dependency.version_constraint,
            "optional": bool(dependency.optional),
        }
        for dependency, owner, version in rows
    ]


def _published_versions_with_scripts(db: Session, skill_id: str) -> list[int]:
    rows = db.execute(
        select(SkillVersion.version)
        .join(SkillFile, SkillFile.skill_version_id == SkillVersion.id)
        .where(
            SkillVersion.skill_id == skill_id,
            SkillVersion.status == "published",
            SkillFile.content_kind == "script",
        )
        .distinct()
    ).all()
    return sorted(int(value) for (value,) in rows)


def update_skill(
    db: Session,
    skill: Skill,
    *,
    name: str | None = None,
    display_name: str | None = None,
    description: str | None = None,
    labels: list[str] | None = None,
    risk_level: str | None = None,
    status: str | None = None,
) -> Skill:
    """元数据更新（名称仅未发布过版本时可改；风险级别不可低于已发布脚本的实际风险）。"""
    if all(
        value is None
        for value in (name, display_name, description, labels, risk_level, status)
    ):
        raise ApiError(400, "SKILL_UPDATE_EMPTY", "PATCH 未提供任何可更新字段")
    if name is not None and name != skill.name:
        normalized = validate_skill_name(name)
        _, published = latest_versions(db, skill.id)
        if published is not None:
            raise ApiError(
                409,
                "SKILL_NAME_IMMUTABLE",
                "技能已有已发布版本，名称不可修改（display_name 可改）",
                details={"name": skill.name, "latest_published_version": published},
            )
        if db.scalar(select(Skill).where(Skill.name == normalized)) is not None:
            raise ApiError(409, "SKILL_NAME_TAKEN", "技能名称已存在（全局唯一）",
                           details={"name": normalized})
        skill.name = normalized
    if display_name is not None:
        skill.display_name = display_name
    if description is not None:
        skill.description = description
    if labels is not None:
        skill.labels_json = json.dumps(list(labels), ensure_ascii=False)
    if risk_level is not None:
        _validate_risk_level(risk_level)
        if risk_level != "privileged":
            scripted = _published_versions_with_scripts(db, skill.id)
            if scripted:
                raise ApiError(
                    409,
                    "SKILL_RISK_UNDERSTATED",
                    "已发布版本包含脚本，风险级别必须保持 privileged",
                    details={"versions": scripted, "risk_level": risk_level},
                )
        skill.risk_level = risk_level
    if status is not None:
        skill.status = _validate_status(status)
    skill.updated_at = utc_now()
    db.add(skill)
    db.flush()
    return skill


def published_references(db: Session, skill_id: str) -> dict[str, list[dict[str, Any]]]:
    """已发布版本 / 配置快照引用清单（删除守卫第三类：历史不可物理删除）。

    设计 ``02_skill_model.md`` §4.3 末：**审计/历史版本不物理删除**（技能下架用
    ``status=archived``，版本下架用 ``revoked``）。``fa_config_skill_snapshots.skill_id``
    没有外键，硬删技能会让旧配置的「这版用了哪版技能」留下悬空引用且正文不可恢复，
    因此把这两类引用一并作为删除守卫。
    """
    versions = list(
        db.scalars(
            select(SkillVersion)
            .where(SkillVersion.skill_id == skill_id, SkillVersion.status == "published")
            .order_by(SkillVersion.version)
        )
    )
    snapshots = db.execute(
        select(ConfigSkillSnapshot, ConfigVersion)
        .join(ConfigVersion, ConfigVersion.id == ConfigSkillSnapshot.config_version_id)
        .where(ConfigSkillSnapshot.skill_id == skill_id)
        .order_by(ConfigVersion.created_at.desc())
    ).all()
    return {
        "published_versions": [
            {
                "version_id": row.id,
                "version": int(row.version),
                "published_at": row.published_at,
            }
            for row in versions
        ],
        "config_versions": [
            {
                "config_version_id": version.id,
                "template_id": version.template_id,
                "version_no": int(version.version_no),
                "status": version.status,
                "skill_version_id": snapshot.skill_version_id,
            }
            for snapshot, version in snapshots
        ],
    }


def delete_skill(db: Session, skill: Skill) -> dict[str, Any]:
    """删除技能；仍被 Profile 挂载或被其他技能依赖时 **409 SKILL_IN_USE**。

    删除顺序是硬约束（0012 外键）：文件 → 依赖 → 版本 → 技能。``fa_skill_versions``
    对 ``fa_skills`` 是 ``ON DELETE RESTRICT``，先删技能会直接撞 FK。

    **已发布历史不可物理删除**（设计 02 §4.3）：存在 ``published`` 版本或被
    ``fa_config_skill_snapshots`` 引用时 **409 SKILL_PUBLISHED_IMMUTABLE**，下架请改
    ``status=archived``（草稿版本仍可删，避免存量的「刚建错」无法收拾）。
    """
    references = skill_references(db, skill.id)
    dependencies = dependency_references(db, skill.id)
    if references or dependencies:
        raise ApiError(
            409,
            "SKILL_IN_USE",
            "技能仍被 Profile 挂载或被其他技能依赖，禁止删除",
            details={"references": references, "dependencies": dependencies},
        )
    history = published_references(db, skill.id)
    if history["published_versions"] or history["config_versions"]:
        raise ApiError(
            409,
            "SKILL_PUBLISHED_IMMUTABLE",
            "技能存在已发布版本或被配置版本快照引用，历史不可物理删除"
            "（设计 02 §4.3）：下架请改用 PATCH status=archived / revoked",
            details={
                "skill_id": skill.id,
                "skill_name": skill.name,
                **history,
                "replacement": {"method": "PATCH", "path": f"/api/v1/skills/{skill.id}"},
            },
        )
    payload = skill_payload(skill)
    version_ids = [
        row.id for row in db.scalars(select(SkillVersion).where(SkillVersion.skill_id == skill.id))
    ]
    if version_ids:
        db.query(SkillFile).filter(SkillFile.skill_version_id.in_(version_ids)).delete(
            synchronize_session=False
        )
        db.query(SkillDependency).filter(
            SkillDependency.skill_version_id.in_(version_ids)
        ).delete(synchronize_session=False)
        db.query(SkillVersion).filter(SkillVersion.id.in_(version_ids)).delete(
            synchronize_session=False
        )
    db.delete(skill)
    db.flush()
    return payload


# ---------------------------------------------------------------------------
# 版本：创建
# ---------------------------------------------------------------------------
def _entry_body(skill: Skill, skill_md: str | None) -> str:
    try:
        return validate_skill_file_body(
            f"{SKILL_DIR_NAME}/{skill.name}/{ENTRY_REL_PATH}", skill_md
        )
    except SkillPathError as exc:
        raise ApiError(
            400, "SKILL_ENTRY_INVALID", f"SKILL.md 不合规：{exc}",
            details={"rel_path": ENTRY_REL_PATH},
        ) from exc


def _normalize_rel_path(skill: Skill, rel_path: str | None) -> str:
    raw = str(rel_path or "").strip()
    prefix = f"{SKILL_DIR_NAME}/{skill.name}/"
    if raw.startswith(prefix):
        raw = raw[len(prefix):]
    try:
        validated = validate_skill_file_path(f"{SKILL_DIR_NAME}/{skill.name}/{raw}")
    except SkillPathError as exc:
        raise ApiError(
            400, "SKILL_FILE_PATH_INVALID", f"技能文件路径不合规：{exc}",
            details={"rel_path": rel_path},
        ) from exc
    return validated[len(f"{SKILL_DIR_NAME}/{skill.name}/"):]


def _prepare_files(skill: Skill, files: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """校验 ``files[]``（脚本白名单 / 路径 / 体积 / sha256）并归一化成文件行。"""
    prepared: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in files:
        rel_path = _normalize_rel_path(skill, item.get("rel_path"))
        if rel_path == ENTRY_REL_PATH:
            raise ApiError(
                400,
                "SKILL_FILE_RESERVED_PATH",
                "SKILL.md 是入口文档，请用 skill_md 字段提交",
                details={"rel_path": rel_path},
            )
        if rel_path in seen:
            raise ApiError(
                400, "SKILL_FILE_DUPLICATE_PATH", "同一路径在 files[] 中重复",
                details={"rel_path": rel_path},
            )
        seen.add(rel_path)
        if not is_allowed_skill_script(
            f"{SKILL_DIR_NAME}/{skill.name}/{rel_path}"
        ):
            raise ApiError(
                400,
                "SKILL_FILE_TYPE_NOT_ALLOWED",
                "技能附属文件只收白名单文本脚本（.py/.sh/.js/.mjs）",
                details={"rel_path": rel_path},
            )
        try:
            body = validate_skill_file_body(
                f"{SKILL_DIR_NAME}/{skill.name}/{rel_path}", item.get("body")
            )
        except SkillPathError as exc:
            raise ApiError(
                400, "SKILL_FILE_INVALID", f"技能文件不合规：{exc}",
                details={"rel_path": rel_path},
            ) from exc
        digest = sha256_text(body)
        declared = str(item.get("sha256") or "").strip().lower()
        if declared and declared != digest:
            raise ApiError(
                400,
                "SKILL_FILE_SHA_MISMATCH",
                "提交的 sha256 与内容不一致",
                details={"rel_path": rel_path, "declared": declared, "actual": digest},
            )
        prepared.append(
            {
                "rel_path": rel_path,
                "body": body,
                "sha256": digest,
                "size_bytes": len(body.encode("utf-8")),
                "content_kind": "script",
            }
        )
    return prepared


def create_version(
    db: Session,
    skill: Skill,
    *,
    skill_md: str | None,
    files: list[dict[str, Any]] | None = None,
    changelog: str = "",
    based_on_version: int | None = None,
    created_by: str | None = None,
) -> SkillVersion:
    """新建草稿版本（``version = max+1``）；草稿不进入线上配置。"""
    if skill.status == "archived":
        raise ApiError(409, "SKILL_ARCHIVED", "技能已归档，不能再新建版本",
                       details={"skill_id": skill.id})
    entry_text = _entry_body(skill, skill_md)
    prepared = _prepare_files(skill, list(files or []))
    file_count = 1 + len(prepared)
    if file_count > MAX_SKILL_FILES:
        raise ApiError(
            400, "SKILL_TOO_MANY_FILES",
            f"技能文件数 {file_count} 超过上限 {MAX_SKILL_FILES}",
            details={"file_count": file_count, "limit": MAX_SKILL_FILES},
        )
    entry_bytes = len(entry_text.encode("utf-8"))
    total_bytes = entry_bytes + sum(item["size_bytes"] for item in prepared)
    if total_bytes > MAX_SKILL_VERSION_BYTES:
        raise ApiError(
            400,
            "SKILL_VERSION_TOO_LARGE",
            f"版本总量 {total_bytes} 字节超过 {MAX_SKILL_VERSION_BYTES} 上限",
            details={"total_bytes": total_bytes, "limit": MAX_SKILL_VERSION_BYTES},
        )
    if based_on_version is not None:
        _require_version(db, skill.id, based_on_version)
    latest = db.scalar(
        select(func.max(SkillVersion.version)).where(SkillVersion.skill_id == skill.id)
    )
    next_version = int(latest or 0) + 1
    entry_sha = sha256_text(entry_text)
    manifest = manifest_sha256(
        [(ENTRY_REL_PATH, entry_sha)]
        + [(item["rel_path"], item["sha256"]) for item in prepared]
    )
    now = utc_now()
    version = SkillVersion(
        id=str(uuid.uuid4()),
        skill_id=skill.id,
        version=next_version,
        status="draft",
        entry_rel_path=ENTRY_REL_PATH,
        manifest_sha256=manifest,
        file_count=file_count,
        total_bytes=total_bytes,
        changelog=changelog or "",
        based_on_version=based_on_version,
        created_by=created_by,
        created_at=now,
    )
    db.add(version)
    db.flush()
    db.add(
        SkillFile(
            id=str(uuid.uuid4()),
            skill_version_id=version.id,
            rel_path=ENTRY_REL_PATH,
            sha256=entry_sha,
            body=entry_text,
            size_bytes=entry_bytes,
            content_kind="doc",
        )
    )
    for item in prepared:
        db.add(
            SkillFile(
                id=str(uuid.uuid4()),
                skill_version_id=version.id,
                rel_path=item["rel_path"],
                sha256=item["sha256"],
                body=item["body"],
                size_bytes=item["size_bytes"],
                content_kind=item["content_kind"],
            )
        )
    skill.updated_at = now
    db.add(skill)
    db.flush()
    return version


# ---------------------------------------------------------------------------
# 版本：查询 / 发布
# ---------------------------------------------------------------------------
def _require_version(db: Session, skill_id: str, version: int) -> SkillVersion:
    row = db.scalar(
        select(SkillVersion).where(
            SkillVersion.skill_id == skill_id, SkillVersion.version == int(version)
        )
    )
    if row is None:
        raise ApiError(
            404, "SKILL_VERSION_NOT_FOUND", "技能版本不存在",
            details={"skill_id": skill_id, "version": int(version)},
        )
    return row


def list_versions(
    db: Session, skill_id: str, *, include_body: bool = False
) -> list[dict[str, Any]]:
    rows = list(
        db.scalars(
            select(SkillVersion)
            .where(SkillVersion.skill_id == skill_id)
            .order_by(SkillVersion.version.desc())
        ).all()
    )
    return [version_payload(db, row, include_body=include_body) for row in rows]


def publish_version(
    db: Session,
    skill: Skill,
    version: int,
    *,
    published_by: str | None = None,
) -> SkillVersion:
    """``draft → published``：发布前按 §4.2 全量复核（文件/体积/sha256/manifest/风险级别）。"""
    row = _require_version(db, skill.id, version)
    if row.status == "published":
        raise ApiError(
            409, "SKILL_VERSION_ALREADY_PUBLISHED", "版本已发布",
            details={"version": row.version},
        )
    if row.status == "revoked":
        raise ApiError(
            409, "SKILL_VERSION_REVOKED", "版本已下架，不能重新发布",
            details={"version": row.version},
        )
    if skill.status == "archived":
        raise ApiError(409, "SKILL_ARCHIVED", "技能已归档，不能发布版本",
                       details={"skill_id": skill.id})
    files = list(
        db.scalars(
            select(SkillFile)
            .where(SkillFile.skill_version_id == row.id)
            .order_by(text_order(db, SkillFile.rel_path))
        ).all()
    )
    entry = next((item for item in files if item.rel_path == ENTRY_REL_PATH), None)
    if entry is None:
        raise ApiError(
            409, "SKILL_ENTRY_MISSING", "版本缺少入口文档 SKILL.md",
            details={"version": row.version},
        )
    if not (entry.body or "").strip():
        raise ApiError(
            409, "SKILL_ENTRY_EMPTY", "入口文档 SKILL.md 不能为空",
            details={"version": row.version},
        )
    if len(files) > MAX_SKILL_FILES:
        raise ApiError(
            409, "SKILL_TOO_MANY_FILES",
            f"技能文件数 {len(files)} 超过上限 {MAX_SKILL_FILES}",
            details={"version": row.version, "limit": MAX_SKILL_FILES},
        )
    total_bytes = 0
    for item in files:
        normalized = item.rel_path
        try:
            path = validate_skill_file_path(f"{SKILL_DIR_NAME}/{skill.name}/{normalized}")
            validate_skill_file_body(path, item.body)
        except SkillPathError as exc:
            raise ApiError(
                409, "SKILL_FILE_INVALID", f"技能文件不合规：{exc}",
                details={"version": row.version, "rel_path": normalized},
            ) from exc
        if item.rel_path != ENTRY_REL_PATH and not is_allowed_skill_script(path):
            raise ApiError(
                409,
                "SKILL_FILE_TYPE_NOT_ALLOWED",
                "技能附属文件只收白名单文本脚本（.py/.sh/.js/.mjs）",
                details={"version": row.version, "rel_path": normalized},
            )
        size = len((item.body or "").encode("utf-8"))
        if size != item.size_bytes or size > MAX_SKILL_FILE_BYTES:
            raise ApiError(
                409,
                "SKILL_FILE_SIZE_MISMATCH",
                "文件体积与入库记录不一致或超过单文件上限",
                details={"version": row.version, "rel_path": normalized, "size_bytes": size},
            )
        actual = sha256_text(item.body)
        if actual != item.sha256:
            raise ApiError(
                409,
                "SKILL_FILE_SHA_MISMATCH",
                "文件内容与入库 sha256 不一致",
                details={"version": row.version, "rel_path": normalized,
                         "expected": item.sha256, "actual": actual},
            )
        total_bytes += size
    if total_bytes > MAX_SKILL_VERSION_BYTES:
        raise ApiError(
            409,
            "SKILL_VERSION_TOO_LARGE",
            f"版本总量 {total_bytes} 字节超过 {MAX_SKILL_VERSION_BYTES} 上限",
            details={"version": row.version, "limit": MAX_SKILL_VERSION_BYTES},
        )
    manifest = manifest_sha256([(item.rel_path, item.sha256) for item in files])
    if manifest != row.manifest_sha256:
        raise ApiError(
            409,
            "SKILL_MANIFEST_MISMATCH",
            "文件集 manifest 与版本记录不一致（版本被绕过服务层篡改）",
            details={"version": row.version, "expected": row.manifest_sha256,
                     "actual": manifest},
        )
    has_script = any(item.rel_path != ENTRY_REL_PATH for item in files)
    if has_script and skill.risk_level != "privileged":
        raise ApiError(
            409,
            "SKILL_RISK_UNDERSTATED",
            "版本包含脚本，技能风险级别必须先提升为 privileged",
            details={"version": row.version, "risk_level": skill.risk_level},
        )
    # v1.1 W2-1b：依赖复核（设计 §4.2 不变量 7）——非可选依赖必须可满足、无环、
    # 风险传递不得低估；失败在翻转状态**之前**抛出，保证「发布失败 = 零变更」。
    skill_dependency_service.assert_version_dependencies_publishable(db, skill, row)
    now = utc_now()
    row.status = "published"
    row.published_at = now
    row.file_count = len(files)
    row.total_bytes = total_bytes
    row.manifest_sha256 = manifest
    skill.updated_at = now
    db.add(row)
    db.add(skill)
    db.flush()
    return row


__all__ = [
    "ENTRY_REL_PATH",
    "MAX_SKILL_VERSION_BYTES",
    "RISK_LEVELS",
    "SKILL_NAME_PATTERN",
    "SKILL_STATUSES",
    "binding_count_map",
    "create_skill",
    "create_version",
    "delete_skill",
    "dependency_references",
    "file_payload",
    "latest_versions",
    "list_skills",
    "list_versions",
    "manifest_sha256",
    "publish_version",
    "require_skill",
    "skill_payload",
    "skill_references",
    "update_skill",
    "utc_now",
    "validate_skill_name",
    "version_payload",
]
