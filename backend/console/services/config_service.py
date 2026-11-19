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
from console.db.models import ConfigTemplate, ConfigVersion, Runtime
from shared.protocols.config_schema import CONFIG_SCHEMA_VERSION, RUNTIME_CONFIG_SCHEMA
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


def validate_config_body(body: dict[str, Any]) -> ValidationOutcome:
    validator = Draft202012Validator(RUNTIME_CONFIG_SCHEMA)
    errors = [
        f"{'/'.join(str(part) for part in error.absolute_path) or '<root>'}: {error.message}"
        for error in sorted(validator.iter_errors(body), key=lambda e: list(e.absolute_path))
    ]
    return ValidationOutcome(valid=not errors, errors=errors)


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
        for runtime in db.scalars(select(Runtime)).all():
            if _template_applies(db, runtime.id, scope):
                runtime.desired_version_id = version.id
                runtime.updated_at = utc_now()
                db.add(runtime)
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
        "status": version.status,
        "schema_version": version.schema_version,
        "body_sha256": version.body_sha256,
        "change_summary": version.change_summary,
        "created_by": version.created_by,
        "created_at": version.created_at,
        "published_at": version.published_at,
    }
    if include_body:
        payload["body"] = json.loads(version.body_json)
    return payload
