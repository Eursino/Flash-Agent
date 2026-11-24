"""Runner 策略门面（UI-12 / M-09）：面向控制台的便捷视图，底层复用配置管线。

**单一事实源 = 配置管线**（lead 定的设计原则）：所谓「runner 策略」就是配置
``body["runner"]`` 段，由 ``config_service`` 的三级继承（global → runtime_group →
runtime）解析下发，运行期从同一段取值。本模块**不建任何平行配置体系**：

* 读：从 ``config_service.effective_config()`` / ``runtime_layers()`` 提取 ``runner`` 段；
* 写：在当前生效配置的基础上合并 ``runner`` 段，落成该 Runtime 作用域的
  ``runner-policy`` 模板草稿版本（其余段继承当前生效，不复制运行时资源段
  ``channels`` —— 它由资源表按归属动态生成，写进配置体只会过期）；
* 校验：与运行期**同一份** ``shared.protocols.runner_policy`` 常量与规则；
* 发布：由路由层直接调用既有的 ``config_service.validate_version`` +
  ``publish_version``（同一状态机、同一下发链路、同一回执收敛）。

模板命名固定为 ``POLICY_TEMPLATE_NAME``，作用域固定为 ``runtime`` + 目标 Runtime：
``(name, scope_type, scope_id)`` 唯一约束保证每个 Runtime 至多一条策略模板。
"""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from console.api.errors import ApiError
from console.db.models import ConfigTemplate, ConfigVersion, Runtime
from console.services import config_service
from shared.protocols import config_merge
from shared.protocols.config_schema import CONFIG_SCHEMA_VERSION, default_runtime_config
from shared.protocols.runner_policy import (
    POLICY_PRESETS,
    RUNNER_POLICY_FIELDS,
    apply_mode_defaults,
    limits_document,
    validate_policy_values,
)

#: UI-12 策略模板名（每个 Runtime 一条）。
POLICY_TEMPLATE_NAME = "runner-policy"

_DEFAULT_RUNNER = default_runtime_config()["runner"]


def load_runtime(db: Session, runtime_id: str) -> Runtime:
    runtime = db.get(Runtime, runtime_id)
    if runtime is None:
        raise ApiError(404, "RUNTIME_NOT_FOUND", "Runtime 不存在")
    return runtime


def normalize_runner(conf: dict[str, Any] | None) -> dict[str, Any]:
    """把任意 ``runner`` 段归一成 UI-12 的 5 个字段。

    缺失字段回落到公司默认值（``default_runtime_config()["runner"]``）：老版本配置
    体里没有 ``max_visible_tools`` 时，UI 必须显示**真正生效**的默认值，而不是空白。
    """
    source = dict(conf or {})
    runner: dict[str, Any] = {}
    for field in RUNNER_POLICY_FIELDS:
        value = source.get(field)
        runner[field] = _DEFAULT_RUNNER[field] if value is None else value
    return runner


def _effective_body(db: Session, runtime_id: str) -> dict[str, Any]:
    """当前生效配置体（不含运行期资源段 ``channels``）。"""
    body = config_service.effective_config(db, runtime_id)
    return {key: value for key, value in body.items() if key != "channels"}


def effective_runner(db: Session, runtime_id: str) -> dict[str, Any]:
    return normalize_runner(_effective_body(db, runtime_id).get("runner"))


def policy_template(db: Session, runtime_id: str) -> ConfigTemplate | None:
    """该 Runtime 的策略模板（不存在时返回 None，绝不写库）。"""
    return db.scalar(
        select(ConfigTemplate).where(
            ConfigTemplate.name == POLICY_TEMPLATE_NAME,
            ConfigTemplate.scope_type == "runtime",
            ConfigTemplate.scope_id == runtime_id,
        )
    )


def _latest_version(db: Session, template_id: str) -> ConfigVersion | None:
    return db.scalar(
        select(ConfigVersion)
        .where(ConfigVersion.template_id == template_id)
        .order_by(ConfigVersion.version_no.desc())
        .limit(1)
    )


def _latest_published(db: Session, template_id: str) -> ConfigVersion | None:
    return db.scalar(
        select(ConfigVersion)
        .where(
            ConfigVersion.template_id == template_id,
            ConfigVersion.status == "published",
        )
        .order_by(ConfigVersion.version_no.desc())
        .limit(1)
    )


