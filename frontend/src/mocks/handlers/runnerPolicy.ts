/** Runner 策略 handlers（UI-12 / M-09 缺口补齐，2026-11-24）。
 * [CONTRACT] 逐字镜像 console/api/routes/runner_policy.py +
 * console/services/runner_policy_service.py + shared/protocols/runner_policy.py（86 paths）：
 *  - 单一事实源：策略 = 配置 body 的 runner 段，复用 config 三级继承与 validate+publish 管线，
 *    无平行配置体系（与 config:effective 同源解析）。
 *  - GET /runner-policy?runtime_id=：configs:read + 作用域；只读不懒创建模板；
 *    effective/global_default/sources/overrides/layers/limits/presets/draft_version/published_version。
 *  - PUT /runner-policy：configs:write + 作用域；pydantic 类型级校验（extra=forbid，
 *    max_model_calls 1~64 / max_tool_rounds 0~16 / max_visible_tools 0~50 / timeout 1~600）
 *    → 业务校验（RUNNER_POLICY_INVALID issues）；草稿原地更新（If-Match:*）或新建；无变化不写库。
 *  - POST /runner-policy/publish：configs:publish；validate→publish 管线；审计 runner.policy.publish。
 *  - POST /runner-policy/test：tests:write + 作用域 + Idempotency-Key 必填（缺失 400）；
 *    L4 agent_e2e 隔离会话（复用测试中心 Job 管线）；202 {test, policy, policy_source, timeout_seconds}；
 *    超时夹取 TEST_TIMEOUT_CAP_SECONDS=300 并如实回报；幂等重放 200。
 */
import { http } from 'msw'
import type {
  ConfigBody,
  ConfigTemplate,
  ConfigVersion,
  RunnerPolicy,
  RunnerPolicyDraft,
  RunnerPolicyFields,
  RunnerPolicyIssue,
  RunnerPolicyPublishResult,
  RunnerPolicySource,
  RunnerPolicyTestResult,
  RunnerPolicyVersionBrief,
  TestRun,
} from '@/api/types'
import { canonicalJsonString, defaultRuntimeConfig, validateConfigBody } from '@/utils/configSchema'
import { flatDiffChanges, deepEqualJson } from '@/utils/diff'
import { hasRuntimeScope } from '@/utils/permissions'
import {
  applyRunnerModeDefaults,
  RUNNER_LIMITS,
  RUNNER_MODES,
  RUNNER_PRESETS,
  validateRunnerPolicyIssues,
} from '@/utils/validation'
import {
  configTemplates,
  configVersions,
  nextId,
  nowIso,
  runtimes,
  sha256Hex,
  tests,
} from '../db'
import { scheduleTestPushes } from '../jobs'
import { API, auditFailure, auditSuccess, fail, guarded, ok } from '../helpers'
import {
  buildEffective,
  createConfigOperation,
  latestPublished,
  publishTargets,
  templateVersions,
  versionOut,
} from './config'

/** 镜像 runner_policy_service.normalize_runner：缺失字段回落内置默认（五字段白名单） */
function normalizeRunner(conf: unknown): RunnerPolicyFields {
  const defaults = defaultRuntimeConfig().runner as unknown as RunnerPolicyFields
  const runner = (typeof conf === 'object' && conf !== null ? conf : {}) as Record<string, unknown>
  const out = {} as RunnerPolicyFields
  for (const field of ['mode', 'max_model_calls', 'max_tool_rounds', 'max_visible_tools', 'timeout_seconds'] as const) {
    const value = runner[field]
    ;(out as unknown as Record<string, unknown>)[field] = value == null ? defaults[field] : value
  }
  return out
}

/** 深合并（镜像 config_merge.deep_merge）：对象逐键递归，数组/标量整体替换。
 * 草稿体只固化 runner 段（MAJOR-1），叠加到生效基准时，基准 runner 段里五字段白名单
 * 之外的键（engine/finalize_on_exhaustion/max_recovery_calls 等）必须保留，
 * 否则 changed_paths 误报这些键被删除（后端 resolved=deep_merge(base_body, body) 同源）。 */
