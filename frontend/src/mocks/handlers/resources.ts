/** 资源 handlers：nodes / runtimes / groups / providers / profiles / mcp / channels / secrets */
import { http } from 'msw'
import type {
  ChannelInput,
  CreateArtifactRequest,
  CreateNodeRequest,
  CreateProfileRequest,
  CreateRuntimeGroupRequest,
  CreateRuntimeRequest,
  CreateSecretRequest,
  McpServerInput,
  ProviderPresetInput,
  RotateSecretRequest,
} from '@/api/types'
import {
  validateAllowedTools,
  validateChannelForm,
  validateMcpForm,
  validateProviderForm,
  validateRuntimeName,
  validateSecretName,
  validateSecretValue,
} from '@/utils/validation'
import { hasRuntimeScope } from '@/utils/permissions'
import { registerEnrollmentToken } from './device'
import { API, auditSuccess, fail, guarded, ok, paginate } from '../helpers'
import {
  artifacts,
  channels,
  configVersions,
  mcpServers,
  nextId,
  nodes,
  nowIso,
  profiles,
  providers,
  runtimeGroups,
  runtimes,
  secrets,
  sha256Hex,
  uuid,
} from '../db'

function ifMatchCheck(request: Request, etag: string): Response | null {
  const ifMatch = request.headers.get('If-Match')
  if (ifMatch && ifMatch !== etag) {
    return fail(409, 'ETAG_MISMATCH', '资源已被他人修改，请刷新后重试（If-Match 不匹配）')
  }
  return null
}