def _field_sources(
    db: Session, runtime_id: str, layers: list[config_merge.ConfigLayer]
) -> dict[str, dict[str, Any]]:
    """每个策略字段最终由哪一层提供（global / runtime_group / runtime）。

    UI 需要如实显示「全局默认 vs Runtime 覆盖」（需求 §6.3 ``config source``）：
    逐层扫过（低 → 高），记录**最后一次**出现该字段的层。
    """
    sources: dict[str, dict[str, Any]] = {}
    for layer in config_merge.ordered_layers(layers):
        runner = (layer.body or {}).get("runner")
        if not isinstance(runner, dict):
            continue
        for field in RUNNER_POLICY_FIELDS:
            if runner.get(field) is None:
                continue
            sources[field] = {
                "scope_type": layer.scope_type,
                "scope_id": layer.scope_id,
                "name": layer.name,
                "version_id": layer.version_id,
                "version_no": layer.version_no,
            }
    for field in RUNNER_POLICY_FIELDS:
        sources.setdefault(
            field,
            {"scope_type": "builtin", "scope_id": "", "name": "默认值",
             "version_id": None, "version_no": None},
        )
    return sources


def _version_brief(version: ConfigVersion | None) -> dict[str, Any] | None:
    if version is None:
        return None
    return {
        "version_id": version.id,
        "template_id": version.template_id,
        "version_no": version.version_no,
        "status": config_service.version_lifecycle(version),
        "etag": version.body_sha256,
        "change_summary": version.change_summary,
        "created_by": version.created_by,
        "created_at": version.created_at,
        "published_at": version.published_at,
    }


def policy_view(db: Session, runtime_id: str) -> dict[str, Any]:
    """GET /runner-policy 的完整视图：生效策略 + 全局默认 + 来源 + 预设 + 草稿。"""
    load_runtime(db, runtime_id)
    layers = config_service.runtime_layers(db, runtime_id)
    effective_body = _effective_body(db, runtime_id)
    effective = normalize_runner(effective_body.get("runner"))

    global_layers = [layer for layer in layers if layer.scope_type == "global"]
    if global_layers:
        global_body = config_merge.resolve_effective_config(global_layers)
        global_default = normalize_runner(global_body.get("runner"))
    else:
        # 没有 global 层（理论上有 ensure_company_default 兜底）→ 用内置默认值，
        # 并如实标注来源，不假装存在公司默认模板。
        global_default = normalize_runner(_DEFAULT_RUNNER)

    sources = _field_sources(db, runtime_id, layers)
    overrides = [
        {**{"field": field}, **source}
        for field, source in sources.items()
        if source["scope_type"] not in ("global", "builtin")
    ]

    template = policy_template(db, runtime_id)
    latest = _latest_version(db, template.id) if template is not None else None
    draft = latest if latest is not None and latest.status in {"draft", "validated"} else None
    published = _latest_published(db, template.id) if template is not None else None

    return {
        "runtime_id": runtime_id,
        "effective": effective,
        "global_default": global_default,
        "sources": sources,
        "overrides": overrides,
        "layers": [layer.as_dict() for layer in layers],
        "limits": limits_document(),
        "presets": [dict(preset) for preset in POLICY_PRESETS],
        "policy_template_id": template.id if template is not None else None,
        "draft_version": _version_brief(draft),
        "published_version": _version_brief(published),
    }


def validate_candidate(
    values: dict[str, Any], *, current: dict[str, Any] | None = None
) -> dict[str, Any]:
    """校验候选策略（``values`` 覆盖 ``current`` 后整体校验）。

    返回合并后的完整策略；合并语义：

    * 只提交一部分字段 → 其余字段保持 ``current``（部分更新）；
    * 提交了 ``mode`` 且与 ``current`` 不同、又没提交预算字段 → 预算取该模式的
      建议预设（§4.2），否则「从 fast_tool 2/1 切到 direct」这种合理操作必然越界；
    * 显式提交的值越界/自相矛盾 → ``400 RUNNER_POLICY_INVALID``，
      ``details.issues`` 逐字段给出稳定错误码（前端可直接映射到表单字段）。
    """
    unknown = sorted(set(values) - set(RUNNER_POLICY_FIELDS))
    if unknown:
        raise ApiError(
            400,
            "RUNNER_POLICY_INVALID",
            "包含未知的 runner 策略字段",
            details={"issues": [
                {"field": key, "code": "UNKNOWN_FIELD", "message": f"未知字段 {key}"}
                for key in unknown
            ]},
        )
    base = normalize_runner(current) if current is not None else dict(_DEFAULT_RUNNER)
    supplied = apply_mode_defaults(
        {key: value for key, value in values.items() if key in RUNNER_POLICY_FIELDS}, base
    )
    merged = {**base, **supplied}
    issues = validate_policy_values(merged)
    if issues:
        raise ApiError(
            400,
            "RUNNER_POLICY_INVALID",
            "runner 策略校验失败",
            details={"issues": [issue.as_dict() for issue in issues], "policy": merged},
        )
    return merged


def draft_runner(db: Session, runtime_id: str) -> dict[str, Any] | None:
    """当前**草稿**版本的 runner 段（没有草稿返回 None，绝不写库）。"""
    template = policy_template(db, runtime_id)
    if template is None:
        return None
    latest = _latest_version(db, template.id)
    if latest is None or latest.status != "draft":
        return None
    try:
        body = json.loads(latest.body_json)
    except ValueError:
        return None
    runner = body.get("runner")
    return normalize_runner(runner if isinstance(runner, dict) else None)


