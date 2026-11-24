// @vitest-environment jsdom
/**
 * UI-12（M-09）：/runner-policy API 族 —— 真实 MSW handlers × 真实 api client 的 wire 级用例。
 * 覆盖：GET 契约形状（三级继承来源/limits/presets/版本）、PUT 草稿流程（部分更新/预设补齐/
 * 原地更新/无变化不写库）、校验 400（issues 逐字）、publish 管线、test 202/幂等/超时夹取、
 * 错误态（404/400/403）。契约基准：父卡 t_cc9d0ad1 快照 4412f2a（86 paths）。
 */
import { describe, it, expect, beforeAll, afterAll, vi } from 'vitest'
import { setupServer } from 'msw/node'
import { apiGet, apiPost, apiPut, http } from '@/api/client'
import { authHandlers } from '@/mocks/handlers/auth'
import { resourceHandlers } from '@/mocks/handlers/resources'
import { configHandlers } from '@/mocks/handlers/config'
import { runnerPolicyHandlers } from '@/mocks/handlers/runnerPolicy'
import { opsHandlers } from '@/mocks/handlers/ops'
import { adminHandlers } from '@/mocks/handlers/admin'
import { deviceHandlers } from '@/mocks/handlers/device'
import { canonicalJsonString } from '@/utils/configSchema'
import { DEMO_PASSWORD, configVersions, initDb, sha256Hex } from '@/mocks/db'
import type {
  ConfigBody, RunnerPolicy, RunnerPolicyDraft, RunnerPolicyPublishResult, RunnerPolicyTestResult,
} from '@/api/types'

vi.mock('@/views/LoginView.vue', () => ({ default: { render: () => null } }))

const server = setupServer(
  ...authHandlers,
  ...resourceHandlers,
  ...configHandlers,
  ...runnerPolicyHandlers,
  ...opsHandlers,
  ...adminHandlers,
  ...deviceHandlers,
)

beforeAll(async () => {
  await initDb()
  // UI-12 自包含 fixture：种子组版本（cv-sup-v1/cv-dev-v1）是全量 clone body，其中默认
  // 填充值（timeout 60 等）会掩盖跨级继承。真实组模板是部分更新（只含覆盖字段，后端
  // deep_merge 逐字段合并）。此处补两条部分更新已发布版本，使 timeout/max_visible_tools
  // 真正继承公司默认 cv-global-v2=180。不改共享 db.ts（SEC-007 在途文件）；vitest 按文件
  // 隔离模块实例，本 seed 只影响本套件。
  const partialSeeds = [
    {
      id: 'cv-sup-v2', template_id: 'tpl-sup', summary: '客服组：只覆盖执行模式与工具（部分更新）',
      body: { runner: { mode: 'complex', max_model_calls: 12, max_tool_rounds: 4 }, tools: { allowed: ['query_ticket'], denied: [], max_tools_per_request: 16 } },
    },
    {
      id: 'cv-dev-v2', template_id: 'tpl-dev', summary: '研发组：只覆盖执行模式与工具（部分更新）',
      body: { runner: { mode: 'complex', max_model_calls: 16, max_tool_rounds: 8 }, tools: { allowed: ['query_ticket', 'create_ticket'], denied: [], max_tools_per_request: 24 } },
    },
  ]
  for (const s of partialSeeds) {
    const hash = await sha256Hex(canonicalJsonString(s.body))
    const now = new Date().toISOString()
    configVersions.push({
      id: s.id, template_id: s.template_id, version_no: 2, status: 'published', apply_status: '',
      schema_version: '1.0', body: s.body as unknown as ConfigBody, body_sha256: hash, etag: hash,
      change_summary: s.summary, created_by: 'usr-editor', created_at: now, published_at: now,
      applied_at: null, rolled_back_at: null,
    })
  }
  server.listen({ onUnhandledRequest: 'error' })
  await apiPost('/auth/login', { username: 'admin', password: DEMO_PASSWORD })
})
afterAll(() => server.close())

/** 原始 wire 响应（读错误信封用；validateStatus 放行非 2xx） */
async function raw(
  method: 'get' | 'post' | 'put',
  path: string,
  body?: unknown,
  headers?: Record<string, string>,
): Promise<{ status: number; body: Record<string, unknown> }> {
  const res = await http.request({
    url: path, method, data: body, headers, validateStatus: () => true,
  })
  return { status: res.status, body: res.data as Record<string, unknown> }
}

const FIVE_FIELDS = ['mode', 'max_model_calls', 'max_tool_rounds', 'max_visible_tools', 'timeout_seconds']

