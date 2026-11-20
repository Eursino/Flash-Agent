"""B-06 资源清单 REST API（需求 §7.3）。

端点（全部带 RBAC + 资源 scope + 审计）：

- ``/profiles``、``/profiles/{id}/artifacts``：SOUL/AGENTS/Skills 版本化，防目录穿越；
- ``/provider-presets``：模型预设，额外参数白名单；
- ``/mcp-servers``、``/mcp-servers/{id}/discover``：传输/工具白名单/风险分级/发现缓存；
- ``/channels``：企微等 Channel 配置。

读权限 = 对应 ``*_READ``；写权限 = 对应 ``*_WRITE``。这些是全局资源，写操作要求
全局范围（``require_global``），避免用 runtime scope 绕过配置中心治理。
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Query, Request

from console.api.deps import DbSession, PrincipalDep, client_ip, request_id
from console.api.errors import ApiError
from console.api.responses import ok, page
from console.api.schemas import (
    ArtifactCreate,
    ArtifactOut,
    ChannelCreate,
    ChannelOut,
    ChannelPatch,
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
from console.db.models import Channel, McpServer, Profile, ProfileArtifact, ProviderPreset, Secret
from console.services import provider_discovery, resource_service, secret_service
from console.services.audit_service import record_audit
from shared.protocols.roles import Permission

router = APIRouter(tags=["resources"])

logger = logging.getLogger("flashagent.console")


def _audit(request: Request, db, principal, action: str, target_type: str, target_id: str,
           *, before: Any = None, after: Any = None, outcome: str = "success") -> None:  # noqa: ANN001
    record_audit(
        db, action=action, target_type=target_type, target_id=target_id, outcome=outcome,
        actor_id=principal.user_id, request_id=request_id(request) or None,
        ip_address=client_ip(request) or None, before=before, after=after,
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
             status_code=201, summary="创建新版本文件（SOUL/AGENTS/SKILL）")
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
        # 注意：请求以异常结束时依赖层会 rollback，所以失败审计必须显式提交。
        try:
            record_audit(
                db, action="provider.preset.discover_models", target_type="provider_preset",
                target_id=audit_target, outcome="failure",
                actor_id=principal.user_id, request_id=request_id(request) or None,
                ip_address=client_ip(request) or None,
                detail={"error_code": exc.code, "http_status": exc.status_code},
            )
            db.commit()
        except Exception:  # noqa: BLE001 - 审计失败不得改变错误响应
            logger.warning("discover failure audit write failed", exc_info=True)
            db.rollback()
        raise
    record_audit(
        db, action="provider.preset.discover_models", target_type="provider_preset",
        target_id=audit_target, outcome="success",
        actor_id=principal.user_id, request_id=request_id(request) or None,
        ip_address=client_ip(request) or None,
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
             summary="创建 MCP Server")
def create_mcp_server(payload: McpServerCreate, request: Request, db: DbSession,
                      principal: PrincipalDep):
    principal.require_global(Permission.MCP_WRITE)
    server = resource_service.create_mcp_server(
        db, name=payload.name, transport=payload.transport, endpoint=payload.endpoint,
        settings=payload.settings, risk_level=payload.risk_level,
        secret_ref_id=payload.secret_ref_id,
    )
    _audit(request, db, principal, "mcp.server.create", "mcp_server", server.id,
           after={"name": server.name, "transport": server.transport,
                  "risk_level": server.risk_level})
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
              summary="更新 MCP Server（含工具白名单）")
def patch_mcp_server(server_id: str, payload: McpServerPatch, request: Request, db: DbSession,
                     principal: PrincipalDep):
    principal.require_global(Permission.MCP_WRITE)
    server = db.get(McpServer, server_id)
    if server is None:
        raise ApiError(404, "MCP_NOT_FOUND", "MCP Server 不存在")
    changes = payload.model_dump(exclude_unset=True)
    before = resource_service.mcp_payload(server)
    resource_service.update_mcp_server(db, server, **changes)
    _audit(request, db, principal, "mcp.server.update", "mcp_server", server.id,
           before=before, after=resource_service.mcp_payload(server))
    return ok(request, resource_service.mcp_payload(server))


@router.delete("/mcp-servers/{server_id}", status_code=204, summary="删除 MCP Server")
def delete_mcp_server(server_id: str, request: Request, db: DbSession, principal: PrincipalDep):
    principal.require_global(Permission.MCP_WRITE)
    server = db.get(McpServer, server_id)
    if server is None:
        raise ApiError(404, "MCP_NOT_FOUND", "MCP Server 不存在")
    before = resource_service.mcp_payload(server)
    db.delete(server)
    db.flush()
    _audit(request, db, principal, "mcp.server.delete", "mcp_server", server_id, before=before)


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


@router.post("/mcp-servers/{server_id}/discover", response_model=DataEnvelope[McpServerOut],
             summary="工具发现（结果按版本缓存，可注入 Mock）")
async def discover_mcp_tools(server_id: str, request: Request, db: DbSession,
                             principal: PrincipalDep):
    principal.require_global(Permission.MCP_WRITE)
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
        _audit(request, db, principal, "mcp.server.discover", "mcp_server", server.id,
               outcome="failure", after={"error": f"{type(exc).__name__}: {str(exc)[:200]}"})
        raise ApiError(502, "MCP_DISCOVERY_FAILED", f"工具发现失败: {type(exc).__name__}") from exc
    cache = resource_service.apply_discovery(server, tools)
    db.add(server)
    db.flush()
    _audit(request, db, principal, "mcp.server.discover", "mcp_server", server.id,
           after={"version": cache["version"], "tools": [t["name"] for t in cache["tools"]],
                  "risk_level": server.risk_level})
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
    )
    _audit(request, db, principal, "channel.create", "channel", channel.id,
           after={"name": channel.name, "channel_type": channel.channel_type})
    return ok(request, resource_service.channel_payload(channel))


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
    _audit(request, db, principal, "channel.update", "channel", channel.id,
           before=before, after=resource_service.channel_payload(channel))
    return ok(request, resource_service.channel_payload(channel))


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