function mergeDeep(target: Record<string, unknown>, src: Record<string, unknown>): Record<string, unknown> {
  for (const [k, v] of Object.entries(src)) {
    if (typeof v === 'object' && v !== null && !Array.isArray(v)) {
      target[k] = mergeDeep((target[k] as Record<string, unknown>) ?? {}, v as Record<string, unknown>)
    } else {
      target[k] = v
    }
  }
  return target
}

/** 镜像 policy_template：name='runner-policy' 的 runtime 作用域模板（每 Runtime 一条） */
function policyTemplate(runtimeId: string): ConfigTemplate | undefined {
  return configTemplates.find(
    (t) => t.name === 'runner-policy' && t.scope_type === 'runtime' && t.scope_id === runtimeId,
  )
}

function latestVersion(templateId: string): ConfigVersion | undefined {
  return templateVersions(templateId).slice(-1)[0]
}

/** 镜像 _version_brief */
function versionBrief(v: ConfigVersion): RunnerPolicyVersionBrief {
  return {
    version_id: v.id,
    template_id: v.template_id,
    version_no: v.version_no,
    status: v.status as RunnerPolicyVersionBrief['status'],
    etag: v.body_sha256,
    change_summary: v.change_summary,
    created_by: v.created_by,
    created_at: v.created_at,
    published_at: v.published_at,
  }
}

/** pydantic RequestValidationError → 400 VALIDATION_ERROR（与 config handlers 同形状） */
function pydanticFail(fields: Array<{ loc: Array<string | number>; type: string; msg: string }>) {
  return fail(400, 'VALIDATION_ERROR', '请求参数校验失败', { fields })
}

/** RunnerPolicyFields 基类类型级校验（extra=forbid + 各字段 ge/le；null ≡ 未提交）。
 * 返回 {values, errors}：values 只含显式提交的非 null 字段。 */
function parsePolicyFields(
  payload: Record<string, unknown>,
  extraAllowed: Record<string, 'string' | 'boolean' | 'tools'>,
): { values: Partial<RunnerPolicyFields>; errors: Array<{ loc: Array<string | number>; type: string; msg: string }> } {
  const errors: Array<{ loc: Array<string | number>; type: string; msg: string }> = []
  const values: Partial<RunnerPolicyFields> = {}
  const ranges: Record<string, [number, number]> = {
    max_model_calls: [1, 64],
    max_tool_rounds: [0, 16],
    max_visible_tools: [0, 50],
    timeout_seconds: [1, 600],
  }
  for (const [key, raw] of Object.entries(payload)) {
    if (key === 'runtime_id' || key === 'change_summary' || key in extraAllowed) continue
    if (!(key in ranges) && key !== 'mode') {
      errors.push({ loc: ['body', key], type: 'extra_forbidden', msg: 'Extra inputs are not permitted' })
      continue
    }
    if (raw == null) continue
    if (key === 'mode') {
      if (!(RUNNER_MODES as readonly string[]).includes(raw as string)) {
        errors.push({ loc: ['body', 'mode'], type: 'literal_error', msg: "Input should be 'direct', 'fast_tool' or 'complex'" })
      } else {
        values.mode = raw as RunnerPolicyFields['mode']
      }
      continue
    }
    const [min, max] = ranges[key]
    // pydantic int：拒绝 bool/浮点/字符串（JSON 数字 2.0 会被 pydantic 拒为 int_type）
    if (typeof raw !== 'number' || !Number.isInteger(raw)) {
      errors.push({ loc: ['body', key], type: 'int_type', msg: 'Input should be a valid integer' })
    } else if (raw < min) {
      errors.push({ loc: ['body', key], type: 'greater_than_equal', msg: `Input should be greater than or equal to ${min}` })
    } else if (raw > max) {
      errors.push({ loc: ['body', key], type: 'less_than_equal', msg: `Input should be less than or equal to ${max}` })
    } else {
      ;(values as Record<string, unknown>)[key] = raw
    }
  }
  return { values, errors }
}

