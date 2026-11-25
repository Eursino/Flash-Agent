"""v1.1 W2-1b：技能依赖（``fa_skill_dependencies``）服务 + 风险传递。

设计依据 ``docs/design/v1.1/02_skill_model.md``：

- §4.1：``fa_skill_dependencies(skill_version_id, depends_on_skill_id, version_constraint,
  optional)``，``version_constraint`` 形如 ``exact:<n>`` / ``>=:<n>``；
- §4.2 不变量 7（发布必须强制）：依赖必须指向**已发布**版本、满足版本约束、**无环**；
  被依赖技能的风险级别不得低于自身（``privileged`` 传递）——即「依赖了 privileged
  技能，自己也必须是 privileged」；
- §4.2 不变量 10：写操作审计到 ``skill*`` 主体、before/after 显式（路由层负责）。

依赖挂在**技能版本**上（草稿可改，已发布版本不可变）；发布时
:func:`assert_version_dependencies_publishable` 由 ``skill_service.publish_version``
调用，缺失/不满足/环/风险低估一律 fail-closed（会话按错误码收敛，不静默放行）。

``optional=1`` 的依赖在目标缺失或不满足约束时**不阻塞发布**（设计 §4.2 末与 §12 K3），
但格式非法/自依赖/重复/成环仍然拒绝——这些是声明本身的错误，不是目标状态问题。
"""

from __future__ import annotations

import re
import uuid
from typing import Any, Iterable, NoReturn

from sqlalchemy import select
from sqlalchemy.orm import Session

from console.api.errors import ApiError
from console.db.models import Skill, SkillDependency, SkillVersion

#: 版本约束白名单（``exact:<n>`` / ``>=:<n>``）。
CONSTRAINT_RE = re.compile(r"^(exact|>=):([0-9]+)$")

#: 风险级别偏序（越高越危险；privileged 传递）。
RISK_ORDER: dict[str, int] = {"read_only": 0, "business_write": 1, "privileged": 2}

#: 依赖图最大遍历深度（防御脏数据造成的超长链；环检测本身有 visited 集合）。
_MAX_GRAPH_DEPTH = 64

__all__ = [
    "CONSTRAINT_RE",
    "RISK_ORDER",
    "assert_version_dependencies_publishable",
    "effective_risk_level",
    "list_dependencies",
    "parse_constraint",
    "replace_dependencies",
    "satisfying_version",
]


def _now() -> str:
    from console.services.skill_service import utc_now

    return utc_now()


def _fail(status_code: int, code: str, message: str, **details: Any) -> NoReturn:
    raise ApiError(status_code, code, message, details=details or None)


def parse_constraint(value: Any) -> tuple[str, int]:
    """解析版本约束；非法格式 → ``400 SKILL_DEPENDENCY_CONSTRAINT_INVALID``。"""
    raw = str(value or "").strip()
    match = CONSTRAINT_RE.match(raw)
    if match is None:
        _fail(
            400,
            "SKILL_DEPENDENCY_CONSTRAINT_INVALID",
            "版本约束必须是 exact:<n> 或 >=:<n>（n 为正整数）",
            version_constraint=raw,
        )
    return match.group(1), int(match.group(2))


def satisfying_version(
    db: Session, depends_on_skill_id: str, version_constraint: str
) -> SkillVersion | None:
    """满足约束的**最新已发布**版本；没有则 ``None``（草稿/下架版本永不算满足）。"""
    kind, number = parse_constraint(version_constraint)
    query = select(SkillVersion).where(
        SkillVersion.skill_id == depends_on_skill_id,
        SkillVersion.status == "published",
    )
    if kind == "exact":
        query = query.where(SkillVersion.version == number)
    else:
        query = query.where(SkillVersion.version >= number)
    return db.scalar(query.order_by(SkillVersion.version.desc()).limit(1))


def _current_version(db: Session, skill_id: str) -> SkillVersion | None:
    """该技能的「当前版本」：优先最新已发布，其次最新任意版本（风险传递用）。"""
    published = db.scalar(
        select(SkillVersion)
        .where(SkillVersion.skill_id == skill_id, SkillVersion.status == "published")
        .order_by(SkillVersion.version.desc())
        .limit(1)
    )
    if published is not None:
        return published
    return db.scalar(
        select(SkillVersion)
        .where(SkillVersion.skill_id == skill_id)
        .order_by(SkillVersion.version.desc())
        .limit(1)
    )


