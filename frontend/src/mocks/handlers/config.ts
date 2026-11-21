/** 配置中心 handlers：模板 / 版本 / 校验 / 发布 / 应用 / 回滚 / diff / effective / reconcile。
 * [CONTRACT] 镜像后端真实契约（73 paths）：
 *  - validate/publish 为斜杠路径；apply/rollback/diff/effective/reconcile/correct 为冒号路径（B-05）。
 *  - ConfigVersionOut lean（schema_version 为 string，无 template_name、scope_type、created_by_name）。
 *  - apply→ConfigApplyOut、rollback→ConfigRollbackOut、publish→PublishOut、validate→ValidationOut、
 *    diff→DiffOut{left,right,changes}、effective→EffectiveConfigOut{body,layers,runtime_id,sha256}。
 *  - PATCH 版本 If-Match 必填（etag=body_sha256）：缺失 428 / 不匹配 409。
 * 后端缺口（不假装实现，模块已降级）：GET/DELETE /config-versions/{id}、:preview、/runner-policy 系列。
 */
import { http } from 'msw'
import type {
  ConfigApplyRequest,
  ConfigApplyResult,
  ConfigBody,
  ConfigLayer,
  ConfigReconcile,
  ConfigRollbackRequest,
  ConfigRollbackResult,
  ConfigVersion,
  CreateConfigVersionRequest,
  EffectiveConfig,
  Operation,
  PatchConfigVersionRequest,
  PublishResult,
  RuntimeConfigDiff,
  ValidateResult,
} from '@/api/types'
import { classifyConfigChange } from '@/utils/configChange'
import { channelsSectionForRuntime } from '@/utils/channelContract'
import { changedOnly, diffJson } from '@/utils/diff'
import { hasRuntimeScope } from '@/utils/permissions'
import { num, validateRunnerPolicy } from '@/utils/validation'
import { API, auditSuccess, fail, guarded, ok, okPage, paginate } from '../helpers'
import {
  channels,
  configTemplates,
  configVersions,
  nextId,
  nowIso,
  operations,
  providers,
  runtimes,
  secrets,
  sha256Hex,
  uuid,
} from '../db'
import { advanceOperation, scheduleOperationPushes } from '../jobs'

/** 配置 body 为契约自由 dict；按 §6.4 结构化投影做安全校验，返回字符串错误列表（ValidationOut.errors） */
function validateConfigBody(body: ConfigBody): string[] {
  const errors: string[] = []
  const b = body as Record<string, unknown>
  const runner = (b.runner ?? {}) as Record<string, unknown>
  const runnerErrors = validateRunnerPolicy(runner as never)
  for (const [k, v] of Object.entries(runnerErrors)) errors.push(`runner.${k}: ${v}`)
  const provider = (b.provider ?? {}) as Record<string, unknown>
  const preset = providers.find((p) => p.id === provider.preset_ref)
  if (!preset) errors.push('provider.preset_ref: 引用的 Provider 预设不存在')
  const cb = (b.context_budget ?? {}) as Record<string, unknown>
  const cw = num(cb.context_window_tokens)
  const hw = num(cb.history_window_tokens)
  if (preset) {
    const pcw = num((preset.options as Record<string, unknown> | undefined)?.context_window_tokens)
    if (Number.isFinite(pcw) && Number.isFinite(cw) && cw > pcw)
      errors.push('context_budget.context_window_tokens: 超出 Provider 支持的上下文窗口')
  }
  if (Number.isFinite(hw) && Number.isFinite(cw) && hw >= cw)
    errors.push('context_budget.history_window_tokens: 历史窗口必须小于总上下文窗口')
  if (!b.profile_ref) errors.push('profile_ref: 必须绑定 Agent Profile')
  const container = (b.container ?? {}) as Record<string, unknown>
  const mem = num(container.memory_limit_mb)
  if (Number.isFinite(mem) && mem < 512) errors.push('container.memory_limit_mb: 容器内存不得低于 512MB')
  return errors
}

