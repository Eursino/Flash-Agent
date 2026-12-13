// @vitest-environment jsdom
/**
 * v1.4.0 FA-03/FA-05-FE（t_a208bcc7）：测试中心 execution_profile 选项 + 业务结果展示。
 *
 * 证伪设计（harness 沿用本仓 createApp 范式，无 @vue/test-utils 依赖）：
 *  - FA-03：execution_profile 三态（runtime_equivalent 推荐 / explicit / 省略=旧行为）；
 *    Runtime 未声明 test_execution_profile 能力时显式报错并拦截提交（禁悄悄降级）；
 *    explicit 不接受 Profile；非 L4 不发送字段。
 *  - FA-05：业务状态与技术判据分离展示；旧记录缺业务字段 → 「未评估」（不得推断成功）；
 *    技术通过但业务 partial/failed/pending_approval → 醒目提示 + missing_steps。
 *  - 预置用例分栏：model_source=fixture 标记「模拟模型」，与真实模型分开统计。
 *  - MSW 镜像后端：capability 409 / explicit+profile 400 / 非 L4 400，
 *    以及 business_result_view 的 unknown/not_evaluated/unverified/[] 投影。
 *
 * 纪律：不改后端；契约快照不变（execution_profile 已在权威契约内）。
 */
import { createApp, nextTick, type App } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { createRouter, createMemoryHistory } from 'vue-router'
import ElementPlus from 'element-plus'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import * as ElementPlusIconsVue from '@element-plus/icons-vue'
import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'
import { setupServer } from 'msw/node'
import { apiPost, ApiError, http } from '@/api/client'
import { testsApi } from '@/api/modules/tests'
import { operationsApi } from '@/api/modules/operations'
import { profilesApi } from '@/api/modules/profiles'
import { authHandlers } from '@/mocks/handlers/auth'
import { resourceHandlers } from '@/mocks/handlers/resources'
import { confirmationHandlers } from '@/mocks/handlers/confirmations'
import { opsHandlers } from '@/mocks/handlers/ops'
import { configHandlers } from '@/mocks/handlers/config'
import { adminHandlers } from '@/mocks/handlers/admin'
import { deviceHandlers } from '@/mocks/handlers/device'
import { initDb, tests, runtimes, configVersions, DEMO_PASSWORD } from '@/mocks/db'
import { advanceTest } from '@/mocks/jobs'
import { useAuthStore } from '@/stores/auth'
import TestCenterView from '@/views/TestCenterView.vue'
import {
  EXECUTION_PROFILE_CAPABILITY,
  EXECUTION_PROFILE_LABELS,
  EXECUTION_PROFILE_OMITTED_LABEL,
  businessStatusDisplay,
  differenceFlags,
  differenceRows,
  effectiveBudgetOf,
  evaluationBasisLabel,
  executionProfileLabel,
  hasExecutionProfile,
  isBusinessEvaluated,
  isTechnicalBusinessDivergence,
  missingStepsOf,
  modelSourceDisplay,
  modelSourceOf,
  runtimeSupportsExecutionProfile,
  taskReasonLabel,
  technicalPassDisplay,
  visibleToolsOf,
  zeroToolNoteOf,
} from '@/utils/testResult'
import type { CreateTestRequest, TestResult, TestRun } from '@/api/types'
import type { Permission } from '@/utils/permissions'

vi.mock('@/views/LoginView.vue', () => ({ default: { render: () => null } }))

const server = setupServer(
  ...authHandlers, ...resourceHandlers, ...confirmationHandlers,
  ...opsHandlers, ...configHandlers, ...adminHandlers, ...deviceHandlers,
)

const ADMIN_PERMS: Permission[] = [
  'audit:read', 'channels:read', 'channels:write', 'runtimes:read', 'tests:read', 'tests:write',
]

vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
vi.stubGlobal('IntersectionObserver', class { observe() {} unobserve() {} disconnect() {} })
vi.stubGlobal('matchMedia', vi.fn().mockImplementation((query: string) => ({
  matches: false, media: query, onchange: null,
  addListener: vi.fn(), removeListener: vi.fn(),
  addEventListener: vi.fn(), removeEventListener: vi.fn(), dispatchEvent: vi.fn(),
})))

let host: HTMLElement | null = null
let app: App | null = null
let testsSnapshot: TestRun[] = []

async function flush(n = 12): Promise<void> {
  for (let i = 0; i < n; i += 1) {
    await nextTick()
    await new Promise((r) => setTimeout(r, 0))
  }
}
async function waitUntil(cond: () => boolean, what: string, timeoutMs = 8000): Promise<void> {
  const t0 = Date.now()
  while (!cond()) {
    if (Date.now() - t0 > timeoutMs) throw new Error(`waitUntil 超时：${what}`)
    await flush(2)
  }
}
function q(sel: string): HTMLElement | null {
  return (host?.querySelector(sel) ?? document.querySelector(sel)) as HTMLElement | null
}
function btnByText(root: ParentNode, text: string): HTMLButtonElement | null {
  return (Array.from(root.querySelectorAll('button'))
    .find((b) => b.textContent?.trim().includes(text)) ?? null) as HTMLButtonElement | null
}
async function login(): Promise<void> {
  await apiPost('/auth/login', { username: 'admin', password: DEMO_PASSWORD })
}
async function mountView(): Promise<void> {
  host = document.createElement('div')
  document.body.appendChild(host)
  const pinia = createPinia()
  setActivePinia(pinia)
  useAuthStore().permissions = ADMIN_PERMS
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/tests', component: TestCenterView as never }],
  })
  await router.push('/tests')
  await router.isReady()
  app = createApp(TestCenterView as never)
  app.use(pinia)
  app.use(router)
  app.use(ElementPlus, { locale: zhCn })
  for (const [name, comp] of Object.entries(ElementPlusIconsVue)) app.component(name, comp)
  app.mount(host)
  await flush()
}
/**
 * EP 下拉选择：点 wrapper 展开后，仅在下拉自身 listbox（input[aria-controls]）内找选项，
 * 避免与页面其它同文案下拉（工具栏级别/状态过滤、对话框其它字段）串台。
 */
