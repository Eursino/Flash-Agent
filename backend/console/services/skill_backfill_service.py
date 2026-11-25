"""legacy ``fa_profile_artifacts kind='SKILL'`` 回填工具（v1.1 W1-2：migrate + delete）。

设计来源
--------
``docs/design/v1.1/02_skill_model.md`` §5.4 / §8.1–§8.2，裁决 **D3=立刻删除**：

1. 扫描 ``fa_profile_artifacts`` 中 ``kind='SKILL'`` 的行，按 ``skills/<name>/...``
   聚合为独立技能库（``fa_skills`` + ``fa_skill_versions`` + ``fa_skill_files``），
   并为原 Profile 建 ``fa_skill_bindings``；
2. 迁移校验通过后**立即删除** legacy ``kind='SKILL'`` 行（无「双读」过渡）；
   SOUL / AGENTS / USER / MEMORY / OTHER 一行不碰；
3. 删除前把 legacy 原始行**完整快照**落盘（JSON 文件，路径见报告），``--rollback``
   依快照逐列还原并清理本次新建的 Skill/绑定。

关键语义（逐条对应卡验收）
-------------------------
* **去重**：同名且 ``manifest_sha256``（= sha256(按 ``rel_path`` 排序的
  ``rel_path\\0sha256\\n``)）相等 → 跨 Profile 复用同一 ``fa_skills``，只多一条绑定；
* **冲突**：同名异内容 → 映射为 ``<name>-p<slug前12位>``（再撞则 ``-2``/``-3``…），
  并在计划/报告的 ``conflicts`` 里列出待人工复核的映射表；
* **内容口径**：只导入每个 ``path`` 最新 ``published`` 的**生效集**为技能 v1
  （历史中间版本不还原成技能版本，随 legacy 行一起删除，但全部保留在快照里）；
  仍有草稿时，草稿按「生效集 + 各 path 最新草稿」叠加成**未发布**草稿版本；
  只有草稿、没有已发布内容的技能：导入为草稿版本但**不建绑定**（避免把
  「草稿不影响线上」的语义改成「自动生效」）；
* **幂等**：按 Profile 单事务（新建 + 删除同事务提交），重复执行只会看到
  「没有 legacy SKILL 行 → 跳过」；重放同一份 legacy 数据（如 1.0 备份导入）时
  同名同内容复用已有技能与绑定，不重复创建、不误删；
* **事务性**：单 Profile 失败只回滚该 Profile 并记入报告，其余 Profile 继续；
* **回退**：``--rollback`` 在单事务内还原 legacy 行、删除本次新建行；本次新建的
  技能若已被后续数据引用（新版本 / 新绑定 / 依赖 / 配置快照）则 fail-closed，
  宁可报错也不级联删掉别人的数据。

本模块只做纯数据面，不写审计行：回填是停机窗口内的运维动作，可追溯性由
「快照文件 + 报告文件（含逐 Profile 结果）+ 工程日志」承担；W2 的 API 写路径才
遵循 SEC-005 的 ``before/after`` 审计门禁。
"""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

from sqlalchemy import delete, select
from sqlalchemy.orm import Session, sessionmaker

from console.db.models import (
    ConfigSkillSnapshot,
    Profile,
    ProfileArtifact,
    Skill,
    SkillBinding,
    SkillDependency,
    SkillFile,
    SkillVersion,
)
from shared.protocols.skill_artifacts import (
    MAX_SKILL_FILES,
    MAX_SKILL_FILE_BYTES,
    SKILL_FILE_NAME,
    SKILL_SCRIPT_EXTENSIONS,
    SkillPathError,
    sha256_text,
    split_skill_path,
    suffix_of,
    validate_skill_file_body,
)
from shared.protocols.urls import redact_url

#: 快照文件结构版本（回退只接受本版本；结构变更必须显式升级并兼容旧文件）。
SNAPSHOT_SCHEMA = 1

#: 工具标识（写进快照/报告，便于运维确认「这份快照是谁产的」）。
TOOL_NAME = "backfill_skill_model"

#: 版本总量上限（与 0012 DDL ``ck_fa_skill_versions_total_bytes`` 同源）。
MAX_VERSION_TOTAL_BYTES = 2 * 1024 * 1024

#: 回填新建绑定使用的优先级：全部相同 → 解析顺序退化为技能名排序，
#: 与 legacy ``skills/<name>/SKILL.md`` 的路径排序一致（v1.0 内联顺序不变）。
DEFAULT_BINDING_PRIORITY = 100

#: 支持的绑定策略：``follow_published``（卡默认，升级后跟随最新已发布版）/
#: ``pinned``（锁到本次导入的版本，行为更接近 v1.0 的「内容静态」）。
BINDING_POLICIES = ("follow_published", "pinned")

#: 技能名后缀里的 slug 截断长度（``skills/<name>-p<slug>`` 必须仍是合法技能名）。
SLUG_SUFFIX_LEN = 12

#: 技能名最大长度（与 ``shared.protocols.skill_artifacts._SKILL_NAME`` 一致）。
MAX_SKILL_NAME_LEN = 63


class BackfillError(RuntimeError):
    """回填/回退的可报告失败（带机器可读 ``code`` 与结构化 ``details``）。"""

    def __init__(self, code: str, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


# ---------------------------------------------------------------------------
# 纯函数：manifest / 内容口径
# ---------------------------------------------------------------------------
def manifest_sha256(files: Iterable[tuple[str, str]]) -> str:
    """``manifest_sha256`` = sha256(按 ``rel_path`` 排序的 ``rel_path\\0sha256\\n``)。

    与设计 §4.2 逐字一致；同一文件集在不同 Profile 上必然算出同一值，这是
    「同名同内容跨 Profile 去重」的判据。
    """
    payload = "".join(f"{rel}\0{digest}\n" for rel, digest in sorted(files))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def content_kind(rel_path: str) -> str:
    """文件类型：``doc``（.md 文档）/ ``script``（白名单文本脚本）。"""
    return "script" if suffix_of(rel_path) in SKILL_SCRIPT_EXTENSIONS else "doc"


def _validate_skill_name(name: str) -> str:
    """用共享路径约束校验技能名（``skills/<name>/SKILL.md`` 的目录名口径）。"""
    split_skill_path(f"skills/{name}/{SKILL_FILE_NAME}")
    return name


# ---------------------------------------------------------------------------
# 计划结构
# ---------------------------------------------------------------------------
@dataclass
class PlannedFile:
    """一件即将入库的技能文件（``rel_path`` 相对技能根，不含 ``skills/<name>/``）。"""

    artifact_id: str
    rel_path: str
    sha256: str
    body: str
    legacy_version: int
    legacy_status: str

    @property
    def size_bytes(self) -> int:
        return len(self.body.encode("utf-8"))

    @property
    def content_kind(self) -> str:
        return content_kind(self.rel_path)

    def to_dict(self, *, include_body: bool = False) -> dict[str, Any]:
        payload = {
            "artifact_id": self.artifact_id,
            "rel_path": self.rel_path,
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
            "content_kind": self.content_kind,
            "legacy_version": self.legacy_version,
            "legacy_status": self.legacy_status,
        }
        if include_body:
            payload["body"] = self.body
        return payload


@dataclass
class PlannedVersion:
    """一个技能版本（新建或复用已有已发布版本）。"""

    id: str
    version: int
    status: str
    manifest_sha256: str
    files: list[PlannedFile]
    changelog: str
    existing: bool = False

    @property
    def total_bytes(self) -> int:
        return sum(item.size_bytes for item in self.files)

    def to_dict(self, *, include_body: bool = False) -> dict[str, Any]:
        return {
            "id": self.id,
            "version": self.version,
            "status": self.status,
            "manifest_sha256": self.manifest_sha256,
            "file_count": len(self.files),
            "total_bytes": self.total_bytes,
            "changelog": self.changelog,
            "existing": self.existing,
            "files": [item.to_dict(include_body=include_body) for item in self.files],
        }


@dataclass
class PlannedSkill:
    """一个目标技能（可能是本次新建，也可能是按内容复用的存量技能）。"""

    id: str
    name: str
    source_name: str
    display_name: str
    description: str
    risk_level: str
    existing: bool
    published: PlannedVersion | None
    drafts: list[PlannedVersion] = field(default_factory=list)
    profile_slugs: list[str] = field(default_factory=list)

    def to_dict(self, *, include_body: bool = False) -> dict[str, Any]:
        return {
            "skill_id": self.id,
            "name": self.name,
            "source_name": self.source_name,
            "display_name": self.display_name,
            "description": self.description,
            "risk_level": self.risk_level,
            "existing": self.existing,
            "profile_slugs": list(self.profile_slugs),
            "published": self.published.to_dict(include_body=include_body)
            if self.published
            else None,
            "drafts": [item.to_dict(include_body=include_body) for item in self.drafts],
        }


@dataclass
class PlannedBinding:
    id: str
    profile_id: str
    profile_slug: str
    skill_id: str
    skill_name: str
    version_policy: str
    pinned_version_id: str | None
    priority: int
    existing: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "binding_id": self.id,
            "profile_id": self.profile_id,
            "profile_slug": self.profile_slug,
            "skill_id": self.skill_id,
            "skill_name": self.skill_name,
            "version_policy": self.version_policy,
            "pinned_version_id": self.pinned_version_id,
            "priority": self.priority,
            "existing": self.existing,
        }


