/** 配置中心 handlers：模板 / 版本 / 校验 / 发布 / 应用 / 回滚 / diff / effective */
import { http } from 'msw'
import type {
  ConfigApplyRequest,
  ConfigBody,
  ConfigRollbackRequest,
  ConfigVersion,
  CreateConfigVersionRequest,
  EffectiveConfigEntry,
  PatchConfigVersionRequest,
  PublishRequest,
  RunnerPolicy,
} from '@/api/types'
import { classifyConfigChange } from '@/utils/configChange'
import { changedOnly, diffJson } from '@/utils/diff'
import { hasRuntimeScope } from '@/utils/permissions'
import { validateProviderForm, validateRunnerPolicy } from '@/utils/validation'
import { API, auditSuccess, fail, guarded, ok, paginate } from '../helpers'
import {
  configTemplates,
  configVersions,
  nextId,
  nowIso,
  operations,
  providers,
  runnerOverrides,
  runnerPolicyGlobal,
  runtimes,
  sha256Hex,
  users,
  uuid,
} from '../db'
import { advanceOperation, scheduleOperationPushes } from '../jobs'
import type { Operation } from '@/api/types'

/** 校验配置 body（§6.4 规则在配置层的投影） */
function validateConfigBody(body: ConfigBody): Array<{ path: string; message: string }> {
  const errors: Array<{ path: string; message: string }> = []
  const runnerErrors = validateRunnerPolicy(body.runner)
  for (const [k, v] of Object.entries(runnerErrors)) errors.push({ path: `runner.${k}`, message: v })
  const preset = providers.find((p) => p.id === body.provider.preset_ref)
  if (!preset) errors.push({ path: 'provider.preset_ref', message: '引用的 Provider 预设不存在' })
  else {
    const providerErrors = validateProviderForm(preset)
    for (const [k, v] of Object.entries(providerErrors)) errors.push({ path: `provider.${k}`, message: v })
    if (body.context_budget.context_window_tokens > preset.options.context_window_tokens)
      errors.push({ path: 'context_budget.context_window_tokens', message: '超出 Provider 支持的上下文窗口' })
  }
  if (body.context_budget.history_window_tokens >= body.context_budget.context_window_tokens)
    errors.push({ path: 'context_budget.history_window_tokens', message: '历史窗口必须小于总上下文窗口' })
  if (!body.profile_ref) errors.push({ path: 'profile_ref', message: '必须绑定 Agent Profile' })
  if (body.container.memory_limit_mb < 512)
    errors.push({ path: 'container.memory_limit_mb', message: '容器内存不得低于 512MB' })
  return errors
}

function latestPublished(templateId: string): ConfigVersion | undefined {
  return configVersions
    .filter((v) => v.template_id === templateId && v.status === 'published')
    .sort((a, b) => b.version_no - a.version_no)[0]
}

/** 三级继承合并：global → group → runtime override（CFG-002） */
function flattenLeaves(obj: unknown, prefix: string, out: Map<string, unknown>): void {
  if (typeof obj === 'object' && obj !== null && !Array.isArray(obj)) {
    for (const [k, v] of Object.entries(obj as Record<string, unknown>)) {
      flattenLeaves(v, prefix ? `${prefix}.${k}` : k, out)
    }
  } else {
    out.set(prefix, obj)
  }
}