async function chooseOption(dataTest: string, optionText: string): Promise<void> {
  const root = q(`[data-test="${dataTest}"]`)
  expect(root, `下拉 ${dataTest} 应存在`).toBeTruthy()
  const wrapper = (root!.querySelector('.el-select__wrapper') ?? root) as HTMLElement
  const input = root!.querySelector('input[role="combobox"]') as HTMLInputElement | null
  wrapper.click()
  await flush()
  const listId = input?.getAttribute('aria-controls')
  const scope = listId ? document.getElementById(listId) : null
  const pool = scope
    ? Array.from(scope.querySelectorAll('.el-select-dropdown__item'))
    : Array.from(document.querySelectorAll('.el-select-dropdown__item'))
  const opt = pool.find((li) => li.textContent?.trim() === optionText)
  expect(opt, `选项「${optionText}」应可见（${dataTest}）`).toBeTruthy()
  ;(opt as HTMLElement).click()
  await flush()
}
function setResult(id: string, result: Record<string, unknown>): void {
  const t = tests.find((x) => x.id === id)
  expect(t, `测试种子 ${id} 应存在`).toBeTruthy()
  t!.result = result as TestRun['result']
}
async function expectApiError(p: Promise<unknown>, status: number, code: string): Promise<void> {
  let err: unknown = null
  try {
    await p
  } catch (e) {
    err = e
  }
  expect(err, `应抛出 ${code}`).toBeInstanceOf(ApiError)
  expect((err as ApiError).status).toBe(status)
  expect((err as ApiError).code).toBe(code)
}
/** 强制 mock 时间线进入终态后回读（镜像 GET 轮询路径） */
async function createAndFinish(runtimeId: string, body: CreateTestRequest): Promise<TestRun> {
  const created = await testsApi.create(runtimeId, body)
  const stored = tests.find((x) => x.id === created.id)
  expect(stored, '新建测试应落库').toBeTruthy()
  // finalizeTest 内部按真实时间重算：回拨 created_at 让时间线进入终态
  stored!.created_at = new Date(Date.now() - 600_000).toISOString()
  advanceTest(stored!)
  return testsApi.get(created.id)
}
/** 契约必填字段（dry_run/save_transcript/tool_policy/timeout_seconds） */
function createBody(extra: Partial<CreateTestRequest> = {}): CreateTestRequest {
  return {
    level: 'agent_e2e',
    prompt: '请回复 pong',
    timeout_seconds: 40,
    tool_policy: 'mock_write_tools',
    save_transcript: false,
    dry_run: false,
    ...extra,
  }
}
function rowById(id: string): HTMLElement {
  const tag = q(`[data-test="test-verdict-${id}"]`)
  const row = (tag?.closest('tr') ?? null) as HTMLElement | null
  expect(row, `应存在 ${id} 行（按 test-verdict 定位）`).toBeTruthy()
  return row as HTMLElement
}
async function openDetail(row: HTMLElement): Promise<void> {
  btnByText(row, '详情')!.click()
  await waitUntil(() => q('[data-test="business-result-panel"]') !== null, '详情业务结果面板载入')
}
async function openCreateDialog(): Promise<void> {
  btnByText(host!, '发起测试')!.click()
  await waitUntil(() => q('[data-test="create-level-select"]') !== null, '发起对话框打开')
}
async function selectL4(): Promise<void> {
  await chooseOption('create-level-select', 'L4 Agent E2E')
  await waitUntil(() => q('[data-test="execution-profile-group"]') !== null, 'L4 显示执行口径')
}
async function openRuntimeList(runtimeName: string): Promise<void> {
  await chooseOption('test-runtime-filter', runtimeName)
  await waitUntil(() => (host?.querySelectorAll('tbody tr').length ?? 0) >= 4, `${runtimeName} 列表载入`)
}

beforeAll(async () => {
  await initDb()
  server.listen({ onUnhandledRequest: 'error' })
  setActivePinia(createPinia())
  await login()
})
afterAll(() => server.close())
beforeEach(() => {
  testsSnapshot = JSON.parse(JSON.stringify(tests)) as TestRun[]
})
afterEach(async () => {
  app?.unmount()
  app = null
  host?.remove()
  host = null
  document.body.innerHTML = ''
  tests.splice(0, tests.length, ...JSON.parse(JSON.stringify(testsSnapshot)))
  await login()
})