export const resourceHandlers = [
  // --- Nodes -----------------------------------------------------------------
  http.get(`${API}/nodes`, guarded('nodes:read', async ({ requestId }, { request }) => {
    const url = new URL(request.url)
    const status = url.searchParams.get('status')
    const keyword = url.searchParams.get('keyword')?.toLowerCase()
    const page = paginate(nodes, url, {
      filter: (n) =>
        (!status || n.status === status) &&
        (!keyword || n.name.toLowerCase().includes(keyword) || n.host_label.includes(keyword)),
      sortFields: { name: (n) => n.name, created_at: (n) => n.created_at, status: (n) => n.status },
      defaultSort: 'name',
    })
    return ok(page, requestId)
  })),

  http.get(`${API}/nodes/:id`, guarded('nodes:read', async ({ requestId }, { params }) => {
    const node = nodes.find((n) => n.id === params.id)
    if (!node) return fail(404, 'NOT_FOUND', 'Node 不存在')
    return ok(node, requestId)
  })),

  http.post(`${API}/nodes`, guarded('nodes:write', async (ctx, { request }) => {
    const body = (await request.json()) as CreateNodeRequest
    if (!body.name?.trim()) return fail(422, 'VALIDATION_ERROR', 'Node 名称不能为空')
    if (nodes.some((n) => n.name === body.name.trim()))
      return fail(409, 'DUPLICATE', '同名 Node 已存在')
    const node = {
      id: nextId('node'),
      name: body.name.trim(),
      host_label: body.host_label ?? '',
      status: 'pending' as const,
      version: '',
      protocol_version: '1.0',
      capabilities: [],
      docker_version: '',
      containers: { total: 0, running: 0, flashagent: 0 },
      capacity: { cpu_cores: 0, memory_mb: 0, disk_free_gb: 0, runtime_slots: 0, runtime_used: 0 },
      last_seen_at: null,
      created_at: nowIso(),
      updated_at: nowIso(),
    }
    nodes.push(node)
    auditSuccess(ctx, 'node.create', 'node', node.id, {}, node.name)
    return ok(node, ctx.requestId)
  })),

  http.post(`${API}/nodes/:id/enrollment-token`, guarded('nodes:write', async (ctx, { params }) => {
    const node = nodes.find((n) => n.id === params.id)
    if (!node) return fail(404, 'NOT_FOUND', 'Node 不存在')
    const token = `fa-enroll-${uuid()}`
    registerEnrollmentToken(token, 'node', node.id, 15 * 60)
    auditSuccess(ctx, 'node.enrollment_token', 'node', node.id, { message: '一次性注册凭证已生成（仅显示一次）' }, node.name)
    return ok({
      enrollment_token: token,
      expires_at: new Date(Date.now() + 15 * 60_000).toISOString(),
      deployment_command: `docker run -d --name flash-agent-node -e FA_CONSOLE_URL=https://console.internal -e FA_ENROLL_TOKEN=${token} registry.internal/flash-agent/node:1.0.0`,
      target_id: node.id,
      device_type: 'node',
    }, ctx.requestId)
  })),

  // --- Runtimes ---------------------------------------------------------------
  http.get(`${API}/runtimes`, guarded('runtimes:read', async ({ requestId }, { request }) => {
    const url = new URL(request.url)
    const status = url.searchParams.get('status')
    const groupId = url.searchParams.get('group_id')
    const nodeId = url.searchParams.get('node_id')
    const tag = url.searchParams.get('tag')
    const keyword = url.searchParams.get('keyword')?.toLowerCase()
    const page = paginate(runtimes, url, {
      filter: (r) =>
        (!status || r.status === status) &&
        (!groupId || r.group_ids.includes(groupId)) &&
        (!nodeId || r.node_id === nodeId) &&
        (!tag || r.tags.includes(tag)) &&
        (!keyword || r.name.toLowerCase().includes(keyword) || r.id.toLowerCase().includes(keyword)),
      sortFields: {
        name: (r) => r.name,
        status: (r) => r.status,
        created_at: (r) => r.created_at,
        last_seen_at: (r) => r.last_seen_at ?? '',
      },
      defaultSort: 'name',
    })
    return ok(page, requestId)
  })),

  http.get(`${API}/runtimes/:id`, guarded('runtimes:read', async ({ requestId }, { params }) => {
    const rt = runtimes.find((r) => r.id === params.id)
    if (!rt) return fail(404, 'NOT_FOUND', 'Runtime 不存在')
    return ok(rt, requestId)
  })),

  http.post(`${API}/runtimes`, guarded('runtimes:write', async (ctx, { request }) => {
    const body = (await request.json()) as CreateRuntimeRequest
    const node = nodes.find((n) => n.id === body.node_id)
    if (!node) return fail(422, 'VALIDATION_ERROR', '必须选择有效 Node')
    const groupIds = body.group_ids ?? []
    const siblings = runtimes
      .filter((r) => r.node_id === body.node_id && r.group_ids.some((g) => groupIds.includes(g)))
      .map((r) => r.name)
    const nameErr = validateRuntimeName(body.name ?? '', siblings)
    if (nameErr) return fail(422, 'VALIDATION_ERROR', nameErr)
    const rt = {
      id: nextId('rt'),
      node_id: node.id,
      node_name: node.name,
      name: body.name.trim(),
      status: 'pending' as const,
      runtime_version: '',
      protocol_version: '1.0',
      capabilities: [],
      group_ids: groupIds,
      tags: body.tags ?? [],
      desired_version_id: null,
      applied_version_id: null,
      last_good_version_id: null,
      desired_version_no: null,
      applied_version_no: null,
      effective_config_sha256: null,
      in_flight_tasks: 0,
      components: { provider: 'unknown' as const, channel: 'unknown' as const, mcp: 'unknown' as const },
      last_seen_at: null,
      created_at: nowIso(),
      updated_at: nowIso(),
    }
    runtimes.push(rt)
    auditSuccess(ctx, 'runtime.create', 'runtime', rt.id, {}, rt.name)
    return ok(rt, ctx.requestId)
  })),

  http.delete(`${API}/runtimes/:id`, guarded('runtimes:write', async (ctx, { params }) => {
    const idx = runtimes.findIndex((r) => r.id === params.id)
    if (idx < 0) return fail(404, 'NOT_FOUND', 'Runtime 不存在')
    const rt = runtimes[idx]
    if (!hasRuntimeScope(ctx.user, rt)) return fail(403, 'FORBIDDEN', '超出角色资源范围')
    if (rt.status === 'online' || rt.status === 'degraded')
      return fail(409, 'RUNNING', '在线/降级 Runtime 不可删除，请先停止')
    runtimes.splice(idx, 1)
    auditSuccess(ctx, 'runtime.delete', 'runtime', rt.id, {}, rt.name)
    return ok({ ok: true }, ctx.requestId)
  })),

  http.post(`${API}/runtimes/:id/enrollment`, guarded('runtimes:write', async (ctx, { params }) => {
    const rt = runtimes.find((r) => r.id === params.id)
    if (!rt) return fail(404, 'NOT_FOUND', 'Runtime 不存在')
    if (!hasRuntimeScope(ctx.user, rt)) return fail(403, 'FORBIDDEN', '超出角色资源范围')
    const token = `fa-enroll-${uuid()}`
    registerEnrollmentToken(token, 'runtime', rt.id, 15 * 60)
    auditSuccess(ctx, 'runtime.enrollment_token', 'runtime', rt.id, { message: '一次性注册凭证已生成（仅显示一次）' }, rt.name)
    return ok({
      enrollment_token: token,
      expires_at: new Date(Date.now() + 15 * 60_000).toISOString(),
      deployment_command: `docker run -d --name ${rt.name} -e FA_CONSOLE_URL=https://console.internal -e FA_ENROLL_TOKEN=${token} registry.internal/flash-agent/runtime:1.0.0`,
      target_id: rt.id,
      device_type: 'runtime',
    }, ctx.requestId)
  })),

  // --- Runtime Groups ----------------------------------------------------------
  http.get(`${API}/runtime-groups`, guarded('runtimes:read', async ({ requestId }, { request }) => {
    const url = new URL(request.url)
    const page = paginate(runtimeGroups, url, { sortFields: { name: (g) => g.name }, defaultSort: 'name' })
    return ok(page, requestId)
  })),

  http.post(`${API}/runtime-groups`, guarded('runtimes:write', async (ctx, { request }) => {
    const body = (await request.json()) as CreateRuntimeGroupRequest
    if (!body.name?.trim()) return fail(422, 'VALIDATION_ERROR', '分组名称不能为空')
    if (runtimeGroups.some((g) => g.name === body.name.trim()))
      return fail(409, 'DUPLICATE', '同名分组已存在')
    const group = {
      id: nextId('grp'),
      name: body.name.trim(),
      description: body.description ?? '',
      member_count: body.member_ids?.length ?? 0,
      created_at: nowIso(),
    }
    runtimeGroups.push(group)
    for (const rid of body.member_ids ?? []) {
      const rt = runtimes.find((r) => r.id === rid)
      if (rt && !rt.group_ids.includes(group.id)) rt.group_ids.push(group.id)
    }
    auditSuccess(ctx, 'runtime_group.create', 'runtime_group', group.id, {}, group.name)
    return ok(group, ctx.requestId)
  })),

  http.delete(`${API}/runtime-groups/:id`, guarded('runtimes:write', async (ctx, { params }) => {
    const idx = runtimeGroups.findIndex((g) => g.id === params.id)
    if (idx < 0) return fail(404, 'NOT_FOUND', '分组不存在')
    const group = runtimeGroups[idx]
    if (runtimes.some((r) => r.group_ids.includes(group.id)))
      return fail(409, 'IN_USE', '分组内仍有 Runtime，不可删除')
    runtimeGroups.splice(idx, 1)
    auditSuccess(ctx, 'runtime_group.delete', 'runtime_group', group.id, {}, group.name)
    return ok({ ok: true }, ctx.requestId)
  })),

  // --- Provider Presets ---------------------------------------------------------
  http.get(`${API}/provider-presets`, guarded('configs:read', async ({ requestId }, { request }) => {
    const url = new URL(request.url)
    const page = paginate(providers, url, { sortFields: { name: (p) => p.name, created_at: (p) => p.created_at }, defaultSort: 'name' })
    return ok(page, requestId)
  })),

  http.get(`${API}/provider-presets/:id`, guarded('configs:read', async ({ requestId }, { params }) => {
    const p = providers.find((x) => x.id === params.id)
    if (!p) return fail(404, 'NOT_FOUND', 'Provider 预设不存在')
    return ok(p, requestId)
  })),

  http.post(`${API}/provider-presets`, guarded('configs:write', async (ctx, { request }) => {
    const body = (await request.json()) as ProviderPresetInput
    const errors = validateProviderForm(body)
    if (Object.keys(errors).length > 0)
      return fail(422, 'VALIDATION_ERROR', '表单校验失败', errors)
    if (providers.some((p) => p.name === body.name.trim()))
      return fail(409, 'DUPLICATE', '同名预设已存在')
    const preset = {
      id: nextId('prov'),
      ...body,
      name: body.name.trim(),
      secret_name: secrets.find((s) => s.id === body.secret_ref_id)?.name ?? null,
      health: 'unverified' as const,
      created_at: nowIso(),
      updated_at: nowIso(),
      etag: `etag-${uuid()}`,
    }
    providers.push(preset)
    auditSuccess(ctx, 'provider.create', 'provider', preset.id, {}, preset.name)
    return ok(preset, ctx.requestId)
  })),

  http.patch(`${API}/provider-presets/:id`, guarded('configs:write', async (ctx, { request, params }) => {
    const p = providers.find((x) => x.id === params.id)
    if (!p) return fail(404, 'NOT_FOUND', 'Provider 预设不存在')
    const conflict = ifMatchCheck(request, p.etag)
    if (conflict) return conflict
    const body = (await request.json()) as Partial<ProviderPresetInput>
    const merged = { ...p, ...body, options: { ...p.options, ...(body.options ?? {}) } }
    const errors = validateProviderForm(merged)
    if (Object.keys(errors).length > 0)
      return fail(422, 'VALIDATION_ERROR', '表单校验失败', errors)
    Object.assign(p, merged, {
      secret_name: secrets.find((s) => s.id === p.secret_ref_id)?.name ?? null,
      updated_at: nowIso(),
      etag: `etag-${uuid()}`,
    })
    auditSuccess(ctx, 'provider.update', 'provider', p.id, {}, p.name)
    return ok(p, ctx.requestId)
  })),

  http.delete(`${API}/provider-presets/:id`, guarded('configs:write', async (ctx, { params }) => {
    const idx = providers.findIndex((x) => x.id === params.id)
    if (idx < 0) return fail(404, 'NOT_FOUND', 'Provider 预设不存在')
    const p = providers[idx]
    if (configVersions.some((v) => v.status !== 'retired' && v.body.provider.preset_ref === p.id))
      return fail(409, 'IN_USE', '预设仍被配置版本引用，不可删除')
    providers.splice(idx, 1)
    auditSuccess(ctx, 'provider.delete', 'provider', p.id, {}, p.name)
    return ok({ ok: true }, ctx.requestId)
  })),

  http.post(`${API}/provider-presets/:id\\:test-connection`, guarded('providers:read', async (ctx, { params }) => {
    const p = providers.find((x) => x.id === params.id)
    if (!p) return fail(404, 'NOT_FOUND', 'Provider 预设不存在')
    const okConn = p.health !== 'unsupported'
    auditSuccess(ctx, 'provider.test_connection', 'provider', p.id, { ok: okConn }, p.name)
    return ok({
      ok: okConn,
      latency_ms: okConn ? 120 + (p.id.length % 5) * 30 : 0,
      model_list: okConn ? [p.model_id] : [],
      tool_call_support: p.health === 'verified' ? 'verified' : 'unverified',
      streaming_support: p.options.stream ? 'verified' : 'unsupported',
      thinking_disable_support: p.health === 'verified' ? 'verified' : 'unverified',
      message: okConn ? 'Mock 端点连接成功（未访问真实外部服务）' : 'Custom Adapter 尚未实现连接探测',
    }, ctx.requestId)
  })),

  // --- Profiles / Artifacts ------------------------------------------------------
  http.get(`${API}/profiles`, guarded('configs:read', async ({ requestId }, { request }) => {
    const url = new URL(request.url)
    const page = paginate(profiles, url, { sortFields: { name: (p) => p.name }, defaultSort: 'name' })
    return ok(page, requestId)
  })),

  http.get(`${API}/profiles/:id`, guarded('configs:read', async ({ requestId }, { params }) => {
    const p = profiles.find((x) => x.id === params.id)
    if (!p) return fail(404, 'NOT_FOUND', 'Profile 不存在')
    return ok(p, requestId)
  })),

  http.post(`${API}/profiles`, guarded('configs:write', async (ctx, { request }) => {
    const body = (await request.json()) as CreateProfileRequest
    if (!body.name?.trim() || !body.slug?.trim())
      return fail(422, 'VALIDATION_ERROR', '名称与 slug 不能为空')
    if (!/^[a-z0-9][a-z0-9-]{1,63}$/.test(body.slug))
      return fail(422, 'VALIDATION_ERROR', 'slug 仅允许小写字母/数字/连字符')
    if (profiles.some((p) => p.slug === body.slug))
      return fail(409, 'DUPLICATE', 'slug 已存在')
    const profile = {
      id: nextId('prof'),
      name: body.name.trim(),
      slug: body.slug,
      description: body.description ?? '',
      created_by: ctx.user.id,
      created_at: nowIso(),
      updated_at: nowIso(),
    }
    profiles.push(profile)
    auditSuccess(ctx, 'profile.create', 'profile', profile.id, {}, profile.name)
    return ok(profile, ctx.requestId)
  })),

  http.get(`${API}/profiles/:id/artifacts`, guarded('configs:read', async ({ requestId }, { request, params }) => {
    const url = new URL(request.url)
    const list = artifacts.filter((a) => a.profile_id === params.id)
    const page = paginate(list, url, {
      sortFields: { version: (a) => a.version, created_at: (a) => a.created_at },
      defaultSort: 'created_at',
    })
    return ok(page, requestId)
  })),

  http.post(`${API}/profiles/:id/artifacts`, guarded('configs:write', async (ctx, { request, params }) => {
    const profile = profiles.find((p) => p.id === params.id)
    if (!profile) return fail(404, 'NOT_FOUND', 'Profile 不存在')
    const body = (await request.json()) as CreateArtifactRequest
    if (!body.body?.trim()) return fail(422, 'VALIDATION_ERROR', '文档内容不能为空')
    if (!body.path?.trim()) return fail(422, 'VALIDATION_ERROR', '路径不能为空')
    const sameLine = artifacts.filter(
      (a) => a.profile_id === profile.id && a.kind === body.kind && a.path === body.path,
    )
    const version = sameLine.reduce((m, a) => Math.max(m, a.version), 0) + 1
    const artifact = {
      id: nextId('art'),
      profile_id: profile.id,
      kind: body.kind,
      path: body.path,
      version,
      sha256: await sha256Hex(body.body),
      body: body.body,
      status: 'draft' as const,
      created_by: ctx.user.id,
      created_at: nowIso(),
    }
    artifacts.push(artifact)
    profile.updated_at = nowIso()
    auditSuccess(ctx, 'artifact.create_draft', 'profile_artifact', artifact.id, { kind: body.kind, version }, profile.name)
    return ok(artifact, ctx.requestId)
  })),

  http.post(`${API}/profiles/:id/artifacts/:artifactId\\:publish`, guarded('configs:publish', async (ctx, { params }) => {
    const artifact = artifacts.find((a) => a.id === params.artifactId && a.profile_id === params.id)
    if (!artifact) return fail(404, 'NOT_FOUND', '文档制品不存在')
    if (artifact.status !== 'draft') return fail(409, 'STATE', '仅草稿可发布')
    artifact.status = 'published'
    auditSuccess(ctx, 'artifact.publish', 'profile_artifact', artifact.id, { version: artifact.version })
    return ok(artifact, ctx.requestId)
  })),

  // --- MCP -----------------------------------------------------------------------
  http.get(`${API}/mcp-servers`, guarded('configs:read', async ({ requestId }, { request }) => {
    const url = new URL(request.url)
    const page = paginate(mcpServers, url, { sortFields: { name: (m) => m.name }, defaultSort: 'name' })
    return ok(page, requestId)
  })),

  http.get(`${API}/mcp-servers/:id`, guarded('configs:read', async ({ requestId }, { params }) => {
    const m = mcpServers.find((x) => x.id === params.id)
    if (!m) return fail(404, 'NOT_FOUND', 'MCP Server 不存在')
    return ok(m, requestId)
  })),

  http.post(`${API}/mcp-servers`, guarded('configs:write', async (ctx, { request }) => {
    const body = (await request.json()) as McpServerInput
    const errors = validateMcpForm(body)
    if (Object.keys(errors).length > 0) return fail(422, 'VALIDATION_ERROR', '表单校验失败', errors)
    const server = {
      id: nextId('mcp'),
      ...body,
      secret_name: secrets.find((s) => s.id === body.secret_ref_id)?.name ?? null,
      tools: [],
      connection_status: 'unknown' as const,
      created_at: nowIso(),
      updated_at: nowIso(),
      etag: `etag-${uuid()}`,
    }
    mcpServers.push(server)
    auditSuccess(ctx, 'mcp.create', 'mcp_server', server.id, {}, server.name)
    return ok(server, ctx.requestId)
  })),

  http.patch(`${API}/mcp-servers/:id`, guarded('configs:write', async (ctx, { request, params }) => {
    const m = mcpServers.find((x) => x.id === params.id)
    if (!m) return fail(404, 'NOT_FOUND', 'MCP Server 不存在')
    const conflict = ifMatchCheck(request, m.etag)
    if (conflict) return conflict
    const body = (await request.json()) as Partial<McpServerInput>
    const merged = { ...m, ...body, settings: { ...m.settings, ...(body.settings ?? {}) } }
    const errors = validateMcpForm(merged)
    if (Object.keys(errors).length > 0) return fail(422, 'VALIDATION_ERROR', '表单校验失败', errors)
    const toolErr = validateAllowedTools(merged.allowed_tools, merged.tools.map((t) => t.name))
    if (toolErr) return fail(422, 'VALIDATION_ERROR', toolErr)
    Object.assign(m, merged, {
      secret_name: secrets.find((s) => s.id === m.secret_ref_id)?.name ?? null,
      updated_at: nowIso(),
      etag: `etag-${uuid()}`,
    })
    auditSuccess(ctx, 'mcp.update', 'mcp_server', m.id, {}, m.name)
    return ok(m, ctx.requestId)
  })),

  http.delete(`${API}/mcp-servers/:id`, guarded('configs:write', async (ctx, { params }) => {
    const idx = mcpServers.findIndex((x) => x.id === params.id)
    if (idx < 0) return fail(404, 'NOT_FOUND', 'MCP Server 不存在')
    const m = mcpServers[idx]
    if (configVersions.some((v) => v.status !== 'retired' && v.body.mcp.servers.some((s) => s.ref === m.id)))
      return fail(409, 'IN_USE', 'MCP 仍被配置版本引用，不可删除')
    mcpServers.splice(idx, 1)
    auditSuccess(ctx, 'mcp.delete', 'mcp_server', m.id, {}, m.name)
    return ok({ ok: true }, ctx.requestId)
  })),

  http.post(`${API}/mcp-servers/:id\\:discover-tools`, guarded('configs:write', async (ctx, { params }) => {
    const m = mcpServers.find((x) => x.id === params.id)
    if (!m) return fail(404, 'NOT_FOUND', 'MCP Server 不存在')
    m.connection_status = 'connected'
    m.updated_at = nowIso()
    auditSuccess(ctx, 'mcp.discover_tools', 'mcp_server', m.id, { tool_count: m.tools.length }, m.name)
    return ok({ tools: m.tools }, ctx.requestId)
  })),

  http.post(`${API}/mcp-servers/:id/tools/:toolName\\:test`, guarded('providers:read', async (ctx, { params }) => {
    const m = mcpServers.find((x) => x.id === params.id)
    if (!m) return fail(404, 'NOT_FOUND', 'MCP Server 不存在')
    const toolName = decodeURIComponent(String(params.toolName))
    const tool = m.tools.find((t) => t.name === toolName)
    if (!tool) return fail(404, 'NOT_FOUND', `工具 ${toolName} 不存在`)
    if (!m.allowed_tools.includes(toolName)) {
      return ok({
        ok: false, tool_name: toolName, duration_ms: 0, result_category: 'blocked',
        output_preview: '', message: '工具不在 allowed_tools 白名单内，已拦截',
      }, ctx.requestId)
    }
    const isWrite = tool.risk_level !== 'read_only'
    auditSuccess(ctx, 'mcp.test_tool', 'mcp_server', m.id, { tool: toolName, risk: tool.risk_level }, m.name)
    return ok({
      ok: true,
      tool_name: toolName,
      duration_ms: 280,
      result_category: isWrite ? 'mocked' : 'ok',
      output_preview: isWrite
        ? '{"mock": true, "message": "写工具以 Mock 方式执行，未产生真实业务副作用"}'
        : '{"invoice_no": "INV-2026-0001", "status": "posted", "amount": 12800.00}',
      message: isWrite ? 'Mock 执行成功（写工具禁止真实调用）' : '只读工具调用成功',
    }, ctx.requestId)
  })),

  // --- Channels ---------------------------------------------------------------------
  http.get(`${API}/channels`, guarded('configs:read', async ({ requestId }, { request }) => {
    const url = new URL(request.url)
    const page = paginate(channels, url, { sortFields: { name: (c) => c.name }, defaultSort: 'name' })
    return ok(page, requestId)
  })),

  http.get(`${API}/channels/:id`, guarded('configs:read', async ({ requestId }, { params }) => {
    const c = channels.find((x) => x.id === params.id)
    if (!c) return fail(404, 'NOT_FOUND', 'Channel 不存在')
    return ok(c, requestId)
  })),

  http.post(`${API}/channels`, guarded('configs:write', async (ctx, { request }) => {
    const body = (await request.json()) as ChannelInput
    const errors = validateChannelForm(body.name ?? '', body.settings)
    if (Object.keys(errors).length > 0) return fail(422, 'VALIDATION_ERROR', '表单校验失败', errors)
    const channel = {
      id: nextId('chan'),
      ...body,
      secret_name: secrets.find((s) => s.id === body.secret_ref_id)?.name ?? null,
      connection_status: 'connecting' as const,
      created_at: nowIso(),
      updated_at: nowIso(),
      etag: `etag-${uuid()}`,
    }
    channels.push(channel)
    auditSuccess(ctx, 'channel.create', 'channel', channel.id, {}, channel.name)
    return ok(channel, ctx.requestId)
  })),

  http.patch(`${API}/channels/:id`, guarded('configs:write', async (ctx, { request, params }) => {
    const c = channels.find((x) => x.id === params.id)
    if (!c) return fail(404, 'NOT_FOUND', 'Channel 不存在')
    const conflict = ifMatchCheck(request, c.etag)
    if (conflict) return conflict
    const body = (await request.json()) as Partial<ChannelInput>
    const merged = { ...c, ...body, settings: { ...c.settings, ...(body.settings ?? {}) } }
    const errors = validateChannelForm(merged.name, merged.settings)
    if (Object.keys(errors).length > 0) return fail(422, 'VALIDATION_ERROR', '表单校验失败', errors)
    Object.assign(c, merged, {
      secret_name: secrets.find((s) => s.id === c.secret_ref_id)?.name ?? null,
      updated_at: nowIso(),
      etag: `etag-${uuid()}`,
    })
    auditSuccess(ctx, 'channel.update', 'channel', c.id, {}, c.name)
    return ok(c, ctx.requestId)
  })),

  http.delete(`${API}/channels/:id`, guarded('configs:write', async (ctx, { params }) => {
    const idx = channels.findIndex((x) => x.id === params.id)
    if (idx < 0) return fail(404, 'NOT_FOUND', 'Channel 不存在')
    const c = channels[idx]
    if (configVersions.some((v) => v.status !== 'retired' && v.body.channels.some((b) => b.ref === c.id)))
      return fail(409, 'IN_USE', 'Channel 仍被配置版本引用，不可删除')
    channels.splice(idx, 1)
    auditSuccess(ctx, 'channel.delete', 'channel', c.id, {}, c.name)
    return ok({ ok: true }, ctx.requestId)
  })),

  // --- Secrets（值只写不读回） ----------------------------------------------------------
  http.get(`${API}/secrets`, guarded('configs:read', async ({ requestId }, { request }) => {
    const url = new URL(request.url)
    const page = paginate(secrets, url, { sortFields: { name: (s) => s.name }, defaultSort: 'name' })
    return ok(page, requestId)
  })),

  http.get(`${API}/secrets/:id`, guarded('configs:read', async ({ requestId }, { params }) => {
    const s = secrets.find((x) => x.id === params.id)
    if (!s) return fail(404, 'NOT_FOUND', 'Secret 不存在')
    return ok(s, requestId)
  })),

  http.post(`${API}/secrets`, guarded('secrets:read', async (ctx, { request }) => {
    const body = (await request.json()) as CreateSecretRequest
    const nameErr = validateSecretName(body.name ?? '')
    const valueErr = validateSecretValue(body.secret_value ?? '')
    if (nameErr || valueErr) return fail(422, 'VALIDATION_ERROR', nameErr ?? valueErr ?? '参数错误')
    if (secrets.some((s) => s.name === body.name.trim()))
      return fail(409, 'DUPLICATE', '同名 Secret 已存在')
    const meta = {
      id: nextId('sec'),
      name: body.name.trim(),
      key_version: 1,
      algorithm: 'AES-256-GCM',
      rotated_at: null,
      created_at: nowIso(),
      updated_at: nowIso(),
      bindings: [],
      masked_value: '********' as const,
    }
    secrets.push(meta)
    // 审计绝不记录 secret_value
    auditSuccess(ctx, 'secret.create', 'secret', meta.id, { message: '创建 Secret（值不落审计）' }, meta.name)
    return ok(meta, ctx.requestId)
  })),

  http.post(`${API}/secrets/:id\\:rotate`, guarded('secrets:read', async (ctx, { request, params }) => {
    const s = secrets.find((x) => x.id === params.id)
    if (!s) return fail(404, 'NOT_FOUND', 'Secret 不存在')
    const body = (await request.json()) as RotateSecretRequest
    const valueErr = validateSecretValue(body.secret_value ?? '')
    if (valueErr) return fail(422, 'VALIDATION_ERROR', valueErr)
    s.key_version += 1
    s.rotated_at = nowIso()
    s.updated_at = nowIso()
    auditSuccess(ctx, 'secret.rotate', 'secret', s.id, { key_version: s.key_version }, s.name)
    return ok(s, ctx.requestId)
  })),

  http.delete(`${API}/secrets/:id`, guarded('secrets:read', async (ctx, { params }) => {
    const idx = secrets.findIndex((x) => x.id === params.id)
    if (idx < 0) return fail(404, 'NOT_FOUND', 'Secret 不存在')
    const s = secrets[idx]
    if (s.bindings.length > 0) return fail(409, 'IN_USE', 'Secret 仍有绑定资源，不可删除')
    secrets.splice(idx, 1)
    auditSuccess(ctx, 'secret.delete', 'secret', s.id, {}, s.name)
    return ok({ ok: true }, ctx.requestId)
  })),
]