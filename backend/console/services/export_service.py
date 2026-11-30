"""配置导出（脱敏）/ 导入（CFG-009 / SEC-004）。

导出内容：

- Profiles + 每个文件的**最新版本**（body 明文，这是配置本身，不是密钥）；
- Provider Presets（``secret_ref`` 只导出**名称**，绝不导出明文/密文）；
- MCP Servers（settings 去除内部发现缓存，``secret_ref`` 名称）；
- Channels（同上）；
- Config Templates + 每个模板最新已发布版本 body。

导入：

- 只接受本模块定义的字段（未知字段忽略），逐项校验；
- 若 ``secret_ref`` 名称不存在于目标库 → 该项导入成功但 secret_ref 置空并给出 warning，
  绝不把占位符当成明文密钥存储；
- 已存在（同名/slug）则跳过并记录，不覆盖线上配置。
"""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from console.api.errors import ApiError
from console.db.models import (
    Channel,
    ConfigTemplate,
    ConfigVersion,
    McpServer,
    Profile,
    ProfileArtifact,
    ProviderPreset,
    Secret,
)
from console.services import (
    config_service,
    resource_service,
    secret_injection,
    skill_backfill_service,
)

EXPORT_SCHEMA_VERSION = "1.0"
REDACTED = "***REDACTED***"


def _secret_name(db: Session, secret_id: str | None) -> str | None:
    if not secret_id:
        return None
    row = db.get(Secret, secret_id)
    return row.name if row else None


def export_bundle(db: Session) -> dict[str, Any]:
    profiles: list[dict[str, Any]] = []
    for profile in db.scalars(select(Profile).order_by(Profile.created_at)).all():
        # M-09：导出 = 交付内容，只包含**已发布**（生效）的版本，草稿不外流。
        artifacts = [
            resource_service.artifact_payload(a, include_body=True)
            for a in resource_service.list_artifacts(
                db, profile_id=profile.id, latest_only=True, published_only=True
            )
        ]
        profiles.append({**resource_service.profile_payload(profile), "artifacts": artifacts})

    providers = []
    for preset in db.scalars(select(ProviderPreset).order_by(ProviderPreset.created_at)).all():
        payload = resource_service.provider_payload(preset)
        payload.pop("id", None)
        payload.pop("created_at", None)
        payload.pop("updated_at", None)
        payload["secret_ref"] = _secret_name(db, preset.secret_ref_id)
        payload.pop("secret_ref_id", None)
        payload.pop("secret_configured", None)
        providers.append(payload)

    mcp_servers = []
    for server in db.scalars(select(McpServer).order_by(McpServer.created_at)).all():
        payload = resource_service.mcp_payload(server, include_tools=False)
        payload.pop("id", None)
        payload.pop("created_at", None)
        payload.pop("updated_at", None)
        payload.pop("tool_cache_version", None)
        payload.pop("tool_cache_discovered_at", None)
        payload["secret_ref"] = _secret_name(db, server.secret_ref_id)
        payload.pop("secret_ref_id", None)
        payload.pop("secret_configured", None)
        mcp_servers.append(payload)

    channels = []
    for channel in db.scalars(select(Channel).order_by(Channel.created_at)).all():
        payload = resource_service.channel_payload(channel)
        payload.pop("id", None)
        payload.pop("created_at", None)
        payload.pop("updated_at", None)
        payload["secret_ref"] = _secret_name(db, channel.secret_ref_id)
        payload.pop("secret_ref_id", None)
        payload.pop("secret_configured", None)
        channels.append(payload)

    templates = []
    for template in db.scalars(select(ConfigTemplate).order_by(ConfigTemplate.created_at)).all():
        published = db.scalar(
            select(ConfigVersion)
            .where(ConfigVersion.template_id == template.id, ConfigVersion.status == "published")
            .order_by(ConfigVersion.version_no.desc())
        )
        templates.append(
            {
                "name": template.name,
                "scope_type": template.scope_type,
                "scope_id": template.scope_id,
                "schema_version": template.schema_version,
                "published_body": json.loads(published.body_json) if published else None,
            }
        )

    return {
        "export_schema_version": EXPORT_SCHEMA_VERSION,
        "generated_at": resource_service.utc_now(),
        "secrets": [
            {"name": s.name, "key_version": s.key_version, "configured": True}
            for s in db.scalars(select(Secret).order_by(Secret.created_at)).all()
        ],
        "profiles": profiles,
        "provider_presets": providers,
        "mcp_servers": mcp_servers,
        "channels": channels,
        "config_templates": templates,
        "notes": "密钥明文与密文均不导出；provider.presets/mcp/channels 的 secret_ref 为名称引用",
    }