// ---------------------------------------------------------------------------
// FA-05 业务结果展示口径（纯函数）
// ---------------------------------------------------------------------------
describe('FA-05：业务状态与技术判据分离（不得把非空回答/技术终止当作业务成功）', () => {
  it('旧记录（无业务字段）与后端兜底投影 → 未评估', () => {
    expect(isBusinessEvaluated(null)).toBe(false)
    expect(isBusinessEvaluated({} as TestResult)).toBe(false)
    expect(isBusinessEvaluated({ task_status: 'unknown', task_reason: 'not_evaluated' })).toBe(false)
    expect(businessStatusDisplay({} as TestResult)).toEqual({ label: '未评估', tag: 'info' })
    expect(businessStatusDisplay({ task_status: 'unknown', task_reason: 'not_evaluated' }))
      .toEqual({ label: '未评估', tag: 'info' })
  })

  it('已知枚举给中文语义 + 色彩区分；unknown+no_business_assertion → 已回复', () => {
    expect(businessStatusDisplay({ task_status: 'success', task_reason: 'required_evidence_matched' }))
      .toEqual({ label: '业务成功', tag: 'success' })
    expect(businessStatusDisplay({ task_status: 'partial' })).toEqual({ label: '部分完成', tag: 'warning' })
    expect(businessStatusDisplay({ task_status: 'failed' })).toEqual({ label: '业务失败', tag: 'danger' })
    expect(businessStatusDisplay({ task_status: 'pending_approval' }))
      .toEqual({ label: '待审批（未完成）', tag: 'warning' })
    expect(businessStatusDisplay({ task_status: 'unknown', task_reason: 'no_business_assertion' }))
      .toEqual({ label: '已回复（未绑定业务断言）', tag: 'info' })
  })

  it('未知枚举原样透传（后端不重分类，前端同样不归入已知语义）', () => {
    const display = businessStatusDisplay({ task_status: 'future_enum', task_reason: 'x' })
    expect(display.label).toBe('future_enum')
    expect(display.tag).toBe('info')
  })

  it('技术判据独立展示；技术通过但业务未成功 → 醒目提示', () => {
    expect(technicalPassDisplay({ technical_passed: true })).toEqual({ label: '技术通过', tag: 'success' })
    expect(technicalPassDisplay({ technical_passed: false })).toEqual({ label: '技术未通过', tag: 'danger' })
    expect(technicalPassDisplay({})).toEqual({ label: '技术未评估', tag: 'info' })
    expect(isTechnicalBusinessDivergence({ technical_passed: true, task_status: 'partial' })).toBe(true)
    expect(isTechnicalBusinessDivergence({ technical_passed: true, task_status: 'failed' })).toBe(true)
    expect(isTechnicalBusinessDivergence({ technical_passed: true, task_status: 'pending_approval' })).toBe(true)
    expect(isTechnicalBusinessDivergence({ technical_passed: true, task_status: 'success' })).toBe(false)
    expect(isTechnicalBusinessDivergence({ technical_passed: false, task_status: 'failed' })).toBe(false)
    expect(isTechnicalBusinessDivergence({ task_status: 'partial' })).toBe(false)
  })

  it('原因码 / 判定依据 / missing_steps 展示', () => {
    expect(taskReasonLabel('missing_required_result')).toBe('缺少必要回执')
    expect(taskReasonLabel('no_business_assertion')).toBe('未绑定业务断言')
    expect(taskReasonLabel('unknown_future_reason')).toBe('unknown_future_reason')
    expect(taskReasonLabel(null)).toBe('—')
    expect(evaluationBasisLabel('assertion')).toBe('业务断言')
    expect(evaluationBasisLabel('tool_evidence')).toBe('工具回执')
    expect(evaluationBasisLabel('unverified')).toBe('未验证')
    expect(missingStepsOf({ missing_steps: ['purchase_contract_list', 3 as unknown as string] }))
      .toEqual(['purchase_contract_list'])
    expect(missingStepsOf({})).toEqual([])
  })

  it('预置用例：model_source=fixture 标记模拟模型，与真实模型区分', () => {
    expect(modelSourceOf({ model_source: 'fixture' })).toBe('fixture')
    expect(modelSourceOf({ model_source: 'runtime' })).toBe('runtime')
    expect(modelSourceOf({})).toBe('unknown')
    expect(modelSourceDisplay({ model_source: 'fixture' })).toEqual({ label: '模拟模型', tag: 'warning' })
    expect(modelSourceDisplay({ model_source: 'runtime' })).toEqual({ label: '真实模型', tag: 'success' })
  })
})