@dataclass
class ProfilePlan:
    profile_id: str
    profile_slug: str
    profile_name: str
    groups: list[dict[str, Any]] = field(default_factory=list)
    legacy_rows: list[dict[str, Any]] = field(default_factory=list)
    #: 本 Profile 事务内需要**新建**的技能 id（跨 Profile 复用的技能只在首个 Profile 建）
    skills_to_create: list[str] = field(default_factory=list)
    #: 本 Profile 事务内需要**新建**的版本（可为存量技能补草稿版本）
    versions_to_create: list["PlannedVersion"] = field(default_factory=list)
    bindings: list[PlannedBinding] = field(default_factory=list)
    skipped: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def legacy_row_ids(self) -> list[str]:
        return [row["id"] for row in self.legacy_rows]

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile_id": self.profile_id,
            "profile_slug": self.profile_slug,
            "profile_name": self.profile_name,
            "groups": list(self.groups),
            "skills_to_create": list(self.skills_to_create),
            "versions_to_create": [
                {
                    "id": version.id,
                    "version": version.version,
                    "status": version.status,
                    "manifest_sha256": version.manifest_sha256,
                    "file_count": len(version.files),
                }
                for version in self.versions_to_create
            ],
            "bindings": [item.to_dict() for item in self.bindings],
            "skipped": list(self.skipped),
            "warnings": list(self.warnings),
            "legacy_rows_to_delete": [
                {
                    "id": row["id"],
                    "path": row["path"],
                    "version": row["version"],
                    "status": row["status"],
                    "sha256": row["sha256"],
                }
                for row in self.legacy_rows
            ],
        }


@dataclass
class BackfillPlan:
    profiles: list[ProfilePlan]
    skills: dict[str, PlannedSkill]
    binding_policy: str
    strict: bool = True
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    errors: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    stats: dict[str, int] = field(default_factory=dict)

    @property
    def blocking(self) -> bool:
        """存在校验错误 → 拒绝执行（``--dry-run`` 仍可查看完整计划）。

        ``errors`` 只收「真失败」（sha 与正文不符 / 内容非法 / 文件超限等），**任何模式
        都阻断**；``--lenient`` 只放宽「缺 SKILL.md」与「非 ``skills/`` 路径」两类历史脏
        数据（在计划里降级为 warning，不进 errors）。
        """
        return bool(self.errors)

    def snapshot_payload(self, *, database: dict[str, Any], created_at: str) -> dict[str, Any]:
        legacy_rows = [row for profile in self.profiles for row in profile.legacy_rows]
        created_skills = [skill for skill in self.skills.values() if not skill.existing]
        created_versions: list[dict[str, Any]] = []
        created_files: list[dict[str, Any]] = []
        for skill in self.skills.values():
            versions = ([skill.published] if skill.published else []) + skill.drafts
            for version in versions:
                if version.existing:
                    continue
                created_versions.append(
                    {
                        "id": version.id,
                        "skill_id": skill.id,
                        "version": version.version,
                        "status": version.status,
                        "manifest_sha256": version.manifest_sha256,
                    }
                )
                created_files.extend(
                    {
                        "id": _file_row_id(version.id, item.rel_path),
                        "skill_version_id": version.id,
                        "rel_path": item.rel_path,
                        "sha256": item.sha256,
                    }
                    for item in version.files
                )
        created_bindings = [
            {
                "id": binding.id,
                "profile_id": binding.profile_id,
                "skill_id": binding.skill_id,
            }
            for profile in self.profiles
            for binding in profile.bindings
            if not binding.existing
        ]
        return {
            "snapshot_schema": SNAPSHOT_SCHEMA,
            "tool": TOOL_NAME,
            "created_at": created_at,
            "database": database,
            "binding_policy": self.binding_policy,
            "legacy_scope": "fa_profile_artifacts.kind='SKILL'",
            "counts": dict(self.stats),
            "profiles": [
                {
                    "profile_id": profile.profile_id,
                    "slug": profile.profile_slug,
                    "name": profile.profile_name,
                }
                for profile in self.profiles
            ],
            "legacy_rows": legacy_rows,
            "created": {
                "skills": [{"id": skill.id, "name": skill.name} for skill in created_skills],
                "versions": created_versions,
                "files": created_files,
                "bindings": created_bindings,
            },
            "conflicts": list(self.conflicts),
            "warnings": list(self.warnings),
            "errors": list(self.errors),
        }

    def to_dict(self, *, include_body: bool = False, snapshot_path: str | None = None) -> dict[str, Any]:
        payload = {
            "mode": "plan",
            "binding_policy": self.binding_policy,
            "strict": self.strict,
            "blocking": self.blocking,
            "stats": dict(self.stats),
            "warnings": list(self.warnings),
            "errors": list(self.errors),
            "conflicts": list(self.conflicts),
            "profiles": [profile.to_dict() for profile in self.profiles],
            "skills": [
                skill.to_dict(include_body=include_body) for skill in self.skills.values()
            ],
        }
        if snapshot_path is not None:
            payload["snapshot_path"] = snapshot_path
        if include_body:
            payload["legacy_rows"] = [
                row for profile in self.profiles for row in profile.legacy_rows
            ]
        return payload


def _file_row_id(version_id: str, rel_path: str) -> str:
    """文件行 ID：由 ``(version_id, rel_path)`` 确定性派生。

    这样快照里的文件行 ID 与实际入库 ID 一致，``--rollback`` 可按 ID 精确删除，
    也不会在重放同一份计划时产生两套 ID。
    """
    digest = hashlib.sha256(f"{version_id}\0{rel_path}".encode("utf-8")).hexdigest()
    return str(uuid.UUID(digest[:32]))


# ---------------------------------------------------------------------------
# 存量技能索引（去重/冲突判定）
# ---------------------------------------------------------------------------
@dataclass
class _IndexEntry:
    skill_id: str
    name: str
    risk_level: str
    max_version: int = 0
    published_version_id: str | None = None
    published_version: int | None = None
    published_manifest: str | None = None


def _load_index(db: Session) -> dict[str, _IndexEntry]:
    """加载存量技能名 → 索引（只看**最新已发布**版本，避免把内容对不上的技能误合并）。"""
    entries: dict[str, _IndexEntry] = {}
    by_id: dict[str, _IndexEntry] = {}
    for skill in db.scalars(select(Skill).order_by(Skill.name)).all():
        entry = _IndexEntry(
            skill_id=skill.id, name=skill.name, risk_level=skill.risk_level
        )
        entries[skill.name] = entry
        by_id[skill.id] = entry
    if not by_id:
        return entries
    for version in db.scalars(
        select(SkillVersion).where(SkillVersion.skill_id.in_(list(by_id)))
    ).all():
        entry = by_id.get(version.skill_id)
        if entry is None:  # 防御：外键损坏
            continue
        entry.max_version = max(entry.max_version, int(version.version))
        if version.status != "published":
            continue
        if entry.published_version is None or int(version.version) > entry.published_version:
            entry.published_version_id = version.id
            entry.published_version = int(version.version)
            entry.published_manifest = version.manifest_sha256
    return entries


# ---------------------------------------------------------------------------
# 计划构建
# ---------------------------------------------------------------------------
def _row_snapshot(row: ProfileArtifact, profile_slug: str) -> dict[str, Any]:
    """legacy 行完整快照（全部列 + profile_slug 便于人读；回退按列名取值）。"""
    return {
        "id": row.id,
        "profile_id": row.profile_id,
        "profile_slug": profile_slug,
        "kind": row.kind,
        "path": row.path,
        "version": int(row.version),
        "sha256": row.sha256,
        "body": row.body,
        "status": row.status,
        "published_at": row.published_at,
        "created_by": row.created_by,
        "created_at": row.created_at,
    }


def _legacy_skill_rows(db: Session, profile_id: str) -> list[ProfileArtifact]:
    return list(
        db.scalars(
            select(ProfileArtifact)
            .where(
                ProfileArtifact.profile_id == profile_id,
                ProfileArtifact.kind == "SKILL",
            )
            .order_by(ProfileArtifact.path, ProfileArtifact.version)
        ).all()
    )