describe('UI-12 GET /runner-policy —— 契约形状与三级继承', () => {
  it('信封 data+request_id；11 键齐全；五字段 effective/global_default', async () => {
    const { status, body } = await raw('get', '/runner-policy?runtime_id=rt-sup-01')
    expect(status).toBe(200)
    expect(Object.keys(body).sort()).toEqual(['data', 'request_id'])
    const data = body.data as RunnerPolicy
    expect(Object.keys(data).sort()).toEqual([
      'draft_version', 'effective', 'global_default', 'layers', 'limits', 'overrides',
      'policy_template_id', 'presets', 'published_version', 'runtime_id', 'sources',
    ].sort())
    expect(data.runtime_id).toBe('rt-sup-01')
    for (const f of FIVE_FIELDS) {
      expect(data.effective).toHaveProperty(f)
      expect(data.global_default).toHaveProperty(f)
      expect(data.sources[f]).toBeTruthy()
    }
  })

  it('生效策略=组模板覆盖+全局继承（客服组 complex 12/4；timeout 继承公司默认 v2=180）', async () => {
    const view = await apiGet<RunnerPolicy>('/runner-policy', { runtime_id: 'rt-sup-01' })
    expect(view.effective).toEqual({
      mode: 'complex', max_model_calls: 12, max_tool_rounds: 4, max_visible_tools: 16, timeout_seconds: 180,
    })
    // 全局默认 = 公司默认模板最新已发布（cv-global-v2：timeout 180）
    expect(view.global_default).toEqual({
      mode: 'fast_tool', max_model_calls: 2, max_tool_rounds: 1, max_visible_tools: 16, timeout_seconds: 180,
    })
    // 逐字段来源：mode/预算来自分组模板，timeout/可见工具来自公司默认
    expect(view.sources.mode.scope_type).toBe('runtime_group')
    expect(view.sources.mode.name).toBe('客服组模板')
    expect(view.sources.timeout_seconds.scope_type).toBe('global')
    expect(view.sources.timeout_seconds.version_no).toBe(2)
    // overrides = 非 global/builtin 来源字段
    expect(view.overrides.map((o) => o.field).sort()).toEqual(['max_model_calls', 'max_tool_rounds', 'mode'])
    // GET 只读不懒创建：无 runner-policy 模板
    expect(view.policy_template_id).toBeNull()
    expect(view.draft_version).toBeNull()
    expect(view.published_version).toBeNull()
  })

  it('limits：组织上限 20 + §6.4 范围 + 模式硬上限；presets=§4.2 三档', async () => {
    const view = await apiGet<RunnerPolicy>('/runner-policy', { runtime_id: 'rt-sup-01' })
    expect(view.limits.org_max_model_calls).toBe(20)
    expect(view.limits.max_model_calls).toEqual({ min: 1, max: 20 })
    expect(view.limits.max_tool_rounds).toEqual({ min: 0, max: 10 })
    expect(view.limits.max_visible_tools).toEqual({ min: 0, max: 50 })
    expect(view.limits.timeout_seconds).toEqual({ min: 1, max: 600 })
    // 模式硬上限三键 = max_model_calls/max_tool_rounds/max_recovery_calls（后端 MODE_LIMITS 同源；
    // max_visible_tools 无模式硬上限，只有 §6.4 范围 0~50）
    expect(view.limits.mode_limits.direct).toEqual({ max_model_calls: 1, max_tool_rounds: 0, max_recovery_calls: 0 })
    expect(view.limits.mode_limits.fast_tool).toEqual({ max_model_calls: 2, max_tool_rounds: 1, max_recovery_calls: 1 })
    expect(view.limits.mode_limits.complex).toEqual({ max_model_calls: 16, max_tool_rounds: 8, max_recovery_calls: 4 })
    expect(view.presets.map((p) => p.name)).toEqual(['direct', 'fast_tool', 'complex'])
    expect(view.presets[0].policy).toMatchObject({ mode: 'direct', max_model_calls: 1, max_tool_rounds: 0 })
    expect(view.presets[1].policy).toMatchObject({ mode: 'fast_tool', max_model_calls: 2, max_tool_rounds: 1 })
    expect(view.presets[2].policy).toMatchObject({ mode: 'complex', max_model_calls: 6, max_tool_rounds: 4 })
  })

  it('错误态：未知 Runtime 404；runtime_id 超长 400（不假装有能力）', async () => {
    const missing = await raw('get', '/runner-policy?runtime_id=rt-not-exist')
    expect(missing.status).toBe(404)
    expect((missing.body.error as Record<string, unknown>).code).toBe('RUNTIME_NOT_FOUND')
    const tooLong = await raw('get', `/runner-policy?runtime_id=${'x'.repeat(65)}`)
    expect(tooLong.status).toBe(400)
    expect((tooLong.body.error as Record<string, unknown>).code).toBe('VALIDATION_ERROR')
  })
})