def _resolve_secret(db: Session, name: str | None) -> tuple[str | None, list[str]]:
    if not name:
        return None, []
    row = db.scalar(select(Secret).where(Secret.name == name))
    if row is None:
        return None, [f"secret_ref '{name}' 在目标环境不存在，已置空"]
    return row.id, []


def _no_plaintext_secret(entry: dict[str, Any]) -> None:
    for key in ("api_key", "value", "secret_value", "password", "token"):
        if key in entry and entry[key] not in (None, "", REDACTED):
            raise ApiError(
                400, "IMPORT_CONTAINS_PLAINTEXT_SECRET",
                f"导入包包含明文字段 {key!r}；密钥必须通过 SecretRef 管理",
            )


def _resolve_channel_settings_secret_refs(
    db: Session, settings: dict[str, Any], *, channel_name: str
) -> tuple[dict[str, Any], list[str]]:
    """导入侧对 ``settings.bot_secret_ref`` 的**宽松口径**（审查 MINOR-3）。

    导出包只带**引用名**（永不带明文/密文），目标环境（灾备、换环境）通常还没建齐密钥。
    写入侧 ``validate_channel_secret_refs()`` 对缺密钥是硬 400，会让整包导入失败 ——
    而同一导入流程里通道级 ``secret_ref`` 早已是「warning + 置空」（``_resolve_secret``）。
    这里把两种引用拉齐：缺密钥 → 记 warning 并清空该字段，通道本身照常导入，之后在
    Console → 密钥管理建好密钥、重新选择即可（写入侧仍保持严格，不能拿宽松当默认）。
    """
    cleaned = dict(settings or {})
    notes: list[str] = []
    ref = str(cleaned.get("bot_secret_ref") or "").strip()
    if ref and secret_injection.find_secret_by_ref(db, ref) is None:
        cleaned["bot_secret_ref"] = ""
        notes.append(
            f"Channel「{channel_name}」的 bot_secret_ref「{ref}」在目标环境不存在："
            "已置空后导入（请在 密钥管理 创建该密钥，再在通道设置里重新选择）"
        )
    return cleaned, notes