function buildEffective(runtimeId: string): EffectiveConfigEntry[] {
  const rt = runtimes.find((r) => r.id === runtimeId)
  if (!rt) return []
  const layers: Array<{ source: EffectiveConfigEntry['source']; name: string; version: ConfigVersion | undefined }> = []
  const globalTpl = configTemplates.find((t) => t.scope_type === 'global')
  if (globalTpl) layers.push({ source: 'company_default', name: globalTpl.name, version: latestPublished(globalTpl.id) })
  for (const gid of rt.group_ids) {
    const tpl = configTemplates.find((t) => t.scope_type === 'runtime_group' && t.scope_id === gid)
    if (tpl) layers.push({ source: 'group_template', name: tpl.name, version: latestPublished(tpl.id) })
  }
  const overrideTpl = configTemplates.find((t) => t.scope_type === 'runtime' && t.scope_id === runtimeId)
  if (overrideTpl) layers.push({ source: 'runtime_override', name: overrideTpl.name, version: latestPublished(overrideTpl.id) })

  const merged = new Map<string, EffectiveConfigEntry>()
  for (const layer of layers) {
    if (!layer.version) continue
    const leaves = new Map<string, unknown>()
    flattenLeaves(layer.version.body, '', leaves)
    for (const [path, value] of leaves) {
      merged.set(path, {
        path,
        value,
        source: layer.source,
        source_name: layer.name,
        source_version_no: layer.version.version_no,
      })
    }
  }
  return [...merged.values()].sort((a, b) => a.path.localeCompare(b.path))
}

/** 创建配置应用 Operation（发布/应用/回滚共用） */
function createConfigOperation(
  runtimeIds: string[],
  version: ConfigVersion,
  kind: 'config_apply' | 'config_rollback',
  userId: string,
  idempotencyKey: string,
  extra: Record<string, unknown>,
): Operation {
  const first = runtimes.find((r) => r.id === runtimeIds[0])
  const op: Operation = {
    id: nextId('op'),
    runtime_id: runtimeIds.length === 1 ? runtimeIds[0] : null,
    runtime_name: runtimeIds.length === 1 ? first?.name ?? null : `${runtimeIds.length} 个 Runtime`,
    node_id: first?.node_id ?? null,
    node_name: first?.node_name ?? null,
    operation_type: kind,
    idempotency_key: idempotencyKey,
    status: 'queued',
    phase: '',
    requested_by: userId,
    requested_by_name: users.find((u) => u.id === userId)?.display_name ?? null,
    request: { config_version_id: version.id, target_runtime_ids: runtimeIds, ...extra },
    result: null,
    error_code: null,
    error_message: null,
    created_at: nowIso(),
    started_at: null,
    finished_at: null,
    events: [],
  }
  operations.unshift(op)
  for (const rid of runtimeIds) {
    const rt = runtimes.find((r) => r.id === rid)
    if (rt) {
      rt.desired_version_id = version.id
      rt.desired_version_no = version.version_no
      rt.updated_at = nowIso()
    }
  }
  scheduleOperationPushes(op)
  return op
}

/** Operation 完成后对 Runtime 的副作用（幂等） */
export function applyOperationSideEffects(op: Operation): void {
  if (op.status !== 'succeeded' || op.request._side_effects_done) return
  const type = op.operation_type
  if (type === 'config_apply' || type === 'config_rollback') {
    const version = configVersions.find((v) => v.id === op.request.config_version_id)
    const targets = (op.request.target_runtime_ids as string[] | undefined) ?? (op.runtime_id ? [op.runtime_id] : [])
    for (const rid of targets) {
      const rt = runtimes.find((r) => r.id === rid)
      if (!rt || !version) continue
      if (rt.applied_version_id && rt.applied_version_id !== version.id)
        rt.last_good_version_id = rt.applied_version_id
      rt.applied_version_id = version.id
      rt.applied_version_no = version.version_no
      rt.effective_config_sha256 = version.body_sha256
      rt.updated_at = nowIso()
    }
    if (op.result) {
      for (const pr of op.result.per_runtime) {
        const rt = runtimes.find((r) => r.id === pr.runtime_id)
        pr.version_no = rt?.applied_version_no ?? null
      }
    }
  } else if (['restart', 'start', 'upgrade', 'recreate', 'rollback'].includes(type)) {
    const rt = runtimes.find((r) => r.id === op.runtime_id)
    if (rt) {
      rt.status = 'online'
      rt.components = { provider: 'ok', channel: 'ok', mcp: 'ok' }
      rt.last_seen_at = nowIso()
      rt.in_flight_tasks = 0
      if (type === 'upgrade' && typeof op.request.image_version === 'string')
        rt.runtime_version = op.request.image_version
      rt.updated_at = nowIso()
    }
  } else if (type === 'stop') {
    const rt = runtimes.find((r) => r.id === op.runtime_id)
    if (rt) {
      rt.status = 'offline'
      rt.in_flight_tasks = 0
      rt.updated_at = nowIso()
    }
  }
  op.request._side_effects_done = true
}