describe('UI-12 PUT /runner-policy —— 草稿流程（rt-dev-01）', () => {
  it('部分更新：只改 timeout → 懒创建 runner-policy 模板草稿 v1，其余段继承', async () => {
    const draft = await apiPut<RunnerPolicyDraft>('/runner-policy', {
      runtime_id: 'rt-dev-01', timeout_seconds: 90, change_summary: 'UI-12 冒烟预算',
    })
    expect(draft.runtime_id).toBe('rt-dev-01')
    expect(draft.template_created).toBe(true)
    expect(draft.reused_draft).toBe(false)
    expect(draft.unchanged).toBe(false)
    expect(draft.version_no).toBe(1)
    expect(draft.status).toBe('draft')
    expect(draft.changed_paths).toEqual(['runner.timeout_seconds'])
    expect(draft.runner.timeout_seconds).toBe(90)
    // 生效策略不受草稿影响（发布前）
    const view = await apiGet<RunnerPolicy>('/runner-policy', { runtime_id: 'rt-dev-01' })
    expect(view.effective.timeout_seconds).toBe(180)
    expect(view.draft_version?.version_id).toBe(draft.version_id)
    expect(view.policy_template_id).toBe(draft.template_id)
  })

  it('原地更新草稿：再改 max_model_calls → 同一 version_id，version_no 不变', async () => {
    const before = await apiGet<RunnerPolicy>('/runner-policy', { runtime_id: 'rt-dev-01' })
    const draft = await apiPut<RunnerPolicyDraft>('/runner-policy', {
      runtime_id: 'rt-dev-01', max_model_calls: 10,
    })
    expect(draft.reused_draft).toBe(true)
    expect(draft.version_id).toBe(before.draft_version?.version_id)
    expect(draft.version_no).toBe(1)
    expect(draft.runner.max_model_calls).toBe(10)
    expect(draft.runner.timeout_seconds).toBe(90) // 草稿基准=当前草稿
  })

  it('无变化不写库：重放同值 → unchanged=true，不产生新版本', async () => {
    const draft = await apiPut<RunnerPolicyDraft>('/runner-policy', {
      runtime_id: 'rt-dev-01', max_model_calls: 10, timeout_seconds: 90,
    })
    expect(draft.unchanged).toBe(true)
    expect(draft.reused_draft).toBe(true)
    // 后端 changed_paths 恒为 diff(生效基准, resolved)（runner_policy_service.draft_policy），
    // 与 unchanged 无关：草稿相对生效配置仍有两处差异，重放不写库但差异清单照常返回。
    expect(draft.changed_paths).toEqual(['runner.max_model_calls', 'runner.timeout_seconds'])
  })

  it('只提交 mode 切换 → §4.2 预设补齐未提交预算并回显（direct 1/0）', async () => {
    const draft = await apiPut<RunnerPolicyDraft>('/runner-policy', {
      runtime_id: 'rt-dev-01', mode: 'direct',
    })
    expect(draft.runner.mode).toBe('direct')
    expect(draft.runner.max_model_calls).toBe(1)
    expect(draft.runner.max_tool_rounds).toBe(0)
  })

  it('空补丁 400 EMPTY_PATCH；未知字段 400 VALIDATION_ERROR（extra=forbid）', async () => {
    const empty = await raw('put', '/runner-policy', { runtime_id: 'rt-dev-01' })
    expect(empty.status).toBe(400)
    expect((empty.body.error as Record<string, unknown>).code).toBe('EMPTY_PATCH')
    const unknown = await raw('put', '/runner-policy', { runtime_id: 'rt-dev-01', temperature: 0.5 })
    expect(unknown.status).toBe(400)
    expect((unknown.body.error as Record<string, unknown>).code).toBe('VALIDATION_ERROR')
  })
})