// ---------------------------------------------------------------------------
// FA-03 差异展示与门控（纯函数）
// ---------------------------------------------------------------------------
describe('FA-03：实际配置差异与 Runtime 能力门控', () => {
  const differences = {
    mode: { requested: 'direct', effective: 'fast_tool', differs: true },
    tools: { requested: [], visible: ['company_query_list'], differs: true },
    budget: {
      requested: null,
      effective: { max_model_calls: 3, max_tool_rounds: 2, max_recovery_calls: 1 },
      differs: false,
    },
    profile: { requested: null, effective: 'profile-applied', differs: false },
    engine: { requested: 'flash', effective: 'native', differs: true, fallback_reason: 'native 不可用' },
    flags: ['mode_from_config', 'tools_from_config'],
  }

  it('差异逐项渲染：请求 vs 实际 + differs 标记', () => {
    const rows = differenceRows(differences)
    expect(rows.map((r) => r.key)).toEqual(['mode', 'tools', 'budget', 'profile', 'engine'])
    const mode = rows.find((r) => r.key === 'mode')!
    expect(mode.requested).toBe('direct')
    expect(mode.effective).toBe('fast_tool')
    expect(mode.differs).toBe(true)
    expect(rows.find((r) => r.key === 'tools')!.requested).toBe('（无）')
    expect(rows.find((r) => r.key === 'tools')!.effective).toBe('company_query_list')
    expect(rows.find((r) => r.key === 'budget')!.effective).toBe('模型调用 3 · 工具轮 2 · 恢复调用 1')
    expect(rows.find((r) => r.key === 'engine')!.effective).toContain('回退：native 不可用')
    expect(differenceFlags(differences)).toEqual(['mode_from_config', 'tools_from_config'])
    expect(differenceRows(null)).toEqual([])
  })

  it('可见工具 / 有效预算 / 零工具标记回退取值', () => {
    expect(visibleToolsOf({ visible_tools: ['a', 'b'] })).toEqual(['a', 'b'])
    expect(visibleToolsOf({ differences })).toEqual(['company_query_list'])
    expect(effectiveBudgetOf({ effective_budget: { max_model_calls: 2 } })).toEqual({ max_model_calls: 2 })
    expect(effectiveBudgetOf({ differences })?.max_model_calls).toBe(3)
    expect(zeroToolNoteOf({ display_note: '本次仅测模型回复' })).toBe('本次仅测模型回复')
    expect(zeroToolNoteOf({ zero_tool_reason: 'model_only' })).toBe('本次仅测模型回复')
    expect(zeroToolNoteOf({})).toBeNull()
  })

  it('差异面板按 execution_profile 门控；省略字段 = 旧行为', () => {
    expect(hasExecutionProfile({ execution_profile: 'runtime_equivalent' })).toBe(true)
    expect(hasExecutionProfile({ execution_profile: 'explicit' })).toBe(true)
    expect(hasExecutionProfile({})).toBe(false)
    expect(hasExecutionProfile(null)).toBe(false)
    expect(executionProfileLabel('runtime_equivalent')).toBe(EXECUTION_PROFILE_LABELS.runtime_equivalent)
    expect(executionProfileLabel(undefined)).toBe(EXECUTION_PROFILE_OMITTED_LABEL)
  })

  it('Runtime 能力判定：仅 capabilities 含 test_execution_profile 才支持', () => {
    expect(EXECUTION_PROFILE_CAPABILITY).toBe('test_execution_profile')
    expect(runtimeSupportsExecutionProfile({ capabilities: ['test_execution_profile'] })).toBe(true)
    expect(runtimeSupportsExecutionProfile({ capabilities: [] })).toBe(false)
    expect(runtimeSupportsExecutionProfile({ capabilities: ['other'] })).toBe(false)
    expect(runtimeSupportsExecutionProfile(null)).toBeNull()
    expect(runtimeSupportsExecutionProfile({})).toBeNull()
  })
})