export const configHandlers = [
  // --- 模板 -----------------------------------------------------------------
  http.get(`${API}/config-templates`, guarded('configs:read', async ({ requestId }, { request }) => {
    const url = new URL(request.url)
    const scopeType = url.searchParams.get('scope_type')
    const page = paginate(configTemplates, url, {
      filter: (t) => !scopeType || t.scope_type === scopeType,
      sortFields: { name: (t) => t.name },
      defaultSort: 'name',
    })
    return ok(page, requestId)
  })),

  http.get(`${API}/config-templates/:id`, guarded('configs:read', async ({ requestId }, { params }) => {
    const t = configTemplates.find((x) => x.id === params.id)
    if (!t) return fail(404, 'NOT_FOUND', '配置模板不存在')
    return ok(t, requestId)
  })),

  // --- 版本 -----------------------------------------------------------------
  http.get(`${API}/config-versions`, guarded('configs:read', async ({ requestId }, { request }) => {
    const url = new URL(request.url)
    const templateId = url.searchParams.get('template_id')
    const status = url.searchParams.get('status')
    const page = paginate(configVersions, url, {
      filter: (v) => (!templateId || v.template_id === templateId) && (!status || v.status === status),
      sortFields: { version_no: (v) => v.version_no, created_at: (v) => v.created_at },
      defaultSort: 'created_at',
    })
    return ok(page, requestId)
  })),

  http.get(`${API}/config-versions/:id`, guarded('configs:read', async ({ requestId }, { params }) => {
    const v = configVersions.find((x) => x.id === params.id)
    if (!v) return fail(404, 'NOT_FOUND', '配置版本不存在')
    return ok(v, requestId)
  })),

  http.post(`${API}/config-versions`, guarded('configs:write', async (ctx, { request }) => {
    const body = (await request.json()) as CreateConfigVersionRequest
    const tpl = configTemplates.find((t) => t.id === body.template_id)
    if (!tpl) return fail(422, 'VALIDATION_ERROR', '模板不存在')
    if (!body.change_summary?.trim()) return fail(422, 'VALIDATION_ERROR', '变更说明不能为空')
    const errors = validateConfigBody(body.body)
    if (errors.length > 0)
      return fail(422, 'VALIDATION_ERROR', '配置校验失败', { errors })
    const versionNo = configVersions.filter((v) => v.template_id === tpl.id).reduce((m, v) => Math.max(m, v.version_no), 0) + 1
    const version: ConfigVersion = {
      id: nextId('cv'),
      template_id: tpl.id,
      template_name: tpl.name,
      scope_type: tpl.scope_type,
      scope_id: tpl.scope_id,
      scope_name: tpl.scope_name,
      version_no: versionNo,
      status: 'draft',
      schema_version: body.body.schema_version,
      body: body.body,
      body_sha256: await sha256Hex(JSON.stringify(body.body)),
      change_summary: body.change_summary.trim(),
      created_by: ctx.user.id,
      created_by_name: ctx.user.display_name,
      created_at: nowIso(),
      published_at: null,
      etag: `etag-${uuid()}`,
    }
    configVersions.unshift(version)
    auditSuccess(ctx, 'config_version.create', 'config_version', version.id, { version_no: versionNo }, tpl.name)
    return ok(version, ctx.requestId)
  })),

  http.patch(`${API}/config-versions/:id`, guarded('configs:write', async (ctx, { request, params }) => {
    const v = configVersions.find((x) => x.id === params.id)
    if (!v) return fail(404, 'NOT_FOUND', '配置版本不存在')
    if (v.status !== 'draft') return fail(409, 'STATE', '仅草稿可编辑')
    const ifMatch = request.headers.get('If-Match')
    if (ifMatch && ifMatch !== v.etag) return fail(409, 'ETAG_MISMATCH', '版本已被修改，请刷新')
    const body = (await request.json()) as PatchConfigVersionRequest
    if (body.body) {
      const errors = validateConfigBody(body.body)
      if (errors.length > 0) return fail(422, 'VALIDATION_ERROR', '配置校验失败', { errors })
      v.body = body.body
      v.body_sha256 = await sha256Hex(JSON.stringify(body.body))
    }
    if (body.change_summary !== undefined) v.change_summary = body.change_summary
    v.etag = `etag-${uuid()}`
    auditSuccess(ctx, 'config_version.update', 'config_version', v.id, { after_sha256: v.body_sha256 })
    return ok(v, ctx.requestId)
  })),

  http.post(`${API}/config-versions/:id\\:validate`, guarded('configs:write', async (ctx, { params }) => {
    const v = configVersions.find((x) => x.id === params.id)
    if (!v) return fail(404, 'NOT_FOUND', '配置版本不存在')
    const errors = validateConfigBody(v.body)
    const base = latestPublished(v.template_id)
    const change = base
      ? classifyConfigChange(base.body, v.body)
      : { change_type: 'hot_reload' as const, changed_paths: [] }
    if (errors.length === 0 && v.status === 'draft') v.status = 'validated'
    auditSuccess(ctx, 'config_version.validate', 'config_version', v.id, { ok: errors.length === 0, change_type: change.change_type })
    return ok({
      ok: errors.length === 0,
      errors,
      warnings: change.change_type === 'container_recreate'
        ? [{ path: 'container', message: '该变更将重建容器，在途任务会被排空，请确认影响范围' }]
        : [],
      change_type: change.change_type,
      changed_paths: change.changed_paths,
    }, ctx.requestId)
  })),

  http.post(`${API}/config-versions/:id\\:publish`, guarded('configs:publish', async (ctx, { request, params }) => {
    const v = configVersions.find((x) => x.id === params.id)
    if (!v) return fail(404, 'NOT_FOUND', '配置版本不存在')
    if (v.status !== 'validated') return fail(409, 'STATE', '仅已校验版本可发布（draft → validated → published）')
    const body = (await request.json()) as PublishRequest
    let targets: string[] = []
    if (body.group_id) {
      targets = runtimes.filter((r) => r.group_ids.includes(body.group_id!) && r.status !== 'revoked').map((r) => r.id)
    } else {
      targets = body.target_runtime_ids ?? []
    }
    if (targets.length === 0) return fail(422, 'VALIDATION_ERROR', '发布目标不能为空')
    for (const rid of targets) {
      const rt = runtimes.find((r) => r.id === rid)
      if (!rt) return fail(422, 'VALIDATION_ERROR', `目标 Runtime ${rid} 不存在`)
      if (!hasRuntimeScope(ctx.user, rt)) return fail(403, 'FORBIDDEN', `超出角色资源范围：${rt.name}`)
    }
    const base = latestPublished(v.template_id)
    const change = base ? classifyConfigChange(base.body, v.body) : { change_type: 'hot_reload' as const, changed_paths: [] }
    if (body.dry_run) {
      return ok({ operation_id: '', target_count: targets.length, change_type: change.change_type }, ctx.requestId)
    }
    const idem = request.headers.get('Idempotency-Key') ?? uuid()
    const existing = operations.find((o) => o.idempotency_key === idem)
    if (existing) return ok({ operation_id: existing.id, target_count: targets.length, change_type: change.change_type }, ctx.requestId)
    v.status = 'published'
    v.published_at = nowIso()
    const op = createConfigOperation(targets, v, 'config_apply', ctx.user.id, idem, { strategy: body.strategy, publish: true })
    auditSuccess(ctx, 'config.publish', 'config_version', v.id, {
      targets, strategy: body.strategy, change_type: change.change_type, operation_id: op.id,
      before_sha256: base?.body_sha256 ?? null, after_sha256: v.body_sha256,
    }, v.template_name)
    return ok({ operation_id: op.id, target_count: targets.length, change_type: change.change_type }, ctx.requestId)
  })),

  // --- Runtime 级应用 / 回滚 ----------------------------------------------------
  http.post(`${API}/runtimes/:id/config\\:apply`, guarded('configs:publish', async (ctx, { request, params }) => {
    const rt = runtimes.find((r) => r.id === params.id)
    if (!rt) return fail(404, 'NOT_FOUND', 'Runtime 不存在')
    if (!hasRuntimeScope(ctx.user, rt)) return fail(403, 'FORBIDDEN', '超出角色资源范围')
    const body = (await request.json()) as ConfigApplyRequest
    const v = configVersions.find((x) => x.id === body.config_version_id)
    if (!v) return fail(422, 'VALIDATION_ERROR', '配置版本不存在')
    if (v.status !== 'published' && v.status !== 'validated')
      return fail(409, 'STATE', '仅已校验/已发布版本可应用')
    if (body.if_applied_version !== undefined && rt.applied_version_no !== body.if_applied_version)
      return fail(409, 'APPLIED_VERSION_MISMATCH', `当前已应用版本为 v${rt.applied_version_no ?? '无'}，与 If-Applied-Version 不符`)
    const idem = request.headers.get('Idempotency-Key') ?? uuid()
    const existing = operations.find((o) => o.idempotency_key === idem)
    if (existing) return ok(existing, ctx.requestId)
    if (body.dry_run) {
      const dryOp: Operation = {
        id: nextId('op'), runtime_id: rt.id, runtime_name: rt.name, node_id: rt.node_id, node_name: rt.node_name,
        operation_type: 'config_apply', idempotency_key: idem, status: 'succeeded', phase: 'done',
        requested_by: ctx.user.id, requested_by_name: ctx.user.display_name,
        request: { ...body, dry_run: true },
        result: { summary: 'dry-run：差异与影响范围校验通过，未实际下发', healthy_after: null, per_runtime: [{ runtime_id: rt.id, runtime_name: rt.name, status: 'skipped', version_no: v.version_no, error_code: null, message: 'dry-run' }] },
        error_code: null, error_message: null, created_at: nowIso(), started_at: nowIso(), finished_at: nowIso(), events: [],
      }
      operations.unshift(dryOp)
      return ok(dryOp, ctx.requestId)
    }
    const op = createConfigOperation([rt.id], v, 'config_apply', ctx.user.id, idem, { deployment_strategy: body.deployment_strategy })
    auditSuccess(ctx, 'config.apply', 'runtime', rt.id, { config_version_id: v.id, operation_id: op.id }, rt.name)
    return ok(op, ctx.requestId)
  })),

  http.post(`${API}/runtimes/:id/config\\:rollback`, guarded('configs:publish', async (ctx, { request, params }) => {
    const rt = runtimes.find((r) => r.id === params.id)
    if (!rt) return fail(404, 'NOT_FOUND', 'Runtime 不存在')
    if (!hasRuntimeScope(ctx.user, rt)) return fail(403, 'FORBIDDEN', '超出角色资源范围')
    const body = (await request.json()) as ConfigRollbackRequest
    if (!body.reason?.trim()) return fail(422, 'VALIDATION_ERROR', '回滚必须填写原因')
    const v = configVersions.find((x) => x.id === body.target_version_id)
    if (!v) return fail(422, 'VALIDATION_ERROR', '目标版本不存在')
    if (v.status !== 'published') return fail(409, 'STATE', '回滚目标必须是已发布版本（last_good）')
    const idem = request.headers.get('Idempotency-Key') ?? uuid()
    const existing = operations.find((o) => o.idempotency_key === idem)
    if (existing) return ok(existing, ctx.requestId)
    const op = createConfigOperation([rt.id], v, 'config_rollback', ctx.user.id, idem, { reason: body.reason })
    auditSuccess(ctx, 'config.rollback', 'runtime', rt.id, { target_version_id: v.id, reason: body.reason, operation_id: op.id }, rt.name)
    return ok(op, ctx.requestId)
  })),

  // --- desired/applied diff 与 effective ------------------------------------------
  http.get(`${API}/runtimes/:id/config\\:diff`, guarded('configs:read', async ({ requestId }, { params }) => {
    const rt = runtimes.find((r) => r.id === params.id)
    if (!rt) return fail(404, 'NOT_FOUND', 'Runtime 不存在')
    const desired = configVersions.find((v) => v.id === rt.desired_version_id) ?? null
    const applied = configVersions.find((v) => v.id === rt.applied_version_id) ?? null
    const lastGood = configVersions.find((v) => v.id === rt.last_good_version_id) ?? null
    const ref = (v: ConfigVersion | null) => v ? { version_id: v.id, version_no: v.version_no, sha256: v.body_sha256 } : null
    let reconcile: 'in_sync' | 'pending' | 'applying' | 'drift' | 'failed' | 'unknown' = 'in_sync'
    const relatedOps = operations.filter((o) => o.runtime_id === rt.id && (o.operation_type === 'config_apply' || o.operation_type === 'config_rollback'))
    for (const o of relatedOps) advanceOperation(o)
    const active = relatedOps.find((o) => ['queued', 'accepted', 'running'].includes(o.status))
    const failedOp = relatedOps.find((o) => o.status === 'failed')
    const unknownOp = relatedOps.find((o) => o.status === 'unknown' || o.status === 'reconcile_required')
    if (active) reconcile = 'applying'
    else if (unknownOp) reconcile = 'unknown'
    else if (desired && applied && desired.id !== applied.id) reconcile = failedOp ? 'failed' : 'pending'
    else if (!applied && desired) reconcile = 'pending'
    const fieldDiffs = desired && applied
      ? changedOnly(diffJson(applied.body, desired.body)).map((e) => ({ path: e.path, desired: e.newValue, applied: e.oldValue }))
      : []
    return ok({
      runtime_id: rt.id,
      desired: ref(desired),
      applied: ref(applied),
      last_good: ref(lastGood),
      reconcile_status: reconcile,
      field_diffs: fieldDiffs,
      last_error_code: failedOp?.error_code ?? null,
    }, requestId)
  })),

  http.get(`${API}/runtimes/:id/config\\:effective`, guarded('configs:read', async ({ requestId }, { params }) => {
    const rt = runtimes.find((r) => r.id === params.id)
    if (!rt) return fail(404, 'NOT_FOUND', 'Runtime 不存在')
    return ok({ runtime_id: rt.id, entries: buildEffective(rt.id) }, requestId)
  })),

  // --- 发布前预览：差异 + 影响范围 + 变更类型（UI-13，[EXT]） ---------------------
  http.post(`${API}/config-versions/:id\\:preview`, guarded('configs:read', async (ctx, { request, params }) => {
    const v = configVersions.find((x) => x.id === params.id)
    if (!v) return fail(404, 'NOT_FOUND', '配置版本不存在')
    const body = (await request.json()) as { target_runtime_ids?: string[]; group_id?: string }
    let targets = runtimes.filter((r) => r.status !== 'revoked')
    if (body.group_id) targets = targets.filter((r) => r.group_ids.includes(body.group_id!))
    else if (body.target_runtime_ids?.length) targets = targets.filter((r) => body.target_runtime_ids!.includes(r.id))
    else if (v.scope_type === 'runtime') targets = targets.filter((r) => r.id === v.scope_id)
    else if (v.scope_type === 'runtime_group') targets = targets.filter((r) => r.group_ids.includes(v.scope_id))
    const base = latestPublished(v.template_id)
    const change = base
      ? classifyConfigChange(base.body, v.body)
      : { change_type: 'hot_reload' as const, changed_paths: [] }
    const fieldDiffs = base
      ? changedOnly(diffJson(base.body, v.body)).map((e) => ({ path: e.path, desired: e.newValue, applied: e.oldValue }))
      : []
    const warnings: string[] = []
    if (change.change_type === 'container_recreate')
      warnings.push('容器重建类变更：在途任务将被排空，Runtime 会短暂离线，请确认影响范围后再发布')
    else if (change.change_type === 'component_restart')
      warnings.push('组件重启类变更：Provider/MCP/Channel 组件将重启，会话上下文保留')
    return ok({
      version_id: v.id,
      change_type: change.change_type,
      changed_paths: change.changed_paths,
      affected_runtimes: targets.map((r) => ({ id: r.id, name: r.name, status: r.status })),
      field_diffs: fieldDiffs,
      warnings,
    }, ctx.requestId)
  })),

  // --- Runner 策略：全局 + Runtime 覆盖（UI-12） ---------------------------------
  http.get(`${API}/runner-policy/global`, guarded('configs:read', async ({ requestId }) => {
    return ok(runnerPolicyGlobal, requestId)
  })),

  http.put(`${API}/runner-policy/global`, guarded('configs:write', async (ctx, { request }) => {
    const policy = (await request.json()) as RunnerPolicy
    const errors = validateRunnerPolicy(policy)
    if (Object.keys(errors).length > 0)
      return fail(422, 'VALIDATION_ERROR', 'Runner 策略校验失败', { errors })
    Object.assign(runnerPolicyGlobal, policy)
    auditSuccess(ctx, 'runner_policy.update_global', 'runner_policy', 'global', { mode: policy.mode })
    return ok(runnerPolicyGlobal, ctx.requestId)
  })),

  http.get(`${API}/runtimes/:id/runner-policy`, guarded('configs:read', async ({ requestId }, { params }) => {
    const rt = runtimes.find((r) => r.id === params.id)
    if (!rt) return fail(404, 'NOT_FOUND', 'Runtime 不存在')
    return ok(runnerOverrides.get(rt.id) ?? null, requestId)
  })),

  http.put(`${API}/runtimes/:id/runner-policy`, guarded('configs:write', async (ctx, { request, params }) => {
    const rt = runtimes.find((r) => r.id === params.id)
    if (!rt) return fail(404, 'NOT_FOUND', 'Runtime 不存在')
    if (!hasRuntimeScope(ctx.user, rt)) return fail(403, 'FORBIDDEN', '超出角色资源范围')
    const policy = (await request.json()) as RunnerPolicy
    const errors = validateRunnerPolicy(policy)
    if (Object.keys(errors).length > 0)
      return fail(422, 'VALIDATION_ERROR', 'Runner 策略校验失败', { errors })
    runnerOverrides.set(rt.id, policy)
    auditSuccess(ctx, 'runner_policy.update_runtime', 'runtime', rt.id, { mode: policy.mode }, rt.name)
    return ok(policy, ctx.requestId)
  })),

  http.delete(`${API}/runtimes/:id/runner-policy`, guarded('configs:write', async (ctx, { params }) => {
    const rt = runtimes.find((r) => r.id === params.id)
    if (!rt) return fail(404, 'NOT_FOUND', 'Runtime 不存在')
    if (!hasRuntimeScope(ctx.user, rt)) return fail(403, 'FORBIDDEN', '超出角色资源范围')
    runnerOverrides.delete(rt.id)
    auditSuccess(ctx, 'runner_policy.delete_runtime', 'runtime', rt.id, {}, rt.name)
    return ok({ deleted: true }, ctx.requestId)
  })),
]