def _latest_published(rows: list[ProfileArtifact]) -> dict[str, ProfileArtifact]:
    """每个 ``rel_path`` 维度上「生效」的已发布行（published_at 最新，其次 version 最大）。"""
    best: dict[str, ProfileArtifact] = {}
    for row in rows:
        if row.status != "published":
            continue
        try:
            rel = split_skill_path(row.path)[1]
        except SkillPathError:
            continue
        current = best.get(rel)
        key = (row.published_at or "", int(row.version))
        if current is None or key > (current.published_at or "", int(current.version)):
            best[rel] = row
    return best


def _latest_drafts(rows: list[ProfileArtifact]) -> dict[str, ProfileArtifact]:
    """每个 ``rel_path`` 维度上最新的草稿行（version 最大）。"""
    best: dict[str, ProfileArtifact] = {}
    for row in rows:
        if row.status == "published":
            continue
        try:
            rel = split_skill_path(row.path)[1]
        except SkillPathError:
            continue
        current = best.get(rel)
        if current is None or int(row.version) > int(current.version):
            best[rel] = row
    return best


def _prepare_files(
    rows: dict[str, ProfileArtifact],
    *,
    profile: Profile,
    skill_name: str,
    stage: str,
) -> list[PlannedFile]:
    """把一组 legacy 行转成 PlannedFile（逐条校验路径/内容/sha）。失败抛 ``BackfillError``。"""
    files: list[PlannedFile] = []
    for rel_path in sorted(rows):
        row = rows[rel_path]
        try:
            validate_skill_file_body(rel_path, row.body)
        except SkillPathError as exc:
            raise BackfillError(
                "LEGACY_SKILL_FILE_INVALID",
                f"Profile「{profile.slug}」技能 {skill_name!r} 的 {stage} 文件 "
                f"{row.path} v{row.version} 不合法：{exc}",
                details={
                    "profile_slug": profile.slug,
                    "skill": skill_name,
                    "artifact_id": row.id,
                    "path": row.path,
                    "stage": stage,
                },
            ) from exc
        digest = sha256_text(row.body)
        if row.sha256 and row.sha256 != digest:
            raise BackfillError(
                "LEGACY_SKILL_SHA_MISMATCH",
                f"Profile「{profile.slug}」技能 {skill_name!r} 的 {stage} 文件 "
                f"{row.path} v{row.version} sha256 与内容不符"
                f"（存储 {row.sha256[:12]}… / 实算 {digest[:12]}…）",
                details={
                    "profile_slug": profile.slug,
                    "skill": skill_name,
                    "artifact_id": row.id,
                    "path": row.path,
                    "stage": stage,
                    "stored_sha256": row.sha256,
                    "computed_sha256": digest,
                },
            )
        files.append(
            PlannedFile(
                artifact_id=row.id,
                rel_path=rel_path,
                sha256=row.sha256 or digest,
                body=row.body,
                legacy_version=int(row.version),
                legacy_status=row.status,
            )
        )
    if not files:
        return files
    if len(files) > MAX_SKILL_FILES:
        raise BackfillError(
            "LEGACY_SKILL_TOO_MANY_FILES",
            f"Profile「{profile.slug}」技能 {skill_name!r} 的 {stage} 文件数 "
            f"{len(files)} 超过上限 {MAX_SKILL_FILES}",
            details={"profile_slug": profile.slug, "skill": skill_name, "stage": stage},
        )
    total = sum(item.size_bytes for item in files)
    if total > MAX_VERSION_TOTAL_BYTES:
        raise BackfillError(
            "LEGACY_SKILL_TOO_LARGE",
            f"Profile「{profile.slug}」技能 {skill_name!r} 的 {stage} 总量 "
            f"{total} 字节超过上限 {MAX_VERSION_TOTAL_BYTES}",
            details={"profile_slug": profile.slug, "skill": skill_name, "stage": stage},
        )
    if max(item.size_bytes for item in files) > MAX_SKILL_FILE_BYTES:  # pragma: no cover - 已由 body 校验
        raise BackfillError(
            "LEGACY_SKILL_FILE_TOO_LARGE",
            f"Profile「{profile.slug}」技能 {skill_name!r} 存在超过 "
            f"{MAX_SKILL_FILE_BYTES} 字节的文件",
            details={"profile_slug": profile.slug, "skill": skill_name, "stage": stage},
        )
    return files


def _ensure_entry_skill_md(
    files: list[PlannedFile],
    *,
    profile: Profile,
    skill_name: str,
    strict: bool,
    warnings: list[str],
) -> list[PlannedFile]:
    """已发布集合必须有 ``SKILL.md``：默认严格失败；``--lenient`` 补占位文档并告警。"""
    if any(item.rel_path == SKILL_FILE_NAME for item in files):
        return files
    if strict:
        raise BackfillError(
            "LEGACY_SKILL_MISSING_ENTRY",
            f"Profile「{profile.slug}」技能 {skill_name!r} 缺少 {SKILL_FILE_NAME}"
            f"（历史脏数据；加 --lenient 可导入并生成占位入口文档）",
            details={"profile_slug": profile.slug, "skill": skill_name},
        )
    placeholder = (
        f"# {skill_name}\n\n"
        "> 回填占位：legacy 数据缺少 SKILL.md，由 backfill_skill_model --lenient 生成。\n"
    )
    warnings.append(
        f"Profile「{profile.slug}」技能 {skill_name!r} 缺少 {SKILL_FILE_NAME}，"
        "已按 --lenient 生成占位入口文档"
    )
    files = [
        PlannedFile(
            artifact_id="",
            rel_path=SKILL_FILE_NAME,
            sha256=sha256_text(placeholder),
            body=placeholder,
            legacy_version=0,
            legacy_status="generated",
        ),
        *files,
    ]
    files.sort(key=lambda item: item.rel_path)
    return files


def _overlay_draft_files(
    published: list[PlannedFile],
    drafts: dict[str, ProfileArtifact],
    *,
    profile: Profile,
    skill_name: str,
) -> list[PlannedFile]:
    """草稿版本的文件集 = 已发布生效集 **叠加** 各 path 的最新草稿。"""
    base = {item.rel_path: item for item in published}
    if drafts:
        for item in _prepare_files(
            drafts,
            profile=profile,
            skill_name=skill_name,
            stage="draft",
        ):
            base[item.rel_path] = item
    return [base[key] for key in sorted(base)]


def _risk_level(files: Iterable[PlannedFile]) -> str:
    """含脚本 → ``privileged``（设计 §8.1：升级后首次发布需一次 ack）。"""
    return "privileged" if any(item.content_kind == "script" for item in files) else "read_only"


def _suffix_candidates(name: str, slug: str) -> list[str]:
    """同名异内容的映射候选：``<name>-p<slug前12>``，再撞则 ``-2``/``-3``…"""
    suffix = f"-p{slug[:SLUG_SUFFIX_LEN]}"
    head = name[: MAX_SKILL_NAME_LEN - len(suffix)] or "skill"
    base = f"{head}{suffix}"
    candidates = [base]
    for index in range(2, 100):
        tail = f"-{index}"
        candidates.append(f"{base[: MAX_SKILL_NAME_LEN - len(tail)]}{tail}")
    return candidates


def _pick_name(
    name: str,
    manifest: str | None,
    profile: Profile,
    index: dict[str, _IndexEntry],
    plan: BackfillPlan,
) -> tuple[str, _IndexEntry | None, bool, _IndexEntry | None]:
    """选出目标技能名。

    返回 ``(name, 复用的存量条目|None, 是否走了后缀映射, 被撞的存量条目|None)``。
    第 4 项专供复核清单（W1-4 R1 MINOR-2）：后缀映射时要能看到「与哪个存量技能/
    manifest 撞了」，只回传入参 ``name`` 的条目不够 —— 后缀候选本身也可能撞。
    """
    entry = index.get(name)
    if entry is None:
        return name, None, False, None
    if manifest is not None and entry.published_manifest == manifest:
        return name, entry, False, None
    if manifest is None:
        # 只有草稿：同名技能已存在 → 挂一个草稿版本上去（不参与内容去重判定）
        return name, entry, False, None
    for candidate in _suffix_candidates(name, profile.slug):
        existing = index.get(candidate)
        if existing is None:
            return candidate, None, True, entry
        if existing.published_manifest == manifest:
            return candidate, existing, True, entry
    raise BackfillError(
        "SKILL_SUFFIX_EXHAUSTED",
        f"同名异内容技能 {name!r} 的后缀映射已用尽（-p{profile.slug[:SLUG_SUFFIX_LEN]} 到 -99）",
        details={"profile_slug": profile.slug, "skill": name},
    )