function latestPublished(templateId: string): ConfigVersion | undefined {
  return configVersions
    .filter((v) => v.template_id === templateId && v.status === 'published')
    .sort((a, b) => b.version_no - a.version_no)[0]
}

/** 深合并配置 body（三级继承 CFG-002） */
function deepMerge(target: Record<string, unknown>, src: unknown): Record<string, unknown> {
  if (typeof src !== 'object' || src === null || Array.isArray(src)) return target
  for (const [k, v] of Object.entries(src as Record<string, unknown>)) {
    if (typeof v === 'object' && v !== null && !Array.isArray(v)) {
      target[k] = deepMerge((target[k] as Record<string, unknown>) ?? {}, v)
    } else {
      target[k] = v
    }
  }
  return target
}

/** 三级继承有效配置：global → group → runtime override，返回 body + layers（EffectiveConfigOut） */
function buildEffective(runtimeId: string): { body: Record<string, unknown>; layers: ConfigLayer[] } {
  const rt = runtimes.find((r) => r.id === runtimeId)
  if (!rt) return { body: {}, layers: [] }
  const layers: ConfigLayer[] = []
  const body: Record<string, unknown> = {}
  const pushLayer = (scopeType: ConfigLayer['scope_type'], scopeId: string, name: string, tplId?: string) => {
    const version = tplId ? latestPublished(tplId) : undefined
    layers.push({ scope_type: scopeType, scope_id: scopeId, name, version_id: version?.id ?? null, version_no: version?.version_no ?? null })
    if (version) deepMerge(body, version.body)
  }
  const globalTpl = configTemplates.find((t) => t.scope_type === 'global')
  if (globalTpl) pushLayer('global', globalTpl.scope_id, globalTpl.name, globalTpl.id)
  for (const gid of rt.group_ids ?? []) {
    const tpl = configTemplates.find((t) => t.scope_type === 'runtime_group' && t.scope_id === gid)
    if (tpl) pushLayer('runtime_group', gid, tpl.name, tpl.id)
  }
  const overrideTpl = configTemplates.find((t) => t.scope_type === 'runtime' && t.scope_id === runtimeId)
  if (overrideTpl) pushLayer('runtime', runtimeId, overrideTpl.name, overrideTpl.id)
  return { body, layers }
}

const configIdempotencyStore = new Map<string, string>()

/** 创建配置应用 Operation（发布/应用/回滚共用）；Operation 为 lean 契约形状（params/result/events） */
function createConfigOperation(
  runtimeIds: string[],
  version: ConfigVersion,
  kind: 'config_apply' | 'config_rollback',
  userId: string,
  extra: Record<string, unknown>,
): Operation {
  const first = runtimes.find((r) => r.id === runtimeIds[0])
  const op: Operation = {
    id: nextId('op'),
    runtime_id: runtimeIds.length === 1 ? runtimeIds[0] : null,
    node_id: first?.node_id ?? null,
    operation_type: kind,
    status: 'queued',
    phase: '',
    requested_by: userId,
    params: { config_version_id: version.id, target_runtime_ids: runtimeIds, ...extra },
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
      rt.updated_at = nowIso()
    }
  }
  scheduleOperationPushes(op)
  return op
}