describe('UI-12 校验同源 —— RUNNER_POLICY_INVALID issues（rt-fin-02）', () => {
  it('direct + max_tool_rounds=1 → 400，issues 含 DIRECT_REQUIRES_ZERO_TOOL_ROUNDS 与 MODE_CEILING_EXCEEDED', async () => {
    const res = await raw('put', '/runner-policy', {
      runtime_id: 'rt-fin-02', mode: 'direct', max_tool_rounds: 1,
    })
    expect(res.status).toBe(400)
    const err = res.body.error as { code: string; details: { issues: Array<{ code: string; field: string }> } }
    expect(err.code).toBe('RUNNER_POLICY_INVALID')
    const codes = err.details.issues.map((i) => i.code)
    expect(codes).toContain('DIRECT_REQUIRES_ZERO_TOOL_ROUNDS')
    expect(codes).toContain('MODE_CEILING_EXCEEDED')
  })

  it('fast_tool 16 次调用 → MODE_CEILING_EXCEEDED（硬上限 2）；21 次 → 组织上限 20 业务级 400', async () => {
    const ceiling = await raw('put', '/runner-policy', { runtime_id: 'rt-fin-02', max_model_calls: 16 })
    expect(ceiling.status).toBe(400)
    const err = ceiling.body.error as { code: string; details: { issues: Array<{ code: string }> } }
    expect(err.code).toBe('RUNNER_POLICY_INVALID')
    expect(err.details.issues.map((i) => i.code)).toContain('MODE_CEILING_EXCEEDED')
    // 后端 RunnerPolicyFields.max_model_calls pydantic le=64（类型级）：21 通过类型校验，
    // 但超组织上限 20 → 业务级 RUNNER_POLICY_INVALID/ORG_LIMIT_EXCEEDED
    // （shared/protocols/runner_policy.py validate_runner_policy 同源）。
    const outOfRange = await raw('put', '/runner-policy', { runtime_id: 'rt-fin-02', max_model_calls: 21 })
    expect(outOfRange.status).toBe(400)
    const orgErr = outOfRange.body.error as { code: string; details: { issues: Array<{ code: string }> } }
    expect(orgErr.code).toBe('RUNNER_POLICY_INVALID')
    expect(orgErr.details.issues.map((i) => i.code)).toContain('ORG_LIMIT_EXCEEDED')
  })

  it('非法 mode → INVALID_MODE；timeout 0/601 → 类型级 400', async () => {
    const badMode = await raw('put', '/runner-policy', { runtime_id: 'rt-fin-02', mode: 'turbo' })
    expect(badMode.status).toBe(400)
    const t0 = await raw('put', '/runner-policy', { runtime_id: 'rt-fin-02', timeout_seconds: 0 })
    expect(t0.status).toBe(400)
    const t601 = await raw('put', '/runner-policy', { runtime_id: 'rt-fin-02', timeout_seconds: 601 })
    expect(t601.status).toBe(400)
  })
})