def build_plan(
    db: Session,
    *,
    binding_policy: str = "follow_published",
    strict: bool = True,
    profile_ids: list[str] | None = None,
) -> BackfillPlan:
    """扫描 + 聚合 + 去重 + 校验，产出完整迁移计划（**只读**，零写入）。

    ``profile_ids``：只规划这些 Profile（1.0 备份导入后「导入即回填」用；``None`` =
    全库扫描，与 CLI 口径一致）。
    """
    if binding_policy not in BINDING_POLICIES:
        raise BackfillError(
            "INVALID_BINDING_POLICY",
            f"--binding-policy 必须是 {list(BINDING_POLICIES)}",
            details={"binding_policy": binding_policy},
        )
    plan = BackfillPlan(profiles=[], skills={}, binding_policy=binding_policy, strict=strict)
    index = _load_index(db)
    profiles = list(db.scalars(select(Profile).order_by(Profile.slug)).all())
    if profile_ids is not None:
        wanted = set(profile_ids)
        profiles = [profile for profile in profiles if profile.id in wanted]
    total_legacy = 0
    for profile in profiles:
        rows = _legacy_skill_rows(db, profile.id)
        if not rows:
            continue
        total_legacy += len(rows)
        profile_plan = ProfilePlan(
            profile_id=profile.id,
            profile_slug=profile.slug,
            profile_name=profile.name,
            legacy_rows=[_row_snapshot(row, profile.slug) for row in rows],
        )
        groups: dict[str, list[ProfileArtifact]] = {}
        for row in rows:
            try:
                name = split_skill_path(row.path)[0]
            except SkillPathError:
                message = (
                    f"Profile「{profile.slug}」的 SKILL 制品 {row.path} v{row.version} "
                    "不在 skills/<name>/... 结构下，无法聚合为技能"
                )
                if strict:
                    plan.errors.append(
                        {
                            "code": "LEGACY_SKILL_PATH_UNSUPPORTED",
                            "message": message,
                            "profile_slug": profile.slug,
                            "artifact_id": row.id,
                            "path": row.path,
                        }
                    )
                    profile_plan.skipped.append(
                        {"artifact_id": row.id, "path": row.path, "reason": "path"}
                    )
                else:
                    plan.warnings.append(message + "（--lenient：该行仅删除，原值保留在快照）")
                    profile_plan.skipped.append(
                        {"artifact_id": row.id, "path": row.path, "reason": "path-lenient"}
                    )
                continue
            groups.setdefault(name, []).append(row)
        for name in sorted(groups):
            try:
                _plan_group(
                    db,
                    plan=plan,
                    index=index,
                    profile=profile,
                    profile_plan=profile_plan,
                    name=name,
                    rows=groups[name],
                )
            except BackfillError as exc:
                plan.errors.append(
                    {
                        "code": exc.code,
                        "message": exc.message,
                        "profile_slug": profile.slug,
                        "skill": name,
                        **exc.details,
                    }
                )
        plan.profiles.append(profile_plan)

    new_skills = [skill for skill in plan.skills.values() if not skill.existing]
    new_versions = 0
    new_files = 0
    draft_versions = 0
    for skill in plan.skills.values():
        versions = ([skill.published] if skill.published else []) + skill.drafts
        for version in versions:
            if version.existing:
                continue
            new_versions += 1
            new_files += len(version.files)
            if version.status == "draft":
                draft_versions += 1
    plan.stats = {
        "profiles_scanned": len(profiles),
        "profiles_with_legacy_skills": len(plan.profiles),
        "legacy_skill_rows": total_legacy,
        "skills_total": len(plan.skills),
        "skills_new": len(new_skills),
        "skills_reused": len(plan.skills) - len(new_skills),
        "skill_versions_new": new_versions,
        "skill_versions_draft": draft_versions,
        "skill_files_new": new_files,
        "bindings_new": sum(
            1 for profile in plan.profiles for item in profile.bindings if not item.existing
        ),
        "bindings_existing_skipped": sum(
            1 for profile in plan.profiles for item in profile.bindings if item.existing
        ),
        "conflicts": len(plan.conflicts),
        "errors": len(plan.errors),
    }
    return plan


def _plan_group(
    db: Session,
    *,
    plan: BackfillPlan,
    index: dict[str, _IndexEntry],
    profile: Profile,
    profile_plan: ProfilePlan,
    name: str,
    rows: list[ProfileArtifact],
) -> None:
    """单个 Profile 内单个技能的聚合/去重/冲突映射/绑定计划。"""
    published_rows = _latest_published(rows)
    draft_rows = _latest_drafts(rows)
    published_files: list[PlannedFile] = []
    if published_rows:
        published_files = _prepare_files(
            published_rows, profile=profile, skill_name=name, stage="published"
        )
        published_files = _ensure_entry_skill_md(
            published_files,
            profile=profile,
            skill_name=name,
            strict=plan.strict,
            warnings=profile_plan.warnings,
        )
    manifest = (
        manifest_sha256((item.rel_path, item.sha256) for item in published_files)
        if published_files
        else None
    )
    draft_files: list[PlannedFile] = []
    if draft_rows and not published_files:
        # 只有草稿：草稿自身就是完整的文件集
        draft_files = _prepare_files(
            draft_rows, profile=profile, skill_name=name, stage="draft"
        )

    target_name, entry, mapped, collided = _pick_name(name, manifest, profile, index, plan)
    _validate_skill_name(target_name)   # 后缀映射后仍必须是合法技能名（skills/<name>/…）
    if mapped:
        # MINOR-2（W1-4 R1）：existing_* 记「被撞的存量技能」，不是复用条目 ——
        # 同名异内容时复用条目为空，旧口径会让复核清单看不到与谁撞了。
        plan.conflicts.append(
            {
                "profile_slug": profile.slug,
                "source_name": name,
                "mapped_name": target_name,
                "existing_skill_id": collided.skill_id if collided else None,
                "existing_manifest_sha256": collided.published_manifest if collided else None,
                "incoming_manifest_sha256": manifest,
                "reason": "同名异内容（slug 后缀映射，待人工复核）",
            }
        )
        profile_plan.warnings.append(
            f"技能 {name!r} 与已有技能同名但内容不同 → 映射为 {target_name!r}，"
            "已列入人工复核清单"
        )

    skill = plan.skills.get(target_name)
    if skill is None:
        existing = entry is not None
        skill = PlannedSkill(
            id=entry.skill_id if entry else str(uuid.uuid4()),
            name=target_name,
            source_name=name,
            display_name=target_name,
            description="",
            # 存量技能的风险等级只升不降（含脚本的 legacy 内容可能比存量更危险）
            risk_level=_merge_risk(
                entry.risk_level if entry else "read_only",
                _risk_level(published_files or draft_files),
            ),
            existing=existing,
            published=None,
        )
        plan.skills[target_name] = skill
        if existing:
            index[target_name].risk_level = skill.risk_level
        else:
            index[target_name] = _IndexEntry(
                skill_id=skill.id,
                name=target_name,
                risk_level=skill.risk_level,
                max_version=0,
            )
            profile_plan.skills_to_create.append(skill.id)
    if profile.slug not in skill.profile_slugs:
        skill.profile_slugs.append(profile.slug)

    # ---- 已发布版本（生效集） ------------------------------------------
    if published_files:
        current = index[target_name]
        if entry is not None and entry.published_manifest == manifest:
            # 同名同内容：复用已有已发布版本（可能来自本计划的另一个 Profile）
            version = PlannedVersion(
                id=entry.published_version_id or str(uuid.uuid4()),
                version=int(entry.published_version or 1),
                status="published",
                manifest_sha256=manifest or "",
                files=published_files,
                changelog="",
                existing=True,
            )
        else:
            number = current.max_version + 1 if current.max_version else 1
            version = PlannedVersion(
                id=str(uuid.uuid4()),
                version=number,
                status="published",
                manifest_sha256=manifest or "",
                files=published_files,
                changelog="imported from v1.0 legacy SKILL artifacts",
            )
            profile_plan.versions_to_create.append(version)
        _register_published(current, version)
        if skill.published is None:
            skill.published = version
        skill.risk_level = _merge_risk(skill.risk_level, _risk_level(published_files))
        current.risk_level = skill.risk_level

        binding = PlannedBinding(
            id=str(uuid.uuid4()),
            profile_id=profile.id,
            profile_slug=profile.slug,
            skill_id=skill.id,
            skill_name=skill.name,
            version_policy=plan.binding_policy,
            pinned_version_id=version.id if plan.binding_policy == "pinned" else None,
            priority=DEFAULT_BINDING_PRIORITY,
        )
        existing_binding = db.scalar(
            select(SkillBinding).where(
                SkillBinding.profile_id == profile.id,
                SkillBinding.skill_id == skill.id,
            )
        )
        if existing_binding is not None:
            binding.id = existing_binding.id
            binding.existing = True
        profile_plan.bindings.append(binding)

    # ---- 草稿版本（未发布，不影响线上） --------------------------------
    if draft_rows:
        base_files = (
            _overlay_draft_files(
                published_files, draft_rows, profile=profile, skill_name=name
            )
            if published_files
            else draft_files
        )
        current = index[target_name]
        number = current.max_version + 1
        draft_version = PlannedVersion(
            id=str(uuid.uuid4()),
            version=number,
            status="draft",
            manifest_sha256=manifest_sha256(
                (item.rel_path, item.sha256) for item in base_files
            ),
            files=base_files,
            changelog="imported draft from v1.0 legacy SKILL artifacts",
        )
        current.max_version = number
        skill.drafts.append(draft_version)
        profile_plan.versions_to_create.append(draft_version)
        if skill.published is None:
            profile_plan.warnings.append(
                f"技能 {name!r} 在 legacy 侧没有已发布内容：导入为草稿版本 v{number}，"
                "不创建绑定（发布后再绑定，避免草稿被当作线上内容）"
            )
    profile_plan.groups.append(
        {
            "source_name": name,
            "skill_id": skill.id,
            "skill_name": skill.name,
            "published_files": len(published_files),
            "draft_files": len(draft_rows),
            "manifest_sha256": manifest,
            "legacy_rows": len(rows),
            "existing": skill.existing,
        }
    )