/** 镜像 validate_candidate：未知字段 → UNKNOWN_FIELD；模式切换补默认；业务 issues */
function validateCandidate(
  values: Partial<RunnerPolicyFields>,
  current: RunnerPolicyFields,
): { merged: RunnerPolicyFields; issues: RunnerPolicyIssue[] } {
  const allowed = new Set(['mode', 'max_model_calls', 'max_tool_rounds', 'max_visible_tools', 'timeout_seconds'])
  const unknown = Object.keys(values).filter((k) => !allowed.has(k))
  if (unknown.length > 0) {
    return {
      merged: { ...current, ...values } as RunnerPolicyFields,
      issues: unknown.map((field) => ({
        field,
        code: 'UNKNOWN_FIELD',
        message: `未知 runner 策略字段 ${field}（允许：mode, max_model_calls, max_tool_rounds, max_visible_tools, timeout_seconds）`,
      })),
    }
  }
  const supplied = applyRunnerModeDefaults(values, current)
  const merged = { ...current, ...supplied } as RunnerPolicyFields
  return { merged, issues: validateRunnerPolicyIssues({ ...merged }, RUNNER_LIMITS) }
}

/** 当前生效 runner 段（与 config:effective 同源；buildEffective 不含 channels 段） */
function effectiveRunner(runtimeId: string): RunnerPolicyFields {
  const { body } = buildEffective(runtimeId)
  return normalizeRunner(body.runner)
}

/** 镜像 draft_runner：仅最新 status='draft' 的版本算草稿候选 */
function draftRunner(runtimeId: string): RunnerPolicyFields | null {
  const tpl = policyTemplate(runtimeId)
  if (!tpl) return null
  const latest = latestVersion(tpl.id)
  if (!latest || latest.status !== 'draft') return null
  return normalizeRunner(latest.body.runner)
}

