"""Runner 策略门面（UI-12 / M-09）：面向控制台的便捷视图，底层复用配置管线。

**单一事实源 = 配置管线**（lead 定的设计原则）：所谓「runner 策略」就是配置
``body["runner"]`` 段，由 ``config_service`` 的三级继承（global → runtime_group →
runtime）解析下发，运行期从同一段取值。本模块**不建任何平行配置体系**：

* 读：从 ``config_service.effective_config()`` / ``runtime_layers()`` 提取 ``runner`` 段；
* 写：**只**把 ``runner`` 段差异落成该 Runtime 作用域的 ``runner-policy`` 模板草稿版本
  （其余段继续由 global / runtime_group 继承 —— 发布策略不会把 provider / tools / mcp /
  profile 冻结成 runtime 层快照，也不会复制运行期资源段 ``channels``）；
* 校验：与运行期**同一份** ``shared.protocols.runner_policy`` 常量与规则；
* 发布：由路由层直接调用既有的 ``config_service.validate_version`` +
  ``publish_version``（同一状态机、同一下发链路、同一回执收敛）；发布前用
  :func:`assert_publish_takes_effect` 预演一次生效值，「发布成功但不生效」显式 409。

模板命名固定为 ``POLICY_TEMPLATE_NAME``（常量在 shared，写入侧与解析侧同源），作用域固定为
``runtime`` + 目标 Runtime：``(name, scope_type, scope_id)`` 唯一约束保证每个 Runtime 至多
一条策略模板；解析侧按**模板身份**给策略层最高优先级（``config_service.
template_layer_precedence``），不会因为同作用域有第二份模板（``runtime-config`` 之类）而
被按名字字典序覆盖。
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
from shared.protocols.config_schema import default_runtime_config
from shared.protocols.runner_policy import (
    POLICY_PRESETS,
    POLICY_TEMPLATE_NAME,
    RUNNER_POLICY_FIELDS,
    apply_mode_defaults,
    limits_document,
    validate_policy_values,
)

#: UI-12 策略模板名（每个 Runtime 一条）—— 常量在 ``shared.protocols.runner_policy``
#: 单一事实源：写入侧（本模块）与解析侧（``config_service`` 的层序/段权威判定）必须
#: 认同一个名字，否则「发布 200 但策略不生效」会以另一种形式回来（MAJOR-2）。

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


def effective_runner_preview(
    db: Session, runtime_id: str, version: ConfigVersion
) -> dict[str, Any]:
    """「若把 ``version`` 发布出去」该 Runtime 生效的 runner 段（只读、不落库）。

    走的是运行期同一份解析（``config_service.config_for_version``：把该模板层替换成
    待发布版本再按三层顺序合并），所以这里的结论就是发布后的结论 —— 不是「大概会生效」。
    """
    body = config_service.config_for_version(db, runtime_id, version.id) or {}
    runner = body.get("runner") if isinstance(body, dict) else None
    return normalize_runner(runner if isinstance(runner, dict) else None)


def assert_publish_takes_effect(
    db: Session, *, runtime_id: str, version: ConfigVersion, expected: dict[str, Any]
) -> None:
    """发布**前**核验「发出去之后策略真的是生效值」，否则 409，绝不静默 200。

    MAJOR-2 的兜底：策略层已经按模板身份拿到最高优先级（见
    ``config_service.template_layer_precedence``），同 scope 的第二份 runtime 模板不再能
    覆盖它。但「发布成功 ≠ 生效」必须永远有显式信号，因此这里再用真实解析预演一次：
    预演值与待发布版本的 runner 段不一致 → ``409 RUNNER_POLICY_SHADOWED``，附
    ``reason`` / 实际生效值 / 层序，让人一眼看出是被谁遮蔽（或版本根本不属于该 Runtime）。
    """
    # 先判定「这个版本根本不属于该 Runtime」——那是最明确的「发布也不会生效」，
    # 不需要（也不该）用预演去猜。
    applicable = config_service.version_applies_to_runtime(db, runtime_id, version.id)
    preview = effective_runner_preview(db, runtime_id, version)
    if applicable and preview == normalize_runner(expected):
        return
    layers = config_service.runtime_layers(db, runtime_id)
    raise ApiError(
        409,
        "RUNNER_POLICY_SHADOWED",
        "该版本发布后 Runner 策略不会生效（被其它配置层遮蔽，或版本不属于该 Runtime），"
        "已拒绝发布",
        details={
            # shadowed_by_layer：版本属于该 Runtime，但合并后生效值仍不是它；
            # version_not_applicable：版本的作用域跟请求的 Runtime 对不上。
            "reason": "shadowed_by_layer" if applicable else "version_not_applicable",
            "runtime_id": runtime_id,
            "version_id": version.id,
            "template_id": version.template_id,
            "expected_runner": normalize_runner(expected),
            # 如实回报「**现在**真正生效的值」+ 发布后的预演值（不可适用的版本不给预演值，
            # 免得 UI 把「假如生效」当成「已经生效」）。
            "effective_runner": effective_runner(db, runtime_id),
            "preview_runner": preview if applicable else None,
            "layers": [layer.as_dict() for layer in layers],
        },
    )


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
    * 草稿体 = ``{"runner": <合并后的策略>}``：**只固化 runner 段差异**。其余段
      （provider / tools / mcp / profile …）留在 global / runtime_group 层继承，发布策略
      不会把它们冻结成 runtime 层快照（M-09 审查 MAJOR-1：否则之后全局默认换模型/加授权
      工具都下发不到该 Runtime）；``channels`` 是运行期资源段（资源表按归属动态生成），
      永远不进配置体；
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

    # MAJOR-1：策略版本**只固化 runner 段差异**（``{"runner": {...}}``），不把「发布那一刻
    # 的整份生效配置」复制成 runtime 层 —— 否则 provider / tools / mcp / profile 会被这一
    # 刻的快照永久遮蔽，之后全局默认的变更再也下发不到该 Runtime（三级继承被破坏）。
    # 其余段继续由 global / runtime_group 提供；``channels`` 更是运行期资源段（资源表按归属
    # 动态生成），写进配置体只会过期。
    body = {"runner": merged}
    base_body = _effective_body(db, runtime_id)
    # 校验「合并后的完整生效配置」仍然合法（运行期真正拿到的是这份合并结果），
    # 但落库的只有 runner 段差异。
    resolved = config_merge.deep_merge(base_body, body)
    changed_paths = config_merge.diff_paths(base_body, resolved)
    outcome = config_service.validate_config_body(resolved, partial=False)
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