_RISK_RANK = {"read_only": 0, "business_write": 1, "privileged": 2}


def _merge_risk(current: str, incoming: str) -> str:
    """风险等级只升不降（回填不得把存量/新增的更高风险降级）。"""
    left = _RISK_RANK.get(current, 0)
    right = _RISK_RANK.get(incoming, 0)
    return current if left >= right else incoming


def _register_published(entry: _IndexEntry, version: PlannedVersion) -> None:
    """把「这条技能的最新已发布版本」写回索引，供后续 Profile 内容去重复用。"""
    entry.published_version_id = version.id
    entry.published_version = version.version
    entry.published_manifest = version.manifest_sha256
    entry.max_version = max(entry.max_version, version.version)


# ---------------------------------------------------------------------------
# 执行（按 Profile 原子提交）
# ---------------------------------------------------------------------------
def apply_plan(
    factory: sessionmaker[Session],
    plan: BackfillPlan,
    *,
    begin_write: bool = False,
    hook: Callable[[Session, ProfilePlan], None] | None = None,
) -> dict[str, Any]:
    """执行计划：每个 Profile 一个事务（新建 + 删除 legacy 同事务），失败只回滚该 Profile。"""
    if plan.blocking:
        raise BackfillError(
            "PLAN_NOT_EXECUTABLE",
            f"计划存在 {len(plan.errors)} 个校验错误，拒绝执行（--lenient 可放宽）",
            details={"errors": plan.errors},
        )
    from console.db.base import session_scope

    results: list[dict[str, Any]] = []
    for profile_plan in plan.profiles:
        try:
            with session_scope(factory, write=begin_write) as db:
                if hook is not None:
                    hook(db, profile_plan)
                outcome = _apply_profile(db, plan, profile_plan)
            results.append(outcome)
        except Exception as exc:  # noqa: BLE001 - 单 Profile 失败不影响其余
            code = getattr(exc, "code", exc.__class__.__name__)
            details = getattr(exc, "details", {})
            results.append(
                {
                    "profile_id": profile_plan.profile_id,
                    "profile_slug": profile_plan.profile_slug,
                    "status": "failed",
                    "error": {"code": code, "message": str(exc), "details": details},
                }
            )
    failed = [item for item in results if item["status"] != "committed"]
    return {
        "mode": "apply",
        "status": "partial" if failed else "committed",
        "profiles": results,
        "profiles_committed": len(results) - len(failed),
        "profiles_failed": len(failed),
        "stats": dict(plan.stats),
        "snapshot_schema": SNAPSHOT_SCHEMA,
    }


def backfill_profile_in_session(
    db: Session,
    profile_id: str,
    *,
    binding_policy: str = "follow_published",
    strict: bool = True,
    snapshot_dir: Path | None = None,
    write_snapshot_file: bool = True,
) -> dict[str, Any]:
    """**当前事务内**对单个 Profile 执行 migrate + delete（1.0 备份导入路径用）。

    与 :func:`apply_plan` 的区别：不新开 session/事务——导入包恢复要求「写 legacy 行 →
    回填 → 删除 legacy 行」与导入本身同事务提交（要么全成、要么全回滚，绝不留下
    「已导入但未回填」的半截状态）。任何校验错误抛 :class:`BackfillError`，由调用方
    转成 4xx 并让事务回滚。

    ``snapshot_dir`` / ``write_snapshot_file=False``：dry-run 或内存测试可跳过快照落盘；
    默认写 ``skill_backfill_<stamp>_<profile前缀>.json``（0600，rollback 依此还原）。
    """
    plan = build_plan(
        db, binding_policy=binding_policy, strict=strict, profile_ids=[profile_id]
    )
    if plan.blocking:
        raise BackfillError(
            "IMPORT_SKILL_BACKFILL_FAILED",
            f"导入的技能数据无法回填（{len(plan.errors)} 个校验错误），整包导入已拒绝",
            details={"errors": plan.errors},
        )
    if not plan.profiles:
        return {"status": "skipped", "profile_id": profile_id, "snapshot_path": None,
                "legacy_rows": 0}
    profile_plan = plan.profiles[0]
    snapshot_path: Path | None = None
    created_at = utc_now()
    if write_snapshot_file:
        target_dir = snapshot_dir or Path("var/skill_backfill")
        try:
            url = db.get_bind().url.render_as_string(hide_password=True)
        except Exception:  # noqa: BLE001 - 仅在会话无 bind 时兜底（不写明文口令）
            url = ""
        payload = plan.snapshot_payload(
            database={"url": redact_url(url) if url else ""}, created_at=created_at
        )
        snapshot_path = write_snapshot(
            target_dir / f"{snapshot_file_stem(created_at)}_{profile_id[:8]}.json", payload
        )
    outcome = _apply_profile(db, plan, profile_plan)
    outcome["snapshot_path"] = str(snapshot_path) if snapshot_path is not None else None
    return outcome