export const runnerPolicyHandlers = [
  // --- GET：生效策略 + 全局默认 + 逐字段来源 + 预设 + 边界 + 草稿/已发布版本 ------
  http.get(`${API}/runner-policy`, guarded('configs:read', async (ctx, { request }) => {
    const url = new URL(request.url)
    const runtimeId = url.searchParams.get('runtime_id')
    if (runtimeId == null)
      return pydanticFail([{ loc: ['query', 'runtime_id'], type: 'missing', msg: 'Field required' }])
    if (runtimeId.length < 1)
      return pydanticFail([{ loc: ['query', 'runtime_id'], type: 'string_too_short', msg: 'String should have at least 1 character' }])
    if (runtimeId.length > 64)
      return pydanticFail([{ loc: ['query', 'runtime_id'], type: 'string_too_long', msg: 'String should have at most 64 characters' }])
    const rt = runtimes.find((r) => r.id === runtimeId)
    if (!rt) return fail(404, 'RUNTIME_NOT_FOUND', 'Runtime 不存在')
    if (!hasRuntimeScope(ctx.user, rt)) return fail(403, 'FORBIDDEN', '超出角色资源范围')

    const { body, layers } = buildEffective(runtimeId)
    // 镜像 _field_sources：低层→高层逐字段记录最后出现层；无覆盖兜底 builtin
    const sources: Record<string, RunnerPolicySource> = {}
    for (const field of ['mode', 'max_model_calls', 'max_tool_rounds', 'max_visible_tools', 'timeout_seconds'] as const) {
      let source: RunnerPolicySource = {
        scope_type: 'builtin', scope_id: '', name: '默认值', version_id: null, version_no: null,
      }
      for (const layer of layers) {
        if (!layer.version_id) continue
        const version = configVersions.find((v) => v.id === layer.version_id)
        const runner = (version?.body?.runner ?? {}) as Record<string, unknown>
        if (runner[field] != null) {
          source = {
            scope_type: layer.scope_type, scope_id: layer.scope_id, name: layer.name,
            version_id: layer.version_id, version_no: layer.version_no,
          }
        }
      }
      sources[field] = source
    }
    const overrides: RunnerPolicySource[] = Object.entries(sources)
      .filter(([, s]) => s.scope_type !== 'global' && s.scope_type !== 'builtin')
      .map(([field, s]) => ({ field, ...s }))
    // 镜像 policy_view：全局默认 = 已发布全局层合并后的 runner 段（无则内置默认）
    let globalConf: Record<string, unknown> = {}
    for (const layer of layers) {
      if (layer.scope_type !== 'global' || !layer.version_id) continue
      const version = configVersions.find((v) => v.id === layer.version_id)
      if (version) globalConf = { ...globalConf, ...(version.body.runner as Record<string, unknown> ?? {}) }
    }
    const tpl = policyTemplate(runtimeId)
    const latest = tpl ? latestVersion(tpl.id) : undefined
    const published = tpl ? latestPublished(tpl.id) : undefined
    const view: RunnerPolicy = {
      runtime_id: runtimeId,
      effective: normalizeRunner(body.runner),
      global_default: normalizeRunner(globalConf),
      sources,
      overrides,
      // 后端 runtime_layers 只返回有版本的层（无已发布版本的模板不出现在继承链）
      layers: layers.filter((l) => l.version_id != null),
      limits: RUNNER_LIMITS,
      presets: RUNNER_PRESETS,
      policy_template_id: tpl?.id ?? null,
      draft_version: latest && (latest.status === 'draft' || latest.status === 'validated') ? versionBrief(latest) : null,
      published_version: published ? versionBrief(published) : null,
    }
    return ok(view, ctx.requestId)
  })),

  // --- PUT：写 runtime 作用域 runner-policy 模板草稿（部分更新） ------------------
  http.put(`${API}/runner-policy`, guarded('configs:write', async (ctx, { request }) => {
    const payload = (await request.json()) as Record<string, unknown>
    const errors: Array<{ loc: Array<string | number>; type: string; msg: string }> = []
    const runtimeId = payload.runtime_id
    if (typeof runtimeId !== 'string' || runtimeId.length < 1 || runtimeId.length > 64)
      errors.push({ loc: ['body', 'runtime_id'], type: 'string_type', msg: 'Input should be a valid string, 1~64 characters' })
    const changeSummary = payload.change_summary ?? ''
    if (typeof changeSummary !== 'string' || changeSummary.length > 200)
      errors.push({ loc: ['body', 'change_summary'], type: 'string_too_long', msg: 'String should have at most 200 characters' })
    const parsed = parsePolicyFields(payload, {})
    errors.push(...parsed.errors)
    if (errors.length > 0) return pydanticFail(errors)

    const rt = runtimes.find((r) => r.id === runtimeId)
    if (!rt) return fail(404, 'RUNTIME_NOT_FOUND', 'Runtime 不存在')
    if (!hasRuntimeScope(ctx.user, rt)) return fail(403, 'FORBIDDEN', '超出角色资源范围')
    const values = parsed.values
    if (Object.keys(values).length === 0)
      return fail(400, 'EMPTY_PATCH', 'PUT 至少要包含一个 runner 策略字段')

    // 镜像 draft_policy：基准 = 当前草稿（有则用）否则当前生效
    const liveRunner = effectiveRunner(runtimeId as string)
    const tpl0 = policyTemplate(runtimeId as string)
    const latest0 = tpl0 ? latestVersion(tpl0.id) : undefined
    const pending = latest0 && latest0.status === 'draft' ? latest0 : undefined
    const baseRunner = pending ? normalizeRunner(pending.body.runner) : liveRunner
    const { merged, issues } = validateCandidate(values, baseRunner)
    if (issues.length > 0) {
      auditFailure(ctx, 'runner.policy.draft', 'runtime', runtimeId as string, {
        error: 'RUNNER_POLICY_INVALID', issues: issues.map((i) => i.code),
      })
      return fail(400, 'RUNNER_POLICY_INVALID', 'runner 策略校验失败', { issues, policy: merged })
    }

    // MAJOR-1（后端 draft_policy 同源）：草稿体**只固化 runner 段**，其余段发布时仍走
    // 三级继承实时解析；changed_paths = diff(生效基准, deep_merge(基准, 草稿体))。
    const { body: effectiveBody } = buildEffective(runtimeId as string)
    const baseBody = { ...effectiveBody } as ConfigBody
    delete baseBody.channels
    const body = { runner: { ...merged } } as unknown as ConfigBody
    const resolved = mergeDeep(
      JSON.parse(JSON.stringify(baseBody)) as Record<string, unknown>,
      body as unknown as Record<string, unknown>,
    )
    const schemaCheck = validateConfigBody(resolved, false)
    if (!schemaCheck.valid) {
      return fail(400, 'RUNNER_POLICY_INVALID', '合并后的配置体不满足配置 Schema', {
        issues: [{ field: 'body', code: 'CONFIG_INVALID', message: schemaCheck.errors.join('；') }],
      })
    }
    const changedPaths = Object.keys(flatDiffChanges(baseBody, resolved))

    let tpl = tpl0
    let templateCreated = false
    if (!tpl) {
      tpl = {
        id: nextId('tpl'), name: 'runner-policy', scope_type: 'runtime', scope_id: runtimeId as string,
        schema_version: '1.0', created_by: ctx.user.id, body, created_at: nowIso(), updated_at: nowIso(),
      }
      configTemplates.push(tpl)
      templateCreated = true
    }
    const latest = latestVersion(tpl.id)
    const bodySha = await sha256Hex(canonicalJsonString(body))
    let version: ConfigVersion
    let reusedDraft = false
    let unchanged = false
    if (latest && latest.status === 'draft') {
      // 原地更新草稿（If-Match: *），无变化不写库
      reusedDraft = true
      unchanged = deepEqualJson(latest.body, body)
      if (!unchanged) {
        latest.body = body
        latest.body_sha256 = bodySha
        latest.etag = bodySha
        latest.change_summary = (changeSummary as string) || latest.change_summary
      }
      version = latest
    } else {
      version = {
        id: nextId('cv'), template_id: tpl.id,
        version_no: Math.max(0, ...templateVersions(tpl.id).map((v) => v.version_no)) + 1,
        status: 'draft', schema_version: '1.0', body, body_sha256: bodySha, etag: bodySha,
        change_summary: (changeSummary as string) || '通过 Runner 策略表单保存',
        created_by: ctx.user.id, created_at: nowIso(), published_at: null,
        // 后端 create_version：apply_status 初始 ''（发布只置 assignment.reconcile_status，
        // 不动版本级 apply_status）；若此处写 'pending'，version_lifecycle 会把已发布版本
        // 派生成 'pending'，与后端 publish 响应 status='published' 不符。
        apply_status: '', applied_at: null,
      }
      configVersions.push(version)
    }
    tpl.body = body
    tpl.updated_at = nowIso()
    if (!unchanged) {
      auditSuccess(ctx, 'runner.policy.draft', 'runtime', runtimeId as string, {
        before: { runner: baseRunner }, after: { runner: merged },
        runtime_id: runtimeId, template_id: tpl.id, template_created: templateCreated,
        reused_draft: reusedDraft, mode: merged.mode,
        changed_fields: changedPaths.filter((p) => p.startsWith('runner.')).slice(0, 20),
      })
    }
    const result: RunnerPolicyDraft = {
      runtime_id: runtimeId as string,
      template_id: tpl.id,
      version_id: version.id,
      version_no: version.version_no,
      status: version.status as RunnerPolicyDraft['status'],
      etag: version.body_sha256,
      body,
      runner: merged,
      effective_runner: liveRunner,
      changed_paths: changedPaths,
      template_created: templateCreated,
      reused_draft: reusedDraft,
      unchanged,
      created_by: version.created_by,
      created_at: version.created_at,
    }
    return ok(result, ctx.requestId)
  })),

  // --- publish：复用 validate + publish 管线 --------------------------------------
  http.post(`${API}/runner-policy/publish`, guarded('configs:publish', async (ctx, { request }) => {
    const payload = (await request.json()) as Record<string, unknown>
    const versionId = payload.version_id
    if (typeof versionId !== 'string' || versionId.length < 1 || versionId.length > 64)
      return pydanticFail([{ loc: ['body', 'version_id'], type: 'string_type', msg: 'Input should be a valid string, 1~64 characters' }])
    const v = configVersions.find((x) => x.id === versionId)
    if (!v) return fail(404, 'VERSION_NOT_FOUND', '配置版本不存在')
    const tpl = configTemplates.find((t) => t.id === v.template_id)
    if (!tpl) return fail(404, 'TEMPLATE_NOT_FOUND', '配置模板不存在')
    // 发布授权必须覆盖模板 scope（与 config-versions/:id/publish 同口径）
    const grants = ctx.user.grants ?? []
    const scopeOk = grants.length === 0
      || grants.some((g) => g.scope_type === 'global')
      || grants.some((g) => g.scope_type === tpl.scope_type && g.scope_id === tpl.scope_id)
    if (!scopeOk)
      return fail(403, 'FORBIDDEN', `缺少权限 configs:publish 或超出资源范围 [('${tpl.scope_type}', '${tpl.scope_id}')]`)
    const runtimeId = typeof payload.runtime_id === 'string' && payload.runtime_id
      ? payload.runtime_id
      : tpl.scope_type === 'runtime' ? tpl.scope_id : null

    // 镜像 validate_version：draft/validated 可校验；其余状态 409
    if (v.status !== 'draft' && v.status !== 'validated')
      return fail(409, 'VERSION_STATE_INVALID', `当前状态 ${v.status} 不可校验`)
    const outcome = validateConfigBody(v.body, true)
    if (!outcome.valid) {
      auditFailure(ctx, 'runner.policy.publish', 'config_version', v.id, {
        error: 'RUNNER_POLICY_INVALID', version_id: v.id,
      })
      return fail(400, 'RUNNER_POLICY_INVALID', '策略版本校验未通过，未下发', {
        errors: outcome.errors, version_id: v.id,
      })
    }
    v.status = 'validated'
    // 镜像 publish_version：只有已验证版本可以发布
    const targets = publishTargets(v)
    v.status = 'published'
    v.published_at = nowIso()
    createConfigOperation(targets, v, 'config_apply', ctx.user.id, { publish: true, runner_policy: true })
    auditSuccess(ctx, 'runner.policy.publish', 'config_version', v.id, {
      before: { status: 'validated' },
      after: { status: 'published', affected_runtime_ids: targets },
      runtime_id: runtimeId, template_id: tpl.id,
    })
    const result: RunnerPolicyPublishResult = {
      version: versionOut(v),
      affected_runtime_ids: targets,
      runtime_id: runtimeId,
      effective_runner: runtimeId ? effectiveRunner(runtimeId) : null,
    }
    return ok(result, ctx.requestId)
  })),

  // --- test：L4 agent_e2e 隔离会话试跑候选策略（发布前） ---------------------------
  http.post(`${API}/runner-policy/test`, guarded('tests:write', async (ctx, { request }) => {
    const idem = (request.headers.get('Idempotency-Key') ?? '').trim().slice(0, 128)
    if (!idem) return fail(400, 'IDEMPOTENCY_KEY_REQUIRED', '写操作必须携带 Idempotency-Key')
    const payload = (await request.json()) as Record<string, unknown>
    const errors: Array<{ loc: Array<string | number>; type: string; msg: string }> = []
    const runtimeId = payload.runtime_id
    if (typeof runtimeId !== 'string' || runtimeId.length < 1 || runtimeId.length > 64)
      errors.push({ loc: ['body', 'runtime_id'], type: 'string_type', msg: 'Input should be a valid string, 1~64 characters' })
    const prompt = payload.prompt ?? '请回复 pong'
    if (typeof prompt !== 'string' || prompt.length > 4000)
      errors.push({ loc: ['body', 'prompt'], type: 'string_too_long', msg: 'String should have at most 4000 characters' })
    const toolPolicy = payload.tool_policy ?? 'mock_write_tools'
    if (toolPolicy !== 'mock_write_tools' && toolPolicy !== 'read_only')
      errors.push({ loc: ['body', 'tool_policy'], type: 'literal_error', msg: "Input should be 'mock_write_tools' or 'read_only'" })
    const saveTranscript = payload.save_transcript ?? false
    if (typeof saveTranscript !== 'boolean')
      errors.push({ loc: ['body', 'save_transcript'], type: 'bool_type', msg: 'Input should be a valid boolean' })
    const tools = payload.tools ?? []
    if (!Array.isArray(tools) || tools.length > 32)
      errors.push({ loc: ['body', 'tools'], type: 'too_long', msg: 'List should have at most 32 items' })
    const parsed = parsePolicyFields(payload, { prompt: 'string', tool_policy: 'string', save_transcript: 'boolean', tools: 'tools' })
    errors.push(...parsed.errors)
    if (errors.length > 0) return pydanticFail(errors)

    const rt = runtimes.find((r) => r.id === runtimeId)
    if (!rt) return fail(404, 'RUNTIME_NOT_FOUND', 'Runtime 不存在')
    if (!hasRuntimeScope(ctx.user, rt)) return fail(403, 'FORBIDDEN', '超出角色资源范围')

    // 镜像：基准 = 草稿（仅 draft）否则生效；候选 = 基准 + 显式提交（模式切换补默认）
    const current = draftRunner(runtimeId as string) ?? effectiveRunner(runtimeId as string)
    const { merged, issues } = validateCandidate(parsed.values, current)
    if (issues.length > 0) {
      auditFailure(ctx, 'runner.policy.test', 'runtime', runtimeId as string, {
        error: 'RUNNER_POLICY_INVALID', issues: issues.map((i) => i.code),
      })
      return fail(400, 'RUNNER_POLICY_INVALID', 'runner 策略校验失败', { issues, policy: merged })
    }
    // 镜像 TEST_TIMEOUT_CAP_SECONDS=300：夹取并如实回报实际值
    const timeout = Math.min(merged.timeout_seconds, 300)

    // 幂等重放：同 Key 返回同一 Job（200），策略取首次请求存档
    const replay = runnerTestIdempotency.get(idem)
    if (replay) {
      const existing = tests.find((t) => t.id === replay)
      if (existing) {
        const stored = (existing.request?.runner_policy ?? {}) as Partial<RunnerPolicyFields>
        const result: RunnerPolicyTestResult = {
          test: existing,
          policy: { ...merged, ...stored } as RunnerPolicyFields,
          policy_source: 'candidate',
          timeout_seconds: typeof existing.request?.timeout_seconds === 'number' ? existing.request.timeout_seconds : timeout,
        }
        return ok(result, ctx.requestId)
      }
    }

    const test: TestRun = {
      id: nextId('test'),
      runtime_id: runtimeId as string,
      level: 'agent_e2e',
      level_label: 'agent_e2e',
      mode: merged.mode,
      status: 'queued',
      request: {
        prompt, tool_policy: toolPolicy, save_transcript: saveTranscript, tools,
        runner_policy: merged, timeout_seconds: timeout,
      },
      metrics: {
        model_calls: null, tool_rounds: null, ttft_ms: null, ttfv_ms: null, total_ms: null,
        recovery_calls: null, prompt_tokens: null, completion_tokens: null,
      },
      result: null,
      created_by: ctx.user.id,
      created_at: nowIso(),
      finished_at: null,
    }
    tests.unshift(test)
    runnerTestIdempotency.set(idem, test.id)
    scheduleTestPushes(test)
    auditSuccess(ctx, 'runner.policy.test', 'runtime', runtimeId as string, {
      runtime_id: runtimeId, level: 'agent_e2e', mode: merged.mode,
      policy: merged, timeout_seconds: timeout,
    })
    const result: RunnerPolicyTestResult = {
      test, policy: merged, policy_source: 'candidate', timeout_seconds: timeout,
    }
    return ok(result, ctx.requestId, { status: 202 })
  })),
]

/** runner-policy test 幂等存档（Key → test id；镜像 test_service 幂等重放） */
const runnerTestIdempotency = new Map<string, string>()