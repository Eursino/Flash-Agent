"""v1.1 W2-3 测试工具：legacy 行构造 + v1.0 内联期望值。

W2-3（裁决 D3）之后生产代码**没有** legacy ``kind='SKILL'`` 的读分支，因此黄金对照
用例不能再调用 ``profile_inline_service`` 取「回填前 legacy 内联」，只能由本模块按
v1.0 语义（``02_skill_model.md`` §2.3 / §5.4）从 DB 行**手工构造期望值**：

- ``documents[]``：``(kind, path)`` 维度最新 published 的 SOUL/AGENTS/``skills/*/SKILL.md``，
  按 ``prompt_order_key`` 排序（SOUL → AGENTS → SKILL，同类按 path 升序）；
- ``skill_files[]``：``skills/<name>/...`` 非 SKILL.md、扩展名白名单内的最新 published 行，
  按 path 升序（与 ``skill_binding_service`` 同口径）。

同时提供新模型侧的最小种子函数（技能/版本/挂载），供原本用 legacy 写入表达
「技能参与发布」的用例迁移。
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from console.db.models import Profile, ProfileArtifact
from console.services import resource_service, skill_mount_service, skill_service
from shared.protocols.profile_prompt import document_sha256, prompt_order_key
from shared.protocols.skill_artifacts import (
    SKILL_FILE_NAME,
    is_allowed_skill_script,
    is_skill_asset_path,
    is_skill_prompt_path,
    sha256_text,
)


def seed_legacy_artifact(
    db: Session,
    profile: Profile,
    *,
    kind: str,
    path: str,
    body: str,
    status: str = "published",
) -> ProfileArtifact:
    """显式构造 legacy 行（导入/回填工具与黄金用例专用豁免点）。"""
    return resource_service.create_artifact(
        db,
        profile=profile,
        kind=kind,
        path=path,
        body=body,
        created_by=None,
        status=status,
        allow_legacy_skill=True,
    )


def _published_order(row: ProfileArtifact) -> tuple[str, int]:
    return (row.published_at or "", row.version or 0)


def legacy_inline_expectation(db: Session, profile_id: str) -> dict[str, Any]:
    """v1.0 语义的「回填前 legacy 内联」期望值（只读，纯构造）。"""
    rows = resource_service.list_artifacts(
        db, profile_id=profile_id, latest_only=False, published_only=True
    )
    documents: dict[tuple[str, str], ProfileArtifact] = {}
    skill_files: dict[str, ProfileArtifact] = {}
    for row in rows:
        if row.kind in {"SOUL", "AGENTS"} or (
            row.kind == "SKILL" and is_skill_prompt_path(row.path)
        ):
            key = (row.kind, row.path)
            current = documents.get(key)
            if current is None or _published_order(row) > _published_order(current):
                documents[key] = row
        elif (
            row.kind == "SKILL"
            and is_skill_asset_path(row.path)
            and is_allowed_skill_script(row.path)
        ):
            current = skill_files.get(row.path)
            if current is None or _published_order(row) > _published_order(current):
                skill_files[row.path] = row

    docs: list[dict[str, Any]] = []
    manifest: list[dict[str, Any]] = []
    for key in sorted(documents):
        row = documents[key]
        digest = document_sha256(row.body or "")
        docs.append(
            {
                "kind": row.kind,
                "path": row.path,
                "version": int(row.version or 0),
                "sha256": digest,
                "body": row.body or "",
            }
        )
        manifest.append(
            {"kind": row.kind, "path": row.path, "version": int(row.version or 0),
             "sha256": digest}
        )
    docs.sort(key=prompt_order_key)
    manifest.sort(key=prompt_order_key)
    files = [
        {
            "path": row.path,
            "version": int(row.version or 0),
            "sha256": document_sha256(row.body or ""),
            "body": row.body or "",
        }
        for row in (skill_files[path] for path in sorted(skill_files))
    ]
    return {"documents": docs, "manifest": manifest, "skill_files": files}


def make_skill(
    db: Session,
    name: str,
    *,
    skill_md: str | None = None,
    files: dict[str, str] | None = None,
    risk_level: str = "read_only",
    publish: bool = True,
):
    """建技能 + v1 版本（默认发布）。``files`` 为 ``rel_path -> body``（不含 SKILL.md）。"""
    skill = skill_service.create_skill(
        db, name=name, display_name=name, risk_level=risk_level
    )
    version = skill_service.create_version(
        db,
        skill,
        skill_md=skill_md or f"# {name}\n\n技能正文。\n",
        files=[{"rel_path": rel, "body": text} for rel, text in (files or {}).items()],
    )
    if publish:
        skill_service.publish_version(db, skill, version.version)
    return skill, version


def mount_skills(db: Session, profile_id: str, skills: list[Any]) -> None:
    """把技能按给定顺序挂到 Profile（顺序即绑定 sort_order）。"""
    from console.db.models import Skill as SkillModel

    items = []
    for entry in skills:
        skill = entry[0] if isinstance(entry, tuple) else entry
        assert isinstance(skill, SkillModel)
        items.append({"skill_id": skill.id, "version_mode": "latest"})
    skill_mount_service.replace_profile_skills(db, profile_id, items)


__all__ = [
    "SKILL_FILE_NAME",
    "legacy_inline_expectation",
    "make_skill",
    "mount_skills",
    "seed_legacy_artifact",
    "sha256_text",
]