def _apply_profile(db: Session, plan: BackfillPlan, profile_plan: ProfilePlan) -> dict[str, Any]:
    """单 Profile 事务体：校验 → 建技能/版本/文件/绑定 → 复核 → 删除 legacy 行。"""
    # 1) 并发变更守卫：legacy 行必须与计划完全一致（id/version/status/sha）
    current = _legacy_skill_rows(db, profile_plan.profile_id)
    expected = {
        (row["id"], row["path"], row["version"], row["status"], row["sha256"])
        for row in profile_plan.legacy_rows
    }
    actual = {
        (row.id, row.path, int(row.version), row.status, row.sha256) for row in current
    }
    if actual != expected:
        raise BackfillError(
            "LEGACY_CHANGED",
            f"Profile「{profile_plan.profile_slug}」的 legacy SKILL 行在计划生成后发生变化，"
            "本 Profile 未做任何修改（请重跑）",
            details={
                "profile_slug": profile_plan.profile_slug,
                "missing": sorted(expected - actual),
                "unexpected": sorted(actual - expected),
            },
        )

    now = utc_now()
    created_skills = 0
    created_versions = 0
    created_files = 0
    created_bindings = 0

    # 2) 新建技能（只建本 Profile 首次需要的；跨 Profile 共用的技能在首个 Profile 建）
    for skill_id in profile_plan.skills_to_create:
        skill = _find_planned_skill(plan, skill_id)
        if skill is None or skill.existing:
            continue
        if db.get(Skill, skill.id) is not None:
            continue
        taken = db.scalar(select(Skill).where(Skill.name == skill.name))
        if taken is not None:
            raise BackfillError(
                "SKILL_NAME_TAKEN",
                f"技能名 {skill.name!r} 已被（并发创建的）技能占用，本 Profile 回滚",
                details={"profile_slug": profile_plan.profile_slug, "skill": skill.name},
            )
        db.add(
            Skill(
                id=skill.id,
                name=skill.name,
                display_name=skill.display_name,
                description=skill.description,
                risk_level=skill.risk_level,
                status="active",
                labels_json="[]",
                owner_id=None,
                created_at=now,
                updated_at=now,
            )
        )
        db.flush()
        created_skills += 1

    # 2b) 新建版本（含为存量技能补的草稿版本）
    for version in profile_plan.versions_to_create:
        if version.existing:
            continue
        owner = _find_skill_of_version(plan, version)
        if owner is None:  # pragma: no cover - 计划结构自洽
            raise BackfillError(
                "PLAN_VERSION_ORPHAN",
                f"版本 {version.id} 找不到所属技能",
                details={"profile_slug": profile_plan.profile_slug},
            )
        _insert_version(db, owner, version, now)
        created_versions += 1
        created_files += len(version.files)

    # 3) 绑定（跨 Profile 复用技能时只建绑定）
    for binding in profile_plan.bindings:
        if binding.existing:
            continue
        existing = db.scalar(
            select(SkillBinding).where(
                SkillBinding.profile_id == binding.profile_id,
                SkillBinding.skill_id == binding.skill_id,
            )
        )
        if existing is not None:
            binding.id = existing.id
            binding.existing = True
            continue
        db.add(
            SkillBinding(
                id=binding.id,
                profile_id=binding.profile_id,
                skill_id=binding.skill_id,
                version_policy=binding.version_policy,
                pinned_version_id=binding.pinned_version_id,
                priority=binding.priority,
                enabled=1,
                created_by=None,
                created_at=now,
                updated_at=now,
            )
        )
        created_bindings += 1
    db.flush()

    # 4) 迁移校验：每条绑定的解析版本与 legacy 生效集逐 path/sha 相等
    verification = _verify_profile(db, plan, profile_plan)

    # 5) 删除 legacy kind='SKILL' 行（SOUL/AGENTS/USER/MEMORY/OTHER 不动）
    deleted = 0
    if profile_plan.legacy_row_ids:
        result = db.execute(
            delete(ProfileArtifact).where(
                ProfileArtifact.id.in_(profile_plan.legacy_row_ids),
                ProfileArtifact.profile_id == profile_plan.profile_id,
                ProfileArtifact.kind == "SKILL",
            )
        )
        deleted = int(result.rowcount or 0)
        if deleted != len(profile_plan.legacy_row_ids):
            raise BackfillError(
                "LEGACY_DELETE_MISMATCH",
                f"Profile「{profile_plan.profile_slug}」legacy SKILL 行删除数与计划不符"
                f"（计划 {len(profile_plan.legacy_row_ids)} / 实删 {deleted}），本 Profile 回滚",
                details={
                    "profile_slug": profile_plan.profile_slug,
                    "expected": len(profile_plan.legacy_row_ids),
                    "deleted": deleted,
                },
            )
    remaining = _legacy_skill_rows(db, profile_plan.profile_id)
    if remaining:
        raise BackfillError(
            "LEGACY_DELETE_INCOMPLETE",
            f"Profile「{profile_plan.profile_slug}」仍残留 {len(remaining)} 条 legacy SKILL 行，"
            "本 Profile 回滚",
            details={"profile_slug": profile_plan.profile_slug, "remaining": len(remaining)},
        )

    return {
        "profile_id": profile_plan.profile_id,
        "profile_slug": profile_plan.profile_slug,
        "status": "committed",
        "skills_created": created_skills,
        "versions_created": created_versions,
        "files_created": created_files,
        "bindings_created": created_bindings,
        "bindings_skipped": sum(1 for item in profile_plan.bindings if item.existing),
        "legacy_rows_deleted": deleted,
        "verification": verification,
        "warnings": list(profile_plan.warnings),
    }


def _find_planned_skill(plan: BackfillPlan, skill_id: str) -> PlannedSkill | None:
    for skill in plan.skills.values():
        if skill.id == skill_id:
            return skill
    return None


def _find_skill_of_version(plan: BackfillPlan, version: PlannedVersion) -> PlannedSkill | None:
    """版本 → 所属技能（versions_to_create 是版本对象列表，带创建时的技能上下文）。"""
    for skill in plan.skills.values():
        if skill.published is not None and skill.published.id == version.id:
            return skill
        if any(item.id == version.id for item in skill.drafts):
            return skill
    return None


def _planned_version_by_id(plan: BackfillPlan, version_id: str) -> PlannedVersion | None:
    """按版本 ID 找回计划里的 PlannedVersion（校验期需要区分占位文件）。"""
    for skill in plan.skills.values():
        candidates = ([skill.published] if skill.published else []) + skill.drafts
        for version in candidates:
            if version.id == version_id:
                return version
    return None


def _insert_version(db: Session, skill: PlannedSkill, version: PlannedVersion, now: str) -> None:
    db.add(
        SkillVersion(
            id=version.id,
            skill_id=skill.id,
            version=version.version,
            status=version.status,
            entry_rel_path=SKILL_FILE_NAME,
            manifest_sha256=version.manifest_sha256,
            file_count=len(version.files),
            total_bytes=version.total_bytes,
            changelog=version.changelog,
            based_on_version=(
                skill.published.version
                if version.status == "draft" and skill.published is not None
                else None
            ),
            created_by=None,
            created_at=now,
            published_at=now if version.status == "published" else None,
            revoked_at=None,
        )
    )
    db.flush()
    for item in version.files:
        db.add(
            SkillFile(
                id=_file_row_id(version.id, item.rel_path),
                skill_version_id=version.id,
                rel_path=item.rel_path,
                sha256=item.sha256,
                body=item.body,
                size_bytes=item.size_bytes,
                content_kind=item.content_kind,
            )
        )
    db.flush()


def _verify_profile(
    db: Session, plan: BackfillPlan, profile_plan: ProfilePlan
) -> dict[str, Any]:
    """回填校验（设计 §8.2 第 1/2 条）：数量与逐 path/sha 清单相等 + manifest 可重算。"""
    legacy_by_skill: dict[str, dict[str, str]] = {}
    for row in profile_plan.legacy_rows:
        if row["status"] != "published":
            continue
        try:
            name, rel = split_skill_path(row["path"])
        except SkillPathError:  # pragma: no cover - 计划阶段已拦截
            continue
        legacy_by_skill.setdefault(name, {})[rel] = row["sha256"]
    checked = 0
    for binding in profile_plan.bindings:
        group = next(
            (item for item in profile_plan.groups if item["skill_id"] == binding.skill_id), None
        )
        if group is None:  # pragma: no cover - 计划结构自洽
            raise BackfillError(
                "VERIFY_NO_GROUP",
                f"绑定 {binding.id} 找不到对应的聚合分组",
                details={"profile_slug": profile_plan.profile_slug, "skill_id": binding.skill_id},
            )
        legacy_files = legacy_by_skill.get(group["source_name"], {})
        if not legacy_files:
            continue
        db_version = _resolve_binding_version(db, binding, profile_plan)
        planned = _planned_version_by_id(plan, db_version.id)
        # ``--lenient`` 生成的占位入口文档不在 legacy 生效集里，不参与逐条比对
        generated = {
            item.rel_path for item in (planned.files if planned else [])
            if item.legacy_status == "generated"
        }
        rows = list(
            db.scalars(
                select(SkillFile)
                .where(SkillFile.skill_version_id == db_version.id)
                .order_by(SkillFile.rel_path)
            ).all()
        )
        actual = {
            row.rel_path: row.sha256 for row in rows if row.rel_path not in generated
        }
        if len(actual) != len(legacy_files):
            raise BackfillError(
                "VERIFY_FILE_COUNT_MISMATCH",
                f"Profile「{profile_plan.profile_slug}」技能 {group['skill_name']!r} "
                f"文件数不一致（legacy 生效集 {len(legacy_files)} / 新模型 {len(actual)}）",
                details={
                    "profile_slug": profile_plan.profile_slug,
                    "skill": group["skill_name"],
                    "legacy_files": sorted(legacy_files),
                    "model_files": sorted(actual),
                },
            )
        diff = {
            rel: {"legacy": legacy_files.get(rel), "model": actual.get(rel)}
            for rel in sorted(set(legacy_files) | set(actual))
            if legacy_files.get(rel) != actual.get(rel)
        }
        if diff:
            raise BackfillError(
                "VERIFY_SHA_MISMATCH",
                f"Profile「{profile_plan.profile_slug}」技能 {group['skill_name']!r} "
                f"有 {len(diff)} 个文件的 sha256 与 legacy 生效集不一致",
                details={
                    "profile_slug": profile_plan.profile_slug,
                    "skill": group["skill_name"],
                    "diff": diff,
                },
            )
        recomputed = manifest_sha256((row.rel_path, row.sha256) for row in rows)
        if recomputed != db_version.manifest_sha256:
            raise BackfillError(
                "VERIFY_MANIFEST_MISMATCH",
                f"Profile「{profile_plan.profile_slug}」技能 {group['skill_name']!r} "
                "manifest_sha256 无法重算一致",
                details={
                    "profile_slug": profile_plan.profile_slug,
                    "skill": group["skill_name"],
                    "stored": db_version.manifest_sha256,
                    "recomputed": recomputed,
                },
            )
        checked += 1
    del plan
    return {"bindings_checked": checked, "ok": True}