describe('UI-12 publish + test —— 发布管线与隔离试跑', () => {
  it('publish 草稿 → published + affected_runtime_ids + effective_runner 同源更新', async () => {
    // rt-dev-01 草稿当前为 direct 1/0（上一 describe 末态）；先改回 complex 6/4/12/90 再发布
    const draft = await apiPut<RunnerPolicyDraft>('/runner-policy', {
      runtime_id: 'rt-dev-01', mode: 'complex', max_model_calls: 6, max_tool_rounds: 4,
      max_visible_tools: 12, timeout_seconds: 90,
    })
    const res = await apiPost<RunnerPolicyPublishResult>('/runner-policy/publish', {
      version_id: draft.version_id, runtime_id: 'rt-dev-01',
    })
    expect(res.version.status).toBe('published')
    expect(res.affected_runtime_ids).toContain('rt-dev-01')
    expect(res.effective_runner).toEqual({
      mode: 'complex', max_model_calls: 6, max_tool_rounds: 4, max_visible_tools: 12, timeout_seconds: 90,
    })
    // GET 与 config:effective 同源：sources.mode 升级为 runtime 覆盖
    const view = await apiGet<RunnerPolicy>('/runner-policy', { runtime_id: 'rt-dev-01' })
    expect(view.effective).toEqual(res.effective_runner!)
    expect(view.sources.mode.scope_type).toBe('runtime')
    expect(view.draft_version).toBeNull()
    expect(view.published_version?.version_no).toBe(1)
    const eff = await apiGet<{ body: { runner: Record<string, unknown> } }>(
      '/runtimes/rt-dev-01/config:effective',
    )
    expect(eff.body.runner).toMatchObject(res.effective_runner!)
  })

  it('publish 未知版本 → 404 VERSION_NOT_FOUND', async () => {
    const res = await raw('post', '/runner-policy/publish', { version_id: 'cv-not-exist' })
    expect(res.status).toBe(404)
    expect((res.body.error as Record<string, unknown>).code).toBe('VERSION_NOT_FOUND')
  })

  it('test：202 + agent_e2e + policy_source=candidate；超时 600 夹取 300 如实回报', async () => {
    const res = await apiPost<RunnerPolicyTestResult>('/runner-policy/test', {
      runtime_id: 'rt-fin-02', mode: 'complex', max_model_calls: 6, max_tool_rounds: 4,
      timeout_seconds: 600, prompt: '请回复 pong',
    })
    expect(res.test.level).toBe('agent_e2e')
    expect(res.test.status).toBe('queued')
    expect(res.policy_source).toBe('candidate')
    expect(res.policy.mode).toBe('complex')
    expect(res.timeout_seconds).toBe(300)
    expect(res.test.request?.runner_policy).toMatchObject({ mode: 'complex', max_model_calls: 6 })
  })

  it('test：缺 Idempotency-Key → 400；同 Key 重放 → 200 同一 Job', async () => {
    const missing = await raw('post', '/runner-policy/test',
      { runtime_id: 'rt-fin-02' }, { 'Idempotency-Key': '' })
    expect(missing.status).toBe(400)
    expect((missing.body.error as Record<string, unknown>).code).toBe('IDEMPOTENCY_KEY_REQUIRED')

    const key = 'ui12-replay-key-0001'
    // rt-fin-02 生效基线为 fast_tool 8（种子故意超硬上限 2 的非法态）：空候选必然
    // RUNNER_POLICY_INVALID 400（后端 validate_candidate 对合并结果全量复检），
    // 故显式提交合法候选；两次同 body 同 Key → 幂等重放。
    const candidate = { runtime_id: 'rt-fin-02', mode: 'fast_tool', max_model_calls: 2, max_tool_rounds: 1 }
    const first = await raw('post', '/runner-policy/test', candidate, { 'Idempotency-Key': key })
    expect(first.status).toBe(202)
    const replay = await raw('post', '/runner-policy/test', candidate, { 'Idempotency-Key': key })
    expect(replay.status).toBe(200)
    expect((replay.body.data as RunnerPolicyTestResult).test.id)
      .toBe((first.body.data as RunnerPolicyTestResult).test.id)
  })

  it('test 校验失败 → 400 RUNNER_POLICY_INVALID（direct 带工具批次）', async () => {
    const res = await raw('post', '/runner-policy/test',
      { runtime_id: 'rt-fin-02', mode: 'direct', max_tool_rounds: 2 },
      { 'Idempotency-Key': 'ui12-invalid-test-0001' })
    expect(res.status).toBe(400)
    expect((res.body.error as Record<string, unknown>).code).toBe('RUNNER_POLICY_INVALID')
  })
})

describe('UI-12 权限错误态（viewer 无 configs:read/write）', () => {
  it('viewer GET 403；PUT 403 FORBIDDEN（权限缺失如实拒绝）', async () => {
    await apiPost('/auth/login', { username: 'viewer', password: DEMO_PASSWORD })
    try {
      await expect(apiGet('/runner-policy', { runtime_id: 'rt-sup-01' }))
        .rejects.toMatchObject({ code: 'FORBIDDEN', status: 403 })
      await expect(apiPut('/runner-policy', { runtime_id: 'rt-sup-01', timeout_seconds: 60 }))
        .rejects.toMatchObject({ code: 'FORBIDDEN', status: 403 })
    } finally {
      await apiPost('/auth/login', { username: 'admin', password: DEMO_PASSWORD })
    }
  })
})

describe('UI-12 降级移除 —— 静态守卫', () => {
  it('RunnerPolicyView 与 config API 不再含「后端能力未就绪」/CapabilityUnavailableError', async () => {
    const { readFileSync } = await import('node:fs')
    const { resolve } = await import('node:path')
    const view = readFileSync(resolve(__dirname, '../src/views/RunnerPolicyView.vue'), 'utf8')
    expect(view).not.toContain('后端能力未就绪')
    expect(view).not.toContain('CapabilityUnavailableError')
    expect(view).toContain('configApi.runner.get')
    expect(view).toContain('configApi.runner.saveDraft')
    expect(view).toContain('configApi.runner.publish')
    expect(view).toContain('configApi.runner.test')
    const api = readFileSync(resolve(__dirname, '../src/api/modules/config.ts'), 'utf8')
    const runnerSection = api.slice(api.indexOf('runner:'))
    expect(runnerSection).not.toContain('CapabilityUnavailableError')
  })
})
