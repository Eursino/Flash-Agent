"""资源清单服务（B-06）：Profile/Artifact、Provider Preset、MCP Server、Channel。

安全与契约要点：

- **防目录穿越**（ME-003 / SEC-008）：artifact ``path`` 只允许相对 POSIX 路径片段，
  拒绝绝对路径、``..``、反斜杠、控制字符、Windows 盘符与超长路径；
- **Provider 额外参数白名单**（PV-004）：由 ``shared.protocols.providers`` 单一来源校验，
  受管字段（model/messages/api_key/...）一律拒绝透传；
- **MCP 工具发现缓存 + 白名单 + 风险分级**（MC / §4.4）：发现结果按版本写入
  ``settings_json.tool_cache``；``allowed_tools`` 之外的 Schema 不会进入模型；
  发现到写类工具时服务端风险等级自动升级；
- 所有响应不返回明文密钥，只返回 ``secret_ref_id`` 与脱敏标记。
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from console.api.errors import ApiError
from console.db.base import lock_critical_section
from console.services import secret_injection
from console.db.models import (
    Channel,
    McpServer,
    Profile,
    ProfileArtifact,
    ProviderPreset,
    Runtime,
    Secret,
)
from console.services.url_policy import validate_channel_endpoint_url, validate_outbound_url
from shared.protocols.channel_schema import (
    CHANNEL_SETTINGS,
    ChannelSettingError,
    channel_setting_keys,
    channel_settings_contract,
    normalize_channel_settings,
)
from shared.protocols.config_schema import MAX_CHANNELS
from shared.protocols.skill_artifacts import (
    MAX_SKILL_FILES,
    SkillPathError,
    is_allowed_skill_script,
    is_skill_asset_path,
    validate_skill_file_body,
    validate_skill_file_path,
)
from shared.protocols.providers import (
    CONTEXT_WINDOW_TOKENS_DEFAULT,
    MAX_TOKENS_DEFAULT,
    OPTION_CONTEXT_WINDOW_TOKENS,
    OPTION_MAX_TOKENS,
    OPTION_TIMEOUT_MS,
    PROVIDER_OPTION_FIELDS,
    TIMEOUT_MS_DEFAULT,
    TIMEOUT_MS_RANGE,
    ProviderSpecError,
    TokenUnitError,
    canonicalize_provider_options,
    capabilities_matrix,
    context_window_tokens_range,
    detect_vendor,
    humanize_token_limit,
    max_tokens_range,
    normalize_vendor,
    parse_token_limit,
    validate_extra_params,
)

UTC = timezone.utc

#: channel 上限 / bot_id 唯一性的跨进程临界区键（PG advisory lock 用）。
CHANNEL_LOCK_KEY = "resources:channels:limit-and-bot-id"

ARTIFACT_KINDS = frozenset({"SOUL", "AGENTS", "SKILL", "USER", "MEMORY", "OTHER"})
_MARKDOWN_KINDS = frozenset({"SOUL", "AGENTS", "SKILL", "USER", "MEMORY"})
_SAFE_PATH = re.compile(r"^[A-Za-z0-9._/-]+$")
_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}$")
_MAX_ARTIFACT_BYTES = 256 * 1024
_MAX_PATH_LENGTH = 200
_DEFAULT_PATHS = {"SOUL": "SOUL.md", "AGENTS": "AGENTS.md"}

_MCP_SETTINGS_KEYS = frozenset(
    {
        "command", "args", "connect_timeout_ms", "call_timeout_ms", "allowed_tools",
        "discover_cache_ttl_seconds", "write_approval", "env", "working_dir",
    }
)
_MCP_INTERNAL_KEYS = frozenset({"tool_cache"})
_SAFE_STDIO_COMMANDS = frozenset({"python", "python3", "node", "npx", "uvx", "mcp-server"})
_SHELL_META = re.compile(r"[;|&$`<>\n\r\\]")

#: 兼容别名：历史上本模块直接持有白名单，DEF-009 起单一来源改为
#: ``shared.protocols.channel_schema``（Console 校验、OpenAPI 契约、Runtime 消费共用）。
_CHANNEL_SETTINGS: dict[str, frozenset[str]] = {
    channel_type: channel_setting_keys(channel_type) for channel_type in CHANNEL_SETTINGS
}


def utc_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def json_load(value: str | None, default: Any) -> Any:
    try:
        parsed = json.loads(value or "")
    except (TypeError, ValueError):
        return default
    return parsed if isinstance(parsed, type(default)) else default


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Profile / Artifact
# ---------------------------------------------------------------------------
def validate_slug(slug: str) -> str:
    if not _SLUG.match(slug or ""):
        raise ApiError(
            400, "INVALID_SLUG", "slug 必须是小写字母/数字/连字符，2~63 字符且以字母数字开头"
        )
    return slug


def create_profile(db: Session, *, name: str, slug: str, description: str,
                   created_by: str | None) -> Profile:
    validate_slug(slug)
    if db.scalar(select(Profile).where(Profile.slug == slug)) is not None:
        raise ApiError(409, "PROFILE_SLUG_TAKEN", "Profile slug 已存在")
    now = utc_now()
    profile = Profile(
        id=str(uuid.uuid4()), name=name, slug=slug, description=description,
        created_by=created_by, created_at=now, updated_at=now,
    )
    db.add(profile)
    db.flush()
    return profile


def normalize_artifact_path(kind: str, path: str | None) -> str:
    """把路径限制在 Profile workspace 内的相对路径（ME-003 防目录穿越）。"""
    if kind not in ARTIFACT_KINDS:
        raise ApiError(400, "INVALID_ARTIFACT_KIND", f"kind 必须是 {sorted(ARTIFACT_KINDS)}")
    candidate = (path or _DEFAULT_PATHS.get(kind, "")).strip()
    if not candidate:
        raise ApiError(400, "ARTIFACT_PATH_REQUIRED", "artifact path 不能为空")
    if len(candidate) > _MAX_PATH_LENGTH:
        raise ApiError(400, "ARTIFACT_PATH_TOO_LONG", "artifact path 过长")
    if "\\" in candidate or "\x00" in candidate or ":" in candidate:
        raise ApiError(400, "ARTIFACT_PATH_INVALID", "path 不允许反斜杠/盘符/控制字符")
    if candidate.startswith("/") or candidate.startswith("~"):
        raise ApiError(400, "ARTIFACT_PATH_ABSOLUTE", "path 必须是相对路径")
    parts = candidate.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise ApiError(400, "ARTIFACT_PATH_TRAVERSAL", "path 不允许空片段、. 或 ..")
    if not _SAFE_PATH.match(candidate):
        raise ApiError(400, "ARTIFACT_PATH_INVALID", "path 含不允许的字符")
    if kind in _MARKDOWN_KINDS and not candidate.endswith(".md"):
        # t_a7e0a397：SKILL 目录下允许**文本脚本**（skills/<name>/scripts/x.py），
        # 但它们只参与落盘，不进 system_prompt；扩展名白名单 + 结构/层级校验。
        if not (kind == "SKILL" and is_allowed_skill_script(candidate)):
            raise ApiError(
                400,
                "ARTIFACT_EXTENSION",
                f"{kind} 只允许 .md 文件" if kind != "SKILL"
                else "SKILL 只允许 .md 文档与 skills/<name>/ 下的文本脚本"
                     "（.py/.sh/.js/.mjs）",
            )
    if kind == "SKILL" and is_skill_asset_path(candidate):
        try:
            candidate = validate_skill_file_path(candidate)
        except SkillPathError as exc:
            raise ApiError(400, "ARTIFACT_PATH_INVALID", str(exc)) from exc
    # 解析后必须仍位于 profile 目录之下（双保险）
    resolved = "/workspace/profile/" + candidate
    if "/../" in resolved or not resolved.startswith("/workspace/profile/"):
        raise ApiError(400, "ARTIFACT_PATH_TRAVERSAL", "path 解析后越出 Profile 目录")
    return candidate


def create_artifact(
    db: Session,
    *,
    profile: Profile,
    kind: str,
    path: str | None,
    body: str,
    created_by: str | None,
    status: str = "draft",
    allow_legacy_skill: bool = False,
) -> ProfileArtifact:
    """新建版本。默认 ``draft``：**草稿不影响线上**（M-09 / UI-08）。

    只有经过 ``publish_artifact`` 的版本才是"生效版本"；导入（restore）路径可以显式
    传 ``status="published"`` 保留"导入即生效"的语义。

    **v1.1 W2-3 / 裁决 D3（立刻删除 legacy SKILL）**：``kind='SKILL'`` 的写入路径已下线，
    默认直接 ``400 SKILL_ARTIFACT_DEPRECATED``（技能改由独立技能库
    ``/api/v1/skills`` + Profile 绑定管理）。唯一例外是 1.0 备份导入/回填工具这类
    **legacy 数据搬运用途**，必须显式传 ``allow_legacy_skill=True``；导入完成后由
    ``skill_backfill_service`` 立即 migrate + delete，不在库内留下 legacy 行。
    """
    if kind == "SKILL" and not allow_legacy_skill:
        raise ApiError(
            400,
            "SKILL_ARTIFACT_DEPRECATED",
            "Profile 制品 kind='SKILL' 已下线（v1.1 裁决 D3）：技能请改用独立技能库 "
            "API（POST /api/v1/skills 建技能 → 版本/文件接口写内容 → "
            "/api/v1/profiles/{id}/skills 挂载绑定）；存量 legacy SKILL 请先运行 "
            "scripts/backfill_skill_model.py 回填（migrate+delete）",
            details={
                "kind": "SKILL",
                "replacement": "/api/v1/skills",
                "bind": "/api/v1/profiles/{profile_id}/skills",
                "backfill": "scripts/backfill_skill_model.py",
            },
        )
    normalized = normalize_artifact_path(kind, path)
    if not isinstance(body, str) or not body.strip():
        raise ApiError(400, "ARTIFACT_EMPTY", "artifact 内容不能为空")
    if len(body.encode("utf-8")) > _MAX_ARTIFACT_BYTES:
        raise ApiError(413, "ARTIFACT_TOO_LARGE", "artifact 内容超过 256KB")
    if kind == "SKILL" and is_skill_asset_path(normalized):
        # SEC-008 内容约束：技能脚本必须是文本、无 NUL、不超上限（与落盘侧同源）。
        try:
            validate_skill_file_body(normalized, body)
        except SkillPathError as exc:
            raise ApiError(400, "ARTIFACT_CONTENT_INVALID", str(exc)) from exc
        existing_paths = db.scalars(
            select(ProfileArtifact.path)
            .where(
                ProfileArtifact.profile_id == profile.id,
                ProfileArtifact.kind == "SKILL",
            )
            .distinct()
        ).all()
        skill_paths = {item for item in existing_paths if is_skill_asset_path(item)}
        if normalized not in skill_paths and len(skill_paths) >= MAX_SKILL_FILES:
            raise ApiError(
                400,
                "ARTIFACT_TOO_MANY_SKILL_FILES",
                f"该 Profile 的技能文件数已达上限 {MAX_SKILL_FILES}",
                details={"profile_id": profile.id, "count": len(skill_paths)},
            )
    latest = db.scalar(
        select(ProfileArtifact)
        .where(
            ProfileArtifact.profile_id == profile.id,
            ProfileArtifact.kind == kind,
            ProfileArtifact.path == normalized,
        )
        .order_by(ProfileArtifact.version.desc())
    )
    version = (latest.version + 1) if latest else 1
    artifact = ProfileArtifact(
        id=str(uuid.uuid4()), profile_id=profile.id, kind=kind, path=normalized,
        version=version, sha256=_sha256(body), body=body, created_by=created_by,
        status=status, published_at=utc_now() if status == "published" else None,
        created_at=utc_now(),
    )
    db.add(artifact)
    db.flush()
    return artifact


def publish_artifact(db: Session, *, artifact: ProfileArtifact) -> ProfileArtifact:
    """把某个版本置为生效版本（M-09 / UI-08）。

    "生效版本"定义 = 同 ``(profile_id, kind, path)`` 下 ``published_at`` 最新的一条，
    因此这里不改动其它版本的状态（历史发布记录保留可审计），只推进本条的
    ``published_at``。重复发布会刷新时间戳，语义上是"重新确认为当前生效版本"。

    v1.1 W2-3（D3）：legacy ``kind='SKILL'`` 已下线，历史草稿也不允许再发布为生效
    版本（否则会造出「legacy 已删除但仍在生效」的混合态），一律
    ``400 SKILL_ARTIFACT_DEPRECATED`` 并引导走技能库 + 回填工具。
    """
    if artifact.kind == "SKILL":
        raise ApiError(
            400,
            "SKILL_ARTIFACT_DEPRECATED",
            "Profile 制品 kind='SKILL' 的发布路径已下线（v1.1 裁决 D3）：技能版本请用 "
            "POST /api/v1/skills/{skill_id}/versions/{version}/publish，并在 Profile 上"
            "挂载绑定；存量 legacy SKILL 请运行 scripts/backfill_skill_model.py 回填",
            details={
                "kind": "SKILL",
                "artifact_id": artifact.id,
                "replacement": "/api/v1/skills/{skill_id}/versions/{version}/publish",
                "backfill": "scripts/backfill_skill_model.py",
            },
        )
    artifact.status = "published"
    artifact.published_at = utc_now()
    db.add(artifact)
    db.flush()
    return artifact


def effective_artifact(
    db: Session, *, profile_id: str, kind: str, path: str
) -> ProfileArtifact | None:
    """返回某路径当前**生效**的版本（最近一次发布），没有则 ``None``。"""
    return db.scalar(
        select(ProfileArtifact)
        .where(
            ProfileArtifact.profile_id == profile_id,
            ProfileArtifact.kind == kind,
            ProfileArtifact.path == path,
            ProfileArtifact.status == "published",
        )
        .order_by(ProfileArtifact.published_at.desc(), ProfileArtifact.version.desc())
    )


def list_artifacts(db: Session, *, profile_id: str, kind: str | None = None,
                   latest_only: bool = True, published_only: bool = False,
                   status: str | None = None) -> list[ProfileArtifact]:
    query = select(ProfileArtifact).where(ProfileArtifact.profile_id == profile_id)
    if kind:
        query = query.where(ProfileArtifact.kind == kind)
    if status:
        query = query.where(ProfileArtifact.status == status)
    if published_only:
        query = query.where(ProfileArtifact.status == "published")
    rows = list(db.scalars(query.order_by(ProfileArtifact.kind, ProfileArtifact.path,
                                           ProfileArtifact.version.desc())).all())
    if not latest_only:
        return rows
    seen: set[tuple[str, str]] = set()
    latest: list[ProfileArtifact] = []
    for row in rows:
        key = (row.kind, row.path)
        if key in seen:
            continue
        seen.add(key)
        latest.append(row)
    return latest


def profile_payload(profile: Profile) -> dict[str, Any]:
    return {
        "id": profile.id, "name": profile.name, "slug": profile.slug,
        "description": profile.description, "created_by": profile.created_by,
        "created_at": profile.created_at, "updated_at": profile.updated_at,
    }


def artifact_payload(artifact: ProfileArtifact, *, include_body: bool = True) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": artifact.id, "profile_id": artifact.profile_id, "kind": artifact.kind,
        "path": artifact.path, "version": artifact.version, "sha256": artifact.sha256,
        # M-09：草稿/发布状态与生效时间（UI-08 依赖这两个字段判断"是否影响线上"）
        "status": artifact.status or "draft",
        "published_at": artifact.published_at,
        "created_by": artifact.created_by, "created_at": artifact.created_at,
    }
    if include_body:
        payload["body"] = artifact.body
    return payload


# ---------------------------------------------------------------------------
# Provider Preset
# ---------------------------------------------------------------------------
# BUG-001 / PV-003：ProviderPreset 的标准配置项是**一等字段**，不是 PV-004 额外透传参数。
# 规范名与取值范围在 ``shared.protocols.providers`` 单一定义（Console 校验 + OpenAPI 同源）。
_PROVIDER_OPTION_KEYS = frozenset(PROVIDER_OPTION_FIELDS)

#: 只读派生键：由 ``capabilities_matrix(vendor)`` 算出，不是客户可写配置项。
#: MAJOR-01：历史行与 ``GET`` 载荷里都带着它，校验前必须剔除，否则 API 自己产出的
#: 载荷会被自己拒绝（``PATCH`` 只改名 → 400「未知选项: ['capabilities']」）。
_PROVIDER_DERIVED_KEYS = frozenset({"capabilities"})


def _validate_url(value: str, field: str) -> str:
    # 统一走 url_policy：scheme / userinfo / query / 链路本地与云元数据地址（MINOR-02/05）。
    return validate_outbound_url(value, field)


def validate_provider_base_url(value: str) -> str:
    """供 Provider 写入与 CR-003 模型发现共用的 Base URL 校验。"""
    return _validate_url(value, "base_url")


def _require_secret(db: Session, secret_ref_id: str | None) -> str | None:
    if not secret_ref_id:
        return None
    if db.get(Secret, secret_ref_id) is None:
        raise ApiError(400, "SECRET_NOT_FOUND", "secret_ref_id 指向的密钥不存在")
    return secret_ref_id


def validate_provider_options(
    db: Session, *, base_url: str, model_id: str, provider_kind: str,
    options: dict[str, Any] | None,
) -> dict[str, Any]:
    # BUG-001：先把 PV-003 标准字段的历史别名（context_window / timeout_seconds）
    # 归一为规范名，再做白名单校验 —— 这两个字段属于一等配置项，绝不能被当作
    # PV-004「额外透传参数」拒绝。
    try:
        options, _aliases = canonicalize_provider_options(options)
    except ProviderSpecError as exc:
        raise ApiError(400, "INVALID_PROVIDER_OPTION", str(exc)) from exc
    # MAJOR-01：capabilities 是只读派生字段，不参与白名单校验，也绝不落库。
    options = {k: v for k, v in options.items() if k not in _PROVIDER_DERIVED_KEYS}
    unknown = set(options) - set(_PROVIDER_OPTION_KEYS)
    if unknown:
        raise ApiError(
            400, "INVALID_PROVIDER_OPTION",
            f"未知选项: {sorted(unknown)}；支持的标准配置项: {sorted(_PROVIDER_OPTION_KEYS)}",
        )
    vendor = normalize_vendor(
        options.get("vendor") or detect_vendor(base_url=base_url, model=model_id)
    )
    cleaned: dict[str, Any] = {"vendor": vendor}

    def _range(key: str, cast, low, high, default):
        value = options.get(key, default)
        try:
            parsed = cast(value)
        except (TypeError, ValueError) as exc:
            raise ApiError(400, "INVALID_PROVIDER_OPTION", f"{key} 类型非法") from exc
        if not (low <= parsed <= high):
            raise ApiError(400, "INVALID_PROVIDER_OPTION", f"{key} 必须在 {low}~{high}")
        cleaned[key] = parsed

    def _token_limit(key: str, bounds: tuple[int, int], default: int) -> None:
        """token 上限字段：接受整数或带 K/M 单位的字符串（K=1024 / M=1048576，不分大小写）。

        ``bounds`` 由调用方在**每次请求**现取（``max_tokens_range()`` /
        ``context_window_tokens_range()``），所以改 .env 的
        ``FA_CONFIG_MAX_OUTPUT_TOKENS`` / ``FA_CONFIG_MAX_INPUT_TOKENS`` 后下一条请求
        立刻按新上限判 —— 与发布前 validate 的契约 Schema 同源（``sync_token_bounds``）。
        """
        value = options.get(key, default)
        try:
            parsed = parse_token_limit(value)
        except TokenUnitError as exc:
            raise ApiError(400, "INVALID_PROVIDER_OPTION", f"{key} 类型非法：{exc}") from exc
        low, high = bounds
        if not (low <= parsed <= high):
            # v1.3 B4：文案双写人类口径（``1~384K（393216）``），判定仍用精确 int。
            raise ApiError(
                400, "INVALID_PROVIDER_OPTION",
                f"{key} 必须在 {humanize_token_limit(low)}~{humanize_token_limit(high)}",
            )
        # 单位字符串在落库前已归一为 int（存储恒为 int，读路径不再需要解析）
        cleaned[key] = parsed

    def _token_default(default: int, bounds: tuple[int, int]) -> int:
        """env 把上限收得比内置默认值还小时，默认值跟着收紧。

        MINOR-3（t_9bd98757）：否则 ``FA_CONFIG_MAX_OUTPUT_TOKENS=512`` 时「不填
        max_tokens」的请求会用 1024 去撞 512 的上限，得到「必须在 1~512」的 400 ——
        默认值本身不合规，整条 wizard 被锁死。下限一侧由 ``_positive_env_int`` 钳制，
        区间不会倒置。
        """
        return max(bounds[0], min(default, bounds[1]))

    _range(OPTION_TIMEOUT_MS, int, *TIMEOUT_MS_RANGE, TIMEOUT_MS_DEFAULT)
    # t_f9c88ee8：上限与发布前 validate 的契约 Schema 同源，且由 env 配置 + 接受 K/M 单位。
    output_bounds = max_tokens_range()
    _token_limit(OPTION_MAX_TOKENS, output_bounds, _token_default(MAX_TOKENS_DEFAULT, output_bounds))
    _range("temperature", float, 0.0, 2.0, 0.2)
    # CR-002：下限 2048；上限默认 1M（env FA_CONFIG_MAX_INPUT_TOKENS 可调）
    input_bounds = context_window_tokens_range()
    _token_limit(
        OPTION_CONTEXT_WINDOW_TOKENS,
        input_bounds,
        _token_default(CONTEXT_WINDOW_TOKENS_DEFAULT, input_bounds),
    )
    cleaned["stream"] = bool(options.get("stream", True))
    if "enable_thinking" in options and options["enable_thinking"] is not None:
        cleaned["enable_thinking"] = bool(options["enable_thinking"])
    if options.get("reasoning_effort") is not None:
        effort = str(options["reasoning_effort"]).lower()
        if effort not in {"none", "low", "medium", "high"}:
            raise ApiError(400, "INVALID_PROVIDER_OPTION", "reasoning_effort 非法")
        cleaned["reasoning_effort"] = effort
    try:
        cleaned["extra_params"] = validate_extra_params(vendor, options.get("extra_params"))
    except ProviderSpecError as exc:
        raise ApiError(400, "PROVIDER_EXTRA_PARAM_REJECTED", str(exc)) from exc
    # 注意：不在这里写 capabilities —— 它是 vendor 的派生只读属性，由
    # ``provider_payload`` 统一算出，落库只会制造「读出来再写回去被拒」的往返缺陷。
    return cleaned


def create_provider_preset(
    db: Session, *, name: str, base_url: str, model_id: str, provider_kind: str,
    options: dict[str, Any] | None, secret_ref_id: str | None,
) -> ProviderPreset:
    if db.scalar(select(ProviderPreset).where(ProviderPreset.name == name)) is not None:
        raise ApiError(409, "PROVIDER_NAME_TAKEN", "Provider Preset 名称已存在")
    base_url = validate_provider_base_url(base_url)
    cleaned = validate_provider_options(
        db, base_url=base_url, model_id=model_id, provider_kind=provider_kind, options=options
    )
    now = utc_now()
    preset = ProviderPreset(
        id=str(uuid.uuid4()), name=name, base_url=base_url.rstrip("/"), model_id=model_id,
        provider_kind=provider_kind, options_json=json.dumps(cleaned, ensure_ascii=False),
        secret_ref_id=_require_secret(db, secret_ref_id), created_at=now, updated_at=now,
    )
    db.add(preset)
    db.flush()
    return preset


def _stored_provider_options(preset: ProviderPreset) -> dict[str, Any]:
    """库内 options 的规范化视图（历史别名归一、剔除只读派生键）。"""
    try:
        options, _aliases = canonicalize_provider_options(json_load(preset.options_json, {}))
    except ProviderSpecError:
        options = json_load(preset.options_json, {}) or {}
    return {k: v for k, v in options.items() if k not in _PROVIDER_DERIVED_KEYS}


def update_provider_preset(db: Session, preset: ProviderPreset, **changes: Any) -> ProviderPreset:
    # MAJOR-01：PATCH 是**部分更新**——只有显式提交的字段才参与校验与落库：
    # - 未提交 ``options``：直接复用库内选项（它们来自创建/上次 PATCH 的同一条校验链），
    #   不再重跑额外参数白名单。重校验只会因旧的 ``capabilities`` 键、vendor 与
    #   extra_params 的历史漂移而误报 400，让「只改名 / 只改 base_url / GET→PATCH
    #   回读"全部失败；
    # - 提交 ``options``：在库内选项之上浅合并（提交键覆盖），避免「PATCH 一个
    #   max_tokens 把 context_window_tokens 打回默认值」。
    base_url = validate_provider_base_url(changes.get("base_url", preset.base_url))
    model_id = changes.get("model_id", preset.model_id)
    provider_kind = changes.get("provider_kind", preset.provider_kind)
    stored = _stored_provider_options(preset)
    if "options" in changes:
        submitted = changes.get("options") or {}
        if not isinstance(submitted, dict):
            raise ApiError(400, "INVALID_PROVIDER_OPTION", "options 必须是 JSON 对象")
        cleaned = validate_provider_options(
            db, base_url=base_url, model_id=model_id, provider_kind=provider_kind,
            options={**stored, **submitted},
        )
    else:
        cleaned = stored
    preset.name = changes.get("name", preset.name)
    preset.base_url = base_url.rstrip("/")
    preset.model_id = model_id
    preset.provider_kind = provider_kind
    preset.options_json = json.dumps(cleaned, ensure_ascii=False)
    if "secret_ref_id" in changes:
        preset.secret_ref_id = _require_secret(db, changes["secret_ref_id"])
    preset.updated_at = utc_now()
    db.add(preset)
    db.flush()
    return preset


def provider_payload(preset: ProviderPreset) -> dict[str, Any]:
    # 历史行可能存的是别名键（context_window/timeout_seconds）：读路径同样归一，
    # 保证对外契约只暴露 PV-003 规范字段。
    options = _stored_provider_options(preset)
    # capabilities 由 vendor 派生（只读）：GET 载荷里保留该键以维持既有契约，
    # 但写入侧一律忽略它（见 _PROVIDER_DERIVED_KEYS），所以 GET→PATCH 往返可用。
    capabilities = capabilities_matrix(options.get("vendor", "generic"))
    options_payload = {**options, "capabilities": capabilities}
    return {
        "id": preset.id, "name": preset.name, "base_url": preset.base_url,
        "model_id": preset.model_id, "provider_kind": preset.provider_kind,
        "vendor": options.get("vendor", "generic"), "options": options_payload,
        "secret_ref_id": preset.secret_ref_id,
        "secret_configured": bool(preset.secret_ref_id),
        "capabilities": capabilities,
        "created_at": preset.created_at, "updated_at": preset.updated_at,
    }


# ---------------------------------------------------------------------------
# MCP Server
# ---------------------------------------------------------------------------
def validate_mcp_settings(transport: str, settings: dict[str, Any] | None) -> dict[str, Any]:
    settings = dict(settings or {})
    unknown = set(settings) - set(_MCP_SETTINGS_KEYS) - set(_MCP_INTERNAL_KEYS)
    if unknown:
        raise ApiError(400, "INVALID_MCP_SETTING", f"未知设置: {sorted(unknown)}")
    cleaned: dict[str, Any] = {}
    if transport == "stdio":
        command = str(settings.get("command") or "").strip()
        if not command or command.rsplit("/", 1)[-1] not in _SAFE_STDIO_COMMANDS:
            raise ApiError(
                400, "MCP_COMMAND_REJECTED",
                f"stdio 命令必须在白名单内: {sorted(_SAFE_STDIO_COMMANDS)}",
            )
        args = settings.get("args") or []
        if not isinstance(args, list) or len(args) > 32:
            raise ApiError(400, "MCP_ARGS_INVALID", "args 必须是最多 32 项的数组")
        for item in args:
            if not isinstance(item, str) or len(item) > 300 or _SHELL_META.search(item):
                raise ApiError(400, "MCP_ARGS_REJECTED", "args 含 shell 元字符或非法长度")
        cleaned["command"] = command
        cleaned["args"] = args
    for key, low, high in (
        ("connect_timeout_ms", 100, 120000),
        ("call_timeout_ms", 100, 300000),
        ("discover_cache_ttl_seconds", 0, 86400 * 7),
    ):
        if key in settings:
            try:
                value = int(settings[key])
            except (TypeError, ValueError) as exc:
                raise ApiError(400, "INVALID_MCP_SETTING", f"{key} 必须是整数") from exc
            if not low <= value <= high:
                raise ApiError(400, "INVALID_MCP_SETTING", f"{key} 超出范围")
            cleaned[key] = value
    allowed = settings.get("allowed_tools") or []
    if not isinstance(allowed, list) or len(allowed) > 128:
        raise ApiError(400, "MCP_ALLOWED_TOOLS_INVALID", "allowed_tools 最多 128 项")
    for item in allowed:
        if not isinstance(item, str) or not re.match(r"^[A-Za-z0-9_.:-]{1,128}$", item):
            raise ApiError(400, "MCP_ALLOWED_TOOLS_INVALID", f"非法工具名: {item!r}")
    cleaned["allowed_tools"] = allowed
    cleaned["write_approval"] = bool(settings.get("write_approval", False))
    if settings.get("env") is not None:
        env = settings["env"]
        if not isinstance(env, dict) or len(env) > 32:
            raise ApiError(400, "MCP_ENV_INVALID", "env 必须是最多 32 项的映射")
        for key, value in env.items():
            if not re.match(r"^[A-Z_][A-Z0-9_]{0,63}$", str(key)):
                raise ApiError(400, "MCP_ENV_INVALID", f"环境变量名非法: {key}")
            if not isinstance(value, str) or len(value) > 1000:
                raise ApiError(400, "MCP_ENV_INVALID", "环境变量值非法")
        cleaned["env"] = env
    if settings.get("working_dir"):
        cleaned["working_dir"] = normalize_artifact_path("OTHER", str(settings["working_dir"]))
    return cleaned


def create_mcp_server(
    db: Session, *, name: str, transport: str, endpoint: str | None,
    settings: dict[str, Any] | None, risk_level: str, secret_ref_id: str | None,
) -> McpServer:
    if db.scalar(select(McpServer).where(McpServer.name == name)) is not None:
        raise ApiError(409, "MCP_NAME_TAKEN", "MCP Server 名称已存在")
    if transport in {"http", "sse"}:
        if not endpoint:
            raise ApiError(400, "MCP_ENDPOINT_REQUIRED", f"{transport} 必须提供 endpoint")
        _validate_url(endpoint, "endpoint")
    elif transport == "stdio" and endpoint:
        raise ApiError(400, "MCP_ENDPOINT_UNEXPECTED", "stdio 不使用 endpoint")
    cleaned = validate_mcp_settings(transport, settings)
    now = utc_now()
    server = McpServer(
        id=str(uuid.uuid4()), name=name, transport=transport,
        endpoint=endpoint.rstrip("/") if endpoint else None,
        settings_json=json.dumps(cleaned, ensure_ascii=False), risk_level=risk_level,
        secret_ref_id=_require_secret(db, secret_ref_id), created_at=now, updated_at=now,
    )
    db.add(server)
    db.flush()
    return server


def update_mcp_server(db: Session, server: McpServer, **changes: Any) -> McpServer:
    existing = json_load(server.settings_json, {})
    transport = changes.get("transport", server.transport)
    settings = changes.get("settings", existing)
    endpoint = changes.get("endpoint", server.endpoint)
    if transport in {"http", "sse"}:
        if not endpoint:
            raise ApiError(400, "MCP_ENDPOINT_REQUIRED", f"{transport} 必须提供 endpoint")
        _validate_url(endpoint, "endpoint")
    elif endpoint:
        raise ApiError(400, "MCP_ENDPOINT_UNEXPECTED", "stdio 不使用 endpoint")
    cleaned = validate_mcp_settings(transport, settings)
    # 保留既有发现缓存（除非显式清理），否则每次改白名单都会丢失工具目录版本
    if not changes.get("clear_tool_cache") and existing.get("tool_cache"):
        cleaned["tool_cache"] = existing["tool_cache"]
    server.transport = transport
    server.endpoint = endpoint.rstrip("/") if endpoint else None
    server.settings_json = json.dumps(cleaned, ensure_ascii=False)
    if "risk_level" in changes:
        server.risk_level = changes["risk_level"]
    if "secret_ref_id" in changes:
        server.secret_ref_id = _require_secret(db, changes["secret_ref_id"])
    server.updated_at = utc_now()
    db.add(server)
    db.flush()
    return server


_RISK_ORDER = {"read_only": 0, "business_write": 1, "privileged": 2}
#: 形状不可识别时的 fail-closed 档位：宁可多要一次凭据，也不能把 privileged 判低。
_UNKNOWN_RISK = "privileged"


def _worst_risk(levels: "list[str]") -> str:
    worst = "read_only"
    for level in levels:
        if level in _RISK_ORDER and _RISK_ORDER[level] > _RISK_ORDER[worst]:
            worst = level
    return worst


def worst_risk_level(*levels: str | None) -> str:
    """若干**已分类**的风险档取最坏的一档（``None``/非法值忽略）。

    调用方负责先把「未知形状」按 fail-closed 归一化（``_UNKNOWN_RISK``）再传进来；
    这里只做取大，不猜形状。
    """
    return _worst_risk([level for level in levels if isinstance(level, str)])


def tool_risk_level(tool: dict[str, Any]) -> str:
    """**MCP fetch 规格**形状 ``{name, _meta|annotations}`` 的单个工具风险档。"""
    meta = tool.get("_meta") or tool.get("annotations") or {}
    level = meta.get("risk_level")
    if level is None:
        level = "read_only" if meta.get("read_only", meta.get("readOnlyHint", True)) else "business_write"
    return level if level in _RISK_ORDER else "read_only"


def cached_tool_risk_level(tool: dict[str, Any]) -> str:
    """**缓存快照**形状 ``{name, description, risk_level, allowed}`` 的权威风险档。

    SEC-007 R2 MAJOR-1：``tool_cache`` 里的 ``risk_level`` 是 discover 当时落库的
    权威标签，闸门必须**直接认它**。快照没有 ``_meta``/``annotations``，如果拿
    ``tool_risk_level`` 去套（只认 fetch 规格），privileged 会被读成 read_only——
    等于允许无凭据把 privileged 服务器「洗白」。

    形状不可识别（非 dict / 缺 ``risk_level`` / 非法值）一律 fail-closed 按最高风险
    处理；若缓存里存的是 fetch 规格形状（历史数据 / 注入），按规格口径分类。
    """
    if not isinstance(tool, dict):
        return _UNKNOWN_RISK
    level = tool.get("risk_level")
    if isinstance(level, str) and level in _RISK_ORDER:
        return level
    if isinstance(tool.get("_meta"), dict) or isinstance(tool.get("annotations"), dict):
        return tool_risk_level(tool)
    return _UNKNOWN_RISK


def cached_tools_risk_level(tools: list[dict[str, Any]] | None) -> str:
    """缓存快照集合里最坏的一档风险级。"""
    return _worst_risk([cached_tool_risk_level(tool) for tool in (tools or [])])


def classify_risk(tools: list[dict[str, Any]], configured: str) -> str:
    """fetch 规格集合的分类口径（发现路径用；已存储服务器请用 ``effective_mcp_risk``）。"""
    worst = configured if configured in _RISK_ORDER else "read_only"
    for tool in tools:
        level = tool_risk_level(tool)
        if _RISK_ORDER[level] > _RISK_ORDER[worst]:
            worst = level
    return worst


def effective_mcp_risk(
    configured: str,
    cached_tools: list[dict[str, Any]] | None = None,
    fetched_tools: list[dict[str, Any]] | None = None,
) -> str:
    """MCP 服务器**变更后的有效风险级**——create/patch/delete/discover 闸门唯一口径。

    = max(存储的权威 ``risk_level``, 缓存快照里最坏的一档, fetch 规格里最坏的一档)。

    只按 fetch 规格判定**已存储**服务器是错的：规格只在发现那一刻存在于内存，库里
    留下的是快照（没有 ``_meta``/``annotations``）。这里两条路径各用自己的形状，
    存储值/未知形状一律 fail-closed 取最高风险。
    """
    configured_level = configured if configured in _RISK_ORDER else _UNKNOWN_RISK
    fetched_level = _worst_risk([tool_risk_level(tool) for tool in (fetched_tools or [])])
    return _worst_risk([configured_level, cached_tools_risk_level(cached_tools), fetched_level])


def newly_privileged_tool_names(
    cached: list[dict[str, Any]], fetched: list[dict[str, Any]]
) -> list[str]:
    """本次发现会**新写入**的 privileged 工具名（已在缓存里授权过的不算）。

    SEC-007 R1 BLOCKER-1：`POST /mcp-servers/{id}/discover` 会把工具写进授权缓存，
    等于「新增 privileged 工具授权」。这里给出「新增」集合，供路由判定是否需要
    二次确认凭据；缓存里已有的 privileged 工具重复发现不再要求凭据（避免把日常
    刷新也卡死）。
    """
    known = {str(t.get("name")) for t in cached if cached_tool_risk_level(t) == "privileged"}
    names = {
        str(tool.get("name"))
        for tool in fetched
        if tool.get("name") and tool_risk_level(tool) == "privileged"
    }
    return sorted(names - known)


def fetched_tool_snapshot_level(tool: dict[str, Any]) -> str:
    """给发现结果打快照标签：显式顶层 ``risk_level`` 优先，否则按 fetch 规格口径。

    MINOR-1（SEC-007 R2）：旧实现只认 ``_meta.risk_level``，用 ``annotations`` 声明
    privileged 的工具会被记成 read_only，缓存标签与闸门口径漂移（导致例行刷新永久
    被卡）。这里与 ``tool_risk_level`` 同源。
    """
    level = tool.get("risk_level")
    if isinstance(level, str) and level in _RISK_ORDER:
        return level
    return tool_risk_level(tool)


def apply_discovery(
    server: McpServer, tools: list[dict[str, Any]], *, source: str = "live"
) -> dict[str, Any]:
    """把工具发现结果按版本写入缓存（MC：变更时按版本更新）。"""
    settings = json_load(server.settings_json, {})
    previous = settings.get("tool_cache") or {}
    version = int(previous.get("version", 0)) + 1
    allowed = set(settings.get("allowed_tools") or [])
    snapshot = [
        {
            "name": tool.get("name"),
            "description": str(tool.get("description") or "")[:500],
            "risk_level": fetched_tool_snapshot_level(tool),
            "allowed": (not allowed) or tool.get("name") in allowed,
        }
        for tool in tools
        if tool.get("name")
    ]
    settings["tool_cache"] = {
        "version": version,
        "discovered_at": utc_now(),
        "source": source,
        "tools": snapshot,
    }
    server.settings_json = json.dumps(settings, ensure_ascii=False)
    server.risk_level = classify_risk(tools, server.risk_level)
    server.updated_at = utc_now()
    return settings["tool_cache"]


def mcp_payload(server: McpServer, *, include_tools: bool = True) -> dict[str, Any]:
    settings = json_load(server.settings_json, {})
    cache = settings.get("tool_cache") or {}
    payload: dict[str, Any] = {
        "id": server.id, "name": server.name, "transport": server.transport,
        "endpoint": server.endpoint, "risk_level": server.risk_level,
        "settings": {k: v for k, v in settings.items() if k != "tool_cache"},
        "allowed_tools": settings.get("allowed_tools") or [],
        "secret_ref_id": server.secret_ref_id,
        "secret_configured": bool(server.secret_ref_id),
        "tool_cache_version": cache.get("version", 0),
        "tool_cache_discovered_at": cache.get("discovered_at"),
        "created_at": server.created_at, "updated_at": server.updated_at,
    }
    if include_tools:
        payload["tools"] = cache.get("tools", [])
    return payload


# ---------------------------------------------------------------------------
# Channel
# ---------------------------------------------------------------------------
def validate_channel_settings(channel_type: str, settings: dict[str, Any] | None) -> dict[str, Any]:
    """Channel 设置校验入口（契约见 ``shared.protocols.channel_schema``）。

    未知键/类型/范围仍返回 400 ``INVALID_CHANNEL_SETTING``（前端 DEF-009 验收口径不变）；
    端点类字段（长连接/出站地址）额外走 SSRF 收敛校验，scheme 不符/内嵌凭据/链路本地
    地址返回 400 ``INVALID_URL``，消息里**指名设置键**（如
    ``long_connection_url 必须是 ws/wss URL``）——MINOR-02 与部署文档示例同口径。
    """
    try:
        return normalize_channel_settings(
            channel_type, settings, url_validator=validate_channel_endpoint_url
        )
    except ChannelSettingError as exc:
        raise ApiError(400, exc.code, exc.message) from exc


def validate_channel_secret_refs(db: Session, settings: dict[str, Any] | None) -> None:
    """校验 Channel settings 里的 SecretRef 指向真实密钥（v1.3.1 方案乙）。

    与 provider ``api_key_ref`` 同口径：引用名写错在**写入侧**就 400，而不是等
    CONFIG_FETCH/长连接才发现「配了不生效」。引用可填密钥名称或密钥 id。
    """
    ref = str((settings or {}).get("bot_secret_ref") or "").strip()
    if not ref:
        return
    if secret_injection.find_secret_by_ref(db, ref) is None:
        raise ApiError(
            400, "SECRET_REF_NOT_FOUND",
            f"bot_secret_ref: 密钥引用 {ref} 不存在（请在 Console → 密钥管理先创建该密钥；"
            "引用可填密钥名称或密钥 id）",
        )


def channel_settings_schema() -> dict[str, Any]:
    """前端对齐用的设置契约（类型 / 默认值 / 范围 / 未知键行为）。"""
    return channel_settings_contract()


def create_channel(
    db: Session, *, name: str, channel_type: str, settings: dict[str, Any] | None,
    secret_ref_id: str | None, runtime_id: str | None = None,
) -> Channel:
    # MINOR-09：上限（COUNT）与 bot_id 唯一性校验都是 count-then-insert，
    # 与插入不在同一个写事务里时并发创建可以越过 16 或登记重复 bot_id。
    # 这里在**任何读之前**进临界区：SQLite = 写闸 + `BEGIN IMMEDIATE`（跨进程也只有
    # 单写者）；PG = 事务级 advisory lock（`pg_advisory_xact_lock`，提交即释放）。
    # 让「校验 + 插入」落在同一临界区内；SQLite 已在写事务中时是幂等 no-op。
    lock_critical_section(db, key=CHANNEL_LOCK_KEY)
    if db.scalar(select(Channel).where(Channel.name == name)) is not None:
        raise ApiError(409, "CHANNEL_NAME_TAKEN", "Channel 名称已存在")
    # MAJOR-03：写入侧与生效配置 Schema（``channels.maxItems``）同源限量。
    # 只在读取侧限制会让第 17 个通道写库成功、之后整份配置校验失败（CONFIG_FETCH 409），
    # 把该 Runtime 的所有配置应用/回滚一起卡死。
    total = db.scalar(select(func.count()).select_from(Channel)) or 0
    if total >= MAX_CHANNELS:
        raise ApiError(
            400, "CHANNEL_LIMIT_EXCEEDED",
            f"通道数量已达上限 {MAX_CHANNELS}（与生效配置 channels.maxItems 同源）",
        )
    cleaned = validate_channel_settings(channel_type, settings)
    validate_channel_secret_refs(db, cleaned)
    scope = _resolve_channel_runtime_scope(db, runtime_id)
    _assert_bot_id_available(db, channel_type=channel_type, settings=cleaned)
    now = utc_now()
    channel = Channel(
        id=str(uuid.uuid4()), name=name, channel_type=channel_type,
        runtime_id=scope,
        settings_json=json.dumps(cleaned, ensure_ascii=False),
        secret_ref_id=_require_secret(db, secret_ref_id), created_at=now, updated_at=now,
    )
    db.add(channel)
    db.flush()
    return channel


def update_channel(db: Session, channel: Channel, **changes: Any) -> Channel:
    # MINOR-09：与 create_channel 同源 —— bot_id 唯一性校验 + 写入必须在同一个临界区内。
    lock_critical_section(db, key=CHANNEL_LOCK_KEY)
    channel_type = changes.get("channel_type", channel.channel_type)
    settings = changes.get("settings", json_load(channel.settings_json, {}))
    cleaned = validate_channel_settings(channel_type, settings)
    validate_channel_secret_refs(db, cleaned)
    name = changes.get("name", channel.name)
    if name != channel.name:
        clash = db.scalar(select(Channel).where(Channel.name == name, Channel.id != channel.id))
        if clash is not None:
            raise ApiError(409, "CHANNEL_NAME_TAKEN", "Channel 名称已存在")
    runtime_id = channel.runtime_id
    if "runtime_id" in changes:
        runtime_id = _resolve_channel_runtime_scope(db, changes.get("runtime_id"))
    _assert_bot_id_available(
        db, channel_type=channel_type, settings=cleaned, exclude_id=channel.id
    )
    channel.name = name
    channel.channel_type = channel_type
    channel.runtime_id = runtime_id
    channel.settings_json = json.dumps(cleaned, ensure_ascii=False)
    if "secret_ref_id" in changes:
        channel.secret_ref_id = _require_secret(db, changes["secret_ref_id"])
    channel.updated_at = utc_now()
    db.add(channel)
    db.flush()
    return channel


def channel_payload(channel: Channel) -> dict[str, Any]:
    return {
        "id": channel.id, "name": channel.name, "channel_type": channel.channel_type,
        "runtime_id": channel.runtime_id,
        "settings": json_load(channel.settings_json, {}),
        "secret_ref_id": channel.secret_ref_id,
        "secret_configured": bool(channel.secret_ref_id),
        "created_at": channel.created_at, "updated_at": channel.updated_at,
    }


#: 用户白名单策略快照的取值（v1.1.1 FIX-D9，人类裁决 2026-11-27）。
WHITELIST_POLICY_OPEN_ALL = "open_all"
WHITELIST_POLICY_RESTRICTED = "restricted"


def channel_whitelist_policy(settings: dict[str, Any] | None) -> dict[str, Any]:
    """通道用户白名单策略快照（``channel.create`` / ``channel.update`` 审计标注用）。

    v1.1.1 FIX-D9（人类裁决 2026-11-27）明确**覆盖** AUD-004/需求 §6.4 的 fail-closed
    默认：``allowed_users`` 留空 = **允许所有入站用户**（``open_all``）；一旦登记用户
    则只允许白名单内用户（``restricted``）。把结论写进审计 ``detail``，让「这次保存后
    通道对所有人开放 / 收紧到白名单」在审计面直接可读，而不必反解整份 settings。
    """
    raw = (settings or {}).get("allowed_users") or []
    users = (
        [str(user).strip() for user in raw if str(user).strip()]
        if isinstance(raw, (list, tuple))
        else []
    )
    return {
        "whitelist_policy": (
            WHITELIST_POLICY_RESTRICTED if users else WHITELIST_POLICY_OPEN_ALL
        ),
        "allowed_users_count": len(users),
    }


def _resolve_channel_runtime_scope(db: Session, runtime_id: str | None) -> str | None:
    """确定通道归属的 Runtime（MAJOR-02）。

    - 显式指定：必须存在（404），否则 409 会让「写入了却永远收不到配置」无声发生；
    - 未指定：只有 0 个 Runtime 时留空（开发/测试尚未注册设备）；恰好 1 个时直接归属
      （单 Runtime 部署行为不回归）；多于 1 个时必须显式指定，避免同一个 bot 被多个
      Runtime 同时建连（400 ``CHANNEL_RUNTIME_REQUIRED``）。
    """
    if runtime_id:
        runtime = db.get(Runtime, runtime_id)
        if runtime is None:
            raise ApiError(404, "RUNTIME_NOT_FOUND", f"Runtime {runtime_id} 不存在")
        return runtime.id
    total = db.scalar(select(func.count()).select_from(Runtime)) or 0
    if total == 0:
        return None
    if total == 1:
        runtime = db.scalars(select(Runtime).order_by(Runtime.created_at, Runtime.id)).first()
        return runtime.id if runtime is not None else None
    raise ApiError(
        400, "CHANNEL_RUNTIME_REQUIRED",
        "存在多个 Runtime，创建通道必须显式指定 runtime_id（同一 bot_id 只允许一个 Runtime 建连）",
    )


def _wecom_bot_id(channel_type: str, settings: dict[str, Any]) -> str:
    if channel_type != "wecom":
        return ""
    return str(settings.get("bot_id") or "").strip()


def _assert_bot_id_available(
    db: Session,
    *,
    channel_type: str,
    settings: dict[str, Any],
    exclude_id: str | None = None,
) -> None:
    """同一 ``bot_id`` 只允许登记一次（因此只可能被一个 Runtime 建连）。

    企微长连接侧同一个 bot 被两个连接订阅会互相踢线；这里在写入侧直接拒绝，
    比运行期靠退避重连兜底更可靠（复审 MAJOR-02）。
    """
    bot_id = _wecom_bot_id(channel_type, settings)
    if not bot_id:
        return
    rows = db.scalars(select(Channel).where(Channel.channel_type == "wecom")).all()
    for row in rows:
        if exclude_id is not None and row.id == exclude_id:
            continue
        other = json_load(row.settings_json, {})
        if str(other.get("bot_id") or "").strip() != bot_id:
            continue
        owner = row.runtime_id or "未归属（历史）"
        raise ApiError(
            409, "CHANNEL_BOT_CONFLICT",
            f"bot_id {bot_id} 已被通道 {row.name}（runtime={owner}）占用；"
            "同一 bot_id 只允许一个 Runtime 建连",
        )