def _resolve_binding_version(db: Session, binding: PlannedBinding, profile_plan: ProfilePlan):
    version_id = binding.pinned_version_id
    if version_id:
        version = db.get(SkillVersion, version_id)
        if version is None:  # pragma: no cover - 由 FK 兜底
            raise BackfillError(
                "VERIFY_VERSION_MISSING",
                f"绑定 {binding.id} 的固定版本不存在",
                details={"profile_slug": profile_plan.profile_slug, "binding_id": binding.id},
            )
        return version
    return db.scalar(
        select(SkillVersion)
        .where(
            SkillVersion.skill_id == binding.skill_id,
            SkillVersion.status == "published",
        )
        .order_by(SkillVersion.version.desc())
    )


# ---------------------------------------------------------------------------
# 快照 / 报告落盘
# ---------------------------------------------------------------------------
def default_snapshot_dir(database_url: str) -> Path:
    """快照默认目录：SQLite 放在库文件同级的 ``skill_backfill/``，其余放 ``var/``。"""
    if database_url.startswith("sqlite:"):
        raw = database_url.split("://", 1)[1].lstrip("/")
        db_path = Path("/" + raw) if database_url.startswith("sqlite:////") else Path(raw)
        return db_path.expanduser().resolve().parent / "skill_backfill"
    return Path("var/skill_backfill").resolve()


def snapshot_file_stem(created_at: str) -> str:
    stamp = created_at.replace("-", "").replace(":", "").replace("Z", "Z")
    return f"skill_backfill_{stamp}"


