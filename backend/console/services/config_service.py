"""配置中心基础：模板 / 版本 / 校验 / 发布（CFG-001~007 的服务端骨架）。"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from jsonschema import Draft202012Validator
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from console.api.errors import ApiError
from console.db.models import (
    ConfigAssignment,
    ConfigTemplate,
    ConfigVersion,
    Runtime,
    RuntimeGroupMember,
)
from shared.protocols import config_merge
from shared.protocols.config_schema import (
    CONFIG_SCHEMA_VERSION,
    RUNTIME_CONFIG_SCHEMA,
    default_runtime_config,
)
from shared.protocols.roles import SCOPE_RUNTIME, SCOPE_RUNTIME_GROUP, VALID_SCOPE_TYPES


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def canonical_json(body: dict[str, Any]) -> str:
    return json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def body_sha256(body: dict[str, Any]) -> str:
    return hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class ValidationOutcome:
    valid: bool
    errors: list[str]


def validate_config_body(body: dict[str, Any], *, partial: bool = True) -> ValidationOutcome:
    """校验配置。

    - ``partial=True``（模板/版本层）：允许只写要覆盖的字段，类型与取值范围仍然校验，
      这样三级继承才有意义；
    - ``partial=False``（有效配置）：必须满足完整 Schema（含必填项），用于下发前检查。
    """
    schema = _partial_schema(RUNTIME_CONFIG_SCHEMA) if partial else RUNTIME_CONFIG_SCHEMA
    validator = Draft202012Validator(schema)
    errors = [
        f"{'/'.join(str(part) for part in error.absolute_path) or '<root>'}: {error.message}"
        for error in sorted(validator.iter_errors(body), key=lambda e: list(e.absolute_path))
    ]
    return ValidationOutcome(valid=not errors, errors=errors)


def _partial_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """递归去掉 required，保留类型/枚举/范围约束（用于单层模板校验）。"""
    result = dict(schema)
    result.pop("required", None)
    properties = result.get("properties")
    if isinstance(properties, dict):
        result["properties"] = {key: _partial_schema(value) for key, value in properties.items()}
    items = result.get("items")
    if isinstance(items, dict):
        result["items"] = _partial_schema(items)
    return result


def validate_effective_config(db: Session, runtime_id: str) -> ValidationOutcome:
    return validate_config_body(effective_config(db, runtime_id), partial=False)


def create_template(
    db: Session,
    *,
    name: str,
    scope_type: str,
    scope_id: str,
    body: dict[str, Any],
    created_by: str | None,
) -> ConfigTemplate:
    if scope_type not in VALID_SCOPE_TYPES:
        raise ApiError(400, "INVALID_SCOPE", "scope_type 非法")
    if scope_type != "global" and not scope_id:
        raise ApiError(400, "INVALID_SCOPE", "非全局模板必须指定 scope_id")
    duplicate = db.scalar(
        select(ConfigTemplate).where(
            ConfigTemplate.name == name,
            ConfigTemplate.scope_type == scope_type,
            ConfigTemplate.scope_id == scope_id,
        )
    )
    if duplicate is not None:
        raise ApiError(409, "TEMPLATE_EXISTS", "同名同范围的模板已存在")
    now = utc_now()
    template = ConfigTemplate(
        id=str(uuid.uuid4()),
        name=name,
        scope_type=scope_type,
        scope_id=scope_id,
        schema_version=CONFIG_SCHEMA_VERSION,
        body_json=canonical_json(body),
        created_by=created_by,
        created_at=now,
        updated_at=now,
    )
    db.add(template)
    db.flush()
    return template


def create_version(
    db: Session,
    *,
    template_id: str,
    body: dict[str, Any],
    change_summary: str,
    created_by: str | None,
) -> ConfigVersion:
    template = db.get(ConfigTemplate, template_id)
    if template is None:
        raise ApiError(404, "TEMPLATE_NOT_FOUND", "配置模板不存在")
    next_no = (
        db.scalar(
            select(func.max(ConfigVersion.version_no)).where(
                ConfigVersion.template_id == template_id
            )
        )
        or 0
    ) + 1
    version = ConfigVersion(
        id=str(uuid.uuid4()),
        template_id=template_id,
        version_no=next_no,
        status="draft",
        schema_version=CONFIG_SCHEMA_VERSION,
        body_json=canonical_json(body),
        body_sha256=body_sha256(body),
        change_summary=change_summary[:500],
        created_by=created_by,
        created_at=utc_now(),
    )
    db.add(version)
    db.flush()
    return version


def update_version(
    db: Session,
    *,
    version_id: str,
    body: dict[str, Any] | None,
    change_summary: str | None,
    if_match: str | None,
) -> ConfigVersion:
    """草稿编辑（M-08 / 需求 §7.2「配置并发编辑用 If-Match/版本字段防丢失更新」）。

    - 只有 ``draft`` 可改：已校验/已发布的版本必须走"新建版本"而不是原地改写，
      否则已下发到设备的 sha 会与库内内容对不上；
    - ``If-Match`` 必填（缺失 → 428），值为上一版的 ``etag``（=``body_sha256``），
      不匹配 → 409 ``ETAG_MISMATCH``，避免两个编辑者互相覆盖；
    - 编辑后 sha 变化，版本回到 ``draft``（若原本是 validated 也已被上面拒绝）。
    """
    version = db.get(ConfigVersion, version_id)
    if version is None:
        raise ApiError(404, "VERSION_NOT_FOUND", "配置版本不存在")
    if version.status != "draft":
        raise ApiError(
            409,
            "VERSION_STATE_INVALID",
            f"当前状态 {version.status} 不可编辑；请新建版本",
        )
    if not if_match or not if_match.strip():
        raise ApiError(
            428,
            "PRECONDITION_REQUIRED",
            "编辑配置草稿必须携带 If-Match（上一版 etag）",
            details={"etag": version.body_sha256},
        )
    expected = if_match.strip().strip('"')
    if expected != "*" and expected != version.body_sha256:
        raise ApiError(
            409,
            "ETAG_MISMATCH",
            "配置草稿已被其他编辑者修改，请重新拉取后再提交",
            details={"current_etag": version.body_sha256, "if_match": expected},
        )
    if body is None and change_summary is None:
        raise ApiError(400, "EMPTY_PATCH", "PATCH 至少要包含 body 或 change_summary 之一")
    if body is not None:
        if not isinstance(body, dict):
            raise ApiError(400, "INVALID_BODY", "body 必须是对象")
        version.body_json = canonical_json(body)
        version.body_sha256 = body_sha256(body)
        version.schema_version = CONFIG_SCHEMA_VERSION
    if change_summary is not None:
        version.change_summary = change_summary[:500]
    db.add(version)
    db.flush()
    return version


def validate_version(db: Session, version_id: str) -> ValidationOutcome:
    version = db.get(ConfigVersion, version_id)
    if version is None:
        raise ApiError(404, "VERSION_NOT_FOUND", "配置版本不存在")
    if version.status not in {"draft", "validated"}:
        raise ApiError(409, "VERSION_STATE_INVALID", f"当前状态 {version.status} 不可校验")
    outcome = validate_config_body(json.loads(version.body_json))
    if outcome.valid:
        version.status = "validated"
        db.add(version)
        db.flush()
    return outcome


_SCOPE_RANK = {"global": 0, "runtime_group": 1, "runtime": 2}


def highest_published_scope_rank(db: Session, runtime_id: str) -> int:
    """Runtime 当前已发布模板的最高层级（0 global / 1 group / 2 runtime）。"""
    buckets = runtime_scope_templates(db, runtime_id)
    rank = 0
    for scope_type in ("global", "runtime_group", "runtime"):
        if any(_latest_published(db, template) for template in buckets[scope_type]):
            rank = _SCOPE_RANK[scope_type]
    return rank


def publish_version(
    db: Session, *, version_id: str, publisher_id: str
) -> tuple[ConfigVersion, list[str]]:
    """发布已校验版本，并把 desired 指向该版本的 Runtime 收敛标记为 pending。

    返回 (版本, 受影响的 runtime_id 列表)。实际下发由 WSS/Operation 通道完成（M2）。
    """
    version = db.get(ConfigVersion, version_id)
    if version is None:
        raise ApiError(404, "VERSION_NOT_FOUND", "配置版本不存在")
    if version.status != "validated":
        raise ApiError(409, "VERSION_NOT_VALIDATED", "只有已验证版本可以发布")
    version.status = "published"
    version.published_at = utc_now()
    db.add(version)

    affected: list[str] = []
    template = db.get(ConfigTemplate, version.template_id)
    if template is not None:
        scope = (template.scope_type, template.scope_id)
        publish_rank = _SCOPE_RANK.get(template.scope_type, 0)
        for runtime in db.scalars(select(Runtime)).all():
            if not _template_applies(db, runtime.id, scope):
                continue
            # 更高层级的模板已发布时，低层发布不覆盖其 desired（三级继承优先级）
            if highest_published_scope_rank(db, runtime.id) > publish_rank:
                continue
            runtime.desired_version_id = version.id
            runtime.updated_at = utc_now()
            db.add(runtime)
            assignment = ensure_assignment(db, runtime.id)
            assignment.desired_version_id = version.id
            if runtime.applied_version_id != version.id:
                assignment.reconcile_status = "pending"
            assignment.last_error_code = None
            assignment.updated_at = utc_now()
            db.add(assignment)
            affected.append(runtime.id)
    db.flush()
    return version, affected


def _template_applies(db: Session, runtime_id: str, scope: tuple[str, str]) -> bool:
    if scope[0] == "global":
        return True
    if scope[0] == SCOPE_RUNTIME:
        return runtime_id == scope[1]
    if scope[0] == SCOPE_RUNTIME_GROUP:
        from console.db.models import RuntimeGroupMember

        return (
            db.scalar(
                select(RuntimeGroupMember.group_id).where(
                    RuntimeGroupMember.runtime_id == runtime_id,
                    RuntimeGroupMember.group_id == scope[1],
                )
            )
            is not None
        )
    return False


def diff_versions(db: Session, left_id: str, right_id: str) -> dict[str, Any]:
    left, right = db.get(ConfigVersion, left_id), db.get(ConfigVersion, right_id)
    if left is None or right is None:
        raise ApiError(404, "VERSION_NOT_FOUND", "配置版本不存在")
    return {"left": left.id, "right": right.id, "changes": _flat_diff(
        json.loads(left.body_json), json.loads(right.body_json)
    )}


def _flat_diff(left: Any, right: Any, prefix: str = "") -> dict[str, Any]:
    changes: dict[str, Any] = {}
    if isinstance(left, dict) and isinstance(right, dict):
        for key in sorted(set(left) | set(right)):
            path = f"{prefix}.{key}" if prefix else key
            if key not in left:
                changes[path] = {"before": None, "after": right[key]}
            elif key not in right:
                changes[path] = {"before": left[key], "after": None}
            elif left[key] != right[key]:
                changes.update(_flat_diff(left[key], right[key], path))
        return changes
    if left != right:
        changes[prefix or "<root>"] = {"before": left, "after": right}
    return changes


def version_payload(version: ConfigVersion, *, include_body: bool = True) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": version.id,
        "template_id": version.template_id,
        "version_no": version.version_no,
        "status": version_lifecycle(version),
        "schema_version": version.schema_version,
        "body_sha256": version.body_sha256,
        # M-08：etag == body_sha256（内容变则变），配合 If-Match 防丢失更新。
        "etag": version.body_sha256,
        "change_summary": version.change_summary,
        "created_by": version.created_by,
        "created_at": version.created_at,
        "published_at": version.published_at,
        "apply_status": version.apply_status or "",
        "applied_at": version.applied_at,
        "rolled_back_at": version.rolled_back_at,
    }
    if include_body:
        payload["body"] = json.loads(version.body_json)
    return payload


# ---------------------------------------------------------------------------
# M2：三级继承 / 生命周期 / 对账 / 回滚
# ---------------------------------------------------------------------------

#: 版本生命周期（需求 §7.6）：draft → validated → published → applying → applied/failed
#: → rolled_back。基线 status CHECK 只覆盖前三个，发布后的状态落在 apply_status。
VERSION_LIFECYCLE_TRANSITIONS: dict[str, set[str]] = {
    "draft": {"validated"},
    "validated": {"published"},
    "published": {"applying"},
    "applying": {"applied", "failed"},
    "applied": {"rolled_back"},
    "failed": {"rolled_back", "applying"},
    "rolled_back": {"applying"},
}


def version_lifecycle(version: ConfigVersion) -> str:
    """返回对外统一的生命周期状态。"""
    if version.status == "published" and version.apply_status:
        return version.apply_status
    return version.status


def transition_version(version: ConfigVersion, target: str) -> None:
    current = version_lifecycle(version)
    allowed = VERSION_LIFECYCLE_TRANSITIONS.get(current, set())
    if target not in allowed:
        raise ApiError(
            409,
            "VERSION_STATE_INVALID",
            f"配置版本状态不允许 {current} → {target}",
        )
    if target in {"draft", "validated", "published", "retired"}:
        version.status = target
    else:
        version.apply_status = target
    now = utc_now()
    if target == "applied":
        version.applied_at = now
    if target == "rolled_back":
        version.rolled_back_at = now


def find_assignment(db: Session, runtime_id: str) -> ConfigAssignment | None:
    """只读查找分配记录，**不存在时返回 None 且绝不写库**（GET 路径专用）。

    GET 接口若顺带 INSERT（``ensure_assignment``），会把只读请求变成写请求：
    请求事务已是 DEFERRED 快照，中途升级写锁会直接 ``database is locked``
    （E2E 实测 ``GET /runtimes/{id}/state`` 与 ``GET /drift`` 各触发一次 503）。
    分配记录的创建属于写路径（发布/应用/对账/注册）。
    """
    return db.scalar(
        select(ConfigAssignment).where(ConfigAssignment.runtime_id == runtime_id)
    )


def ensure_assignment(db: Session, runtime_id: str) -> ConfigAssignment:
    assignment = find_assignment(db, runtime_id)
    if assignment is not None:
        return assignment
    runtime = db.get(Runtime, runtime_id)
    if runtime is None:
        raise ApiError(404, "RUNTIME_NOT_FOUND", "Runtime 不存在")
    assignment = ConfigAssignment(
        id=str(uuid.uuid4()),
        runtime_id=runtime_id,
        desired_version_id=runtime.desired_version_id,
        applied_version_id=runtime.applied_version_id,
        last_good_version_id=runtime.last_good_version_id,
        reconcile_status="in_sync" if runtime.desired_version_id == runtime.applied_version_id
        else "pending",
        updated_at=utc_now(),
    )
    db.add(assignment)
    db.flush()
    return assignment


def ensure_company_default(db: Session) -> ConfigVersion | None:
    """公司默认配置：首次使用时创建并发布一个 global 模板版本（CFG-001）。"""
    existing = db.scalar(
        select(ConfigTemplate).where(ConfigTemplate.scope_type == "global")
    )
    if existing is not None:
        return None
    template = create_template(
        db,
        name="company-default",
        scope_type="global",
        scope_id="",
        body=default_runtime_config(),
        created_by=None,
    )
    version = create_version(
        db,
        template_id=template.id,
        body=default_runtime_config(),
        change_summary="公司默认配置（自动初始化）",
        created_by=None,
    )
    validate_version(db, version.id)
    publish_version(db, version_id=version.id, publisher_id="system")
    return version


def _latest_published(db: Session, template: ConfigTemplate) -> ConfigVersion | None:
    return db.scalar(
        select(ConfigVersion)
        .where(
            ConfigVersion.template_id == template.id,
            ConfigVersion.status == "published",
        )
        .order_by(ConfigVersion.version_no.desc())
        .limit(1)
    )


def runtime_scope_templates(db: Session, runtime_id: str) -> dict[str, list[ConfigTemplate]]:
    """返回 runtime 命中的三层模板（global / runtime_group / runtime）。"""
    buckets: dict[str, list[ConfigTemplate]] = {"global": [], "runtime_group": [], "runtime": []}
    for template in db.scalars(select(ConfigTemplate)).all():
        if template.scope_type == "global":
            buckets["global"].append(template)
        elif template.scope_type == SCOPE_RUNTIME and template.scope_id == runtime_id:
            buckets["runtime"].append(template)
        elif template.scope_type == SCOPE_RUNTIME_GROUP:
            member = db.scalar(
                select(RuntimeGroupMember.group_id).where(
                    RuntimeGroupMember.runtime_id == runtime_id,
                    RuntimeGroupMember.group_id == template.scope_id,
                )
            )
            if member is not None:
                buckets["runtime_group"].append(template)
    for key in buckets:
        buckets[key].sort(key=lambda item: (item.name, item.id))
    return buckets


def runtime_layers(db: Session, runtime_id: str) -> list[config_merge.ConfigLayer]:
    buckets = runtime_scope_templates(db, runtime_id)
    if not buckets["global"]:
        ensure_company_default(db)
        buckets = runtime_scope_templates(db, runtime_id)
    layers: list[config_merge.ConfigLayer] = []
    for scope_type in ("global", "runtime_group", "runtime"):
        for template in buckets[scope_type]:
            version = _latest_published(db, template)
            if version is None:
                continue
            layers.append(
                config_merge.ConfigLayer(
                    scope_type=scope_type,
                    scope_id=template.scope_id,
                    body=json.loads(version.body_json),
                    version_id=version.id,
                    version_no=version.version_no,
                    name=template.name,
                )
            )
    return layers


def effective_config_detail(db: Session, runtime_id: str) -> dict[str, Any]:
    layers = runtime_layers(db, runtime_id)
    body = config_merge.resolve_effective_config(layers)
    return {
        "runtime_id": runtime_id,
        "body": body,
        "sha256": body_sha256(body),
        "layers": [layer.as_dict() for layer in layers],
    }


def effective_config(db: Session, runtime_id: str) -> dict[str, Any]:
    return effective_config_detail(db, runtime_id)["body"]


def applied_body(db: Session, runtime_id: str) -> dict[str, Any] | None:
    runtime = db.get(Runtime, runtime_id)
    if runtime is None:
        return None
    if runtime.applied_config_json:
        try:
            value = json.loads(runtime.applied_config_json)
            return value if isinstance(value, dict) else None
        except ValueError:
            pass
    version_id = runtime.applied_version_id or runtime.last_good_version_id
    if not version_id:
        return None
    version = db.get(ConfigVersion, version_id)
    return json.loads(version.body_json) if version else None


def desired_manifest(db: Session, runtime_id: str) -> dict[str, Any] | None:
    """desired 版本元数据 + 变更分类（服务端权威计算）。

    ``sha256`` 是**有效配置**（三级继承合并后）的哈希，也是 Runtime 应用后必须回传的
    校验值；``version_sha256`` 是该版本自身 body 的哈希（不可变快照指纹）。
    """
    runtime = db.get(Runtime, runtime_id)
    if runtime is None or not runtime.desired_version_id:
        return None
    version = db.get(ConfigVersion, runtime.desired_version_id)
    if version is None:
        return None
    effective = effective_config(db, runtime_id)
    classification = config_merge.classify_config_change(applied_body(db, runtime_id), effective)
    template = db.get(ConfigTemplate, version.template_id)
    return {
        "version_id": version.id,
        "version_no": version.version_no,
        "sha256": body_sha256(effective),
        "version_sha256": version.body_sha256,
        "change_class": classification.change_class,
        "changed_paths": classification.changed_paths,
        "template_id": version.template_id,
        "template_name": template.name if template else "",
        "published_at": version.published_at,
    }


def ensure_runtime_desired(db: Session, runtime_id: str) -> ConfigVersion | None:
    """为尚未指定 desired 的 Runtime 选择最高优先级层的最新发布版本。"""
    runtime = db.get(Runtime, runtime_id)
    if runtime is None:
        return None
    if runtime.desired_version_id:
        version = db.get(ConfigVersion, runtime.desired_version_id)
        if version is not None:
            return version
    layers = runtime_layers(db, runtime_id)
    if not layers:
        return None
    top = layers[-1]
    if not top.version_id:
        return None
    version = db.get(ConfigVersion, top.version_id)
    if version is not None and version.status == "published":
        set_desired(db, runtime_id, version.id)
    return version


def set_desired(
    db: Session, runtime_id: str, version_id: str
) -> tuple[Runtime, ConfigVersion, ConfigAssignment]:
    runtime = db.get(Runtime, runtime_id)
    if runtime is None:
        raise ApiError(404, "RUNTIME_NOT_FOUND", "Runtime 不存在")
    version = db.get(ConfigVersion, version_id)
    if version is None:
        raise ApiError(404, "VERSION_NOT_FOUND", "配置版本不存在")
    if version.status != "published":
        raise ApiError(409, "VERSION_NOT_PUBLISHED", "只能下发已发布版本")
    assignment = ensure_assignment(db, runtime_id)
    runtime.desired_version_id = version.id
    runtime.updated_at = utc_now()
    assignment.desired_version_id = version.id
    assignment.reconcile_status = (
        "in_sync" if runtime.applied_version_id == version.id else "pending"
    )
    assignment.last_error_code = None
    assignment.updated_at = utc_now()
    db.add(runtime)
    db.add(assignment)
    db.flush()
    return runtime, version, assignment


def mark_applying(db: Session, runtime_id: str, version_id: str) -> ConfigVersion | None:
    version = db.get(ConfigVersion, version_id)
    if version is None:
        return None
    if version.apply_status not in {"applied", "failed"}:
        version.apply_status = "applying"
    assignment = ensure_assignment(db, runtime_id)
    assignment.reconcile_status = "applying"
    assignment.updated_at = utc_now()
    db.add(assignment)
    db.add(version)
    db.flush()
    return version


def mark_applied(
    db: Session,
    runtime_id: str,
    version_id: str,
    *,
    sha256: str | None = None,
    change_class: str | None = None,
    applied_body_value: dict[str, Any] | None = None,
) -> ConfigVersion:
    runtime = db.get(Runtime, runtime_id)
    if runtime is None:
        raise ApiError(404, "RUNTIME_NOT_FOUND", "Runtime 不存在")
    version = db.get(ConfigVersion, version_id)
    if version is None:
        raise ApiError(404, "VERSION_NOT_FOUND", "配置版本不存在")
    now = utc_now()
    runtime.applied_version_id = version.id
    runtime.last_good_version_id = version.id
    runtime.effective_config_sha256 = sha256 or version.body_sha256
    if applied_body_value is not None:
        runtime.applied_config_json = canonical_json(applied_body_value)
    runtime.status = "online"
    runtime.last_seen_at = now
    runtime.updated_at = now
    db.add(runtime)

    assignment = ensure_assignment(db, runtime_id)
    assignment.applied_version_id = version.id
    assignment.last_good_version_id = version.id
    assignment.reconcile_status = "in_sync"
    assignment.last_error_code = None
    assignment.last_reconciled_at = now
    assignment.updated_at = now
    db.add(assignment)

    version.apply_status = "applied"
    version.applied_at = now
    db.add(version)
    db.flush()
    _evaluate_version_outcome(db, version.id)
    return version


def mark_failed(
    db: Session, runtime_id: str, version_id: str, *, error_code: str, message: str = ""
) -> ConfigVersion | None:
    version = db.get(ConfigVersion, version_id)
    if version is None:
        return None
    version.apply_status = "failed"
    db.add(version)
    assignment = ensure_assignment(db, runtime_id)
    assignment.reconcile_status = "failed"
    assignment.last_error_code = error_code[:64]
    assignment.updated_at = utc_now()
    db.add(assignment)
    runtime = db.get(Runtime, runtime_id)
    if runtime is not None:
        runtime.status = "degraded"
        runtime.updated_at = utc_now()
        db.add(runtime)
    db.flush()
    return version


def mark_rolled_back(db: Session, version_id: str) -> None:
    version = db.get(ConfigVersion, version_id)
    if version is None:
        return
    version.apply_status = "rolled_back"
    version.rolled_back_at = utc_now()
    db.add(version)
    db.flush()


def _evaluate_version_outcome(db: Session, version_id: str) -> str | None:
    targets = db.scalars(
        select(Runtime).where(Runtime.desired_version_id == version_id)
    ).all()
    if not targets:
        return None
    if all(target.applied_version_id == version_id for target in targets):
        return "applied"
    if any(target.applied_version_id == version_id for target in targets):
        return "applying"
    return None


def reconcile_view(db: Session, runtime_id: str) -> dict[str, Any]:
    """desired / applied / last_good 对账视图（CFG-007）。"""
    runtime = db.get(Runtime, runtime_id)
    if runtime is None:
        raise ApiError(404, "RUNTIME_NOT_FOUND", "Runtime 不存在")
    # C-02：GET 路径绝不写库 —— 缺失分配记录时按 pending 呈现（不落行）。
    assignment = find_assignment(db, runtime_id)
    has_drift = bool(
        runtime.desired_version_id
        and runtime.applied_version_id != runtime.desired_version_id
    )
    return {
        "runtime_id": runtime_id,
        "desired_version_id": runtime.desired_version_id,
        "applied_version_id": runtime.applied_version_id,
        "last_good_version_id": runtime.last_good_version_id,
        "effective_config_sha256": runtime.effective_config_sha256,
        "reconcile_status": assignment.reconcile_status if assignment is not None else "pending",
        "last_error_code": assignment.last_error_code if assignment is not None else None,
        "has_drift": has_drift,
        "last_reconciled_at": assignment.last_reconciled_at if assignment is not None else None,
        "desired_manifest": desired_manifest(db, runtime_id),
        "evaluated_sha256": body_sha256(effective_config(db, runtime_id)),
    }


def diff_bodies(left: dict[str, Any], right: dict[str, Any]) -> dict[str, Any]:
    return _flat_diff(left, right)


def version_applies_to_runtime(db: Session, runtime_id: str, version_id: str) -> bool:
    version = db.get(ConfigVersion, version_id)
    if version is None:
        return False
    template = db.get(ConfigTemplate, version.template_id)
    if template is None:
        return False
    return _template_applies(db, runtime_id, (template.scope_type, template.scope_id))


def classify_preview(db: Session, runtime_id: str, version_id: str) -> dict[str, Any]:
    """dry-run：只计算变更分类与目标有效配置，不写任何状态。"""
    version = db.get(ConfigVersion, version_id)
    if version is None:
        raise ApiError(404, "VERSION_NOT_FOUND", "配置版本不存在")
    template = db.get(ConfigTemplate, version.template_id)
    current = effective_config(db, runtime_id)
    previous = applied_body(db, runtime_id)
    layers = runtime_layers(db, runtime_id)
    target_layers: list[config_merge.ConfigLayer] = []
    replaced = False
    for layer in layers:
        layer_version = db.get(ConfigVersion, layer.version_id) if layer.version_id else None
        if layer_version is not None and layer_version.template_id == version.template_id:
            target_layers.append(
                config_merge.ConfigLayer(
                    scope_type=layer.scope_type,
                    scope_id=layer.scope_id,
                    body=json.loads(version.body_json),
                    version_id=version.id,
                    version_no=version.version_no,
                    name=layer.name,
                )
            )
            replaced = True
        else:
            target_layers.append(layer)
    if not replaced and template is not None:
        target_layers.append(
            config_merge.ConfigLayer(
                scope_type=template.scope_type,
                scope_id=template.scope_id,
                body=json.loads(version.body_json),
                version_id=version.id,
                version_no=version.version_no,
                name=template.name,
            )
        )
    target = config_merge.resolve_effective_config(target_layers)
    classification = config_merge.classify_config_change(previous, target)
    return {
        **classification.as_dict(),
        "current_sha256": body_sha256(current),
        "target_sha256": body_sha256(target),
        "dry_run": True,
    }


def rollback_runtime(
    db: Session, runtime_id: str, target_version_id: str | None
) -> dict[str, Any]:
    """回滚到 last_good（或显式指定的已发布版本）。"""
    runtime = db.get(Runtime, runtime_id)
    if runtime is None:
        raise ApiError(404, "RUNTIME_NOT_FOUND", "Runtime 不存在")
    current = runtime.desired_version_id
    target = target_version_id or runtime.last_good_version_id
    if not target:
        raise ApiError(409, "NO_LAST_GOOD", "没有可回滚的 last_good 版本")
    target_version = db.get(ConfigVersion, target)
    if target_version is None:
        raise ApiError(404, "VERSION_NOT_FOUND", "目标版本不存在")
    if target_version.status != "published":
        raise ApiError(409, "VERSION_NOT_PUBLISHED", "回滚目标必须是已发布版本")
    if current and current != target:
        current_version = db.get(ConfigVersion, current)
        if current_version is not None and current_version.apply_status == "failed":
            mark_rolled_back(db, current_version.id)
    set_desired(db, runtime_id, target)
    return {
        "runtime_id": runtime_id,
        "from_version_id": current,
        "target_version_id": target,
        "target_version_no": target_version.version_no,
        "desired_manifest": desired_manifest(db, runtime_id),
    }