def _latest_version(db: Session, skill_id: str) -> SkillVersion | None:
    """该技能**编号最大**的版本（不论状态）——环检测用「最新声明的依赖图」。

    环检测必须看到草稿上刚声明、尚未发布的依赖边（``_current_version`` 会优先取
    已发布版本而漏掉草稿边），否则「A 草稿 → B、B 草稿 → A」这种真实环检测不到。
    """
    return db.scalar(
        select(SkillVersion)
        .where(SkillVersion.skill_id == skill_id)
        .order_by(SkillVersion.version.desc())
        .limit(1)
    )


def _dependency_rows(db: Session, skill_version_id: str) -> list[SkillDependency]:
    return list(
        db.scalars(
            select(SkillDependency)
            .where(SkillDependency.skill_version_id == skill_version_id)
            .order_by(SkillDependency.depends_on_skill_id)
        ).all()
    )


def _target_ids(db: Session, skill_version_id: str) -> set[str]:
    return {row.depends_on_skill_id for row in _dependency_rows(db, skill_version_id)}


def effective_risk_level(db: Session, skill: Skill, *, _seen: set[str] | None = None) -> str:
    """技能的有效风险级别 = ``max(自身, 依赖传递后的最大风险)``。

    ``privileged`` 沿依赖链向上传递（设计 §4.2 不变量 7）；``_seen`` 防环造成递归爆炸
    （环由 :func:`_assert_no_cycle` 单独拒绝，这里按「已访问 = 不再下钻」收敛）。
    """
    seen = set(_seen or ())
    if skill.id in seen:
        return skill.risk_level
    seen.add(skill.id)
    level = skill.risk_level if skill.risk_level in RISK_ORDER else "read_only"
    version = _current_version(db, skill.id)
    if version is None or len(seen) >= _MAX_GRAPH_DEPTH:
        return level
    for target_id in sorted(_target_ids(db, version.id)):
        target = db.get(Skill, target_id)
        if target is None:
            continue
        target_level = effective_risk_level(db, target, _seen=seen)
        if RISK_ORDER.get(target_level, 0) > RISK_ORDER.get(level, 0):
            level = target_level
    return level


def _assert_no_cycle(
    db: Session, skill: Skill, proposed_targets: Iterable[str]
) -> None:
    """依赖图无环校验（从每个待新增依赖出发，能走回自身即环）。

    使用「其他技能已落库的依赖边 + 本次提议边」；走到 ``skill`` 立即失败，
    因此提议边无需先入库也能判定。
    """
    stack: list[tuple[str, int]] = [(target, 0) for target in proposed_targets]
    visited: set[str] = set()
    while stack:
        current, depth = stack.pop()
        if current == skill.id:
            _fail(
                400,
                "SKILL_DEPENDENCY_CYCLE",
                f"依赖成环：技能「{skill.name}」的依赖链回到自身",
                skill_id=skill.id,
                slug=skill.name,
            )
        if current in visited or depth >= _MAX_GRAPH_DEPTH:
            continue
        visited.add(current)
        version = _latest_version(db, current)
        if version is None:
            continue
        stack.extend((target, depth + 1) for target in _target_ids(db, version.id))


def _dependency_payload(
    db: Session, row: SkillDependency, *, target: Skill | None = None
) -> dict[str, Any]:
    target = target if target is not None else db.get(Skill, row.depends_on_skill_id)
    resolved: SkillVersion | None = None
    if target is not None:
        try:
            resolved = satisfying_version(db, row.depends_on_skill_id, row.version_constraint)
        except ApiError:
            # 历史脏数据里的非法约束：GET 不炸，按「不满足」呈现（发布期会 fail-closed）
            resolved = None
    return {
        "depends_on_skill_id": row.depends_on_skill_id,
        "depends_on_skill_name": target.name if target is not None else "",
        "version_constraint": row.version_constraint,
        "optional": bool(row.optional),
        "resolved_version": int(resolved.version) if resolved is not None else None,
        "resolved_version_id": resolved.id if resolved is not None else None,
        "satisfied": resolved is not None,
        "risk_level": target.risk_level if target is not None else "read_only",
        "effective_risk_level": (
            effective_risk_level(db, target) if target is not None else "read_only"
        ),
    }


