"""Profile 技能绑定 → 内联解析（v1.1 W1-3）。

设计来源：``docs/design/v1.1/02_skill_model.md`` §5.2 / §5.3（版本策略 + 配置发布唯一
解析点）与 §8.2（黄金对照）。

本模块是**只读解析**：给定一个 profile 的启用绑定，产出与 v1.0 线协议**完全一致**的
``documents[] + skill_files[] + manifest[]``（ADR-002：技能独立化不下发新字段），外加
per-skill manifest（``skill_id / slug / version / sha256``）。它**不写库**；发布路径
（``profile_inline_service.resolve_inline_for_publish`` → ``config_service.publish_version``，
v1.1 W2-2）只消费这里的解析结果，快照 / ack 由 ``config_service`` 落库。

解析口径（逐条对齐 02 §5.3）：

=============================  =====================================================
情况                            行为 / 错误码
=============================  =====================================================
绑定排序                         ``(priority ASC, skill.name ASC)``；``enabled=0`` 忽略
``follow_published``            该 Skill **最新** ``published`` 版本（按 version 降序）
无任何 published 版本            fail-closed：``SKILL_NO_PUBLISHED_VERSION``
``pinned`` + 版本仍是 published  用该版本；固化为具体 ``version_id``
``pinned`` + 版本 ``draft``      fail-closed：``SKILL_VERSION_NOT_PUBLISHED``
``pinned`` + 版本 ``revoked``    fail-closed：``SKILL_VERSION_REVOKED``
固定版本不存在/不属于该技能        fail-closed：``SKILL_VERSION_NOT_FOUND``
技能 ``archived``                fail-closed：``SKILL_ARCHIVED``（设计 §5.1 不可再绑定）
版本缺 ``SKILL.md``              fail-closed：``SKILL_ENTRY_MISSING``
文件 sha256 与正文不符            fail-closed：``SKILL_FILE_SHA_MISMATCH``（完整性守卫）
``manifest_sha256`` 重算不符      fail-closed：``SKILL_MANIFEST_SHA_MISMATCH``
路径重复                         fail-closed：``SKILL_PATH_CONFLICT``
文档 / 技能文件超限               fail-closed：``PROFILE_TOO_MANY_DOCUMENTS`` /
                                 ``PROFILE_TOO_MANY_SKILL_FILES``
=============================  =====================================================

技能文件只发 ``skills/<name>/<rel_path>`` 中**v1.0 线协议允许的脚本**（扩展名白名单），
与 v1.0 legacy 内联的 ``skill_files[]`` 口径一致 —— 这是「回填前后
``documents[] / skill_files[]`` 逐 sha256 相等」的前提（黄金对照用例；v1.1 W2-3 起
legacy SKILL 内联分支已删除，黄金期望值只由测试侧构造）。

``merge_inlined_profile`` 是配套的纯函数：把解析结果合并进已有内联 profile（SOUL/AGENTS
保持逐字不动），供 W2-2 接入发布路径与黄金对照测试使用。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, NoReturn

from sqlalchemy import select
from sqlalchemy.orm import Session

from console.api.errors import ApiError
from console.db.models import Profile, Skill, SkillBinding, SkillFile, SkillVersion
from console.services.skill_backfill_service import manifest_sha256 as compute_manifest_sha256
from shared.protocols.config_schema import MAX_PROFILE_DOCUMENTS, MAX_PROFILE_SKILL_FILES
from shared.protocols.profile_prompt import (
    PROFILE_PROMPT_MAX_CHARS,
    assemble_documents,
    assembled_sha256,
    prompt_order_key,
)
from shared.protocols.skill_artifacts import (
    SKILL_DIR_NAME,
    SKILL_FILE_NAME,
    SkillPathError,
    is_allowed_skill_script,
    sha256_text,
    validate_skill_file_body,
    validate_skill_file_path,
)

#: ``follow_published`` 但该技能没有任何已发布版本（fail-closed，绝不下发草稿）。
SKILL_NO_PUBLISHED_VERSION = "SKILL_NO_PUBLISHED_VERSION"
#: ``pinned`` 指向的版本仍是草稿（未发布）。
SKILL_VERSION_NOT_PUBLISHED = "SKILL_VERSION_NOT_PUBLISHED"
#: ``pinned`` 指向的版本已下架。
SKILL_VERSION_REVOKED = "SKILL_VERSION_REVOKED"
#: ``pinned_version_id`` 不存在或不属于该技能。
SKILL_VERSION_NOT_FOUND = "SKILL_VERSION_NOT_FOUND"
#: 技能已归档，不可再被解析（设计 §5.1）。
SKILL_ARCHIVED = "SKILL_ARCHIVED"
#: 版本文件集缺少 ``SKILL.md`` 入口文档。
SKILL_ENTRY_MISSING = "SKILL_ENTRY_MISSING"
#: 版本文件集为空。
SKILL_VERSION_NO_FILES = "SKILL_VERSION_NO_FILES"
#: 版本文件 sha256 与正文不符（数据完整性守卫，不静默「修正」）。
SKILL_FILE_SHA_MISMATCH = "SKILL_FILE_SHA_MISMATCH"
#: 文件路径/内容不合法（路径穿越、空内容、超 256KB 等）。
SKILL_FILE_INVALID = "SKILL_FILE_INVALID"
#: ``manifest_sha256`` 重算与库里记录不一致。
SKILL_MANIFEST_SHA_MISMATCH = "SKILL_MANIFEST_SHA_MISMATCH"
#: 解析后的工作区路径重复。
SKILL_PATH_CONFLICT = "SKILL_PATH_CONFLICT"
#: 绑定策略非法（DDL 已兜底，这里防御历史脏数据/手工改库）。
SKILL_BINDING_POLICY_INVALID = "SKILL_BINDING_POLICY_INVALID"

__all__ = [
    "ProfileSkillInline",
    "ResolvedSkill",
    "SKILL_ARCHIVED",
    "SKILL_BINDING_POLICY_INVALID",
    "SKILL_ENTRY_MISSING",
    "SKILL_FILE_INVALID",
    "SKILL_FILE_SHA_MISMATCH",
    "SKILL_MANIFEST_SHA_MISMATCH",
    "SKILL_NO_PUBLISHED_VERSION",
    "SKILL_PATH_CONFLICT",
    "SKILL_VERSION_NO_FILES",
    "SKILL_VERSION_NOT_FOUND",
    "SKILL_VERSION_NOT_PUBLISHED",
    "SKILL_VERSION_REVOKED",
    "latest_published_version",
    "merge_inlined_profile",
    "resolve_binding",
    "resolve_binding_version",
    "resolve_profile_skills",
    "skill_wire_path",
]


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _fail(status_code: int, code: str, message: str, **details: Any) -> NoReturn:
    raise ApiError(status_code, code, message, details=details or None)


def skill_wire_path(skill_name: str, rel_path: str) -> str:
    """``skills/<name>/<rel_path>`` —— 与 legacy 下发给 Runtime 的路径口径一致。"""
    return f"{SKILL_DIR_NAME}/{skill_name}/{rel_path}"


def latest_published_version(db: Session, skill_id: str) -> SkillVersion | None:
    """该技能最新已发布版本（``version`` 最大者）；没有则 ``None``。"""
    return db.scalar(
        select(SkillVersion)
        .where(
            SkillVersion.skill_id == skill_id,
            SkillVersion.status == "published",
        )
        .order_by(SkillVersion.version.desc())
        .limit(1)
    )


def _load_skill(db: Session, skill_id: str) -> Skill:
    skill = db.get(Skill, skill_id)
    if skill is None:  # pragma: no cover - FK RESTRICT 兜底
        _fail(404, "SKILL_NOT_FOUND", "绑定引用的技能不存在", skill_id=skill_id)
    return skill


def resolve_binding_version(db: Session, binding: SkillBinding) -> SkillVersion:
    """按绑定策略解析出**具体**技能版本（fail-closed）。"""
    policy = str(binding.version_policy or "").strip()
    if policy == "pinned":
        version = (
            db.get(SkillVersion, binding.pinned_version_id)
            if binding.pinned_version_id
            else None
        )
        if version is None or version.skill_id != binding.skill_id:
            _fail(
                409,
                SKILL_VERSION_NOT_FOUND,
                f"绑定 {binding.id} 固定的技能版本不存在或不属于该技能",
                binding_id=binding.id,
                skill_id=binding.skill_id,
                pinned_version_id=binding.pinned_version_id,
            )
        if version.status == "published":
            return version
        if version.status == "revoked":
            _fail(
                409,
                SKILL_VERSION_REVOKED,
                f"绑定固定的技能版本 v{version.version} 已下架（revoked），拒绝发布",
                binding_id=binding.id,
                skill_id=binding.skill_id,
                version=version.version,
                version_id=version.id,
            )
        _fail(
            409,
            SKILL_VERSION_NOT_PUBLISHED,
            f"绑定固定的技能版本 v{version.version} 不是已发布版本（status={version.status}）",
            binding_id=binding.id,
            skill_id=binding.skill_id,
            version=version.version,
            version_id=version.id,
            status=version.status,
        )
    if policy != "follow_published":
        _fail(
            409,
            SKILL_BINDING_POLICY_INVALID,
            f"未知的绑定策略 {policy!r}（只支持 pinned / follow_published）",
            binding_id=binding.id,
            skill_id=binding.skill_id,
            version_policy=policy,
        )
    version = latest_published_version(db, binding.skill_id)
    if version is None:
        _fail(
            409,
            SKILL_NO_PUBLISHED_VERSION,
            "绑定策略 follow_published 但该技能没有任何已发布版本，拒绝发布"
            "（不会下发草稿内容）",
            binding_id=binding.id,
            skill_id=binding.skill_id,
        )
    return version


@dataclass(frozen=True)
class ResolvedSkill:
    """一个绑定解析后的技能：入口文档 + 脚本文件 + 版本固化信息。"""

    skill_id: str
    slug: str
    skill_version_id: str
    version: int
    version_policy: str
    priority: int
    manifest_sha256: str
    document: dict[str, Any]
    files: tuple[dict[str, Any], ...]
    #: ``fa_skills.risk_level``（read_only / business_write / privileged）
    risk_level: str = "read_only"
    #: 该版本下发了脚本文件（``.py/.sh/.js/.mjs``）——按设计 §4.2 不变量 6，
    #: 含脚本的技能发布时必须是 ``privileged``；这里仍按实际文件再判一次，
    #: 让「发布确认」不依赖单一列的取值（历史/回填数据也安全）。
    has_scripts: bool = False

    @property
    def privileged(self) -> bool:
        """是否需要发布确认（privileged ack）。"""
        return self.risk_level == "privileged" or self.has_scripts

    def summary(self) -> dict[str, Any]:
        """per-skill manifest（``skill_id / slug / version / sha256``）。"""
        return {
            "skill_id": self.skill_id,
            "slug": self.slug,
            "version": self.version,
            "version_id": self.skill_version_id,
            "manifest_sha256": self.manifest_sha256,
            "version_policy": self.version_policy,
            "priority": self.priority,
            "path": self.document["path"],
            "sha256": self.document["sha256"],
            "file_count": len(self.files),
            "risk_level": self.risk_level,
            "privileged": self.privileged,
        }


def _resolved_files(skill: Skill, version: SkillVersion, rows: list[SkillFile]) -> tuple[
    dict[str, Any], tuple[dict[str, Any], ...]
]:
    """把版本文件集转成线协议条目（入口文档 + 脚本）。

    - 入口 ``SKILL.md`` → ``documents[]``（``kind='SKILL'``）；
    - 白名单脚本 → ``skill_files[]``（与 legacy 口径一致，非脚本附件不下发）；
    - 逐条重算 sha256 并与存储值比对（数据完整性守卫）。
    """
    document: dict[str, Any] | None = None
    files: list[dict[str, Any]] = []
    for row in rows:
        wire_path = skill_wire_path(skill.name, row.rel_path)
        try:
            normalized = validate_skill_file_path(wire_path)
            body_text = validate_skill_file_body(normalized, row.body or "")
        except SkillPathError as exc:
            _fail(
                409,
                SKILL_FILE_INVALID,
                f"技能「{skill.name}」v{version.version} 的文件 {row.rel_path} 不合法：{exc}",
                skill_id=skill.id,
                slug=skill.name,
                version=version.version,
                rel_path=row.rel_path,
            )
        digest = sha256_text(body_text)
        if row.sha256 and row.sha256 != digest:
            _fail(
                409,
                SKILL_FILE_SHA_MISMATCH,
                f"技能「{skill.name}」v{version.version} 的文件 {row.rel_path} "
                "sha256 与内容不符，拒绝内联（请重新发布该版本）",
                skill_id=skill.id,
                slug=skill.name,
                version=version.version,
                rel_path=row.rel_path,
                stored_sha256=row.sha256,
                computed_sha256=digest,
            )
        if row.rel_path == SKILL_FILE_NAME:
            document = {
                "kind": "SKILL",
                "path": normalized,
                "version": int(version.version),
                "sha256": digest,
                "body": body_text,
            }
        elif is_allowed_skill_script(normalized):
            files.append(
                {
                    "path": normalized,
                    "version": int(version.version),
                    "sha256": digest,
                    "body": body_text,
                }
            )
    if document is None:
        _fail(
            409,
            SKILL_ENTRY_MISSING,
            f"技能「{skill.name}」v{version.version} 缺少入口文档 {SKILL_FILE_NAME}，拒绝发布",
            skill_id=skill.id,
            slug=skill.name,
            version=version.version,
        )
    files.sort(key=lambda item: item["path"])
    return document, tuple(files)


def resolve_binding(
    db: Session, binding: SkillBinding, *, skill: Skill | None = None
) -> ResolvedSkill:
    """解析单个绑定（读 DB，不写库）；任何不确定情况 fail-closed。"""
    skill = skill if skill is not None else _load_skill(db, binding.skill_id)
    if skill.status == "archived":
        _fail(
            409,
            SKILL_ARCHIVED,
            f"技能「{skill.name}」已归档，不可被 Profile 绑定解析",
            profile_id=binding.profile_id,
            binding_id=binding.id,
            skill_id=skill.id,
            slug=skill.name,
        )
    version = resolve_binding_version(db, binding)
    rows = list(
        db.scalars(
            select(SkillFile)
            .where(SkillFile.skill_version_id == version.id)
            .order_by(SkillFile.rel_path.asc())
        ).all()
    )
    if not rows:
        _fail(
            409,
            SKILL_VERSION_NO_FILES,
            f"技能「{skill.name}」v{version.version} 没有文件集，拒绝发布",
            skill_id=skill.id,
            slug=skill.name,
            version=version.version,
        )
    # MINOR-1（W1-4 R1）：``_resolved_files`` 每次调用都要对全部文件重算 sha256 并做
    # 路径白名单校验，因此只解析一次（旧实现连调两次、第二次覆盖第一次，2× 开销）。
    # 保持「先逐文件 sha 校验、再 manifest 校验」的顺序：逐文件错误码更精确。
    document, files = _resolved_files(skill, version, rows)
    computed = compute_manifest_sha256(
        (row.rel_path, row.sha256 or sha256_text(row.body or "")) for row in rows
    )
    if version.manifest_sha256 and version.manifest_sha256 != computed:
        _fail(
            409,
            SKILL_MANIFEST_SHA_MISMATCH,
            f"技能「{skill.name}」v{version.version} 的 manifest_sha256 与文件集不符，"
            "拒绝发布（版本不可变性被破坏）",
            skill_id=skill.id,
            slug=skill.name,
            version=version.version,
            stored_manifest_sha256=version.manifest_sha256,
            computed_manifest_sha256=computed,
        )
    return ResolvedSkill(
        skill_id=skill.id,
        slug=skill.name,
        skill_version_id=version.id,
        version=int(version.version),
        version_policy=str(binding.version_policy or ""),
        priority=int(binding.priority or 0),
        manifest_sha256=computed,
        document=document,
        files=files,
        risk_level=str(skill.risk_level or "read_only"),
        has_scripts=any(is_allowed_skill_script(item["path"]) for item in files),
    )


@dataclass(frozen=True)
class ProfileSkillInline:
    """一个 Profile 的绑定解析结果（线协议片段 + per-skill manifest）。"""

    profile_id: str
    profile_slug: str
    documents: tuple[dict[str, Any], ...]
    skill_files: tuple[dict[str, Any], ...]
    manifest: tuple[dict[str, Any], ...]
    skills: tuple[dict[str, Any], ...]
    resolved_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile_id": self.profile_id,
            "profile_slug": self.profile_slug,
            "documents": [dict(item) for item in self.documents],
            "skill_files": [dict(item) for item in self.skill_files],
            "manifest": [dict(item) for item in self.manifest],
            "skills": [dict(item) for item in self.skills],
            "resolved_at": self.resolved_at,
        }


def _load_profile(db: Session, profile_id: str | Profile) -> Profile:
    """按 **profile_id** 载入 Profile（``Profile`` 对象直接透传）。

    MINOR-5（W1-4 R1）：形参口径显式是 ``profile_id`` —— slug 不做回退推断，
    传 slug 一律 ``404 PROFILE_NOT_FOUND``（避免「ID 不存在」与「slug 写错」在
    同一条静默成功路径上混淆）。
    """
    if isinstance(profile_id, Profile):
        return profile_id
    row = db.get(Profile, profile_id)
    if row is None:
        _fail(
            404,
            "PROFILE_NOT_FOUND",
            "Profile 不存在（形参是 profile_id，不接受 slug）",
            profile_id=profile_id,
        )
    return row


def resolve_profile_skills(
    db: Session, profile_id: str | Profile
) -> ProfileSkillInline:
    """解析一个 Profile 的**启用**绑定，产出内联片段（只读，不写库）。

    形参 ``profile_id`` 是 **profile_id**（也可传 ``Profile`` 对象），不是 slug
    （MINOR-5 / W1-4 R1，文档见 ``docs/design/v1.1/02_skill_model.md`` §5.3）。
    """
    profile_row = _load_profile(db, profile_id)
    bindings = db.execute(
        select(SkillBinding, Skill)
        .join(Skill, Skill.id == SkillBinding.skill_id)
        .where(
            SkillBinding.profile_id == profile_row.id,
            SkillBinding.enabled == 1,
        )
        .order_by(SkillBinding.priority.asc(), Skill.name.asc())
    ).all()

    documents: list[dict[str, Any]] = []
    skill_files: list[dict[str, Any]] = []
    manifest: list[dict[str, Any]] = []
    skills: list[dict[str, Any]] = []
    seen_paths: dict[str, str] = {}
    for binding, skill in bindings:
        resolved = resolve_binding(db, binding, skill=skill)
        paths = [resolved.document["path"], *(item["path"] for item in resolved.files)]
        for path in paths:
            owner = seen_paths.get(path)
            if owner is not None:
                _fail(
                    409,
                    SKILL_PATH_CONFLICT,
                    f"Profile「{profile_row.slug}」解析后的工作区路径重复：{path}"
                    f"（已由技能 {owner} 占用，冲突技能 {resolved.slug}）",
                    profile_id=profile_row.id,
                    path=path,
                    existing_skill=owner,
                    skill=resolved.slug,
                )
            seen_paths[path] = resolved.slug
        documents.append(resolved.document)
        skill_files.extend(resolved.files)
        summary = resolved.summary()
        skills.append(summary)
        manifest.append(
            {
                "kind": "SKILL",
                "path": resolved.document["path"],
                "version": resolved.version,
                "sha256": resolved.document["sha256"],
            }
        )

    if len(documents) > MAX_PROFILE_DOCUMENTS:
        _fail(
            400,
            "PROFILE_TOO_MANY_DOCUMENTS",
            f"Profile「{profile_row.slug}」绑定解析出 {len(documents)} 篇技能文档，"
            f"超过上限 {MAX_PROFILE_DOCUMENTS}",
            profile_id=profile_row.id,
            count=len(documents),
        )
    if len(skill_files) > MAX_PROFILE_SKILL_FILES:
        _fail(
            400,
            "PROFILE_TOO_MANY_SKILL_FILES",
            f"Profile「{profile_row.slug}」绑定解析出 {len(skill_files)} 个技能文件，"
            f"超过上限 {MAX_PROFILE_SKILL_FILES}",
            profile_id=profile_row.id,
            count=len(skill_files),
        )

    documents.sort(key=prompt_order_key)
    manifest.sort(key=prompt_order_key)
    skill_files.sort(key=lambda item: item["path"])
    return ProfileSkillInline(
        profile_id=profile_row.id,
        profile_slug=profile_row.slug,
        documents=tuple(documents),
        skill_files=tuple(skill_files),
        manifest=tuple(manifest),
        skills=tuple(skills),
        resolved_at=_now(),
    )


def merge_inlined_profile(
    inlined: dict[str, Any], resolved: ProfileSkillInline
) -> dict[str, Any]:
    """把绑定解析结果合并进已有内联 profile（纯函数，不改入参）。

    - 只保留入参里的 **非 SKILL** 文档（SOUL/AGENTS 逐字、相对顺序不变）与对应 manifest；
    - 技能文档/技能文件/技能 manifest 一律以 ``resolved`` 为准（唯一解析点，不叠加 legacy）；
    - 重算 ``assembled_sha256`` / ``prompt_chars``，超 65536 字符 fail-closed。

    W2-2 接入发布路径时直接用它；本卡只提供函数，不改 ``profile_inline_service`` 行为。
    """
    base_documents = [
        dict(item)
        for item in (inlined.get("documents") or [])
        if isinstance(item, dict) and item.get("kind") != "SKILL"
    ]
    base_manifest = [
        dict(item)
        for item in (inlined.get("manifest") or [])
        if isinstance(item, dict) and item.get("kind") != "SKILL"
    ]
    documents = [*base_documents, *(dict(item) for item in resolved.documents)]
    manifest = [*base_manifest, *(dict(item) for item in resolved.manifest)]
    if len(documents) > MAX_PROFILE_DOCUMENTS:
        _fail(
            400,
            "PROFILE_TOO_MANY_DOCUMENTS",
            f"Profile「{resolved.profile_slug}」合并后 {len(documents)} 篇文档，"
            f"超过上限 {MAX_PROFILE_DOCUMENTS}",
            profile_id=resolved.profile_id,
            count=len(documents),
        )
    documents.sort(key=prompt_order_key)
    manifest.sort(key=prompt_order_key)
    merged = dict(inlined)
    merged["documents"] = documents
    merged["manifest"] = manifest
    merged["skill_files"] = [dict(item) for item in resolved.skill_files]
    merged["assembled_sha256"] = assembled_sha256({"documents": documents})
    prompt_chars = len(assemble_documents({"documents": documents}))
    merged["prompt_chars"] = prompt_chars
    merged["prompt_limit"] = PROFILE_PROMPT_MAX_CHARS
    if prompt_chars > PROFILE_PROMPT_MAX_CHARS:
        _fail(
            400,
            "PROFILE_PROMPT_TOO_LONG",
            f"Profile「{resolved.profile_slug}」合并后 {prompt_chars} 字符，"
            f"超过 system_prompt 上限 {PROFILE_PROMPT_MAX_CHARS}",
            profile_id=resolved.profile_id,
            chars=prompt_chars,
            limit=PROFILE_PROMPT_MAX_CHARS,
        )
    return merged