// ---------------------------------------------------------------------------
// MSW 镜像后端契约
// ---------------------------------------------------------------------------
describe('MSW 镜像：execution_profile 校验与结果字段', () => {
  it('省略 execution_profile → 旧行为：不门控、结果不带执行口径', async () => {
    const done = await createAndFinish('rt-fin-01', createBody())
    expect(done.request?.execution_profile).toBeUndefined()
    expect(done.result?.execution_profile).toBeUndefined()
    expect(done.result?.visible_tools).toBeUndefined()
    // 无业务断言：技术通过但业务 unknown（不得因非空回答推断成功）
    expect(done.result?.technical_passed).toBe(true)
    expect(done.result?.task_status).toBe('unknown')
    expect(done.result?.task_reason).toBe('no_business_assertion')
    expect(done.result?.evaluation_basis).toBe('unverified')
  })

  it('runtime_equivalent → 结果含实际 Profile/可见工具/有效预算/差异', async () => {
    const done = await createAndFinish('rt-fin-01', createBody({
      prompt: '查询最近合同编号', mode: 'direct', execution_profile: 'runtime_equivalent',
    }))
    expect(done.request?.execution_profile).toBe('runtime_equivalent')
    expect(done.result?.execution_profile).toBe('runtime_equivalent')
    expect(done.result?.model_source).toBe('runtime')
    expect(done.result?.visible_tools).toEqual(['company_query_list', 'purchase_contract_list'])
    expect(done.result?.effective_budget).toMatchObject({ max_model_calls: 3 })
    expect(done.result?.differences?.mode).toMatchObject({ requested: 'direct', effective: 'fast_tool', differs: true })
    // R1-MAJOR-1：mock 镜像后端 _execution_differences —— 显式指定了 mode（direct）时
    // 不追加 mode_from_config；tools_filtered 与 tools_from_config 可同时出现
    expect(done.result?.differences?.flags).toContain('tools_filtered')
    expect(done.result?.differences?.flags).toContain('tools_from_config')
    expect(done.result?.differences?.flags).not.toContain('mode_from_config')
    expect(done.result?.profile).toMatchObject({ profile_id: 'profile-applied', prompt_tokens: 320 })
    expect(done.result?.zero_tool_reason).toBeUndefined()
  })

  it('explicit 零工具 → zero_tool_reason=model_only + 「本次仅测模型回复」', async () => {
    const done = await createAndFinish('rt-fin-01', createBody({
      level: 'release_smoke', execution_profile: 'explicit',
    }))
    expect(done.result?.execution_profile).toBe('explicit')
    expect(done.result?.visible_tools).toEqual([])
    expect(done.result?.zero_tool_reason).toBe('model_only')
    expect(done.result?.display_note).toBe('本次仅测模型回复')
  })

  it('Runtime 未声明能力 → 409 RUNTIME_CAPABILITY_UNSUPPORTED（不静默降级）', async () => {
    await expectApiError(
      testsApi.create('rt-dev-01', createBody({ execution_profile: 'runtime_equivalent' })),
      409,
      'RUNTIME_CAPABILITY_UNSUPPORTED',
    )
  })

  it('explicit + profile_id → 400 PROFILE_REQUIRES_RUNTIME_EQUIVALENT', async () => {
    await expectApiError(
      testsApi.create('rt-fin-01', createBody({ execution_profile: 'explicit', profile_id: 'profile-fin-v2' })),
      400,
      'PROFILE_REQUIRES_RUNTIME_EQUIVALENT',
    )
  })

  it('非 L4 发送 execution_profile → 400 EXECUTION_PROFILE_REQUIRES_L4', async () => {
    await expectApiError(
      testsApi.create('rt-fin-01', createBody({ level: 'health', execution_profile: 'runtime_equivalent' })),
      400,
      'EXECUTION_PROFILE_REQUIRES_L4',
    )
  })

  // R1-MINOR-2 + 裁决 t_80f111f9（B · 实机口径）：非法枚举由 Pydantic 层先拦
  // （schemas.py:672 Literal），路由/服务分支不可达；后端 errors.py:151-161 统一映射
  // 400 VALIDATION_ERROR，权威契约 150 个 operation 0 处声明 422 → 取 400。
  it('非法 execution_profile 枚举 → 400 VALIDATION_ERROR（Pydantic 层先于路由/服务拦截，实机口径）', async () => {
    await expectApiError(
      testsApi.create('rt-fin-01', createBody({ execution_profile: 'bogus' as never })),
      400,
      'VALIDATION_ERROR',
    )
  })

  // R1-MINOR-2：runtime_equivalent 的前置条件是「版本存在 + published + applied_body 非空」
  it('runtime_equivalent：已应用版本未发布 / 应用体为空 → 409 PROFILE_NOT_AVAILABLE_FOR_RUNTIME', async () => {
    const rt = runtimes.find((r) => r.id === 'rt-fin-01')!
    const version = configVersions.find((v) => v.id === rt.applied_version_id)!
    const original = { status: version.status, body: version.body }

    // 1) 版本存在但非 published
    version.status = 'draft'
    await expectApiError(
      testsApi.create('rt-fin-01', createBody({ execution_profile: 'runtime_equivalent' })),
      409,
      'PROFILE_NOT_AVAILABLE_FOR_RUNTIME',
    )
    version.status = original.status

    // 2) 版本已发布但 applied body 为空
    version.body = null as unknown as typeof original.body
    await expectApiError(
      testsApi.create('rt-fin-01', createBody({ execution_profile: 'runtime_equivalent' })),
      409,
      'PROFILE_NOT_AVAILABLE_FOR_RUNTIME',
    )
    version.body = original.body

    // 还原后仍可正常创建（证明门控不是恒真）
    const okRun = await testsApi.create('rt-fin-01', createBody({ execution_profile: 'runtime_equivalent' }))
    expect(okRun.id).toBeTruthy()
  })

  // R1-MINOR-3：后端 serialize 对空 result 也恒执行 business_result_view 投影
  it('result 为空的记录（排队中）→ 出参仍投影 unknown/not_evaluated/unverified/[]', async () => {
    const queued = await testsApi.create('rt-fin-01', createBody())
    const raw = tests.find((x) => x.id === queued.id)!
    expect(raw.result, '刚创建时落库 result 为空').toBeNull()
    const out = await testsApi.get(queued.id)
    expect(out.result).toBeTruthy()
    expect(out.result?.task_status).toBe('unknown')
    expect(out.result?.task_reason).toBe('not_evaluated')
    expect(out.result?.evaluation_basis).toBe('unverified')
    expect(out.result?.missing_steps).toEqual([])
    expect(out.result?.technical_passed).toBeUndefined()
  })

  it('旧记录读取 → business_result_view 投影 unknown/not_evaluated/unverified/[]，不改存量字段', async () => {
    const legacy = await testsApi.get('test-seed-04')
    expect(legacy.result?.task_status).toBe('unknown')
    expect(legacy.result?.task_reason).toBe('not_evaluated')
    expect(legacy.result?.evaluation_basis).toBe('unverified')
    expect(legacy.result?.missing_steps).toEqual([])
    expect(legacy.result?.execution_profile).toBeUndefined()
    expect(legacy.result?.summary).toContain('INV-2026-0001')
  })

  // R1-MAJOR-2：L1~L3 走 _health/_provider_check/_mcp_check，后端不产出任何 FA-05 字段
  it.each(['health', 'provider', 'mcp'] as const)(
    '%s 终态：mock 不写业务字段，serialize 投影 unknown/not_evaluated/unverified/[] 且无 technical_passed',
    async (level) => {
      const done = await createAndFinish('rt-fin-01', createBody({ level }))
      const stored = tests.find((x) => x.id === done.id)!
      // 落库 result：后端 L1~L3 payload 无业务字段（不得由 mock 伪造）
      expect(stored.result).toBeTruthy()
      expect('task_status' in stored.result!).toBe(false)
      expect('task_reason' in stored.result!).toBe(false)
      expect('evaluation_basis' in stored.result!).toBe(false)
      expect('missing_steps' in stored.result!).toBe(false)
      expect('technical_passed' in stored.result!).toBe(false)
      expect('model_finish_reason' in stored.result!).toBe(false)
      // 出参 = {**result, **business_result_view(result)}（test_service.py:439）
      expect(done.result?.task_status).toBe('unknown')
      expect(done.result?.task_reason).toBe('not_evaluated')
      expect(done.result?.evaluation_basis).toBe('unverified')
      expect(done.result?.missing_steps).toEqual([])
      expect(done.result?.technical_passed).toBeUndefined()
      expect(done.result?.model_finish_reason).toBeUndefined()
    },
  )

  // R1-MAJOR-2：失败原因码按 evaluate_task 的 stop_reason 分派，不得一律 technical_check_failed
  it('失败原因码分派：超时 → execution_incomplete；工具失败 → tool_execution_failed', async () => {
    const timeout = await createAndFinish('rt-fin-01', createBody({
      simulate: 'timeout',
    } as Partial<CreateTestRequest>))
    expect(timeout.status).toBe('timed_out')
    expect(timeout.result?.task_status).toBe('failed')
    expect(timeout.result?.task_reason).toBe('execution_incomplete')
    expect(timeout.result?.evaluation_basis).toBe('tool_evidence')
    expect(timeout.result?.technical_passed).toBe(false)

    const toolFailed = await createAndFinish('rt-fin-01', createBody({
      simulate: 'tool_failed',
    } as Partial<CreateTestRequest>))
    expect(toolFailed.status).toBe('failed')
    expect(toolFailed.result?.task_status).toBe('failed')
    expect(toolFailed.result?.task_reason).toBe('tool_execution_failed')
    expect(toolFailed.result?.technical_passed).toBe(false)

    const failed = await createAndFinish('rt-fin-01', createBody({
      simulate: 'fail',
    } as Partial<CreateTestRequest>))
    expect(failed.result?.task_reason).toBe('technical_check_failed')
  })

  // D1-MINOR-1：ops.ts「L4 缺/空白 prompt」分支的仓内守卫 —— 该分支状态码被改回 422 时本用例必须红。
  it('L4 缺 prompt → 400 VALIDATION_ERROR（实机口径，非 422）', async () => {
    await expectApiError(
      testsApi.create('rt-fin-01', createBody({ prompt: '' })),
      400,
      'VALIDATION_ERROR',
    )
  })

  // D1-MINOR-2：操作创建 handler 两条可达分支的守卫（后端 ops.py:146 / :608 实机 400）。
  it('操作创建：reason 空白 → 400 VALIDATION_ERROR（审计要求，非 422）', async () => {
    await expectApiError(
      operationsApi.createForRuntime('rt-fin-01', {
        operation_type: 'restart',
        params: { reason: '   ' },
      }),
      400,
      'VALIDATION_ERROR',
    )
  })

  it('操作创建：缺 Idempotency-Key → 400 IDEMPOTENCY_KEY_REQUIRED（实机口径，非 422）', async () => {
    // 客户端拦截器对写操作自动补幂等键；显式传空串即等价于「未携带」（同 runnerPolicyContract 口径）。
    const res = await http.request({
      url: '/runtimes/rt-fin-01/operations',
      method: 'post',
      data: { operation_type: 'restart', params: { reason: 'D1 守卫：缺幂等键' } },
      headers: { 'Idempotency-Key': '' },
      validateStatus: () => true,
    })
    expect(res.status).toBe(400)
    expect((res.data as { error: { code: string } }).error.code).toBe('IDEMPOTENCY_KEY_REQUIRED')
  })
})