def _version_or_404(db: Session, skill_id: str, version: int | None) -> SkillVersion:
    if version is None:
        row = _current_version(db, skill_id)
        if row is None:
            _fail(
                404,
                "SKILL_VERSION_NOT_FOUND",
                "技能还没有任何版本，无法声明依赖",
                skill_id=skill_id,
            )
        return row
    row = db.scalar(
        select(SkillVersion).where(
            SkillVersion.skill_id == skill_id, SkillVersion.version == int(version)
        )
    )
    if row is None:
        _fail(
            404,
            "SKILL_VERSION_NOT_FOUND",
            "技能版本不存在",
            skill_id=skill_id,
            version=int(version),
        )
    return row


def list_dependencies(
    db: Session, skill: Skill, *, version: int | None = None
) -> dict[str, Any]:
    """``GET /skills/{id}/dependencies``：某版本（默认当前版本）的依赖声明。"""
    row = _version_or_404(db, skill.id, version)
    dependencies = [_dependency_payload(db, item) for item in _dependency_rows(db, row.id)]
    level = skill.risk_level if skill.risk_level in RISK_ORDER else "read_only"
    for item in dependencies:
        if RISK_ORDER.get(item["effective_risk_level"], 0) > RISK_ORDER.get(level, 0):
            level = item["effective_risk_level"]
    return {
        "skill_id": skill.id,
        "slug": skill.name,
        "version": int(row.version),
        "version_id": row.id,
        "version_status": row.status,
        "effective_risk_level": level,
        "dependencies": dependencies,
    }


def _normalize_dependencies(
    db: Session, skill: Skill, items: Iterable[dict[str, Any]]
) -> list[dict[str, Any]]:
    """载荷归一化：目标存在性 / 自依赖 / 重复 / 约束格式 / 非可选依赖可满足性。"""
    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in items:
        target_id = str(raw.get("depends_on_skill_id") or "").strip()
        if not target_id:
            _fail(400, "SKILL_DEPENDENCY_TARGET_REQUIRED", "depends_on_skill_id 不能为空")
        if target_id == skill.id:
            _fail(
                400,
                "SKILL_DEPENDENCY_SELF",
                "技能不能依赖自身",
                skill_id=skill.id,
                slug=skill.name,
            )
        if target_id in seen:
            _fail(
                400,
                "SKILL_DEPENDENCY_DUPLICATE",
                "同一版本内重复声明同一依赖（(skill_version_id, depends_on_skill_id) 唯一）",
                depends_on_skill_id=target_id,
            )
        seen.add(target_id)
        target = db.get(Skill, target_id)
        if target is None:
            _fail(
                404,
                "SKILL_NOT_FOUND",
                "被依赖的技能不存在",
                skill_id=skill.id,
                depends_on_skill_id=target_id,
            )
        constraint = str(raw.get("version_constraint") or "").strip()
        parse_constraint(constraint)
        optional = bool(raw.get("optional", False))
        if not optional and satisfying_version(db, target_id, constraint) is None:
            _fail(
                400,
                "SKILL_DEPENDENCY_UNSATISFIED",
                f"依赖「{target.name}」没有满足 {constraint} 的已发布版本"
                "（非可选依赖必须可满足）",
                depends_on_skill_id=target_id,
                version_constraint=constraint,
            )
        normalized.append(
            {
                "depends_on_skill_id": target_id,
                "version_constraint": constraint,
                "optional": 1 if optional else 0,
            }
        )
    return normalized


def _assert_risk_not_understated(
    db: Session, skill: Skill, normalized: Iterable[dict[str, Any]], *, status_code: int
) -> None:
    """风险传递：依赖的有效风险高于自身声明 → 拒绝（先 PATCH 提升 risk_level）。"""
    own = RISK_ORDER.get(skill.risk_level, 0)
    for item in normalized:
        target = db.get(Skill, item["depends_on_skill_id"])
        if target is None:
            continue
        target_level = effective_risk_level(db, target)
        if RISK_ORDER.get(target_level, 0) > own:
            _fail(
                status_code,
                "SKILL_RISK_UNDERSTATED",
                f"技能「{skill.name}」依赖了风险级别更高的技能「{target.name}」"
                f"（{target_level}），自身 risk_level 必须先提升到 {target_level}",
                skill_id=skill.id,
                depends_on_skill_id=target.id,
                depends_on_skill=target.name,
                risk_level=skill.risk_level,
                required_risk_level=target_level,
            )