def draft_policy(
    db: Session,
    *,
    runtime_id: str,
    values: dict[str, Any],
    change_summary: str,
    created_by: str | None,
) -> dict[str, Any]:
    """创建/更新该 Runtime 的策略草稿版本（其余段继承当前生效）。

    语义（本接口的权威口径）：

    * ``values`` 里**未提交**的字段保持合并基准值；合并基准是**当前草稿**（若存在），
      否则是当前生效策略 —— 否则「保存草稿 → 再改一个字段」会把上一次的改动悄悄退回；
    * 提交了 ``mode`` 且模式变化、又没提交预算 → 预算取该模式建议预设（§4.2）；
    * 草稿体 = 当前生效配置（去掉 ``channels``）+ 合并后的 ``runner`` 段，
      因此发布后「其余段」与提交时的生效内容一致，不会被悄悄清空；
    * 已存在**草稿**版本时**原地更新**（``If-Match: *``：门面接口以本次提交为准，
      同一 Runtime 的策略表单是单一编辑器），内容无变化则不写库、不造新版本；
    * 最新版本已是 ``validated`` / ``published`` → **新建**草稿版本（已校验/已下发的
      版本不允许原地改写，否则已下发 sha 会与库内内容对不上）；
    * ``configs:write`` 的 RBAC 与作用域由路由层校验，这里只做数据面。
    """
    load_runtime(db, runtime_id)
    live_runner = effective_runner(db, runtime_id)
    template = policy_template(db, runtime_id)
    latest = _latest_version(db, template.id) if template is not None else None
    pending = latest if latest is not None and latest.status == "draft" else None
    base_runner = live_runner
    if pending is not None:
        try:
            pending_body = json.loads(pending.body_json)
        except ValueError:
            pending_body = {}
        base_runner = normalize_runner(
            pending_body.get("runner") if isinstance(pending_body, dict) else None
        )
    merged = validate_candidate(values, current=base_runner)

    base_body = _effective_body(db, runtime_id)
    body = {**base_body, "runner": merged}
    body["schema_version"] = body.get("schema_version") or CONFIG_SCHEMA_VERSION
    changed_paths = config_merge.diff_paths(base_body, body)
    outcome = config_service.validate_config_body(body, partial=False)
    if not outcome.valid:
        raise ApiError(
            400,
            "RUNNER_POLICY_INVALID",
            "合并后的配置体不满足配置 Schema",
            details={"issues": [
                {"field": "body", "code": "CONFIG_INVALID", "message": item}
                for item in outcome.errors
            ]},
        )

    template_created = False
    if template is None:
        template = config_service.create_template(
            db,
            name=POLICY_TEMPLATE_NAME,
            scope_type="runtime",
            scope_id=runtime_id,
            body=body,
            created_by=created_by,
        )
        template_created = True

    reused_draft = False
    unchanged = False
    if latest is not None and latest.status == "draft":
        if json.loads(latest.body_json) == body:
            version = latest
            unchanged = True
        else:
            version = config_service.update_version(
                db,
                version_id=latest.id,
                body=body,
                change_summary=change_summary or latest.change_summary,
                if_match="*",
            )
            reused_draft = True
    else:
        version = config_service.create_version(
            db,
            template_id=template.id,
            body=body,
            change_summary=change_summary or "通过 Runner 策略表单保存",
            created_by=created_by,
        )

    return {
        "runtime_id": runtime_id,
        "template_id": template.id,
        "template_created": template_created,
        "version": version,
        "version_id": version.id,
        "version_no": version.version_no,
        "status": config_service.version_lifecycle(version),
        "etag": version.body_sha256,
        "body": body,
        "runner": merged,
        "base_runner": base_runner,
        "changed_paths": changed_paths,
        "effective_runner": live_runner,
        "reused_draft": reused_draft,
        "unchanged": unchanged,
    }


def draft_payload(db: Session, runtime_id: str, result: dict[str, Any]) -> dict[str, Any]:
    """``draft_policy`` 结果 → API 响应体（发布前再算一次生效策略，如实呈现）。"""
    version: ConfigVersion = result["version"]
    return {
        "runtime_id": runtime_id,
        "template_id": result["template_id"],
        "version_id": version.id,
        "version_no": version.version_no,
        "status": result["status"],
        "etag": result["etag"],
        "body": result["body"],
        "runner": result["runner"],
        "effective_runner": effective_runner(db, runtime_id),
        "changed_paths": result["changed_paths"],
        "template_created": result["template_created"],
        "reused_draft": result["reused_draft"],
        "unchanged": result["unchanged"],
        "created_by": version.created_by,
        "created_at": version.created_at,
    }