// ---------------------------------------------------------------------------
// DOM：发起表单
// ---------------------------------------------------------------------------
describe('DOM：发起测试表单的 execution_profile 选项', () => {
  it('非 L4 不提供选项；L4 提供三态且默认推荐「按运行时配置复现」', async () => {
    await mountView()
    await openCreateDialog()
    expect(q('[data-test="execution-profile-l4-only"]'), '非 L4 应提示仅 L4 可用').toBeTruthy()
    expect(q('[data-test="execution-profile-group"]')).toBeNull()

    await selectL4()
    const group = q('[data-test="execution-profile-group"]')!
    expect(group.textContent).toContain('按运行时配置复现')
    expect(group.textContent).toContain('显式指定')
    expect(group.textContent).toContain('不指定（兼容旧行为）')
    expect(q('[data-test="execution-profile-hint"]')!.textContent).toContain('推荐')
  })

  it('显式指定：Profile 选择禁用 + 零工具「本次仅测模型回复」提示', async () => {
    await mountView()
    await openCreateDialog()
    await selectL4()
    const group = q('[data-test="execution-profile-group"]')!
    const explicit = Array.from(group.querySelectorAll('.el-radio'))
      .find((el) => el.textContent?.includes('显式指定')) as HTMLElement
    expect(explicit, '应有显式指定选项').toBeTruthy()
    explicit.click()
    await flush()
    expect(q('[data-test="execution-profile-hint"]')!.textContent).toContain('不接受 Profile')
    expect(q('[data-test="explicit-zero-tools-note"]')!.textContent).toContain('本次仅测模型回复')
    expect(q('[data-test="explicit-profile-disabled"]')).toBeTruthy()
    const profileSelect = q('[data-test="execution-profile-profile-select"]')!
    const disabled = profileSelect.className.includes('is-disabled')
      || profileSelect.querySelector('.is-disabled') !== null
    expect(disabled, 'explicit 下 Profile 选择应禁用').toBe(true)
  })

  it('R1-MINOR-1：已选 Profile → 切 explicit → 就地提示「已清空」且 form.profile_id 为空', async () => {
    const listSpy = vi.spyOn(profilesApi, 'list')
    await mountView()
    await openCreateDialog()
    await selectL4()
    // openCreate 异步拉取 Profile 列表：等真实响应落地后再展开下拉（否则选项尚未渲染）
    await waitUntil(() => listSpy.mock.results.length > 0, 'Profile 列表请求已发出')
    await Promise.resolve(listSpy.mock.results[0].value).catch(() => undefined)
    await flush(6)
    await chooseOption('execution-profile-profile-select', '财务助手')
    const profileSelect = q('[data-test="execution-profile-profile-select"]')!
    expect(profileSelect.textContent ?? '', '已选 Profile 应显示在下拉框内').toContain('财务助手')
    expect(q('[data-test="explicit-profile-cleared"]'), '切 explicit 前不应有清空提示').toBeNull()

    const group = q('[data-test="execution-profile-group"]')!
    const radio = (text: string): HTMLElement =>
      Array.from(group.querySelectorAll('.el-radio')).find((el) => el.textContent?.includes(text)) as HTMLElement
    radio('显式指定').click()
    await flush()

    const cleared = q('[data-test="explicit-profile-cleared"]')
    expect(cleared, '切换为显式指定应就地提示已清空（原 v-else-if 分支不可达）').toBeTruthy()
    expect(cleared!.textContent).toContain('已清空 Profile')
    expect(q('[data-test="explicit-profile-disabled"]')!.textContent).toContain('不接受 Profile')
    expect(profileSelect.textContent ?? '', 'form.profile_id 应已被清空').not.toContain('财务助手')

    // 切回「按运行时配置复现」：选择器仍为空 → 证明是模型值被清空，而非仅禁用隐藏
    radio('按运行时配置复现').click()
    await flush()
    expect(profileSelect.textContent ?? '').not.toContain('财务助手')
    expect(q('[data-test="explicit-profile-cleared"]'), '切回后清空提示应消失').toBeNull()
    listSpy.mockRestore()
  })

  it('Runtime 不支持 → 显式报错并拦截提交（禁止悄悄降级）', async () => {
    await mountView()
    await openCreateDialog()
    await chooseOption('create-runtime-select', 'dev-assistant-01')
    await selectL4()
    await waitUntil(() => q('[data-test="execution-profile-capability-error"]') !== null, '能力缺失显式报错')
    const alert = q('[data-test="execution-profile-capability-error"]')!
    expect(alert.textContent).toContain('test_execution_profile')
    expect(alert.textContent).toContain('不会自动降级')
    // 口径未被悄悄改写
    expect(q('[data-test="execution-profile-hint"]')!.textContent).toContain('推荐')

    const before = tests.length
    const dialog = q('.el-dialog')!
    btnByText(dialog, '发起测试')!.click()
    await flush(20)
    expect(tests.length, '被拦截的提交不得创建测试').toBe(before)
    expect(document.querySelector('.el-message-box'), '不应进入确认框（提交前已拦截）').toBeNull()
    expect(q('[data-test="execution-profile-capability-error"]'), '报错应保持可见').toBeTruthy()
  })
})