def replace_dependencies(
    db: Session,
    skill: Skill,
    version: int,
    items: Iterable[dict[str, Any]],
) -> dict[str, Any]:
    """``PUT /skills/{id}/versions/{version}/dependencies``：替换草稿版本的依赖声明。

    已发布版本不可变（``409 SKILL_VERSION_IMMUTABLE``）——要改依赖请新建版本。
    """
    row = _version_or_404(db, skill.id, version)
    if row.status != "draft":
        _fail(
            409,
            "SKILL_VERSION_IMMUTABLE",
            f"版本 v{row.version} 状态为 {row.status}，依赖声明只能在草稿上修改"
            "（已发布版本不可变，请新建版本）",
            skill_id=skill.id,
            version=row.version,
            status=row.status,
        )
    if skill.status == "archived":
        _fail(
            409,
            "SKILL_ARCHIVED",
            f"技能「{skill.name}」已归档，不能修改依赖",
            skill_id=skill.id,
            slug=skill.name,
        )
    normalized = _normalize_dependencies(db, skill, items)
    _assert_no_cycle(db, skill, [item["depends_on_skill_id"] for item in normalized])
    _assert_risk_not_understated(db, skill, normalized, status_code=409)
    db.query(SkillDependency).filter(SkillDependency.skill_version_id == row.id).delete(
        synchronize_session=False
    )
    for item in normalized:
        db.add(
            SkillDependency(
                id=str(uuid.uuid4()),
                skill_version_id=row.id,
                depends_on_skill_id=item["depends_on_skill_id"],
                version_constraint=item["version_constraint"],
                optional=item["optional"],
            )
        )
    from console.services.skill_service import utc_now

    skill.updated_at = utc_now()
    db.add(skill)
    db.flush()
    return list_dependencies(db, skill, version=int(row.version))


def assert_version_dependencies_publishable(
    db: Session, skill: Skill, version: SkillVersion
) -> list[dict[str, Any]]:
    """发布期依赖复核（设计 §4.2 不变量 7）；返回解析后的依赖清单供审计/诊断。

    非可选依赖必须命中已发布且满足约束的版本；依赖成环拒绝；依赖有效风险高于自身
    风险级别 → ``SKILL_RISK_UNDERSTATED``。``optional=1`` 的「目标缺失/不满足」不阻塞。
    """
    rows = _dependency_rows(db, version.id)
    resolved: list[dict[str, Any]] = []
    for row in rows:
        target = db.get(Skill, row.depends_on_skill_id)
        if target is None:
            if row.optional:
                continue
            _fail(
                409,
                "SKILL_DEPENDENCY_TARGET_MISSING",
                "依赖的技能不存在（非可选依赖禁止发布）",
                skill_id=skill.id,
                version=version.version,
                depends_on_skill_id=row.depends_on_skill_id,
            )
        try:
            hit = satisfying_version(db, row.depends_on_skill_id, row.version_constraint)
        except ApiError as exc:
            _fail(
                409,
                "SKILL_DEPENDENCY_CONSTRAINT_INVALID",
                f"依赖「{target.name}」的版本约束非法：{exc.message}",
                skill_id=skill.id,
                version=version.version,
                depends_on_skill_id=row.depends_on_skill_id,
                version_constraint=row.version_constraint,
            )
        if hit is None:
            if row.optional:
                continue
            _fail(
                409,
                "SKILL_DEPENDENCY_UNSATISFIED",
                f"依赖「{target.name}」没有满足 {row.version_constraint} 的已发布版本，禁止发布",
                skill_id=skill.id,
                version=version.version,
                depends_on_skill_id=row.depends_on_skill_id,
                version_constraint=row.version_constraint,
            )
        resolved.append(
            {
                "depends_on_skill_id": target.id,
                "depends_on_skill": target.name,
                "version_constraint": row.version_constraint,
                "optional": bool(row.optional),
                "resolved_version": int(hit.version),
                "resolved_version_id": hit.id,
            }
        )
    try:
        _assert_no_cycle(db, skill, [row.depends_on_skill_id for row in rows])
    except ApiError as exc:
        _fail(
            409,
            "SKILL_DEPENDENCY_CYCLE",
            f"依赖成环，禁止发布：{exc.message}",
            skill_id=skill.id,
            version=version.version,
        )
    _assert_risk_not_understated(
        db,
        skill,
        [{"depends_on_skill_id": row.depends_on_skill_id} for row in rows],
        status_code=409,
    )
    return resolved