/** Operation 完成后对 Runtime 的副作用（幂等）；params/result 为契约自由 dict，安全取值 */
export function applyOperationSideEffects(op: Operation): void {
  const params = (op.params ?? {}) as Record<string, unknown>
  if (op.status !== 'succeeded' || params._side_effects_done) return
  const type = op.operation_type
  if (type === 'config_apply' || type === 'config_rollback') {
    const version = configVersions.find((v) => v.id === params.config_version_id)
    const targets = (params.target_runtime_ids as string[] | undefined) ?? (op.runtime_id ? [op.runtime_id] : [])
    for (const rid of targets) {
      const rt = runtimes.find((r) => r.id === rid)
      if (!rt || !version) continue
      if (rt.applied_version_id && rt.applied_version_id !== version.id)
        rt.last_good_version_id = rt.applied_version_id
      rt.applied_version_id = version.id
      rt.effective_config_sha256 = version.body_sha256
      rt.updated_at = nowIso()
    }
    const perRuntime = (op.result?.per_runtime as Array<Record<string, unknown>> | undefined) ?? []
    for (const pr of perRuntime) {
      const rt = runtimes.find((r) => r.id === pr.runtime_id)
      pr.version_no = rt?.applied_version_id ? version?.version_no ?? null : null
    }
  } else if (['restart', 'start', 'upgrade', 'recreate', 'rollback'].includes(type)) {
    const rt = runtimes.find((r) => r.id === op.runtime_id)
    if (rt) {
      rt.status = 'online'
      rt.last_seen_at = nowIso()
      rt.in_flight_tasks = 0
      if (type === 'upgrade' && typeof params.image_version === 'string')
        rt.runtime_version = params.image_version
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
  params._side_effects_done = true
}

/** 由模板作用域推导发布目标 Runtime（publish 无请求体） */
function publishTargets(v: ConfigVersion): string[] {
  const tpl = configTemplates.find((t) => t.id === v.template_id)
  const active = runtimes.filter((r) => r.status !== 'revoked')
  if (!tpl) return []
  if (tpl.scope_type === 'runtime') return active.filter((r) => r.id === tpl.scope_id).map((r) => r.id)
  if (tpl.scope_type === 'runtime_group') return active.filter((r) => (r.group_ids ?? []).includes(tpl.scope_id)).map((r) => r.id)
  return active.map((r) => r.id)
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
    return okPage(page, requestId)
  })),
  // N-m3：原 GET /config-templates/{id} 已删除——后端无此路由（模板仅列表/创建/删除），
  // API 层已显式降级，此 handler 为死代码，避免 Mock 假装能力。
  http.post(`${API}/config-templates`, guarded('configs:write', async (ctx, { request }) => {
    const body = (await request.json()) as Record<string, unknown>
    const tpl = {
      id: nextId('ct'),
      name: String(body.name ?? '未命名模板'),
      scope_type: String(body.scope_type ?? 'global'),
      scope_id: String(body.scope_id ?? 'global'),
      schema_version: String(body.schema_version ?? '1'),
      body: (body.body ?? {}) as ConfigBody,
      created_by: ctx.user.id,
      created_at: nowIso(),
      updated_at: nowIso(),
    }
    configTemplates.unshift(tpl)
    auditSuccess(ctx, 'config_template.create', 'config_template', tpl.id, {}, tpl.name)
    return ok(tpl, ctx.requestId, { status: 201 })
  })),

  // --- 版本（GET/DELETE 单条为后端缺口；列表/创建/PATCH/validate/publish/diff 真实） ---
  http.get(`${API}/config-versions`, guarded('configs:read', async ({ requestId }, { request }) => {
    const url = new URL(request.url)
    const templateId = url.searchParams.get('template_id')
    const status = url.searchParams.get('status')
    const page = paginate(configVersions, url, {
      filter: (v) => (!templateId || v.template_id === templateId) && (!status || v.status === status),
      sortFields: { version_no: (v) => v.version_no, created_at: (v) => v.created_at },
      defaultSort: 'created_at',
    })
    return okPage(page, requestId)
  })),
  http.post(`${API}/config-versions`, guarded('configs:write', async (ctx, { request }) => {
    const body = (await request.json()) as CreateConfigVersionRequest
    const tpl = configTemplates.find((t) => t.id === body.template_id)
    if (!tpl) return fail(422, 'VALIDATION_ERROR', '模板不存在')
    if (!body.change_summary?.trim()) return fail(422, 'VALIDATION_ERROR', '变更说明不能为空')
    const errors = validateConfigBody(body.body)
    if (errors.length > 0) return fail(422, 'VALIDATION_ERROR', '配置校验失败', { errors })
    const versionNo = configVersions.filter((v) => v.template_id === tpl.id).reduce((m, v) => Math.max(m, v.version_no), 0) + 1
    const bodySha = await sha256Hex(JSON.stringify(body.body))
    const version: ConfigVersion = {
      id: nextId('cv'),
      template_id: tpl.id,
      version_no: versionNo,
      status: 'draft',
      apply_status: 'pending',
      schema_version: String(body.body.schema_version ?? tpl.schema_version ?? '1'),
      body: body.body,
      body_sha256: bodySha,
      change_summary: body.change_summary.trim(),
      created_by: ctx.user.id,
      created_at: nowIso(),
      published_at: null,
      etag: bodySha,
    }
    configVersions.unshift(version)
    auditSuccess(ctx, 'config_version.create', 'config_version', version.id, { version_no: versionNo }, tpl.name)
    return ok(version, ctx.requestId, { status: 201 })
  })),
  http.patch(`${API}/config-versions/:id`, guarded('configs:write', async (ctx, { request, params }) => {
    const v = configVersions.find((x) => x.id === params.id)
    if (!v) return fail(404, 'NOT_FOUND', '配置版本不存在')
    if (v.status !== 'draft') return fail(409, 'STATE', '仅草稿可编辑')
    const ifMatch = request.headers.get('If-Match')
    if (!ifMatch) return fail(428, 'PRECONDITION_REQUIRED', '编辑必须携带 If-Match（etag=body_sha256）')
    if (ifMatch !== v.body_sha256) return fail(409, 'ETAG_MISMATCH', '版本已被修改，请刷新')
    const body = (await request.json()) as PatchConfigVersionRequest
    if (body.body) {
      const errors = validateConfigBody(body.body as ConfigBody)
      if (errors.length > 0) return fail(422, 'VALIDATION_ERROR', '配置校验失败', { errors })
      v.body = body.body as ConfigBody
      v.body_sha256 = await sha256Hex(JSON.stringify(body.body))
      v.etag = v.body_sha256
    }
    if (body.change_summary !== undefined && body.change_summary !== null) v.change_summary = body.change_summary
    auditSuccess(ctx, 'config_version.update', 'config_version', v.id, { after_sha256: v.body_sha256 })
    return ok(v, ctx.requestId)
  })),
  // 版本差异 GET /config-versions/diff?left=&right=（DiffOut）
  http.get(`${API}/config-versions/diff`, guarded('configs:read', async ({ requestId }, { request }) => {
    const url = new URL(request.url)
    const left = url.searchParams.get('left') ?? ''
    const right = url.searchParams.get('right') ?? ''
    const lv = configVersions.find((v) => v.id === left)
    const rv = configVersions.find((v) => v.id === right)
    const diff: RuntimeConfigDiff = {
      left,
      right,
      changes: { entries: changedOnly(diffJson(lv?.body ?? {}, rv?.body ?? {})) },
    }
    return ok(diff, requestId)
  })),
  http.post(`${API}/config-versions/:id/validate`, guarded('configs:write', async (ctx, { params }) => {
    const v = configVersions.find((x) => x.id === params.id)
    if (!v) return fail(404, 'NOT_FOUND', '配置版本不存在')
    const errors = validateConfigBody(v.body)
    const valid = errors.length === 0
    if (valid && v.status === 'draft') v.status = 'validated'
    auditSuccess(ctx, 'config_version.validate', 'config_version', v.id, { valid })
    const result: ValidateResult = { valid, errors }
    return ok(result, ctx.requestId)
  })),
  http.post(`${API}/config-versions/:id/publish`, guarded('configs:publish', async (ctx, { request, params }) => {
    const v = configVersions.find((x) => x.id === params.id)
    if (!v) return fail(404, 'NOT_FOUND', '配置版本不存在')
    if (v.status !== 'validated') return fail(409, 'STATE', '仅已校验版本可发布（draft → validated → published）')
    const targets = publishTargets(v)
    if (targets.length === 0) return fail(422, 'VALIDATION_ERROR', '发布目标不能为空')
    for (const rid of targets) {
      const rt = runtimes.find((r) => r.id === rid)
      if (rt && !hasRuntimeScope(ctx.user, rt)) return fail(403, 'FORBIDDEN', `超出角色资源范围：${rt.name}`)
    }
    const idem = request.headers.get('Idempotency-Key') ?? uuid()
    const cachedId = configIdempotencyStore.get(idem)
    if (!cachedId) {
      v.status = 'published'
      v.published_at = nowIso()
      const op = createConfigOperation(targets, v, 'config_apply', ctx.user.id, { publish: true })
      configIdempotencyStore.set(idem, op.id)
      auditSuccess(ctx, 'config.publish', 'config_version', v.id, {
        targets, operation_id: op.id, after_sha256: v.body_sha256,
      })
    }
    const result: PublishResult = { affected_runtime_ids: targets, version: v }
    return ok(result, ctx.requestId)
  })),

  // --- Runtime 级应用 / 回滚（冒号路径；返回 ConfigApplyOut/ConfigRollbackOut，非 Operation） ---
  http.post(`${API}/runtimes/:id/config\\:apply`, guarded('configs:publish', async (ctx, { request, params }) => {
    const rt = runtimes.find((r) => r.id === params.id)
    if (!rt) return fail(404, 'NOT_FOUND', 'Runtime 不存在')
    if (!hasRuntimeScope(ctx.user, rt)) return fail(403, 'FORBIDDEN', '超出角色资源范围')
    const body = (await request.json()) as ConfigApplyRequest
    const v = configVersions.find((x) => x.id === body.config_version_id)
    if (!v) return fail(422, 'VALIDATION_ERROR', '配置版本不存在')
    if (v.status !== 'published' && v.status !== 'validated')
      return fail(409, 'STATE', '仅已校验/已发布版本可应用')
    const appliedVersion = configVersions.find((x) => x.id === rt.applied_version_id)
    if (body.if_applied_version != null && appliedVersion?.version_no !== body.if_applied_version)
      return fail(409, 'APPLIED_VERSION_MISMATCH', `当前已应用版本为 v${appliedVersion?.version_no ?? '无'}，与 If-Applied-Version 不符`)
    const base = latestPublished(v.template_id)
    const change = base ? classifyConfigChange(base.body, v.body) : { change_type: 'hot_reload' as const, changed_paths: [] }
    const idem = request.headers.get('Idempotency-Key') ?? uuid()
    const cachedId = configIdempotencyStore.get(idem)
    const previous = rt.applied_version_id ?? null
    if (body.dry_run) {
      const result: ConfigApplyResult = {
        accepted: true, change_class: change.change_type, desired_version_id: v.id, desired_version_no: v.version_no,
        dry_run: { field_diffs: changedOnly(diffJson(appliedVersion?.body ?? {}, v.body)) },
        operation_id: null, previous_applied_version_id: previous, replayed: false, runtime_id: rt.id,
      }
      return ok(result, ctx.requestId)
    }
    let opId = cachedId ?? null
    if (!cachedId) {
      const op = createConfigOperation([rt.id], v, 'config_apply', ctx.user.id, { deployment_strategy: body.deployment_strategy })
      configIdempotencyStore.set(idem, op.id)
      opId = op.id
      auditSuccess(ctx, 'config.apply', 'runtime', rt.id, { config_version_id: v.id, operation_id: op.id }, rt.name)
    }
    const result: ConfigApplyResult = {
      accepted: true, change_class: change.change_type, desired_version_id: v.id, desired_version_no: v.version_no,
      operation_id: opId, previous_applied_version_id: previous, replayed: !!cachedId, runtime_id: rt.id,
    }
    return ok(result, ctx.requestId, { status: 202 })
  })),
  http.post(`${API}/runtimes/:id/config\\:rollback`, guarded('configs:publish', async (ctx, { request, params }) => {
    const rt = runtimes.find((r) => r.id === params.id)
    if (!rt) return fail(404, 'NOT_FOUND', 'Runtime 不存在')
    if (!hasRuntimeScope(ctx.user, rt)) return fail(403, 'FORBIDDEN', '超出角色资源范围')
    const body = (await request.json()) as ConfigRollbackRequest
    if (!body.reason?.trim()) return fail(422, 'VALIDATION_ERROR', '回滚必须填写原因')
    const targetId = body.target_version_id ?? rt.last_good_version_id ?? null
    const v = configVersions.find((x) => x.id === targetId)
    if (!v) return fail(422, 'VALIDATION_ERROR', '目标版本不存在')
    if (v.status !== 'published') return fail(409, 'STATE', '回滚目标必须是已发布版本（last_good）')
    const base = latestPublished(v.template_id)
    const change = base ? classifyConfigChange(base.body, v.body) : { change_type: 'hot_reload' as const, changed_paths: [] }
    const idem = request.headers.get('Idempotency-Key') ?? uuid()
    const cachedId = configIdempotencyStore.get(idem)
    let opId = cachedId ?? null
    if (!cachedId) {
      const op = createConfigOperation([rt.id], v, 'config_rollback', ctx.user.id, { reason: body.reason })
      configIdempotencyStore.set(idem, op.id)
      opId = op.id
      auditSuccess(ctx, 'config.rollback', 'runtime', rt.id, { target_version_id: v.id, reason: body.reason, operation_id: op.id }, rt.name)
    }
    const result: ConfigRollbackResult = {
      accepted: true, change_class: change.change_type, from_version_id: rt.applied_version_id ?? null,
      operation_id: opId, replayed: !!cachedId, runtime_id: rt.id, target_version_id: v.id, target_version_no: v.version_no,
    }
    return ok(result, ctx.requestId, { status: 202 })
  })),

  // --- desired/applied diff（DiffOut）与 effective（EffectiveConfigOut） ----------------
  http.get(`${API}/runtimes/:id/config\\:diff`, guarded('configs:read', async ({ requestId }, { params }) => {
    const rt = runtimes.find((r) => r.id === params.id)
    if (!rt) return fail(404, 'NOT_FOUND', 'Runtime 不存在')
    const desired = configVersions.find((v) => v.id === rt.desired_version_id) ?? null
    const applied = configVersions.find((v) => v.id === rt.applied_version_id) ?? null
    const diff: RuntimeConfigDiff = {
      left: applied?.id ?? '',
      right: desired?.id ?? '',
      changes: { entries: changedOnly(diffJson(applied?.body ?? {}, desired?.body ?? {})) },
    }
    return ok(diff, requestId)
  })),
  http.get(`${API}/runtimes/:id/config\\:effective`, guarded('configs:read', async ({ requestId }, { params }) => {
    const rt = runtimes.find((r) => r.id === params.id)
    if (!rt) return fail(404, 'NOT_FOUND', 'Runtime 不存在')
    const { body, layers } = buildEffective(rt.id)
    // DEF-008 / MAJOR-02：Channel 是资源表里的运行态配置，不是模板字段——
    // 按 Runtime 归属下发（只下发命中项 + 兜底承接者的历史未归属项）；
    // 有登记就覆盖模板残留，没有登记则显式剔除 channels 键（镜像 effective_config_detail）
    const secretNames = Object.fromEntries(secrets.map((s) => [s.id, s.name]))
    const section = channelsSectionForRuntime(rt.id, channels, runtimes, secretNames)
    if (section.length > 0) body.channels = section
    else delete body.channels
    const desiredSha = await sha256Hex(JSON.stringify(body))
    // 镜像后端 effective_config_detail（DEF-001/002）：显式标注解析锚点与 applied 内容
    const appliedVersion = configVersions.find((v) => v.id === rt.applied_version_id) ?? null
    const appliedSha = appliedVersion ? await sha256Hex(JSON.stringify(appliedVersion.body)) : null
    const effective: EffectiveConfig = {
      runtime_id: rt.id,
      body,
      layers,
      sha256: desiredSha,
      source: 'desired',
      desired_version_id: rt.desired_version_id ?? null,
      applied_version_id: rt.applied_version_id ?? null,
      applied_sha256: appliedSha,
      in_sync: !!rt.applied_version_id
        && rt.applied_version_id === rt.desired_version_id
        && (appliedSha === null || appliedSha === desiredSha),
    }
    return ok(effective, requestId)
  })),
  http.get(`${API}/runtimes/:id/config\\:reconcile`, guarded('configs:read', async ({ requestId }, { params }) => {
    const rt = runtimes.find((r) => r.id === params.id)
    if (!rt) return fail(404, 'NOT_FOUND', 'Runtime 不存在')
    const relatedOps = operations.filter((o) => o.runtime_id === rt.id && (o.operation_type === 'config_apply' || o.operation_type === 'config_rollback'))
    for (const o of relatedOps) advanceOperation(o)
    const active = relatedOps.find((o) => ['queued', 'accepted', 'running'].includes(o.status))
    const failedOp = relatedOps.find((o) => o.status === 'failed')
    const desired = rt.desired_version_id ?? null
    const applied = rt.applied_version_id ?? null
    const hasDrift = !!desired && !!applied && desired !== applied
    const reconcileStatus = active ? 'applying' : hasDrift ? (failedOp ? 'failed' : 'pending') : 'in_sync'
    const reconcile: ConfigReconcile = {
      runtime_id: rt.id,
      desired_version_id: desired,
      applied_version_id: applied,
      last_good_version_id: rt.last_good_version_id ?? null,
      effective_config_sha256: rt.effective_config_sha256 ?? null,
      evaluated_sha256: rt.effective_config_sha256 ?? '',
      desired_manifest: null,
      has_drift: hasDrift,
      reconcile_status: reconcileStatus,
      last_error_code: failedOp?.error_code ?? null,
      last_reconciled_at: rt.last_seen_at ?? null,
    }
    return ok(reconcile, requestId)
  })),
  http.post(`${API}/runtimes/:id/config\\:correct`, guarded('configs:publish', async (ctx, { params }) => {
    const rt = runtimes.find((r) => r.id === params.id)
    if (!rt) return fail(404, 'NOT_FOUND', 'Runtime 不存在')
    auditSuccess(ctx, 'config.correct', 'runtime', rt.id, {}, rt.name)
    return ok({ accepted: true, runtime_id: rt.id }, ctx.requestId, { status: 202 })
  })),

  // --- 配置漂移 / 导出 / 导入（真实端点） ------------------------------------------
  http.get(`${API}/config-drift`, guarded('configs:read', async ({ requestId }, { request }) => {
    const url = new URL(request.url)
    const includeInSync = url.searchParams.get('include_in_sync') === 'true'
    const items = runtimes
      .filter((r) => includeInSync || (r.desired_version_id && r.desired_version_id !== r.applied_version_id))
      .map((r) => ({ runtime_id: r.id, name: r.name, desired_version_id: r.desired_version_id ?? null, applied_version_id: r.applied_version_id ?? null, config_status: r.config_status }))
    return ok({ items, total: items.length }, requestId)
  })),
  http.get(`${API}/config-export`, guarded('configs:read', async ({ requestId }) => {
    return ok({ format: 'json', content: JSON.stringify(configVersions, null, 2) }, requestId)
  })),
  http.post(`${API}/config-import`, guarded('configs:write', async (ctx) => {
    auditSuccess(ctx, 'config.import', 'config_version', 'bulk', {})
    return ok({ imported: true }, ctx.requestId)
  })),
]
