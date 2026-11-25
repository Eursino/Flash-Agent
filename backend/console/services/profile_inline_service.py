"""Profile 内联下发（人类指令 t_e8b3677c 第 2 点）。

**方案（人类选定）**：Profile 不另开下发通道，而是**在 Console 发布配置版本时**把该
profile 下**已发布**的 ``SOUL.md`` / ``AGENTS.md`` / ``skills/*/SKILL.md`` 内联进
``body.profile``，manifest 记 ``path + sha256 + version``。于是：

- 制品来源永远是 profile_service 的**已发布版本**（草稿绝不入线上配置）；
- 配置版本 body 自带 profile 内容 → Runtime 启动/收敛时随配置一起缓存；
- 配置回滚（desired 指回旧版本）→ profile 随之回滚，内联在旧版本 body 里天然成立。

写入侧约束（本模块负责，全部返回明确 4xx）：

===================  ==========================================  ==========================
情况                 行为                                        错误码
===================  ==========================================  ==========================
无 ``profile`` 键    body 原样返回（该版本不注入 profile）        -
引用 ``profile_id``  解析 profile → 内联已发布制品               ``PROFILE_NOT_FOUND``
引用 ``slug``        同上（按 slug 解析）                        ``PROFILE_NOT_FOUND``
手写 ``documents``   拒绝：内联内容只能由发布期按已发布制品生成    ``PROFILE_INLINE_MANUAL``
该 profile 无已发布制品  拒绝：否则「发布成功但人设没生效」是静默故障  ``PROFILE_NO_PUBLISHED_ARTIFACT``
拼装超 65536 字符    拒绝：明确错误与实测字符数                   ``PROFILE_PROMPT_TOO_LONG``
制品 sha256 与 body 不符  拒绝：数据完整性守卫                       ``PROFILE_ARTIFACT_SHA_MISMATCH``
===================  ==========================================  ==========================
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session

from console.api.errors import ApiError
from console.db.models import Profile, ProfileArtifact
from console.services import resource_service, skill_binding_service
from shared.protocols.config_schema import (
    MAX_PROFILE_DOCUMENTS,
    MAX_PROFILE_SKILL_FILES,
    PROFILE_INLINE_KINDS,
)
from shared.protocols.profile_prompt import (
    PROFILE_PROMPT_MAX_CHARS,
    ProfilePromptError,
    assemble_documents,
    assembled_sha256,
    build_system_prompt,
    document_sha256,
    is_skill_prompt_path,
    prompt_order_key,
)
from shared.protocols.skill_artifacts import (
    is_allowed_skill_script,
    is_skill_asset_path,
    validate_skill_file_body,
    validate_skill_file_path,
)


def _prompt_kind(kind: str, path: str | None) -> bool:
    """参与 system_prompt 的制品：SOUL / AGENTS / skills/*/SKILL.md（USER/MEMORY 不注入）。"""
    if kind in {"SOUL", "AGENTS"}:
        return True
    if kind == "SKILL":
        return is_skill_prompt_path(path)
    return False


def _published_order(artifact: ProfileArtifact) -> tuple[str, int]:
    published_at = artifact.published_at or ""
    version = artifact.version or 0
    return published_at, version


def effective_published_artifacts(
    db: Session, profile_id: str
) -> list[ProfileArtifact]:
    """``(kind, path)`` 维度上当前**生效**的已发布制品（发布期内联的唯一来源）。"""
    rows = resource_service.list_artifacts(
        db, profile_id=profile_id, latest_only=False, published_only=True
    )
    best: dict[tuple[str, str], ProfileArtifact] = {}
    for row in rows:
        if not _prompt_kind(row.kind, row.path):
            continue
        key = (row.kind, row.path)
        current = best.get(key)
        if current is None or _published_order(row) > _published_order(current):
            best[key] = row
    return [best[key] for key in sorted(best)]


def effective_published_skill_files(
    db: Session, profile_id: str
) -> list[ProfileArtifact]:
    """``path`` 维度上当前生效的**技能组成文件**（脚本等，t_a7e0a397）。

    只收 ``SKILL`` 制品里 ``skills/<name>/…``（非 SKILL.md）且扩展名在白名单内的文件；
    这些文件**不进 system_prompt**，而是随配置版本内联后由 Runtime 物化到工作区。
    """
    rows = resource_service.list_artifacts(
        db, profile_id=profile_id, latest_only=False, published_only=True
    )
    best: dict[str, ProfileArtifact] = {}
    for row in rows:
        if row.kind != "SKILL" or not is_skill_asset_path(row.path):
            continue
        if not is_allowed_skill_script(row.path):
            continue
        current = best.get(row.path)
        if current is None or _published_order(row) > _published_order(current):
            best[row.path] = row
    return [best[path] for path in sorted(best)]


def _inline_skill_files(db: Session, profile: Profile) -> list[dict[str, Any]]:
    """把已发布技能组成文件内联进 ``body.profile.skill_files``（逐条校验 + sha 核验）。"""
    rows = effective_published_skill_files(db, profile.id)
    if len(rows) > MAX_PROFILE_SKILL_FILES:
        raise ApiError(
            400,
            "PROFILE_TOO_MANY_SKILL_FILES",
            f"Profile 已发布技能文件 {len(rows)} 条超过上限 {MAX_PROFILE_SKILL_FILES}",
            details={"profile_id": profile.id, "count": len(rows)},
        )
    items: list[dict[str, Any]] = []
    for row in rows:
        try:
            path = validate_skill_file_path(row.path)
            body_text = validate_skill_file_body(path, row.body or "")
        except ValueError as exc:
            raise ApiError(
                400,
                "PROFILE_SKILL_FILE_INVALID",
                f"技能文件 {row.path} v{row.version} 不合法：{exc}",
                details={"artifact_id": row.id, "path": row.path},
            ) from exc
        digest = document_sha256(body_text)
        if row.sha256 and row.sha256 != digest:
            raise ApiError(
                409,
                "PROFILE_SKILL_FILE_SHA_MISMATCH",
                f"技能文件 {row.path} v{row.version} 的 sha256 与内容不符，拒绝内联"
                "（请重新发布该制品）",
                details={
                    "artifact_id": row.id,
                    "stored_sha256": row.sha256,
                    "computed_sha256": digest,
                },
            )
        items.append(
            {
                "path": path,
                "version": int(row.version or 0),
                "sha256": digest,
                "body": body_text,
            }
        )
    return items


def _resolve_profile(db: Session, reference: dict[str, Any]) -> Profile:
    profile_id = str(reference.get("profile_id") or "").strip()
    slug = str(reference.get("slug") or "").strip()
    profile: Profile | None = None
    if profile_id:
        profile = db.get(Profile, profile_id)
    elif slug:
        from sqlalchemy import select

        profile = db.scalar(select(Profile).where(Profile.slug == slug))
    if profile is None:
        raise ApiError(
            404,
            "PROFILE_NOT_FOUND",
            "配置 body.profile 引用的 Profile 不存在",
            details={"profile_id": profile_id or None, "slug": slug or None},
        )
    return profile


def inline_profile_for_publish(
    db: Session, body: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """把 ``body.profile`` 的**引用**解析成发布用的完整内联内容。

    返回 ``(新 body, profile 内联结果)``；没有 profile 键时原样返回 ``(body, None)``
    （返回的是浅拷贝，调用方可以安全落库）。

    W2-2：返回值与历史调用方保持兼容；需要 per-skill manifest（快照 / privileged ack）
    的发布路径请用 :func:`resolve_inline_for_publish`。
    """
    result = resolve_inline_for_publish(db, body)
    return result.body, result.inlined


@dataclass(frozen=True)
class PublishInline:
    """发布期内联结果（线协议 body + Console 侧技能解析元数据）。

    ``skills`` / ``resolved_at`` **不进线协议**（ADR-002：``body.profile`` 顶层与
    profile 段零变更），只供 ``fa_config_skill_snapshots`` 与 privileged ack 使用。
    """

    body: dict[str, Any]
    inlined: dict[str, Any] | None
    skills: tuple[dict[str, Any], ...] = ()
    resolved_at: str | None = None

    @property
    def privileged_skills(self) -> tuple[dict[str, Any], ...]:
        return tuple(item for item in self.skills if item.get("privileged"))


def resolve_inline_for_publish(db: Session, body: dict[str, Any]) -> PublishInline:
    """发布期内联：SOUL/AGENTS（已发布制品）+ 挂载 Skills（绑定解析）汇聚。

    技能段（``documents[]`` 里 ``kind='SKILL'`` / ``skill_files[]`` / 技能 manifest）
    **一律以 ``skill_binding_service`` 的解析结果为准**（02 §5.3「唯一解析点」）：

    - ``follow_published`` 取该技能最新 ``published`` 版本；``pinned`` 取指定版本；
    - 无 published 版本 / 归档 / 禁用 / 版本下架 / 完整性校验失败 → fail-closed
      抛明确错误码（``SKILL_NO_PUBLISHED_VERSION`` 等），绝不静默降级；
    - 线协议与 v1.0 完全一致：只在既有 ``documents[] / skill_files[] / manifest[]``
      里追加 ``skills/<slug>/...`` 条目（ADR-002，Runtime 1.0 可直接消费）。

    过渡说明（W2-3 删除）：legacy ``kind='SKILL'`` 制品在**没有绑定解析结果**时仍按原
    逻辑内联（保证回填前的存量 Profile 可发布）；一旦绑定解析出技能，技能段一律以解析
    结果为准，legacy SKILL 文档不叠加（``merge_inlined_profile`` 的既有契约）。
    """
    candidate = body.get("profile")
    if candidate is None:
        return PublishInline(body=body, inlined=None)
    if not isinstance(candidate, dict):
        raise ApiError(400, "PROFILE_REFERENCE_INVALID", "body.profile 必须是对象")
    if not candidate:
        return PublishInline(body=body, inlined=None)

    has_reference = bool(
        str(candidate.get("profile_id") or "").strip()
        or str(candidate.get("slug") or "").strip()
    )
    if not has_reference:
        # 手写 documents/manifest 一律拒绝：线上配置只能来自已发布制品，
        # 否则「草稿未发布却已生效」会绕过 Profile 编辑器的发布语义。
        raise ApiError(
            400,
            "PROFILE_INLINE_MANUAL",
            "body.profile 只能引用 profile_id / slug；内联内容由发布期按已发布制品生成，"
            "不接受手写 documents/manifest",
        )

    profile = _resolve_profile(db, candidate)
    artifacts = effective_published_artifacts(db, profile.id)
    # 绑定解析（唯一解析点）：只读、fail-closed；校验期也会走到这里，把「技能没发布
    # 版本 / pinned 版本已下架」在发布前暴露成可读错误。
    resolved = skill_binding_service.resolve_profile_skills(db, profile)
    if not artifacts and not resolved.documents:
        raise ApiError(
            400,
            "PROFILE_NO_PUBLISHED_ARTIFACT",
            f"Profile「{profile.name}」没有任何已发布的 SOUL/AGENTS/Skills，"
            "发布后不会生效于对话；请先在 Profile 编辑器发布制品或挂载已发布技能",
            details={"profile_id": profile.id, "slug": profile.slug},
        )
    if len(artifacts) > MAX_PROFILE_DOCUMENTS:
        raise ApiError(
            400,
            "PROFILE_TOO_MANY_DOCUMENTS",
            f"Profile 已发布制品 {len(artifacts)} 条超过上限 {MAX_PROFILE_DOCUMENTS}",
            details={"profile_id": profile.id, "count": len(artifacts)},
        )

    documents: list[dict[str, Any]] = []
    manifest: list[dict[str, Any]] = []
    for artifact in artifacts:
        body_text = artifact.body or ""
        digest = document_sha256(body_text)
        if artifact.sha256 and artifact.sha256 != digest:
            # 数据完整性守卫：manifest 里记的 sha256 必须与逐字内容一致（可核验可审计）。
            raise ApiError(
                409,
                "PROFILE_ARTIFACT_SHA_MISMATCH",
                f"制品 {artifact.kind}:{artifact.path} v{artifact.version} 的 sha256 "
                "与内容不符，拒绝内联（请重新发布该制品）",
                details={
                    "artifact_id": artifact.id,
                    "stored_sha256": artifact.sha256,
                    "computed_sha256": digest,
                },
            )
        kind = artifact.kind if artifact.kind in PROFILE_INLINE_KINDS else ""
        documents.append(
            {
                "kind": kind,
                "path": artifact.path,
                "version": int(artifact.version or 0),
                "sha256": digest,
                "body": body_text,
            }
        )
        manifest.append(
            {
                "kind": kind,
                "path": artifact.path,
                "version": int(artifact.version or 0),
                "sha256": digest,
            }
        )

    documents.sort(key=prompt_order_key)
    manifest.sort(key=prompt_order_key)
    # t_a7e0a397：技能组成文件（脚本等）——只参与落盘，不进 system_prompt。
    skill_files = _inline_skill_files(db, profile)
    inlined: dict[str, Any] = {
        "profile_id": profile.id,
        "profile_slug": profile.slug,
        "profile_name": profile.name,
        "manifest": manifest,
        "documents": documents,
        "skill_files": skill_files,
        "assembled_sha256": assembled_sha256({"documents": documents}),
        "prompt_chars": len(assemble_documents({"documents": documents})),
        "prompt_limit": PROFILE_PROMPT_MAX_CHARS,
    }
    skills: tuple[dict[str, Any], ...] = ()
    resolved_at: str | None = None
    if resolved.documents:
        # 技能段以绑定解析结果为准（legacy SKILL 文档/文件被替换，不叠加）。
        inlined = skill_binding_service.merge_inlined_profile(inlined, resolved)
        skills = resolved.skills
        resolved_at = resolved.resolved_at
    # 发布校验期拒绝超长（第 5 点）：用该版本自己的 provider 段算自述行，逐字拼一次。
    provider = body.get("provider") if isinstance(body.get("provider"), dict) else {}
    try:
        build_system_prompt(inlined, provider=provider)
    except ProfilePromptError as exc:
        raise ApiError(400, exc.code, exc.message, details=exc.details) from exc

    updated = dict(body)
    updated["profile"] = inlined
    return PublishInline(
        body=updated, inlined=inlined, skills=tuple(skills), resolved_at=resolved_at
    )


def profile_prompt_preview(
    db: Session, body: dict[str, Any]
) -> tuple[str | None, str | None]:
    """给校验/诊断用：返回 ``(拼装结果, 错误文案)``，不抛异常（供 ``/validate`` 聚合）。"""
    try:
        _, inlined = inline_profile_for_publish(db, body)
    except ApiError as exc:
        return None, exc.message
    if inlined is None:
        return None, None
    provider = body.get("provider") if isinstance(body.get("provider"), dict) else {}
    try:
        return build_system_prompt(inlined, provider=provider), None
    except ProfilePromptError as exc:
        return None, exc.message