def import_bundle(
    db: Session, bundle: dict[str, Any], *, created_by: str | None, dry_run: bool = False
) -> dict[str, Any]:
    if not isinstance(bundle, dict):
        raise ApiError(400, "INVALID_BUNDLE", "导入包必须是 JSON 对象")
    if bundle.get("export_schema_version") != EXPORT_SCHEMA_VERSION:
        raise ApiError(
            400, "UNSUPPORTED_BUNDLE_VERSION",
            f"仅支持 export_schema_version={EXPORT_SCHEMA_VERSION}",
        )
    created: dict[str, list[str]] = {
        "profiles": [], "artifacts": [], "skills": [], "skill_bindings": [],
        "provider_presets": [], "mcp_servers": [], "channels": [], "config_templates": [],
    }
    skipped: list[dict[str, str]] = []
    warnings: list[str] = []

    for entry in bundle.get("profiles") or []:
        _no_plaintext_secret(entry)
        slug = str(entry.get("slug") or "")
        if db.scalar(select(Profile).where(Profile.slug == slug)) is not None:
            skipped.append({"type": "profile", "key": slug})
            continue
        profile = resource_service.create_profile(
            db, name=str(entry.get("name") or slug), slug=slug,
            description=str(entry.get("description") or ""), created_by=created_by,
        )
        created["profiles"].append(profile.slug)
        legacy_skill_rows = 0
        for artifact in entry.get("artifacts") or []:
            artifact_kind = str(artifact.get("kind") or "OTHER")
            # 导入即生效：备份恢复的语义是"回到备份时刻的线上状态"，因此直接写入
            # published，否则恢复后会得到一堆草稿、Profile 实际不生效（M-09）。
            #
            # v1.1 W2-3 / D3：1.0 包里的 legacy ``kind='SKILL'`` 允许落库（唯一豁免点），
            # 但导入循环结束后立即回填（migrate + delete），库内不留 legacy SKILL 行。
            resource_service.create_artifact(
                db, profile=profile, kind=artifact_kind,
                path=artifact.get("path"), body=str(artifact.get("body") or ""),
                created_by=created_by, status="published",
                allow_legacy_skill=artifact_kind == "SKILL",
            )
            if artifact_kind == "SKILL":
                legacy_skill_rows += 1
            created["artifacts"].append(f"{slug}:{artifact_kind}:{artifact.get('path')}")
        if legacy_skill_rows:
            # 导入 → 回填必须成对执行（02 §5.4）：同事务提交，失败则整个导入回滚。
            try:
                outcome = skill_backfill_service.backfill_profile_in_session(
                    db, profile.id, write_snapshot_file=not dry_run
                )
            except skill_backfill_service.BackfillError as exc:
                raise ApiError(
                    400,
                    "IMPORT_SKILL_BACKFILL_FAILED",
                    f"Profile「{slug}」的 legacy SKILL 制品无法回填为技能库（{exc.message}）；"
                    "整包导入已拒绝（未写入任何数据），请修正导入包或先人工处理脏数据",
                    details={
                        "profile_slug": slug,
                        "reason": exc.code,
                        "backfill": "scripts/backfill_skill_model.py",
                        **exc.details,
                    },
                ) from exc
            if outcome.get("status") == "committed":
                created["skills"].append(
                    f"{slug}:+{outcome.get('skills_created', 0)}"
                    f"/v{outcome.get('versions_created', 0)}"
                    f"/f{outcome.get('files_created', 0)}"
                )
                created["skill_bindings"].append(
                    f"{slug}:+{outcome.get('bindings_created', 0)}"
                )
                warnings.append(
                    f"Profile「{slug}」导入的 {legacy_skill_rows} 条 legacy SKILL 制品已"
                    f"回填为技能库并删除 legacy 行（策略 follow_published，新建绑定 "
                    f"{outcome.get('bindings_created', 0)} 条）"
                )

    for entry in bundle.get("provider_presets") or []:
        _no_plaintext_secret(entry)
        name = str(entry.get("name") or "")
        if db.scalar(select(ProviderPreset).where(ProviderPreset.name == name)) is not None:
            skipped.append({"type": "provider_preset", "key": name})
            continue
        secret_id, notes = _resolve_secret(db, entry.get("secret_ref"))
        warnings.extend(notes)
        preset = resource_service.create_provider_preset(
            db, name=name, base_url=str(entry.get("base_url") or ""),
            model_id=str(entry.get("model_id") or ""),
            provider_kind=str(entry.get("provider_kind") or "openai_compatible"),
            options=entry.get("options") or {}, secret_ref_id=secret_id,
        )
        created["provider_presets"].append(preset.name)

    for entry in bundle.get("mcp_servers") or []:
        _no_plaintext_secret(entry)
        name = str(entry.get("name") or "")
        if db.scalar(select(McpServer).where(McpServer.name == name)) is not None:
            skipped.append({"type": "mcp_server", "key": name})
            continue
        secret_id, notes = _resolve_secret(db, entry.get("secret_ref"))
        warnings.extend(notes)
        server = resource_service.create_mcp_server(
            db, name=name, transport=str(entry.get("transport") or "http"),
            endpoint=entry.get("endpoint"), settings=entry.get("settings") or {},
            risk_level=str(entry.get("risk_level") or "read_only"), secret_ref_id=secret_id,
        )
        created["mcp_servers"].append(server.name)

    for entry in bundle.get("channels") or []:
        _no_plaintext_secret(entry)
        name = str(entry.get("name") or "")
        if db.scalar(select(Channel).where(Channel.name == name)) is not None:
            skipped.append({"type": "channel", "key": name})
            continue
        secret_id, notes = _resolve_secret(db, entry.get("secret_ref"))
        warnings.extend(notes)
        # v1.3.1（审查 MINOR-3）：settings 里的 bot_secret_ref 与通道级 secret_ref 同口径
        # —— 目标环境缺密钥时置空 + warning，不让整包导入被硬 400 顶回去。
        channel_settings, ref_notes = _resolve_channel_settings_secret_refs(
            db, entry.get("settings") or {}, channel_name=name
        )
        warnings.extend(ref_notes)
        channel = resource_service.create_channel(
            db, name=name, channel_type=str(entry.get("channel_type") or "other"),
            settings=channel_settings, secret_ref_id=secret_id,
        )
        created["channels"].append(channel.name)

    for entry in bundle.get("config_templates") or []:
        name = str(entry.get("name") or "")
        scope_type = str(entry.get("scope_type") or "global")
        scope_id = str(entry.get("scope_id") or "")
        exists = db.scalar(
            select(ConfigTemplate).where(
                ConfigTemplate.name == name,
                ConfigTemplate.scope_type == scope_type,
                ConfigTemplate.scope_id == scope_id,
            )
        )
        if exists is not None:
            skipped.append({"type": "config_template", "key": name})
            continue
        body = entry.get("published_body")
        if not isinstance(body, dict) or not body:
            skipped.append({"type": "config_template", "key": f"{name}:no-published-body"})
            continue
        template = config_service.create_template(
            db, name=name, scope_type=scope_type, scope_id=scope_id, body=body,
            created_by=created_by,
        )
        created["config_templates"].append(template.name)

    return {"created": created, "skipped": skipped, "warnings": warnings,
            "imported_at": resource_service.utc_now()}
