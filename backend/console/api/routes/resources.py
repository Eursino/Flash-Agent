"""B-06 资源清单 REST API（需求 §7.3）。

端点（全部带 RBAC + 资源 scope + 审计）：

- ``/profiles``、``/profiles/{id}/artifacts``：SOUL/AGENTS/Skills 版本化，防目录穿越；
- ``/provider-presets``：模型预设，额外参数白名单；
- ``/mcp-servers``、``/mcp-servers/{id}/discover``：传输/工具白名单/风险分级/发现缓存；
- ``/channels``：企微等 Channel 配置。

读权限 = 对应 ``*_READ``；写权限 = 对应 ``*_WRITE``。这些是全局资源，写操作要求
全局范围（``require_global``），避免用 runtime scope 绕过配置中心治理。

DEF-015（WC-006）：``/channels/{id}/approvals`` 查询写审批列表、``/channels/{id}/approve``
批准/拒绝；两者都经 ``CHANNEL_COMMAND`` 下发到归属 Runtime，执行权由 Runtime 的原子
``claim`` 保证「最多执行一次」。
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Header, Query, Request

from console.api.deps import DbSession, PrincipalDep, client_ip, request_id
from console.api.errors import ApiError
from console.api.responses import ok, page
from console.api.schemas import (
    ArtifactCreate,
    ArtifactOut,
    ChannelApprovalOut,
    ChannelApproveOut,
    ChannelApproveRequest,
    ChannelCommandOut,
    ChannelCommandRequest,
    ChannelCreate,
    ChannelOut,
    ChannelPatch,
    ChannelSettingsSchemaOut,
    DataEnvelope,
    McpServerCreate,
    McpServerOut,
    McpServerPatch,
    PageEnvelope,
    ProfileCreate,
    ProfileOut,
    ProfilePatch,
    ProviderDiscoverModelsRequest,
    ProviderModelsOut,
    ProviderPresetCreate,
    ProviderPresetOut,
    ProviderPresetPatch,
)
from console.control.hub import CommandTimeout, DeviceOffline
from console.db.models import (
    Channel,
    Confirmation,
    McpServer,
    Profile,
    ProfileArtifact,
    ProviderPreset,
    Runtime,
    Secret,
)
from console.services import (
    confirmation_service,
    provider_discovery,
    resource_service,
    secret_service,
)
from console.services.audit_service import (
    NO_POST_VALUE,
    NO_PRIOR_VALUE,
    record_audit,
    record_failure_audit_committed,
)
from shared.protocols.channel_schema import channel_settings_contract
from shared.protocols.envelope import EnvelopeType
from shared.protocols.roles import Permission
from shared.protocols.urls import redact_urls

router = APIRouter(tags=["resources"])

logger = logging.getLogger("flashagent.console")


def _audit(request: Request, db, principal, action: str, target_type: str, target_id: str,
           *, before: Any = NO_PRIOR_VALUE, after: Any = NO_POST_VALUE,
           outcome: str = "success",
           detail: dict[str, Any] | None = None) -> None:  # noqa: ANN001
    """SEC-005：默认按「目标不存在 / 目标已不存在」语义快照补齐前后哈希。

    创建/首次登记类调用只传 ``after``；删除类调用只传 ``before``；更新与命令类
    调用必须显式传两者（口径见 ``docs/security/audit_before_after.md``）。
    """
    record_audit(
        db, action=action, target_type=target_type, target_id=target_id, outcome=outcome,
        actor_id=principal.user_id, request_id=request_id(request) or None,
        ip_address=client_ip(request) or None, before=before, after=after, detail=detail,
    )


def _audit_failure_committed(request: Request, db, principal, action: str, target_type: str,
                             target_id: str, *, before: Any, after: Any,
                             detail: dict[str, Any] | None = None) -> bool:  # noqa: ANN001
    """失败审计：写后**立即独立提交**，保证审计不随业务异常回滚丢失（AUD-006 M-1）。

    ``deps.get_db`` 在请求以异常结束时 ``rollback()``——凡是「写审计 → 抛错」的分支
    （discover 失败、审批失败、发布被拒…）都必须走本函数，否则审计面看不到任何失败。
    口径与提交语义集中在 ``record_failure_audit_committed``（审计写失败只告警，不改变
    原本的错误响应）。
    """
    return record_failure_audit_committed(
        db, action=action, target_type=target_type, target_id=target_id,
        actor_id=principal.user_id, request_id=request_id(request) or None,
        ip_address=client_ip(request) or None, before=before, after=after, detail=detail,
    )


# ---------------------------------------------------------------------------
# Profiles / Artifacts
# ---------------------------------------------------------------------------
@router.get("/profiles", response_model=PageEnvelope[ProfileOut], summary="Profile 列表")
def list_profiles(
    request: Request, db: DbSession, principal: PrincipalDep,
    page_no: int = Query(1, alias="page", ge=1),
    page_size: int = Query(20, ge=1, le=100),
):
    principal.require(Permission.PROFILES_READ)
    query = db.query(Profile).order_by(Profile.created_at)
    total = query.count()
    items = query.offset((page_no - 1) * page_size).limit(page_size).all()
    return page(request, [resource_service.profile_payload(p) for p in items],
                total=total, page_no=page_no, page_size=page_size)


@router.post("/profiles", response_model=DataEnvelope[ProfileOut], status_code=201,
             summary="创建 Agent Profile")
def create_profile(payload: ProfileCreate, request: Request, db: DbSession,
                   principal: PrincipalDep):
    principal.require_global(Permission.PROFILES_WRITE)
    profile = resource_service.create_profile(
        db, name=payload.name, slug=payload.slug, description=payload.description,
        created_by=principal.user_id,
    )
    _audit(request, db, principal, "profile.create", "profile", profile.id,
           after={"slug": profile.slug, "name": profile.name})
    return ok(request, resource_service.profile_payload(profile))


@router.get("/profiles/{profile_id}", response_model=DataEnvelope[ProfileOut],
            summary="Profile 详情")
def get_profile(profile_id: str, request: Request, db: DbSession, principal: PrincipalDep):
    principal.require(Permission.PROFILES_READ)
    profile = db.get(Profile, profile_id)
    if profile is None:
        raise ApiError(404, "PROFILE_NOT_FOUND", "Profile 不存在")
    return ok(request, resource_service.profile_payload(profile))


@router.patch("/profiles/{profile_id}", response_model=DataEnvelope[ProfileOut],
              summary="更新 Profile")
def patch_profile(profile_id: str, payload: ProfilePatch, request: Request, db: DbSession,
                  principal: PrincipalDep):
    principal.require_global(Permission.PROFILES_WRITE)
    profile = db.get(Profile, profile_id)
    if profile is None:
        raise ApiError(404, "PROFILE_NOT_FOUND", "Profile 不存在")
    before = resource_service.profile_payload(profile)
    if payload.name is not None:
        profile.name = payload.name
    if payload.description is not None:
        profile.description = payload.description
    profile.updated_at = resource_service.utc_now()
    db.add(profile)
    db.flush()
    _audit(request, db, principal, "profile.update", "profile", profile.id,
           before=before, after=resource_service.profile_payload(profile))
    return ok(request, resource_service.profile_payload(profile))


@router.delete("/profiles/{profile_id}", response_model=DataEnvelope[ProfileOut],
               summary="删除 Profile（需先删除版本化文件）")
def delete_profile(profile_id: str, request: Request, db: DbSession, principal: PrincipalDep):
    principal.require_global(Permission.PROFILES_WRITE)
    profile = db.get(Profile, profile_id)
    if profile is None:
        raise ApiError(404, "PROFILE_NOT_FOUND", "Profile 不存在")
    if db.query(ProfileArtifact).filter(ProfileArtifact.profile_id == profile_id).count():
        raise ApiError(409, "PROFILE_HAS_ARTIFACTS", "Profile 仍有版本化文件，禁止删除")
    payload = resource_service.profile_payload(profile)
    db.delete(profile)
    db.flush()
    _audit(request, db, principal, "profile.delete", "profile", profile_id, before=payload)
    return ok(request, payload)


@router.get("/profiles/{profile_id}/artifacts", response_model=PageEnvelope[ArtifactOut],
            summary="Profile 文件列表（默认只返回各 path 最新版本）")
def list_artifacts(
    profile_id: str, request: Request, db: DbSession, principal: PrincipalDep,
    kind: str | None = Query(None),
    latest_only: bool = Query(True),
    include_body: bool = Query(False),
    status: str | None = Query(None, pattern="^(draft|published)$",
                               description="M-09：按草稿/已发布过滤"),
    effective_only: bool = Query(False, description="只返回每个 path 当前生效（最近发布）版本"),
    page_no: int = Query(1, alias="page", ge=1),
    page_size: int = Query(50, ge=1, le=100),
):
    principal.require(Permission.PROFILES_READ)
    if db.get(Profile, profile_id) is None:
        raise ApiError(404, "PROFILE_NOT_FOUND", "Profile 不存在")
    rows = resource_service.list_artifacts(
        db, profile_id=profile_id, kind=kind, latest_only=latest_only,
        published_only=effective_only, status=status,
    )
    total = len(rows)
    window = rows[(page_no - 1) * page_size: page_no * page_size]
    items = [resource_service.artifact_payload(a, include_body=include_body) for a in window]
    return page(request, items, total=total, page_no=page_no, page_size=page_size)


@router.post("/profiles/{profile_id}/artifacts", response_model=DataEnvelope[ArtifactOut],
             status_code=201,
             summary="创建新版本文件（SOUL/AGENTS/USER/MEMORY/OTHER；SKILL 已下线，"
                     "返回 400 SKILL_ARTIFACT_DEPRECATED）")
def create_artifact(profile_id: str, payload: ArtifactCreate, request: Request, db: DbSession,
                    principal: PrincipalDep):
    principal.require_global(Permission.PROFILES_WRITE)
    profile = db.get(Profile, profile_id)
    if profile is None:
        raise ApiError(404, "PROFILE_NOT_FOUND", "Profile 不存在")
    artifact = resource_service.create_artifact(
        db, profile=profile, kind=payload.kind, path=payload.path, body=payload.body,
        created_by=principal.user_id,
    )
    _audit(request, db, principal, "profile.artifact.create", "profile_artifact", artifact.id,
           after={"profile_id": profile_id, "kind": artifact.kind, "path": artifact.path,
                  "version": artifact.version, "sha256": artifact.sha256})
    return ok(request, resource_service.artifact_payload(artifact))


@router.post("/profiles/{profile_id}/artifacts/{artifact_id}:publish",
             response_model=DataEnvelope[ArtifactOut], summary="发布文件版本（草稿 → 生效）")
def publish_artifact(
    profile_id: str, artifact_id: str, request: Request, db: DbSession, principal: PrincipalDep
):
    """M-09 / UI-08：把某个版本置为生效版本。

    发布需要 ``PROFILES_WRITE``（与创建草稿同权限档）；``artifact`` 必须属于该
    ``profile_id``，否则 404（不泄漏存在性）。重复发布幂等：刷新 ``published_at``。
    """
    principal.require_global(Permission.PROFILES_WRITE)
    artifact = db.get(ProfileArtifact, artifact_id)
    if artifact is None or artifact.profile_id != profile_id:
        raise ApiError(404, "ARTIFACT_NOT_FOUND", "文件版本不存在")
    published = resource_service.publish_artifact(db, artifact=artifact)
    # N-05：发布后用「生效版本」查询确认本次发布确实成为该路径的生效版本
    #（同 (profile_id, kind, path) 下 published_at 最新的一条），并写进审计 before/after，
    # 让"草稿不影响线上"的语义有真实调用点而不是死代码。
    effective = resource_service.effective_artifact(
        db, profile_id=profile_id, kind=published.kind, path=published.path
    )
    _audit(request, db, principal, "profile.artifact.publish", "profile_artifact", artifact.id,
           before={"status": artifact.status, "version": artifact.version,
                   "effective": False},
           after={"profile_id": profile_id, "kind": published.kind, "path": published.path,
                  "version": published.version, "sha256": published.sha256,
                  "status": published.status,
                  "effective_artifact_id": effective.id if effective else None,
                  "effective_version": effective.version if effective else None})
    return ok(request, resource_service.artifact_payload(published))


@router.get("/profile-artifacts/{artifact_id}", response_model=DataEnvelope[ArtifactOut],
            summary="文件指定版本")
def get_artifact(artifact_id: str, request: Request, db: DbSession, principal: PrincipalDep):
    principal.require(Permission.PROFILES_READ)
    artifact = db.get(ProfileArtifact, artifact_id)
    if artifact is None:
        raise ApiError(404, "ARTIFACT_NOT_FOUND", "文件版本不存在")
    return ok(request, resource_service.artifact_payload(artifact))


# ---------------------------------------------------------------------------
# Provider Presets
# ---------------------------------------------------------------------------
@router.get("/provider-presets", response_model=PageEnvelope[ProviderPresetOut],
            summary="模型预设列表")
def list_provider_presets(
    request: Request, db: DbSession, principal: PrincipalDep,
    page_no: int = Query(1, alias="page", ge=1),
    page_size: int = Query(20, ge=1, le=100),
):
    principal.require(Permission.PROVIDERS_READ)
    query = db.query(ProviderPreset).order_by(ProviderPreset.created_at)
    total = query.count()
    items = query.offset((page_no - 1) * page_size).limit(page_size).all()
    return page(request, [resource_service.provider_payload(p) for p in items],
                total=total, page_no=page_no, page_size=page_size)


def _resolve_discovery_target(
    db, payload: ProviderDiscoverModelsRequest,  # noqa: ANN001
) -> tuple[str, str | None, str, str | None]:
    """解析发现目标：``(base_url, api_key, auth_mode, preset_id)``。

    规则（禁止歧义）：
    - ``preset_id`` 与 ``base_url`` 互斥；
    - ``api_key`` 与 ``secret_ref_id`` 互斥（避免"到底用了哪个密钥"说不清）；
    - 只给 ``secret_ref_id`` → 解密密文走现有 AES-GCM 链路；都不给 → 无密钥模式。
    """
    preset_id = (payload.preset_id or "").strip() or None
    base_url = (payload.base_url or "").strip() or None
    if preset_id and base_url:
        raise ApiError(400, "DISCOVERY_TARGET_CONFLICT",
                       "preset_id 与 base_url 只能二选一（preset 已含 Base URL）")
    if not preset_id and not base_url:
        raise ApiError(400, "DISCOVERY_TARGET_REQUIRED",
                       "必须提供 base_url 或 preset_id 之一")
    if payload.api_key and payload.secret_ref_id:
        raise ApiError(400, "DISCOVERY_CREDENTIAL_CONFLICT",
                       "api_key 与 secret_ref_id 只能二选一")

    preset_secret_ref: str | None = None
    if preset_id:
        preset = db.get(ProviderPreset, preset_id)
        if preset is None:
            raise ApiError(404, "PROVIDER_NOT_FOUND", "模型预设不存在")
        base_url = preset.base_url
        preset_secret_ref = preset.secret_ref_id

    base_url = resource_service.validate_provider_base_url(base_url or "")

    if payload.api_key:
        return base_url, payload.api_key, "inline", preset_id
    secret_ref_id = payload.secret_ref_id or preset_secret_ref
    if secret_ref_id:
        secret = db.get(Secret, secret_ref_id)
        if secret is None:
            raise ApiError(400, "SECRET_NOT_FOUND", "secret_ref_id 指向的密钥不存在")
        api_key = secret_service.decrypt_secret(secret) or None
        mode = "secret_ref" if payload.secret_ref_id else "preset_secret_ref"
        return base_url, api_key, mode, preset_id
    return base_url, None, "none", preset_id


@router.post("/provider-presets/discover-models",
             response_model=DataEnvelope[ProviderModelsOut],
             summary="连接上游并加载模型 ID 列表（PV-005 / CR-003）")
def discover_provider_models(
    payload: ProviderDiscoverModelsRequest, request: Request, db: DbSession,
    principal: PrincipalDep,
):
    # 配置编辑者（config_editor）就能做连接发现：这是"编辑草稿/测试连接"的组成部分，
    # 因此接受 providers:write 或 configs:write 任一 —— 但**必须是全局范围**
    # （MINOR-01）：ProviderPreset 是全局资源，其余写端点一律 require_global；
    # 用 scope-blind 判定会让 group-scope 编辑者拿到"让 Console 向外发一次任意
    # HTTP GET"的全局能力，与 SSRF 边界叠加即成为网络探测原语。
    principal.require_any_global(Permission.PROVIDERS_WRITE, Permission.CONFIGS_WRITE)
    settings = request.app.state.settings
    preset_id = (payload.preset_id or "").strip() or None
    audit_target = preset_id or "inline"
    try:
        base_url, api_key, auth_mode, preset_id = _resolve_discovery_target(db, payload)
        timeout_ms = payload.timeout_ms or settings.provider_discovery_timeout_ms
        models, upstream_status = provider_discovery.discover_models(
            base_url=base_url,
            api_key=api_key,
            timeout_ms=timeout_ms,
            transport=getattr(request.app.state, "provider_discovery_transport", None),
        )
    except ApiError as exc:
        # 失败同样留痕（不含任何密钥材料；detail 里只有错误码与 HTTP 状态）。
        # 注意：请求以异常结束时依赖层会 rollback，所以失败审计必须显式提交
        # （AUD-006 M-1 起统一走 ``_audit_failure_committed``）。
        _audit_failure_committed(
            request, db, principal, "provider.preset.discover_models", "provider_preset",
            audit_target,
            before={"discovered": False},
            after={"discovered": False, "error_code": exc.code,
                   "http_status": exc.status_code},
            detail={"error_code": exc.code, "http_status": exc.status_code},
        )
        raise
    record_audit(
        db, action="provider.preset.discover_models", target_type="provider_preset",
        target_id=audit_target, outcome="success",
        actor_id=principal.user_id, request_id=request_id(request) or None,
        ip_address=client_ip(request) or None,
        before={"discovered": False},
        after={"discovered": True, "model_count": len(models),
               "upstream_status": upstream_status, "auth_mode": auth_mode},
        detail={"base_url": base_url, "auth_mode": auth_mode,
                "model_count": len(models), "upstream_status": upstream_status},
    )
    return ok(request, {
        "base_url": base_url, "preset_id": preset_id, "auth_mode": auth_mode,
        "models": models, "count": len(models), "upstream_status": upstream_status,
    })


@router.post("/provider-presets", response_model=DataEnvelope[ProviderPresetOut],
             status_code=201, summary="创建模型预设")
def create_provider_preset(payload: ProviderPresetCreate, request: Request, db: DbSession,
                           principal: PrincipalDep):
    principal.require_global(Permission.PROVIDERS_WRITE)
    preset = resource_service.create_provider_preset(
        db, name=payload.name, base_url=payload.base_url, model_id=payload.model_id,
        provider_kind=payload.provider_kind, options=payload.options,
        secret_ref_id=payload.secret_ref_id,
    )
    _audit(request, db, principal, "provider.preset.create", "provider_preset", preset.id,
           after={"name": preset.name, "base_url": preset.base_url,
                  "model_id": preset.model_id})
    return ok(request, resource_service.provider_payload(preset))


@router.get("/provider-presets/{preset_id}", response_model=DataEnvelope[ProviderPresetOut],
            summary="模型预设详情")
def get_provider_preset(preset_id: str, request: Request, db: DbSession,
                        principal: PrincipalDep):
    principal.require(Permission.PROVIDERS_READ)
    preset = db.get(ProviderPreset, preset_id)
    if preset is None:
        raise ApiError(404, "PROVIDER_NOT_FOUND", "模型预设不存在")
    return ok(request, resource_service.provider_payload(preset))


@router.patch("/provider-presets/{preset_id}", response_model=DataEnvelope[ProviderPresetOut],
              summary="更新模型预设")
def patch_provider_preset(preset_id: str, payload: ProviderPresetPatch, request: Request,
                          db: DbSession, principal: PrincipalDep):
    principal.require_global(Permission.PROVIDERS_WRITE)
    preset = db.get(ProviderPreset, preset_id)
    if preset is None:
        raise ApiError(404, "PROVIDER_NOT_FOUND", "模型预设不存在")
    changes = payload.model_dump(exclude_unset=True)
    before = resource_service.provider_payload(preset)
    resource_service.update_provider_preset(db, preset, **changes)
    _audit(request, db, principal, "provider.preset.update", "provider_preset", preset.id,
           before=before, after=resource_service.provider_payload(preset))
    return ok(request, resource_service.provider_payload(preset))


@router.delete("/provider-presets/{preset_id}", status_code=204, summary="删除模型预设")
def delete_provider_preset(preset_id: str, request: Request, db: DbSession,
                           principal: PrincipalDep):
    principal.require_global(Permission.PROVIDERS_WRITE)
    preset = db.get(ProviderPreset, preset_id)
    if preset is None:
        raise ApiError(404, "PROVIDER_NOT_FOUND", "模型预设不存在")
    before = resource_service.provider_payload(preset)
    db.delete(preset)
    db.flush()
    _audit(request, db, principal, "provider.preset.delete", "provider_preset", preset_id,
           before=before)


# ---------------------------------------------------------------------------
# MCP Servers
# ---------------------------------------------------------------------------
def _mcp_cached_tools(server: McpServer | None) -> list[dict[str, Any]]:
    """已存储服务器的工具缓存快照（``settings_json.tool_cache.tools``）。"""
    if server is None:
        return []
    settings = resource_service.json_load(server.settings_json, {})
    tools = (settings.get("tool_cache") or {}).get("tools") or []
    return tools if isinstance(tools, list) else []


def _mcp_change_needs_confirmation(server: McpServer | None, resulting_risk: str) -> bool:
    """SEC-007：MCP 变更是否属高风险，需要二次确认凭据。

    口径 = **变更涉及的有效风险级** = max(变更后的配置值, **变更前的存储 ``risk_level``**,
    缓存快照里最坏的一档)，收敛在 ``resource_service.effective_mcp_risk``。缓存侧按
    快照自己的 ``risk_level`` 标签判定——快照形状没有 ``_meta``/``annotations``，喂给
    fetch 规格分类器会把 privileged 读成 read_only，等于允许无凭据把 privileged 服务器
    「洗白」后任意 patch/delete（SEC-007 R2 MAJOR-1）。形状不可识别 → fail-closed 按
    最高风险处理。

    这样「给一个 read_only 的 server 授权一个 privileged 工具」、「带着 privileged 缓存
    把配置降级」以及「privileged 配置 + 空缓存先把风险级降下来」都会触发闸门，而不是
    只盯着变更后的 ``risk_level`` 字段。
    """
    stored_risk = server.risk_level if server is not None else None
    return confirmation_service.mcp_change_is_high_risk(
        _mcp_cached_tools(server), resulting_risk, stored_risk=stored_risk
    )


def _require_mcp_confirmation(
    db, request: Request, principal, *, action: str, server_id: str,  # noqa: ANN001
    intent: Any, confirmation_id: str | None, token: str | None,
) -> Confirmation:
    return confirmation_service.enforce(
        db, principal=principal, action=action, target_type="mcp_server",
        target_id=server_id, intent=intent, confirmation_id=confirmation_id,
        token=token, request_id=request_id(request) or None,
        ip_address=client_ip(request) or None,
    )


@router.get("/mcp-servers", response_model=PageEnvelope[McpServerOut], summary="MCP Server 列表")
def list_mcp_servers(
    request: Request, db: DbSession, principal: PrincipalDep,
    page_no: int = Query(1, alias="page", ge=1),
    page_size: int = Query(20, ge=1, le=100),
):
    principal.require(Permission.MCP_READ)
    query = db.query(McpServer).order_by(McpServer.created_at)
    total = query.count()
    items = query.offset((page_no - 1) * page_size).limit(page_size).all()
    return page(request, [resource_service.mcp_payload(m) for m in items],
                total=total, page_no=page_no, page_size=page_size)


@router.post("/mcp-servers", response_model=DataEnvelope[McpServerOut], status_code=201,
             summary="创建 MCP Server（privileged 需二次确认凭据）")
def create_mcp_server(payload: McpServerCreate, request: Request, db: DbSession,
                      principal: PrincipalDep,
                      confirmation_id: str | None = Header(
                          default=None, alias="X-Confirmation-Id"),
                      confirm_token: str | None = Header(
                          default=None, alias="X-Confirm-Token")):
    principal.require_global(Permission.MCP_WRITE)
    # intent 与创建请求体同形（只含客户端显式提交的字段），前端把同一份 body
    # 交给 POST /confirmations 的 intent 即可，不必猜服务端默认值。
    intent = payload.model_dump(exclude_unset=True)
    confirmation = None
    if _mcp_change_needs_confirmation(None, payload.risk_level):
        # 新增一个 privileged server = 一次性引入一组高危工具，属 SEC-007 高风险变更。
        confirmation = _require_mcp_confirmation(
            db, request, principal, action="mcp.server.create",
            server_id=payload.name, intent=intent,
            confirmation_id=confirmation_id, token=confirm_token,
        )
    server = resource_service.create_mcp_server(
        db, name=payload.name, transport=payload.transport, endpoint=payload.endpoint,
        settings=payload.settings, risk_level=payload.risk_level,
        secret_ref_id=payload.secret_ref_id,
    )
    if confirmation is not None:
        confirmation_service.consume(db, confirmation, principal=principal,
                                     request_id=request_id(request) or None,
                                     ip_address=client_ip(request) or None)
    _audit(request, db, principal, "mcp.server.create", "mcp_server", server.id,
           after={"name": server.name, "transport": server.transport,
                  "risk_level": server.risk_level},
           detail={"confirmation": confirmation_service.audit_detail(confirmation)}
           if confirmation is not None else None)
    return ok(request, resource_service.mcp_payload(server))


@router.get("/mcp-servers/{server_id}", response_model=DataEnvelope[McpServerOut],
            summary="MCP Server 详情（含工具缓存）")
def get_mcp_server(server_id: str, request: Request, db: DbSession, principal: PrincipalDep):
    principal.require(Permission.MCP_READ)
    server = db.get(McpServer, server_id)
    if server is None:
        raise ApiError(404, "MCP_NOT_FOUND", "MCP Server 不存在")
    return ok(request, resource_service.mcp_payload(server))


@router.patch("/mcp-servers/{server_id}", response_model=DataEnvelope[McpServerOut],
              summary="更新 MCP Server（高风险变更需二次确认凭据）")
def patch_mcp_server(server_id: str, payload: McpServerPatch, request: Request, db: DbSession,
                     principal: PrincipalDep,
                     confirmation_id: str | None = Header(
                         default=None, alias="X-Confirmation-Id"),
                     confirm_token: str | None = Header(
                         default=None, alias="X-Confirm-Token")):
    principal.require_global(Permission.MCP_WRITE)
    server = db.get(McpServer, server_id)
    if server is None:
        raise ApiError(404, "MCP_NOT_FOUND", "MCP Server 不存在")
    changes = payload.model_dump(exclude_unset=True)
    intent = {"server_id": server_id, "changes": changes}
    resulting_risk = str(changes.get("risk_level", server.risk_level))
    confirmation = None
    if _mcp_change_needs_confirmation(server, resulting_risk):
        # 覆盖：升到 privileged、给 privileged server 改组工具白名单/endpoint 等。
        confirmation = _require_mcp_confirmation(
            db, request, principal, action="mcp.server.update", server_id=server_id,
            intent=intent, confirmation_id=confirmation_id, token=confirm_token,
        )
    before = resource_service.mcp_payload(server)
    resource_service.update_mcp_server(db, server, **changes)
    if confirmation is not None:
        confirmation_service.consume(db, confirmation, principal=principal,
                                     request_id=request_id(request) or None,
                                     ip_address=client_ip(request) or None)
    _audit(request, db, principal, "mcp.server.update", "mcp_server", server.id,
           before=before, after=resource_service.mcp_payload(server),
           detail={"confirmation": confirmation_service.audit_detail(confirmation)}
           if confirmation is not None else None)
    return ok(request, resource_service.mcp_payload(server))


@router.delete("/mcp-servers/{server_id}", status_code=204,
               summary="删除 MCP Server（high-risk 需二次确认凭据）")
def delete_mcp_server(server_id: str, request: Request, db: DbSession, principal: PrincipalDep,
                      confirmation_id: str | None = Header(
                          default=None, alias="X-Confirmation-Id"),
                      confirm_token: str | None = Header(
                          default=None, alias="X-Confirm-Token")):
    principal.require_global(Permission.MCP_WRITE)
    server = db.get(McpServer, server_id)
    if server is None:
        raise ApiError(404, "MCP_NOT_FOUND", "MCP Server 不存在")
    confirmation = None
    if _mcp_change_needs_confirmation(server, server.risk_level):
        confirmation = _require_mcp_confirmation(
            db, request, principal, action="mcp.server.delete", server_id=server_id,
            intent={}, confirmation_id=confirmation_id, token=confirm_token,
        )
    before = resource_service.mcp_payload(server)
    db.delete(server)
    db.flush()
    # SEC-007 R1 MAJOR-1：删除成功必须**消费**凭据（一次性 + 防重放），审计里带上
    # 确认人——与 create/patch 的收尾完全一致，否则同一份凭据在资源回滚/同 id 重建
    # 后还能再用一次，且事后查不到谁确认的。
    if confirmation is not None:
        confirmation_service.consume(db, confirmation, principal=principal,
                                     request_id=request_id(request) or None,
                                     ip_address=client_ip(request) or None)
    _audit(request, db, principal, "mcp.server.delete", "mcp_server", server_id, before=before,
           detail={"confirmation": confirmation_service.audit_detail(confirmation)}
           if confirmation is not None else None)


async def _default_mcp_fetcher(endpoint: str, timeout_seconds: float) -> list[dict[str, Any]]:
    from runtime.mcp_client import McpHttpClient

    client = McpHttpClient(endpoint, timeout_seconds=timeout_seconds)
    try:
        specs = await client.list_tools()
    finally:
        await client.aclose()
    return [
        {
            "name": spec.name,
            "description": spec.description,
            "_meta": {"read_only": spec.read_only,
                      "risk_level": "read_only" if spec.read_only else "business_write"},
        }
        for spec in specs
    ]


#: 发现失败时返回给管理员的诊断摘要上限（字符）。**只给原因、不给凭据**：
#: endpoint 可能带 access_token 或 ``user:pass@``，审计/前端都不该看到明文。
_DISCOVERY_REASON_MAX_CHARS = 300


def _discovery_reason(exc: BaseException) -> str:
    """把发现异常压成可判定的诊断摘要（AUD-006：502 只报 ``McpError`` 无法定位）。

    脱敏走 ``shared.protocols.urls.redact_urls``（抹 userinfo + 查询串）：异常文本里
    回显的是 ``rpc_url``，而 ``mcp_endpoint_url`` 会原样保留用户配置里的 userinfo
    （审查 m-2：旧实现只抹 ``?query``，``http://svc:pass@host/mcp`` 的口令会进 502 与
    审计 ``detail``）。
    """
    text = str(exc).strip() or type(exc).__name__
    text = redact_urls(text)
    if len(text) > _DISCOVERY_REASON_MAX_CHARS:
        text = text[:_DISCOVERY_REASON_MAX_CHARS].rstrip() + "…"
    return text


@router.post("/mcp-servers/{server_id}/discover", response_model=DataEnvelope[McpServerOut],
             summary="工具发现（结果按版本缓存，可注入 Mock）")
async def discover_mcp_tools(server_id: str, request: Request, db: DbSession,
                             principal: PrincipalDep):
    principal.require_global(Permission.MCP_WRITE)
    # 确认凭据从请求头取（与其它受闸端点同形）。这里不声明成 ``Header(...)`` 参数是为了
    # 不在本卡变更 OpenAPI 契约——``docs/contracts/openapi.json`` 正被并行卡改写，
    # 由契约卡统一重导，避免两边互相覆盖。
    confirmation_id = request.headers.get("X-Confirmation-Id")
    confirm_token = request.headers.get("X-Confirm-Token")
    server = db.get(McpServer, server_id)
    if server is None:
        raise ApiError(404, "MCP_NOT_FOUND", "MCP Server 不存在")
    if server.transport == "stdio":
        raise ApiError(
            400, "MCP_STDIO_DISCOVERY_UNAVAILABLE",
            "stdio 工具发现在 Node 侧执行；Console 仅支持 http/sse 发现",
        )
    if not server.endpoint:
        raise ApiError(400, "MCP_ENDPOINT_REQUIRED", "MCP Server 未配置 endpoint")
    fetcher = getattr(request.app.state, "mcp_fetcher", None) or _default_mcp_fetcher
    settings = resource_service.json_load(server.settings_json, {})
    timeout_seconds = min(30.0, int(settings.get("connect_timeout_ms", 5000)) / 1000 + 1)
    try:
        tools = await fetcher(server.endpoint, timeout_seconds)
    except Exception as exc:  # 发现失败不改变既有缓存
        reason = _discovery_reason(exc)
        logger.warning(
            "mcp discover failed server=%s transport=%s error=%s",
            server.id, server.transport, reason,
        )
        # AUD-006 M-1：失败审计必须**独立提交**——请求以 502 结束，依赖层会 rollback，
        # 沿普通写路径落库的审计行会一起消失（审查 PROBE-603-f/606 实测审计面为空）。
        # detail 里放可判定的失败原因（已脱敏：userinfo/query 都不进审计）。
        _audit_failure_committed(
            request, db, principal, "mcp.server.discover", "mcp_server", server.id,
            before={"discovered": False},
            after={"discovered": False, "error": f"{type(exc).__name__}: {reason}"},
            detail={"discovered": False, "transport": server.transport,
                    "exception": type(exc).__name__, "reason": reason},
        )
        raise ApiError(
            502, "MCP_DISCOVERY_FAILED",
            f"工具发现失败: {reason}",
            details={"transport": server.transport, "reason": reason,
                     "exception": type(exc).__name__},
        ) from exc

    # SEC-007 R1 BLOCKER-1：发现会把工具写进授权缓存，并可能把风险级提到 privileged
    # ——这等价于「新增 privileged 工具授权」，必须与 PATCH 走同一把确认闸。否则
    # 「低风险建服 + discover」就能无凭据达成 privileged（绕过 SEC-007 的保护面）。
    previous_risk = server.risk_level
    cached_tools = _mcp_cached_tools(server)
    # 有效风险级同时含**缓存快照**：配置被降级但缓存里仍有 privileged 工具时，
    # 不得因「配置说 read_only」就把发现判低（SEC-007 R2 MAJOR-1 洗白链条）。
    resulting_risk = resource_service.effective_mcp_risk(previous_risk, cached_tools, tools)
    new_privileged = resource_service.newly_privileged_tool_names(cached_tools, tools)
    confirmation = None
    if resulting_risk == "privileged" and (previous_risk != "privileged" or new_privileged):
        # intent 只绑定「哪台 server + 从哪个风险级升」，因为工具集由远端 MCP 决定、
        # 客户端事前不可知（把工具名放进 intent 会造成「确认了 A 集却拿到 B 集」的
        # 必然失配）；实际写入的工具名由审计记录。
        intent = {"discover": True, "risk_from": previous_risk}
        try:
            confirmation = _require_mcp_confirmation(
                db, request, principal, action="mcp.server.update", server_id=server_id,
                intent=intent, confirmation_id=confirmation_id, token=confirm_token,
            )
        except ApiError as exc:
            if exc.code == "CONFIRMATION_REQUIRED":
                # 把「必须确认的那份 intent」一并回显，前端不用猜摘要输入。
                exc.details = {
                    **exc.details, "required_action": "mcp.server.update",
                    "required_intent": intent, "resulting_risk": resulting_risk,
                    "new_privileged_tools": new_privileged,
                }
            raise
    cache = resource_service.apply_discovery(server, tools)
    db.add(server)
    db.flush()
    discovered_summary = {
        "version": cache["version"],
        "risk_level": server.risk_level,
        "risk_from": previous_risk,
        "risk_upgraded": server.risk_level != previous_risk,
        "privileged_tools": [t["name"] for t in cache["tools"]
                             if t.get("risk_level") == "privileged"],
    }
    if confirmation is not None:
        confirmation_service.consume(db, confirmation, principal=principal,
                                     request_id=request_id(request) or None,
                                     ip_address=client_ip(request) or None)
    _audit(request, db, principal, "mcp.server.discover", "mcp_server", server.id,
           before={"discovered": False, "risk_level": previous_risk},
           after={"version": cache["version"], "tools": [t["name"] for t in cache["tools"]],
                  "risk_level": server.risk_level,
                  "risk_upgraded": server.risk_level != previous_risk,
                  "privileged_tools": [t["name"] for t in cache["tools"]
                                       if t.get("risk_level") == "privileged"]},
           # detail 里留可判定的摘要（before/after 只落哈希）：实际写入了哪些 privileged
           # 工具授权、风险级是否被提升、以及这次变更是谁确认的。
           detail={"discovered": discovered_summary,
                   **({"confirmation": confirmation_service.audit_detail(confirmation)}
                      if confirmation is not None else {})})
    return ok(request, resource_service.mcp_payload(server))


# ---------------------------------------------------------------------------
# Channels
# ---------------------------------------------------------------------------
@router.get("/channels", response_model=PageEnvelope[ChannelOut], summary="Channel 列表")
def list_channels(
    request: Request, db: DbSession, principal: PrincipalDep,
    page_no: int = Query(1, alias="page", ge=1),
    page_size: int = Query(20, ge=1, le=100),
):
    principal.require(Permission.CHANNELS_READ)
    query = db.query(Channel).order_by(Channel.created_at)
    total = query.count()
    items = query.offset((page_no - 1) * page_size).limit(page_size).all()
    return page(request, [resource_service.channel_payload(c) for c in items],
                total=total, page_no=page_no, page_size=page_size)


@router.post("/channels", response_model=DataEnvelope[ChannelOut], status_code=201,
             summary="创建 Channel 配置")
def create_channel(payload: ChannelCreate, request: Request, db: DbSession,
                   principal: PrincipalDep):
    principal.require_global(Permission.CHANNELS_WRITE)
    channel = resource_service.create_channel(
        db, name=payload.name, channel_type=payload.channel_type,
        settings=payload.settings, secret_ref_id=payload.secret_ref_id,
        runtime_id=payload.runtime_id,
    )
    created = resource_service.channel_payload(channel)
    _audit(request, db, principal, "channel.create", "channel", channel.id,
           after={"name": channel.name, "channel_type": channel.channel_type,
                  "runtime_id": channel.runtime_id},
           # v1.1.1 FIX-D9：审计标注「该通道是否对所有人开放」（覆盖 AUD-004 fail-closed）。
           detail={"whitelist_policy": resource_service.channel_whitelist_policy(
               created["settings"])})
    return ok(request, created)


@router.get("/channels/settings-schema", response_model=DataEnvelope[ChannelSettingsSchemaOut],
            summary="Channel 设置契约（类型/默认值/取值范围；前端据此对齐）",
            openapi_extra={"x-channel-settings-contract": channel_settings_contract()})
def channel_settings_schema(request: Request, principal: PrincipalDep):
    """channel settings 的**契约权威声明**（DEF-009）。

    每个通道类型的每个键都给出 ``type`` / ``default`` / 取值范围 / 说明；
    未知键仍然是 400 ``INVALID_CHANNEL_SETTING``（见 ``unknown_key_behavior``）。

    同一份契约以 ``x-channel-settings-contract`` 内联进 OpenAPI 文档，前端代码生成
    无需先起服务即可拿到完整键表（键名/类型/默认值/范围）。
    """
    principal.require(Permission.CHANNELS_READ)
    return ok(request, resource_service.channel_settings_schema())


@router.get("/channels/{channel_id}", response_model=DataEnvelope[ChannelOut],
            summary="Channel 详情")
def get_channel(channel_id: str, request: Request, db: DbSession, principal: PrincipalDep):
    principal.require(Permission.CHANNELS_READ)
    channel = db.get(Channel, channel_id)
    if channel is None:
        raise ApiError(404, "CHANNEL_NOT_FOUND", "Channel 不存在")
    return ok(request, resource_service.channel_payload(channel))


@router.patch("/channels/{channel_id}", response_model=DataEnvelope[ChannelOut],
              summary="更新 Channel 配置")
def patch_channel(channel_id: str, payload: ChannelPatch, request: Request, db: DbSession,
                  principal: PrincipalDep):
    principal.require_global(Permission.CHANNELS_WRITE)
    channel = db.get(Channel, channel_id)
    if channel is None:
        raise ApiError(404, "CHANNEL_NOT_FOUND", "Channel 不存在")
    changes = payload.model_dump(exclude_unset=True)
    before = resource_service.channel_payload(channel)
    resource_service.update_channel(db, channel, **changes)
    after = resource_service.channel_payload(channel)
    _audit(request, db, principal, "channel.update", "channel", channel.id,
           before=before, after=after,
           # v1.1.1 FIX-D9：审计标注白名单策略变更（留空=允许所有人 / 非空=仅白名单）。
           detail={
               "whitelist_policy_before": resource_service.channel_whitelist_policy(
                   before["settings"]),
               "whitelist_policy_after": resource_service.channel_whitelist_policy(
                   after["settings"]),
           })
    return ok(request, after)


@router.delete("/channels/{channel_id}", status_code=204, summary="删除 Channel")
def delete_channel(channel_id: str, request: Request, db: DbSession, principal: PrincipalDep):
    principal.require_global(Permission.CHANNELS_WRITE)
    channel = db.get(Channel, channel_id)
    if channel is None:
        raise ApiError(404, "CHANNEL_NOT_FOUND", "Channel 不存在")
    before = resource_service.channel_payload(channel)
    db.delete(channel)
    db.flush()
    _audit(request, db, principal, "channel.delete", "channel", channel_id, before=before)


# ---------------------------------------------------------------------------
# Channel 运行时（DEF-008）：状态 / 连接 / 测试 / 出站
# ---------------------------------------------------------------------------
def _resolve_channel_runtime(db, requested: str | None, channel: Channel | None = None) -> str:  # noqa: ANN001
    """选定承接通道命令的 Runtime。

    优先级：显式 ``?runtime_id=`` > 通道自身的 ``runtime_id`` 归属 > 第一个在线 Runtime。
    通道已归属时必须下发到归属 Runtime：下发给别的实例不会有这条通道的运行态，
    命令会以 ``CHANNEL_NOT_FOUND`` 失败（MAJOR-02）。
    """
    if requested:
        runtime = db.get(Runtime, requested)
        if runtime is None:
            raise ApiError(404, "RUNTIME_NOT_FOUND", "Runtime 不存在")
        if channel is not None and channel.runtime_id and channel.runtime_id != requested:
            raise ApiError(
                409, "CHANNEL_RUNTIME_MISMATCH",
                f"通道归属 Runtime {channel.runtime_id}，与指定的 {requested} 不一致",
            )
        return runtime.id
    if channel is not None and channel.runtime_id:
        runtime = db.get(Runtime, channel.runtime_id)
        if runtime is None:
            raise ApiError(
                409, "CHANNEL_RUNTIME_NOT_FOUND",
                f"通道归属的 Runtime {channel.runtime_id} 不存在，请先修正通道归属",
            )
        return runtime.id
    runtime = (
        db.query(Runtime)
        .filter(Runtime.status.in_(["online", "degraded"]))
        .order_by(Runtime.created_at)
        .first()
    )
    if runtime is None:
        runtime = db.query(Runtime).order_by(Runtime.created_at).first()
    if runtime is None:
        raise ApiError(409, "CHANNEL_RUNTIME_NOT_FOUND", "没有可下发通道命令的 Runtime")
    return runtime.id


def _channel_enabled_state(channel: Channel) -> bool:
    """通道「启用」标记只存在于 ``settings_json``（没有物理列）。

    SEC-005 审计 before 快照需要它，但旧实现直接读 ``channel.enabled`` —— 属性不存在，
    ``/channels/{id}/connect|test|send`` 三个端点在写审计时抛 ``AttributeError`` → 500。
    这里统一按 settings 的 ``enabled`` 读取（缺省视为启用，与通道契约一致）。
    """
    settings = resource_service.json_load(channel.settings_json, {})
    if not isinstance(settings, dict):
        return True
    return bool(settings.get("enabled", True))


#: 通道命令动作 → 审计 before 快照里的「动作尚未发生」标记（SEC-005 命令类口径，
#: 与成功路径的 before 完全一致，失败/成功两行的 before 因此可直接对比）。
_CHANNEL_ACTION_FLAG = {"connect": "connected", "test": "tested", "send": "sent"}


def _channel_command_before(action: str, channel: Channel) -> dict[str, Any]:
    return {
        _CHANNEL_ACTION_FLAG.get(action, "attempted"): False,
        "channel_type": channel.channel_type,
        "enabled": _channel_enabled_state(channel),
    }


def _audit_channel_command_failure(
    request: Request,
    db,  # noqa: ANN001
    principal,  # noqa: ANN001
    *,
    action: str,
    channel: Channel,
    error: ApiError,
    runtime_id: str | None,
    detail_extra: dict[str, Any] | None = None,
) -> None:
    """SEC-005 / MAJOR-2：通道命令**失败路径**同样落审计（含错误码与原因）。

    离线（503）/超时（504）/Runtime 拒绝（502）都在成功审计之前抛出，旧实现因此完全
    没有痕迹，与 ``docs/security/audit_before_after.md``「失败 / 拒绝同样必须留痕并提交」
    矛盾。请求以异常结束时依赖层会 rollback，所以这里显式 ``commit()`` 再让调用方
    re-raise（与 ``channel_approve`` 的失败审计同一做法）。
    """
    target = _target_hint(db, channel, runtime_id)
    detail: dict[str, Any] = {
        "channel_id": channel.id,
        "channel_name": channel.name,
        "action": action,
        "error_code": error.code,
        "reason": error.message,
    }
    if detail_extra:
        detail.update(detail_extra)
    _audit(
        request, db, principal, f"channel.{action}", "channel", channel.id,
        outcome="failure",
        before=_channel_command_before(action, channel),
        after={"runtime_id": target, "error_code": error.code, "reason": error.message},
        detail=detail,
    )
    db.commit()


async def _dispatch_channel_command(
    request: Request,
    db,  # noqa: ANN001
    channel: Channel,
    action: str,
    payload: dict[str, Any],
    *,
    runtime_id: str | None = None,
    timeout_seconds: float = 15.0,
) -> tuple[str, dict[str, Any]]:
    """经控制面把通道命令下发给 Runtime，并返回 ``(runtime_id, 结果)``。

    Runtime 侧（``CHANNEL_COMMAND``）是**同步执行后 ACK**，因此这里拿到的是真实投递/连接
    结果，而不是「已受理」。失败一律结构化返回，绝不假装成功。
    """
    target = _resolve_channel_runtime(db, runtime_id, channel)
    hub = getattr(request.app.state, "hub", None)
    if hub is None or not hub.is_online("runtime", target):
        raise ApiError(
            503, "CHANNEL_RUNTIME_OFFLINE",
            f"Runtime {target} 控制连接不可用，无法下发通道命令",
        )
    command = {
        "action": action,
        "channel": channel.name,
        "channel_id": channel.id,
        "channel_name": channel.name,
        "timeout_seconds": float(timeout_seconds),
        **{key: value for key, value in payload.items() if value is not None},
    }
    try:
        ack = await hub.send_command(
            "runtime", target, EnvelopeType.CHANNEL_COMMAND.value, command,
            correlation_id=f"channel:{action}:{channel.id}",
            ttl_seconds=int(timeout_seconds) + 5,
        )
    except DeviceOffline as exc:
        raise ApiError(503, "CHANNEL_RUNTIME_OFFLINE", "Runtime 控制连接已断开") from exc
    except CommandTimeout as exc:
        raise ApiError(504, "CHANNEL_COMMAND_TIMEOUT", "通道命令等待 Runtime 回执超时") from exc
    result = dict(ack.payload.get("result") or {})
    if not ack.payload.get("ok") or result.get("ok") is False:
        code = str(result.get("error_code") or ack.payload.get("error_code")
                   or "CHANNEL_COMMAND_FAILED")
        message = str(result.get("message") or ack.payload.get("message") or "通道命令失败")
        details = {"runtime_id": target, "action": action, "result": result}
        raise ApiError(502, code, message, details=details)
    return target, result


@router.get("/channels/{channel_id}/status", response_model=DataEnvelope[ChannelCommandOut],
            summary="通道运行态（长连接/心跳/重连/去重计数）")
async def channel_status(
    channel_id: str, request: Request, db: DbSession, principal: PrincipalDep,
    runtime_id: str | None = Query(default=None, description="指定 Runtime（默认取在线实例）"),
):
    principal.require(Permission.CHANNELS_READ)
    channel = db.get(Channel, channel_id)
    if channel is None:
        raise ApiError(404, "CHANNEL_NOT_FOUND", "Channel 不存在")
    target, result = await _dispatch_channel_command(
        request, db, channel, "state", {}, runtime_id=runtime_id
    )
    return ok(request, {"ok": True, "action": "state", "channel_name": channel.name,
                        "runtime_id": target, **result})


@router.post("/channels/{channel_id}/connect", response_model=DataEnvelope[ChannelCommandOut],
             summary="建立/确认通道长连接")
async def channel_connect(
    channel_id: str, request: Request, db: DbSession, principal: PrincipalDep,
    payload: ChannelCommandRequest | None = None,
    runtime_id: str | None = Query(default=None),
):
    principal.require_global(Permission.CHANNELS_WRITE)
    channel = db.get(Channel, channel_id)
    if channel is None:
        raise ApiError(404, "CHANNEL_NOT_FOUND", "Channel 不存在")
    timeout = (payload or ChannelCommandRequest()).timeout_seconds
    try:
        target, result = await _dispatch_channel_command(
            request, db, channel, "connect", {}, runtime_id=runtime_id, timeout_seconds=timeout,
        )
    except ApiError as exc:
        _audit_channel_command_failure(
            request, db, principal, action="connect", channel=channel, error=exc,
            runtime_id=runtime_id,
        )
        raise
    _audit(request, db, principal, "channel.connect", "channel", channel.id,
           before={"connected": False, "channel_type": channel.channel_type,
                   "enabled": _channel_enabled_state(channel)},
           after={"runtime_id": target, "status": (result.get("channel") or {}).get("status")})
    return ok(request, {"ok": True, "action": "connect", "channel_name": channel.name,
                        "runtime_id": target, **result})


@router.post("/channels/{channel_id}/test", response_model=DataEnvelope[ChannelCommandOut],
             summary="通道连通性自测（连接 + 投递测试消息）")
async def channel_test(
    channel_id: str, request: Request, db: DbSession, principal: PrincipalDep,
    payload: ChannelCommandRequest | None = None,
    runtime_id: str | None = Query(default=None),
):
    principal.require_global(Permission.CHANNELS_WRITE)
    channel = db.get(Channel, channel_id)
    if channel is None:
        raise ApiError(404, "CHANNEL_NOT_FOUND", "Channel 不存在")
    body = (payload or ChannelCommandRequest()).model_dump()
    try:
        target, result = await _dispatch_channel_command(
            request, db, channel, "test",
            {
                "text": body.get("text"),
                "chat_type": body.get("chat_type"),
                "chat_id": body.get("chat_id"),
                "user_id": body.get("user_id"),
            },
            runtime_id=runtime_id, timeout_seconds=float(body.get("timeout_seconds") or 15),
        )
    except ApiError as exc:
        _audit_channel_command_failure(
            request, db, principal, action="test", channel=channel, error=exc,
            runtime_id=runtime_id,
        )
        raise
    _audit(request, db, principal, "channel.test", "channel", channel.id,
           before={"tested": False, "channel_type": channel.channel_type,
                   "enabled": _channel_enabled_state(channel)},
           after={"runtime_id": target, "delivery": result.get("delivery")})
    return ok(request, {"ok": True, "action": "test", "channel_name": channel.name,
                        "runtime_id": target, **result})


@router.post("/channels/{channel_id}/send", response_model=DataEnvelope[ChannelCommandOut],
             summary="通道出站发送（按 max_segment_chars 分段）")
async def channel_send(
    channel_id: str, request: Request, db: DbSession, principal: PrincipalDep,
    payload: ChannelCommandRequest,
    runtime_id: str | None = Query(default=None),
):
    principal.require_global(Permission.CHANNELS_WRITE)
    channel = db.get(Channel, channel_id)
    if channel is None:
        raise ApiError(404, "CHANNEL_NOT_FOUND", "Channel 不存在")
    if not (payload.text or "").strip():
        raise ApiError(400, "MESSAGE_TEXT_REQUIRED", "text 不能为空")
    if payload.chat_type == "group" and not payload.chat_id:
        raise ApiError(400, "CHAT_ID_REQUIRED", "群聊发送必须指定 chat_id")
    if payload.chat_type == "single" and not payload.user_id:
        raise ApiError(400, "USER_ID_REQUIRED", "私聊发送必须指定 user_id")
    try:
        target, result = await _dispatch_channel_command(
            request, db, channel, "send",
            {
                "text": payload.text,
                "chat_type": payload.chat_type,
                "chat_id": payload.chat_id,
                "user_id": payload.user_id,
            },
            runtime_id=runtime_id, timeout_seconds=payload.timeout_seconds,
        )
    except ApiError as exc:
        _audit_channel_command_failure(
            request, db, principal, action="send", channel=channel, error=exc,
            runtime_id=runtime_id,
            detail_extra={"chat_type": payload.chat_type},
        )
        raise
    _audit(request, db, principal, "channel.send", "channel", channel.id,
           before={"sent": False, "channel_type": channel.channel_type,
                   "enabled": _channel_enabled_state(channel)},
           after={"runtime_id": target, "segments": result.get("segments"),
                  "chat_type": payload.chat_type})
    return ok(request, {"ok": True, "action": "send", "channel_name": channel.name,
                        "runtime_id": target, **result})


# ---------------------------------------------------------------------------
# 写审批控制面（DEF-015 / WC-006）：列表 + 批准/拒绝
# ---------------------------------------------------------------------------
#: 决策结果 → HTTP 语义。``already_executed`` 是幂等重放（未再执行），仍返回 200，
#: 客户端据 ``status`` 判定；``already_decided``/``in_progress`` 是冲突 → 409；
#: ``failed``（BUG-R3-001：审批通过但这次执行失败、已释放领取权可重试）→ 502。
_APPROVE_HTTP_STATUS: dict[str, int] = {
    "executed": 200,
    "rejected": 200,
    "already_executed": 200,
    # BLOCKER-1：已执行本批调用，但同一次执行里又出现**新的** privilege 调用需要
    # 再次人工确认（审批粒度 = 每次工具调用）→ 不是失败，如实 200 并挂起续审。
    "pending_more": 200,
    "already_decided": 409,
    "in_progress": 409,
    "failed": 502,
}

_APPROVE_MESSAGES: dict[str, str] = {
    "executed": "审批通过，任务已执行（只执行一次）",
    "rejected": "已拒绝该写任务，未执行业务写",
    "already_executed": "该审批此前已执行，本次未重复执行",
    "already_decided": "该审批已被决策，本次未改变状态",
    "in_progress": "该审批正在执行中，本次未重复执行",
    "pending_more": "已执行已批准的调用；后续新的高危调用需再次人工确认",
    "failed": "审批已通过，但本次执行失败（可再次批准重试）",
}

#: 非 200 决策结果 → 稳定错误码（客户端按码分支，不解析文案）。
_APPROVE_FAILURE_CODES: dict[str, str] = {
    "already_decided": "ALREADY_DECIDED",
    "in_progress": "APPROVAL_IN_PROGRESS",
    # BUG-R3-001：Provider 故障等执行失败 —— 已如实置 failed 且可重试。
    "failed": "APPROVAL_EXECUTION_FAILED",
}

#: Runtime 侧失败错误码 → HTTP 语义（``_dispatch_channel_command`` 统一抛 502）。
_APPROVE_ERROR_STATUS: dict[str, int] = {
    "APPROVAL_NOT_FOUND": 404,
    "APPROVAL_RUNNER_UNAVAILABLE": 503,
    # BUG-R3-001：审批已通过但执行失败（Provider 500/超时等），审批项已置 failed，
    # 业务写未发生 —— 502 如实告知失败，客户端可再次批准重试。
    "APPROVAL_EXECUTION_FAILED": 502,
}


#: 审批单风险级的三档顺序（P3-1）。
_APPROVAL_RISK_ORDER = {"read_only": 0, "business_write": 1, "privileged": 2}


def _approval_risk_level(item: dict[str, Any]) -> str:
    """审批单的权威风险级（P3-1 v1.3.4）。

    Runtime 的 ``approvals`` 动作已带 ``risk_level``（审批项落库值）；这里只是**兼容面**：
    Console 可能先于 Runtime 升级，旧 Runtime 的审批项顶层没有该字段，但
    ``pending_tool_calls[].risk_level`` 仍在。此时按待执行调用的最高档回填：

    - 未知/缺失的工具风险级 → ``privileged``（**fail-closed，绝不降级成业务写**）；
    - 没有任何待执行调用（关键词兜底审批）→ ``""``（不编造风险档）。

    契约 ``ChannelApprovalOut.risk_level`` 是 Literal 三档 + 空串，这里归一后再交给
    response_model，避免大小写/脏值把审批列表打成 500。
    """
    stored = str(item.get("risk_level") or "").strip().lower()
    if stored in _APPROVAL_RISK_ORDER:
        return stored
    pending = [tool for tool in (item.get("pending_tool_calls") or []) if isinstance(tool, dict)]
    if not pending and not stored:
        return ""
    worst = ""
    for tool in pending:
        level = str(tool.get("risk_level") or "").strip().lower()
        if level not in _APPROVAL_RISK_ORDER:
            level = "privileged"
        if _APPROVAL_RISK_ORDER[level] > _APPROVAL_RISK_ORDER.get(worst, -1):
            worst = level
    return worst


def _approval_items(result: dict[str, Any], status: str | None = None) -> list[dict[str, Any]]:
    """从 Runtime ``approvals`` 结果取出审批项（``items`` 优先，兼容旧的 ``pending``）。"""
    raw = result.get("items")
    if raw is None:
        raw = result.get("pending") or []
    items = [dict(item) for item in raw if isinstance(item, dict)]
    # P3-1：风险级以 Runtime 判定为准；旧 Runtime 缺顶层字段时按待执行调用回填。
    for item in items:
        item["risk_level"] = _approval_risk_level(item)
    if status:
        items = [item for item in items if str(item.get("status") or "") == status]
    items.reverse()  # 最新在前：Console 先看待办
    return items


def _target_hint(db, channel: Channel, runtime_id: str | None) -> str:  # noqa: ANN001
    """审计用 Runtime 目标（解析失败时不改变主错误响应）。"""
    try:
        return _resolve_channel_runtime(db, runtime_id, channel)
    except ApiError:
        return runtime_id or channel.runtime_id or ""


@router.get("/channels/{channel_id}/approvals", response_model=PageEnvelope[ChannelApprovalOut],
            summary="写审批列表（WC-006：pending/approved/rejected/executed/failed）")
async def channel_approvals(
    channel_id: str, request: Request, db: DbSession, principal: PrincipalDep,
    status: str | None = Query(
        default=None, pattern="^(pending|approved|rejected|executed|failed)$",
        description="按派生状态过滤（executed 优先于 failed，failed 优先于 approved）",
    ),
    page_no: int = Query(1, alias="page", ge=1),
    page_size: int = Query(50, ge=1, le=100),
    runtime_id: str | None = Query(default=None, description="指定 Runtime（默认取通道归属实例）"),
):
    """列出该通道的写审批项（含已决策/已执行，便于确认最终执行状态）。

    ``write_approval_required=false`` 时 Runtime 不会产生审批项，这里返回空列表 —— 不改
    变免审批通道的既有行为（fail-closed 语义也不受影响：审批项只看 Runtime 侧真实状态）。
    """
    principal.require(Permission.CHANNELS_READ)
    channel = db.get(Channel, channel_id)
    if channel is None:
        raise ApiError(404, "CHANNEL_NOT_FOUND", "Channel 不存在")
    _target, result = await _dispatch_channel_command(
        request, db, channel, "approvals", {}, runtime_id=runtime_id
    )
    items = _approval_items(result, status)
    total = len(items)
    window = items[(page_no - 1) * page_size: page_no * page_size]
    return page(request, window, total=total, page_no=page_no, page_size=page_size)


@router.post("/channels/{channel_id}/approve", response_model=DataEnvelope[ChannelApproveOut],
             summary="批准/拒绝写任务（WC-006：审批后只执行一次，返回最终状态）",
             responses={
                 404: {"description": "APPROVAL_NOT_FOUND（审批 id 不存在/不属于该通道）"},
                 409: {"description": "ALREADY_DECIDED / APPROVAL_IN_PROGRESS"},
                 502: {"description": "APPROVAL_EXECUTION_FAILED（审批已通过但本次执行失败，"
                                      "审批项已置 failed，可再次批准重试）"},
                 503: {"description": "APPROVAL_RUNNER_UNAVAILABLE / CHANNEL_RUNTIME_OFFLINE"},
             })
async def channel_approve(
    channel_id: str, payload: ChannelApproveRequest, request: Request, db: DbSession,
    principal: PrincipalDep,
    runtime_id: str | None = Query(default=None, description="指定 Runtime（默认取通道归属实例）"),
):
    """批准（``approved=true``）或拒绝（``approved=false``）一条写审批。

    安全/一致性约束：
    - 需要 ``channels:write`` **且全局范围**，POST 由中间件强制 CSRF（double-submit）；
    - ``decided_by`` 一律取**当前登录用户名**，body 里的同名参数不采信（防冒名）；
    - 执行权由 Runtime 的原子 ``claim`` 保证：并发/重复批准最多执行一次，重放返回
      ``already_executed``（200，不重复执行），已决策项返回 409 ``ALREADY_DECIDED``；
    - 执行失败（runner 抛错 → 502 / runner 不可用 → 503 / Runtime 内部执行失败如
      Provider 500 → 502 ``APPROVAL_EXECUTION_FAILED``）时 Runtime **立即释放领取权**
      并把该项派生状态置为 ``failed``（列表可见），修好后可**再次批准**，不会永久占着
      claim 报 ``in_progress``；Provider 故障时返回的 ``user_message`` 会随错误信息一起
      带给调用方，并已作为故障提示投递到会话；
    - 审批 id 不存在 → 404 ``APPROVAL_NOT_FOUND``（不泄漏其它通道的审批）。
    - 拒绝（``approved=false``）与批准对称：同样向用户会话投递回执（拒绝说明含
      「审批已拒绝」与任务摘要），投递结果在 ``delivery`` 中返回；重放
      （``already_decided``）不重复投递（BUG-R4-002）。
    """
    principal.require_global(Permission.CHANNELS_WRITE)
    channel = db.get(Channel, channel_id)
    if channel is None:
        raise ApiError(404, "CHANNEL_NOT_FOUND", "Channel 不存在")

    decided_by = principal.username
    try:
        target, command_result = await _dispatch_channel_command(
            request, db, channel, "approve",
            {
                "approval_id": payload.approval_id,
                "approved": bool(payload.approved),
                "decided_by": decided_by,
            },
            runtime_id=runtime_id, timeout_seconds=payload.timeout_seconds,
        )
    except ApiError as exc:
        mapped = _APPROVE_ERROR_STATUS.get(exc.code)
        # MINOR-01：失败一律留痕，包含未映射的错误码（如 runner 异常导致的
        # ``COMMAND_REJECTED``、``APPROVAL_DECISION_FAILED``）—— 这类失败最需要审计。
        # 请求以异常结束时依赖层会 rollback，审计必须显式提交。
        _audit_failure_committed(
            request, db, principal, "channel.approve", "channel_approval",
            payload.approval_id,
            before={"approval_status": "pending", "approved": None},
            after={"channel_id": channel.id, "runtime_id": _target_hint(db, channel, runtime_id),
                   "approved": bool(payload.approved), "error_code": exc.code},
            detail={"channel_id": channel.id, "approval_id": payload.approval_id,
                    "approved": bool(payload.approved), "error_code": exc.code,
                    "decided_by": decided_by},
        )
        if mapped is None:
            raise
        raise ApiError(mapped, exc.code, exc.message, details=exc.details) from exc

    outcome = dict(command_result.get("result") or {})
    approval = outcome.get("item") if isinstance(outcome.get("item"), dict) else None
    if isinstance(approval, dict):
        # P3-1：决策响应里的审批项同样走权威风险级（旧 Runtime 缺顶层字段时按
        # 待执行调用回填；脏值归一，避免 Literal 校验把响应打成 500）。
        approval["risk_level"] = _approval_risk_level(approval)
    status_value = str(outcome.get("status") or "")
    http_status = _APPROVE_HTTP_STATUS.get(status_value)
    if http_status is None:
        _audit_failure_committed(
            request, db, principal, "channel.approve", "channel_approval",
            payload.approval_id,
            before={"approval_status": "pending", "approved": None},
            after={"channel_id": channel.id, "approved": bool(payload.approved),
                   "error_code": "APPROVAL_DECISION_FAILED"},
        )
        raise ApiError(
            502, "APPROVAL_DECISION_FAILED",
            f"Runtime 返回未定义的审批结果: {status_value or '空'}",
            details={"channel_id": channel.id, "result": outcome},
        )

    body: dict[str, Any] = {
        "ok": True,
        "action": "approve",
        "approval_id": payload.approval_id,
        "status": status_value,
        "executed": status_value == "executed" or bool((approval or {}).get("executed")),
        "runtime_id": target,
        "channel_name": channel.name,
        "approval": approval,
        "delivery": outcome.get("delivery"),
        "message": _APPROVE_MESSAGES.get(status_value, ""),
    }
    _audit(request, db, principal, "channel.approve", "channel_approval", payload.approval_id,
           outcome="success" if http_status == 200 else "failure",
           before={"approval_status": "pending", "approved": None},
           after={"channel_id": channel.id, "runtime_id": target,
                  "approved": bool(payload.approved), "status": status_value,
                  "executed": body["executed"]},
           detail={"channel_id": channel.id, "approval_id": payload.approval_id,
                   "approved": bool(payload.approved), "status": status_value,
                   "executed": body["executed"], "decided_by": decided_by,
                   "runtime_id": target})
    if http_status != 200:
        db.commit()
        code = _APPROVE_FAILURE_CODES.get(status_value, "APPROVAL_DECISION_FAILED")
        message = body["message"]
        if status_value == "failed":
            # BUG-R3-001：把 Runtime 的如实故障提示（user_message）带给调用方，
            # 运维/用户能看到「哪一步失败、能不能重试」，而不是笼统 500。
            notice = str(outcome.get("reply") or "").strip()
            if notice:
                message = f"{message}：{notice}"
        raise ApiError(http_status, code, message, details=body)
    return ok(request, body)