def write_snapshot(path: Path, payload: dict[str, Any]) -> Path:
    """原子写快照（临时文件 + fsync + rename，权限 0600：含全部技能原文）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    data = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False)
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    except Exception:
        temp.unlink(missing_ok=True)
        raise
    return path


def read_snapshot(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise BackfillError(
            "SNAPSHOT_NOT_FOUND", f"快照文件不存在：{path}", details={"path": str(path)}
        ) from exc
    except (OSError, ValueError) as exc:
        raise BackfillError(
            "SNAPSHOT_UNREADABLE", f"快照文件无法解析：{exc}", details={"path": str(path)}
        ) from exc
    if not isinstance(payload, dict) or payload.get("snapshot_schema") != SNAPSHOT_SCHEMA:
        raise BackfillError(
            "SNAPSHOT_SCHEMA_UNSUPPORTED",
            f"快照结构版本不受支持（期望 {SNAPSHOT_SCHEMA}）",
            details={"path": str(path), "schema": payload.get("snapshot_schema")},
        )
    if payload.get("tool") != TOOL_NAME:
        raise BackfillError(
            "SNAPSHOT_TOOL_MISMATCH",
            "快照不是本工具生成的（tool 标识不符）",
            details={"path": str(path), "tool": payload.get("tool")},
        )
    for key in ("legacy_rows", "created", "profiles"):
        if key not in payload:
            raise BackfillError(
                "SNAPSHOT_INCOMPLETE",
                f"快照缺少必需字段 {key!r}",
                details={"path": str(path), "missing": key},
            )
    required = {
        "id", "profile_id", "kind", "path", "version", "sha256",
        "body", "status", "published_at", "created_by", "created_at",
    }
    for index, row in enumerate(payload["legacy_rows"]):
        if not isinstance(row, dict) or not required.issubset(row):
            raise BackfillError(
                "SNAPSHOT_INCOMPLETE",
                f"快照 legacy_rows[{index}] 缺列，无法逐列还原",
                details={
                    "path": str(path),
                    "row": index,
                    "missing": sorted(required - set(row)) if isinstance(row, dict) else "not-a-dict",
                },
            )
    return payload


def latest_snapshot(snapshot_dir: Path) -> Path:
    candidates = sorted(Path(snapshot_dir).glob("skill_backfill_*.snapshot.json"))
    if not candidates:
        raise BackfillError(
            "SNAPSHOT_NOT_FOUND",
            f"目录 {snapshot_dir} 下没有可用快照",
            details={"dir": str(snapshot_dir)},
        )
    return candidates[-1]


def write_report(path: Path, payload: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    return path


# ---------------------------------------------------------------------------
# 回退
# ---------------------------------------------------------------------------
def rollback(factory: sessionmaker[Session], snapshot: dict[str, Any], *, begin_write: bool = False) -> dict[str, Any]:
    """按快照完整还原 legacy 行并删除本次新建的技能/绑定（单事务，幂等）。

    fail-closed 五种情况（宁可不回退也不级联删别人的数据）：
    1. 本次新建的技能已有**不在快照里的**版本（后续发布）；
    2. 本次新建的技能/版本被**不在快照里的**绑定、依赖或配置快照引用；
    3. 快照之外的绑定仍 pinned 到本次新建的版本（MINOR-4，同 MAJOR-1 一族）；
    4. 还原时撞到同 ``(profile_id, kind, path, version)`` 但 ID 不同的行；
    5. 本次要还原 legacy SKILL 行的 Profile 上仍有**快照之外**的新模型绑定
       （MINOR-3：部分失败后重跑再回退旧快照会造出新旧模型混合态）。

    **删除顺序是硬约束**（W1-4 R1 MAJOR-1）：文件 → **绑定** → 版本 → 技能。
    0012 里 ``pinned_version_id … ON DELETE SET NULL`` 与
    ``CHECK (version_policy <> 'pinned' OR pinned_version_id IS NOT NULL)`` 组合起来
    意味着「先删版本」会把 pinned 绑定的 ``pinned_version_id`` 置 NULL 而撞 CHECK，
    抛未收敛的 ``IntegrityError``（``--binding-policy pinned`` 下回退不可用）。
    """
    from console.db.base import session_scope

    created = snapshot.get("created") or {}
    skill_ids = [item["id"] for item in created.get("skills", [])]
    version_ids = [item["id"] for item in created.get("versions", [])]
    file_ids = [item["id"] for item in created.get("files", [])]
    binding_ids = [item["id"] for item in created.get("bindings", [])]
    legacy_rows: list[dict[str, Any]] = list(snapshot.get("legacy_rows") or [])

    with session_scope(factory, write=begin_write) as db:
        _guard_rollback_safe(db, snapshot)
        _guard_rollback_no_mixed_state(db, snapshot)
        deleted_files = 0
        if file_ids:
            deleted_files = int(
                db.execute(delete(SkillFile).where(SkillFile.id.in_(file_ids))).rowcount or 0
            )
        # 绑定必须早于版本删除（见 docstring：先删版本会触发 SET NULL 撞 0012 CHECK）。
        deleted_bindings = 0
        if binding_ids:
            deleted_bindings = int(
                db.execute(
                    delete(SkillBinding).where(SkillBinding.id.in_(binding_ids))
                ).rowcount
                or 0
            )
        deleted_versions = 0
        if version_ids:
            deleted_versions = int(
                db.execute(delete(SkillVersion).where(SkillVersion.id.in_(version_ids))).rowcount or 0
            )
        deleted_skills = 0
        if skill_ids:
            deleted_skills = int(
                db.execute(delete(Skill).where(Skill.id.in_(skill_ids))).rowcount or 0
            )
        db.flush()

        restored = 0
        skipped = 0
        for row in legacy_rows:
            if db.get(ProfileArtifact, row["id"]) is not None:
                skipped += 1
                continue
            conflict = db.scalar(
                select(ProfileArtifact.id).where(
                    ProfileArtifact.profile_id == row["profile_id"],
                    ProfileArtifact.kind == row["kind"],
                    ProfileArtifact.path == row["path"],
                    ProfileArtifact.version == row["version"],
                )
            )
            if conflict is not None:
                raise BackfillError(
                    "ROLLBACK_ROW_CONFLICT",
                    f"还原 {row['path']} v{row['version']} 时撞到同键异 ID 的行 {conflict}，"
                    "整体回滚（不做部分还原）",
                    details={"artifact_id": row["id"], "conflicting_id": conflict},
                )
            db.add(
                ProfileArtifact(
                    id=row["id"],
                    profile_id=row["profile_id"],
                    kind=row["kind"],
                    path=row["path"],
                    version=int(row["version"]),
                    sha256=row["sha256"],
                    body=row["body"],
                    status=row["status"],
                    published_at=row["published_at"],
                    created_by=row["created_by"],
                    created_at=row["created_at"],
                )
            )
            restored += 1
        db.flush()

        # 还原校验：逐行回读，所有列必须与快照一致
        for row in legacy_rows:
            stored = db.get(ProfileArtifact, row["id"])
            if stored is None:  # pragma: no cover - 上面刚插入
                raise BackfillError(
                    "ROLLBACK_VERIFY_MISSING",
                    f"回退校验失败：legacy 行 {row['id']} 未还原",
                    details={"artifact_id": row["id"]},
                )
            if sha256_text(stored.body or "") != row["sha256"]:
                raise BackfillError(
                    "ROLLBACK_VERIFY_SHA",
                    f"回退校验失败：legacy 行 {row['path']} v{row['version']} 内容与快照不一致",
                    details={"artifact_id": row["id"]},
                )

    return {
        "mode": "rollback",
        "status": "restored",
        "snapshot_created_at": snapshot.get("created_at"),
        "legacy_rows_restored": restored,
        "legacy_rows_already_present": skipped,
        "skills_removed": deleted_skills,
        "versions_removed": deleted_versions,
        "files_removed": deleted_files,
        "bindings_removed": deleted_bindings,
    }


def _guard_rollback_safe(db: Session, snapshot: dict[str, Any]) -> None:
    """回退安全门禁：本次新建的行不得被快照之外的后续数据引用。"""
    created = snapshot.get("created") or {}
    skill_ids = [item["id"] for item in created.get("skills", [])]
    version_ids = [item["id"] for item in created.get("versions", [])]
    binding_ids = [item["id"] for item in created.get("bindings", [])]

    # ---- 版本级引用检查（MINOR-4 / W1-4 R1）--------------------------------
    # 必须**先于** ``if not skill_ids`` 的提前返回：本次只新建版本（存量技能补草稿、
    # 或同名同内容复用技能后补版本）时同样会删版本，若不检查就直撞
    # ``fa_skill_dependencies`` / ``fa_skill_bindings`` 的 FK RESTRICT（裸 IntegrityError）。
    if version_ids:
        pinned_query = select(SkillBinding.id).where(
            SkillBinding.pinned_version_id.in_(version_ids)
        )
        if binding_ids:
            pinned_query = pinned_query.where(SkillBinding.id.notin_(binding_ids))
        extra_pinned = db.scalars(pinned_query).all()
        if extra_pinned:
            # 快照之外的绑定仍 pinned 到这些版本：先删版本会把 pinned_version_id 置
            # NULL 并撞 0012 CHECK（MAJOR-1 同族），因此 fail-closed。
            raise BackfillError(
                "ROLLBACK_VERSION_BOUND",
                "本次回填新建的版本仍被快照之外的绑定 pinned 引用，拒绝回退"
                "（先解绑或改策略）",
                details={
                    "bindings": sorted(extra_pinned),
                    "version_ids": sorted(version_ids),
                },
            )
        dependencies = db.scalars(
            select(SkillDependency).where(SkillDependency.skill_version_id.in_(version_ids))
        ).all()
        if dependencies:
            raise BackfillError(
                "ROLLBACK_EXTRA_DEPENDENCIES",
                "本次回填新建的版本已有依赖数据，拒绝回退",
                details={"dependencies": [item.id for item in dependencies]},
            )
        snapshots = db.scalars(
            select(ConfigSkillSnapshot).where(
                ConfigSkillSnapshot.skill_version_id.in_(version_ids)
            )
        ).all()
        if snapshots:
            raise BackfillError(
                "ROLLBACK_VERSION_IN_USE",
                "本次回填新建的版本已被配置版本快照引用，拒绝回退（先回退相关配置版本）",
                details={
                    "config_versions": sorted({item.config_version_id for item in snapshots})
                },
            )

    if not skill_ids:
        # 没有新建技能 → 不会删技能，只剩版本/绑定清理，上面已做过版本级门禁
        return

    version_query = select(SkillVersion).where(SkillVersion.skill_id.in_(skill_ids))
    if version_ids:
        version_query = version_query.where(SkillVersion.id.notin_(version_ids))
    extra_versions = db.scalars(version_query).all()
    if extra_versions:
        raise BackfillError(
            "ROLLBACK_EXTRA_VERSIONS",
            "本次回填新建的技能已有后续版本，回退会丢数据，拒绝执行",
            details={
                "skill_ids": sorted(skill_ids),
                "extra_versions": [item.id for item in extra_versions],
            },
        )

    binding_query = select(SkillBinding).where(SkillBinding.skill_id.in_(skill_ids))
    if binding_ids:
        binding_query = binding_query.where(SkillBinding.id.notin_(binding_ids))
    extra_bindings = db.scalars(binding_query).all()
    if extra_bindings:
        raise BackfillError(
            "ROLLBACK_EXTRA_BINDINGS",
            "本次回填新建的技能已有快照之外的绑定，回退会改变使用面，拒绝执行",
            details={"bindings": [item.id for item in extra_bindings]},
        )

    referenced = db.scalars(
        select(SkillDependency).where(SkillDependency.depends_on_skill_id.in_(skill_ids))
    ).all()
    if referenced:
        raise BackfillError(
            "ROLLBACK_SKILL_REFERENCED",
            "本次回填新建的技能被依赖引用，拒绝回退",
            details={"dependencies": [item.id for item in referenced]},
        )


def _guard_rollback_no_mixed_state(db: Session, snapshot: dict[str, Any]) -> None:
    """MINOR-3（W1-4 R1）：回退到「新旧模型混合态」一律 fail-closed。

    触发场景（复审 p5_atomic 实测）：首次 apply 部分失败 → 重跑成功 → 再回退**旧
    快照**。旧快照只录得它自己那次运行创建的行，重跑新建的技能/版本/绑定会留下来，
    而 legacy 行被还原 —— 同一 Profile 同时存在 legacy ``kind='SKILL'`` 制品与新模型
    绑定（W2-2 解析器接入后即双份内容）。

    检测口径（按 Profile，不按技能名）：本次要还原 legacy SKILL 行的 Profile 上，
    是否还有**快照之外**的绑定。重跑可能复用同名技能，也可能走了 ``-p<slug>`` 后缀
    改名（复审实测两种都出现），所以按名字比对会漏 —— 只看「快照外绑定」才完整。
    快照内的绑定随后会被本函数之后的删除步骤清掉，因此它们不算混合态。
    """
    created = snapshot.get("created") or {}
    binding_ids = [item["id"] for item in created.get("bindings", [])]
    profiles_with_legacy: dict[str, list[str]] = {}
    for row in snapshot.get("legacy_rows") or []:
        if row.get("kind") != "SKILL":
            continue
        profiles_with_legacy.setdefault(row["profile_id"], []).append(
            f"{row['path']} v{row['version']}"
        )
    for profile_id, paths in sorted(profiles_with_legacy.items()):
        query = (
            select(SkillBinding.id, SkillBinding.skill_id)
            .where(SkillBinding.profile_id == profile_id)
        )
        if binding_ids:
            query = query.where(SkillBinding.id.notin_(binding_ids))
        leftovers = db.execute(query).all()
        if not leftovers:
            continue
        skill_names = sorted(
            db.scalars(
                select(Skill.name).where(
                    Skill.id.in_([item.skill_id for item in leftovers])
                )
            ).all()
        )
        raise BackfillError(
            "ROLLBACK_MIXED_STATE",
            f"Profile {profile_id} 上仍有快照之外的新模型绑定"
            f"（{', '.join(sorted(item.id for item in leftovers))}），"
            f"而本次要还原它 {len(paths)} 条 legacy SKILL 行 —— 回退会造出"
            "新旧模型混合态；请先回退最后一次 apply 的快照",
            details={
                "profile_id": profile_id,
                "bindings": sorted(item.id for item in leftovers),
                "skills": skill_names,
                "legacy_paths": sorted(paths),
            },
        )


# ---------------------------------------------------------------------------
# 兼容别名（02 §8 设计名 ``scripts/import_legacy_skills.py`` 复用同一实现）
# ---------------------------------------------------------------------------
__all__ = [
    "BINDING_POLICIES",
    "BackfillError",
    "BackfillPlan",
    "DEFAULT_BINDING_PRIORITY",
    "ProfilePlan",
    "SNAPSHOT_SCHEMA",
    "TOOL_NAME",
    "apply_plan",
    "build_plan",
    "content_kind",
    "default_snapshot_dir",
    "latest_snapshot",
    "manifest_sha256",
    "read_snapshot",
    "rollback",
    "snapshot_file_stem",
    "utc_now",
    "write_report",
    "write_snapshot",
]