// ---------------------------------------------------------------------------
// DOM：业务结果 / 差异面板 / 分栏
// ---------------------------------------------------------------------------
describe('DOM：业务结果、实际配置差异与预置用例分栏', () => {
  it('旧记录详情：业务「未评估」+ 技术未评估；无执行口径则不渲染差异面板', async () => {
    await mountView()
    await openRuntimeList('finance-assistant-01')
    await openDetail(rowById('test-seed-04'))
    expect(q('[data-test="business-status-tag"]')!.textContent).toContain('未评估')
    expect(q('[data-test="task-reason"]')!.textContent).toContain('未评估')
    expect(q('[data-test="evaluation-basis"]')!.textContent).toContain('—')
    expect(q('[data-test="technical-passed-tag"]')!.textContent).toContain('技术未评估')
    expect(q('[data-test="missing-steps-empty"]')).toBeTruthy()
    expect(q('[data-test="execution-profile-panel"]'), '旧记录不应渲染差异面板').toBeNull()
  })

  it('技术通过但业务 partial：醒目提示 + missing_steps 列表', async () => {
    setResult('test-seed-04', {
      passed: false, technical_passed: true,
      task_status: 'partial', task_reason: 'missing_required_result',
      evaluation_basis: 'tool_evidence', missing_steps: ['purchase_contract_list'],
      model_finish_reason: 'stop',
      finish_reason: 'stop', state: 'completed', stop_reason: 'stop',
      errors: [], engine: 'mock-runner', summary: '只完成了客户查询。', test_session_id: 'sess-test-seed-04',
    })
    await mountView()
    await openRuntimeList('finance-assistant-01')
    await openDetail(rowById('test-seed-04'))
    expect(q('[data-test="business-status-tag"]')!.textContent).toContain('部分完成')
    expect(q('[data-test="technical-passed-tag"]')!.textContent).toContain('技术通过')
    expect(q('[data-test="overall-passed-tag"]')!.textContent).toContain('未通过')
    expect(q('[data-test="technical-business-divergence"]')!.textContent).toContain('技术通过，但业务未成功')
    expect(q('[data-test="task-reason"]')!.textContent).toContain('缺少必要回执')
    expect(q('[data-test="evaluation-basis"]')!.textContent).toContain('工具回执')
    expect(q('[data-test="missing-steps"]')!.textContent).toContain('purchase_contract_list')
  })

  it('runtime_equivalent 结果：实际 Profile / 可见工具 / 有效预算 / 差异表', async () => {
    setResult('test-seed-04', {
      passed: true, technical_passed: true,
      task_status: 'unknown', task_reason: 'no_business_assertion',
      evaluation_basis: 'unverified', missing_steps: [],
      execution_profile: 'runtime_equivalent', model_source: 'runtime',
      profile: { profile_id: 'profile-fin-v2', version: 'v2', digest: 'abc123', prompt_chars: 1280, prompt_tokens: 320 },
      visible_tools: ['company_query_list', 'purchase_contract_list'],
      effective_budget: { max_model_calls: 3, max_tool_rounds: 2, max_recovery_calls: 1 },
      differences: {
        mode: { requested: 'direct', effective: 'fast_tool', differs: true },
        tools: { requested: [], visible: ['company_query_list', 'purchase_contract_list'], differs: true },
        budget: { requested: null, effective: { max_model_calls: 3 }, differs: false },
        profile: { requested: null, effective: 'profile-fin-v2', differs: false },
        flags: ['mode_from_config', 'tools_from_config'],
      },
      finish_reason: 'stop', state: 'completed', stop_reason: 'stop',
      errors: [], engine: 'mock-runner', summary: '已按运行时配置复现。', test_session_id: 'sess-test-seed-04',
    })
    await mountView()
    await openRuntimeList('finance-assistant-01')
    await openDetail(rowById('test-seed-04'))
    expect(q('[data-test="execution-profile-value"]')!.textContent).toContain('按运行时配置复现')
    expect(q('[data-test="effective-profile"]')!.textContent).toContain('profile-fin-v2')
    expect(q('[data-test="visible-tools"]')!.textContent).toContain('company_query_list')
    expect(q('[data-test="effective-budget"]')!.textContent).toContain('模型调用 3')
    expect(q('[data-test="difference-row-mode"]')!.textContent).toContain('fast_tool')
    expect(q('[data-test="difference-row-tools"]')!.textContent).toContain('有差异')
    expect(q('[data-test="difference-flags"]')!.textContent).toContain('模式取自生效配置')
    expect(q('[data-test="detail-model-source-tag"]')!.textContent).toContain('真实模型')
    expect(q('[data-test="business-status-tag"]')!.textContent).toContain('已回复')
    expect(q('[data-test="zero-tool-note"]')).toBeNull()
  })

  it('explicit 零工具结果：显示「本次仅测模型回复」标记', async () => {
    setResult('test-seed-04', {
      passed: true, technical_passed: true,
      task_status: 'unknown', task_reason: 'no_business_assertion',
      evaluation_basis: 'unverified', missing_steps: [],
      execution_profile: 'explicit', model_source: 'runtime',
      visible_tools: [], zero_tool_reason: 'model_only', display_note: '本次仅测模型回复',
      finish_reason: 'stop', state: 'completed', stop_reason: 'stop',
      errors: [], engine: 'mock-runner', summary: '仅模型回复。', test_session_id: 'sess-test-seed-04',
    })
    await mountView()
    await openRuntimeList('finance-assistant-01')
    await openDetail(rowById('test-seed-04'))
    expect(q('[data-test="zero-tool-note"]')!.textContent).toContain('本次仅测模型回复')
    expect(q('[data-test="visible-tools-empty"]')).toBeTruthy()
    expect(q('[data-test="execution-profile-value"]')!.textContent).toContain('显式指定')
  })

  it('预置用例分栏：fixture 标记模拟模型并与真实模型分开统计', async () => {
    setResult('test-seed-04', {
      passed: true, model_source: 'fixture', finish_reason: 'stop', state: 'completed',
      stop_reason: 'stop', errors: [], engine: 'mock-runner', summary: '预置用例回放。',
      test_session_id: 'sess-test-seed-04',
    })
    setResult('test-seed-02', {
      passed: true, model_source: 'runtime', finish_reason: 'stop', state: 'completed',
      stop_reason: 'stop', errors: [], engine: 'mock-runner', summary: '真实模型调用。',
      test_session_id: 'sess-test-seed-02',
    })
    await mountView()
    await openRuntimeList('finance-assistant-01')
    expect(q('[data-test="test-model-source-test-seed-04"]')!.textContent).toContain('模拟模型')
    expect(q('[data-test="test-model-source-test-seed-02"]')!.textContent).toContain('真实模型')
    // R1-MINOR-4 起 rt-fin-01 另有 test-seed-08（case_id 预置用例，model_source=fixture）
    expect(q('[data-test="test-model-source-test-seed-08"]')!.textContent).toContain('模拟模型')
    expect(q('[data-test="stats-fixture"]')!.textContent).toContain('模拟模型 2 条')
    expect(q('[data-test="stats-fixture"]')!.textContent).toContain('通过 2')
    expect(q('[data-test="stats-runtime"]')!.textContent).toContain('真实模型 1 条')
    expect(q('[data-test="stats-unknown"]')!.textContent).toContain('未标注 3 条')
  })

  // R1-MINOR-4：演示种子自带 case_id 预置用例 → 「模拟模型」分栏无需注入即可见
  it('演示种子含 case_id 预置用例 → 列表「模拟模型」分栏开箱可见', async () => {
    const seeded = await testsApi.get('test-seed-08')
    expect(seeded.request?.case_id).toBe('single_mcp_read')
    expect(seeded.result?.model_source).toBe('fixture')
    expect(seeded.result?.technical_passed).toBe(true)
    expect(seeded.result?.task_status).toBe('unknown')
    expect(seeded.result?.task_reason).toBe('no_business_assertion')
    await mountView()
    await openRuntimeList('finance-assistant-01')
    expect(q('[data-test="test-model-source-test-seed-08"]')!.textContent).toContain('模拟模型')
    expect(q('[data-test="stats-fixture"]')!.textContent).toContain('模拟模型 1 条')
  })
})
