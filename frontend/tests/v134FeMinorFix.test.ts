// @vitest-environment jsdom
/**
 * v1.3.4 FIX-FE-MINOR（t_33d987ed）：P3-1 风险级文案 / P3-2 卡片态标注 / P3-4 unresolved 标注。
 *
 * 证伪设计（基线 da59483 先红后绿； harness 沿用本仓 createApp 范式，无 @vue/test-utils 依赖）：
 *  - P3-1：基线 fromChannelApproval 硬编码「业务写（需人工批准后由 Runtime 执行）」/warning，
 *    与后端权威 risk_level 脱钩（privileged 单被低估为业务写）。修复后按权威值映射：
 *    privileged=高危（privileged）/danger、business_write=中危（business_write）/warning、
 *    read_only=低危（read_only）/info、""=未评级（无待执行调用）/info（空串不得当 business_write）；
 *    stored 无效/缺失时按 pending_tool_calls 最高档回填（工具项缺风险级 → privileged fail-closed），
 *    逐字镜像后端 resources.py _approval_risk_level（v1.3.4/be-minor-fix @33d0040）。
 *  - P3-2：基线 Console 决策后 card_state 仍 pending（mock 通道无卡片更新回帧）→ 同行卡片态
 *    仍「待点击」误导。修复后：Console 已决策且卡片态滞后（pending/processing）→ 标注
 *    「Console 已决策」+ tooltip「Console 已决策（企微卡片态以通道回帧为准）」；
 *    企微自身决策/卡片已回帧/未决策不误标（不伪造回帧）。
 *  - P3-4：基线 unresolved_tool_intent（fail-closed 正确拦截）在测试列表/详情显示红色「失败」。
 *    修复后：警示色「未解析工具意图（已拦截）」+ 结束原因「未解析工具意图（fail-closed 拦截）」；
 *    普通失败仍红色「失败」（防过度修正）。不改后端 status 判定（仍 failed）。
 *  - 契约同步：快照 md5 钉 9dd557e32ef5cece35080c45bb331577（113 paths，v1.3.5 conversation-approval；原 42d6b6df），
 *    ChannelApprovalOut.risk_level enum 含 ""、pending_tool_calls 存在。
 *
 * 纪律：范围仅 P3-1/2/4 显示语义，不改闸门行为；种子快照还原防跨用例污染。
 */
import { createApp, nextTick, type App } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { createRouter, createMemoryHistory } from 'vue-router'
import ElementPlus from 'element-plus'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import * as ElementPlusIconsVue from '@element-plus/icons-vue'
import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'
import { setupServer } from 'msw/node'
import { createHash } from 'node:crypto'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { apiPost } from '@/api/client'
import { authHandlers } from '@/mocks/handlers/auth'
import { resourceHandlers } from '@/mocks/handlers/resources'
import { confirmationHandlers } from '@/mocks/handlers/confirmations'
import { opsHandlers } from '@/mocks/handlers/ops'
import { configHandlers } from '@/mocks/handlers/config'
import { adminHandlers } from '@/mocks/handlers/admin'
import { deviceHandlers } from '@/mocks/handlers/device'
import {
  initDb, channelApprovals, approvalOut, tests, DEMO_PASSWORD,
  type MockChannelApproval,
} from '@/mocks/db'
import { useAuthStore } from '@/stores/auth'
import { TEST_DISPLAY } from '@/utils/stateMachine'
import { fromChannelApproval, fromConfirmation } from '@/utils/approvalInbox'
import { CARD_STATE_LABELS, CARD_STATUS_LINES } from '@/utils/wecomConnection'
import type { ChannelApproval, Confirmation, TestRun } from '@/api/types'
import ChannelApprovalsView from '@/views/ChannelApprovalsView.vue'
import ApprovalWorkbenchView from '@/views/ApprovalWorkbenchView.vue'
import TestCenterView from '@/views/TestCenterView.vue'
import ApprovalDecisionDialog from '@/components/ApprovalDecisionDialog.vue'
import type { Permission } from '@/utils/permissions'

vi.mock('@/views/LoginView.vue', () => ({ default: { render: () => null } }))

const server = setupServer(
  ...authHandlers, ...resourceHandlers, ...confirmationHandlers,
  ...opsHandlers, ...configHandlers, ...adminHandlers, ...deviceHandlers,
)

const ROOT = resolve(process.cwd())
const TARGET_MD5 = '9dd557e32ef5cece35080c45bb331577' // v1.3.5/conversation-approval @da61ce5（t_8f643fc8 同步，原 42d6b6df）
const CHAN_WECOM = { id: 'chan-wecom', name: '企微财务通道' }
const ADMIN_PERMS: Permission[] = [
  'audit:read', 'channels:read', 'channels:write', 'runtimes:read', 'tests:read', 'tests:write',
]

// --- jsdom 环境补齐（沿用 feAlignContract 范式） --------------------------------
vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
vi.stubGlobal('IntersectionObserver', class { observe() {} unobserve() {} disconnect() {} })
vi.stubGlobal('matchMedia', vi.fn().mockImplementation((query: string) => ({
  matches: false, media: query, onchange: null,
  addListener: vi.fn(), removeListener: vi.fn(),
  addEventListener: vi.fn(), removeEventListener: vi.fn(), dispatchEvent: vi.fn(),
})))

let host: HTMLElement | null = null
let app: App | null = null
let approvalsSnapshot: MockChannelApproval[] = []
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
function rowByText(text: string): HTMLElement | null {
  const rows = Array.from(host?.querySelectorAll('tbody tr') ?? [])
  return (rows.find((tr) => tr.textContent?.includes(text)) ?? null) as HTMLElement | null
}
function btnByText(root: ParentNode, text: string): HTMLButtonElement | null {
  return (Array.from(root.querySelectorAll('button'))
    .find((b) => b.textContent?.trim().includes(text)) ?? null) as HTMLButtonElement | null
}
async function login(): Promise<void> {
  await apiPost('/auth/login', { username: 'admin', password: DEMO_PASSWORD })
}
async function mountView(view: unknown, routePath: string, path: string): Promise<void> {
  host = document.createElement('div')
  document.body.appendChild(host)
  const pinia = createPinia()
  setActivePinia(pinia)
  useAuthStore().permissions = ADMIN_PERMS
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: routePath, component: view as never }],
  })
  await router.push(path)
  await router.isReady()
  app = createApp(view as never)
  app.use(pinia)
  app.use(router)
  app.use(ElementPlus, { locale: zhCn })
  for (const [name, comp] of Object.entries(ElementPlusIconsVue)) app.component(name, comp)
  app.mount(host)
  await flush()
}
async function mountDialog(item: ReturnType<typeof fromChannelApproval>): Promise<void> {
  host = document.createElement('div')
  document.body.appendChild(host)
  const pinia = createPinia()
  setActivePinia(pinia)
  useAuthStore().permissions = ADMIN_PERMS
  app = createApp(ApprovalDecisionDialog, { item })
  app.use(pinia)
  app.use(ElementPlus, { locale: zhCn })
  for (const [name, comp] of Object.entries(ElementPlusIconsVue)) app.component(name, comp)
  app.mount(host)
  await flush()
}
/** EP 下拉选择：优先 data-test，回退 toolbar 首个 select（基线无 data-test 时仍可操作） */
async function chooseOption(dataTest: string, optionText: string, fallbackSel?: string): Promise<void> {
  const wrapper = q(`[data-test="${dataTest}"]`) ?? (fallbackSel ? q(fallbackSel) : null)
  expect(wrapper, `下拉 ${dataTest} 应存在`).toBeTruthy()
  ;(wrapper as HTMLElement).click()
  await flush()
  const opt = Array.from(document.querySelectorAll('.el-select-dropdown__item'))
    .find((li) => li.textContent?.trim() === optionText)
  expect(opt, `选项「${optionText}」应可见`).toBeTruthy()
  ;(opt as HTMLElement).click()
  await flush()
}
async function openDecisionDialog(row: HTMLElement): Promise<HTMLElement> {
  const btn = btnByText(row, '审批')
  expect(btn, '行内应有「审批」入口').toBeTruthy()
  btn!.click()
  await flush()
  const dlg = q('[data-test="approval-decision-dialog"]')
  expect(dlg, '审批决策框应可见').toBeTruthy()
  return dlg!
}
async function approveViaDialog(row: HTMLElement): Promise<void> {
  const dlg = await openDecisionDialog(row)
  const input = dlg.querySelector('[data-test="decision-approve"] input') as HTMLInputElement | null
  expect(input, '同意选项应存在').toBeTruthy()
  input!.click()
  await flush()
  const submit = btnByText(document, '确认决策')
  expect(submit, '确认决策按钮应存在').toBeTruthy()
  submit!.click()
  await flush(20)
}
/** 动态取新增导出：基线缺失 → 断言红（非整文件崩溃）；修复后返回真实函数 */
async function requireExport(modPath: string, name: string): Promise<unknown> {
  const mod = await import(modPath) as Record<string, unknown>
  const fn = mod[name]
  expect(fn, `${modPath} 应导出 ${name}（v1.3.4 P3 显示语义修复）`).toBeTypeOf('function')
  return fn
}
/** 故意注入的非法 stored 值（模拟后端脏数据，验证 fail-closed 回填；类型上强制透传） */
const BOGUS_RISK = 'bogus' as unknown as ChannelApproval['risk_level']
function mkApproval(over: Partial<ChannelApproval> = {}): ChannelApproval {
  return {
    id: 'apr-x', status: 'pending', executed: false,
    user_id: 'zhang.san', chat_id: 'chat-1', chat_type: 'group',
    text: '写任务', msg_id: 'msg-1', session_key: 'wecom:chan-wecom:chat-1',
    created_at: '2026-12-01T00:00:00Z', expires_at: '2026-12-01T00:15:00Z',
    decided_at: null, decided_by: null, decided_via: null, decided_actor: null,
    decided_by_verified: false, executed_at: null,
    card_state: 'pending', card_sent_at: null, card_updated_at: null, card_recipients: [],
    result: null, approval_reason: '', risk_level: '', pending_tool_calls: [],
    executed_tool_calls: [], tool_calls: [],
    ...over,
  } as ChannelApproval
}
const UNRESOLVED_RESULT = {
  passed: false, finish_reason: 'unresolved_tool_intent', state: 'incomplete',
  stop_reason: 'unresolved_tool_intent',
  errors: ['UNRESOLVED_TOOL_INTENT: 无法将模型输出解析为受支持的工具调用（fail-closed 拦截）'],
  engine: 'mock-runner', summary: '', test_session_id: 'sess-test-seed-05',
}
const NORMAL_FAILED_RESULT = {
  passed: false, finish_reason: 'error', state: 'failed', stop_reason: 'error',
  errors: ['PROVIDER_TIMEOUT: Mock Provider 超时'],
  engine: 'mock-runner', summary: '', test_session_id: 'sess-test-seed-05',
}
function seedApproval(id: string): MockChannelApproval {
  const s = channelApprovals.find((a) => a.id === id)
  expect(s, `种子 ${id} 应存在`).toBeTruthy()
  return s!
}
function setTestResult(id: string, result: Record<string, unknown>): void {
  const t = tests.find((x) => x.id === id)
  expect(t, `测试种子 ${id} 应存在`).toBeTruthy()
  t!.result = result as TestRun['result']
  // simulate=fail：mock computeTest 对终态种子仍按时间线重算 status，缺省会翻成 succeeded
  t!.request = { ...t!.request, simulate: 'fail' }
}

beforeAll(async () => {
  await initDb()
  server.listen({ onUnhandledRequest: 'error' })
  setActivePinia(createPinia())
  await login()
})
afterAll(() => server.close())
beforeEach(() => {
  approvalsSnapshot = JSON.parse(JSON.stringify(channelApprovals)) as MockChannelApproval[]
  testsSnapshot = JSON.parse(JSON.stringify(tests)) as TestRun[]
})
afterEach(async () => {
  app?.unmount()
  app = null
  host?.remove()
  host = null
  document.body.innerHTML = ''
  channelApprovals.splice(0, channelApprovals.length, ...JSON.parse(JSON.stringify(approvalsSnapshot)))
  tests.splice(0, tests.length, ...JSON.parse(JSON.stringify(testsSnapshot)))
  await login()
})

// ---------------------------------------------------------------------------
// 契约同步（P3-1 权威源）
// ---------------------------------------------------------------------------
describe('契约同步：ChannelApprovalOut 权威风险级（md5 9dd557e3…）', () => {
  it('FE 快照与 worktree 真源 md5 严格相等 = 9dd557e32ef5cece35080c45bb331577', () => {
    const snap = readFileSync(`${ROOT}/tests/contract-snapshot/openapi.json`)
    const src = readFileSync(`${ROOT}/docs/contracts/openapi.json`)
    const md5 = (b: Buffer) => createHash('md5').update(b).digest('hex')
    expect(md5(snap), 'FE 快照 md5 应同步到后端 v1.3.5/conversation-approval 契约（da61ce5）').toBe(TARGET_MD5)
    expect(md5(src), 'worktree docs/contracts 真源 md5 应一致').toBe(TARGET_MD5)
  })
  it('ChannelApprovalOut.risk_level enum 含空串 + pending_tool_calls 存在（113 paths）', () => {
    const doc = JSON.parse(readFileSync(`${ROOT}/tests/contract-snapshot/openapi.json`, 'utf8'))
    expect(Object.keys(doc.paths).length).toBe(113)
    const schema = doc.components.schemas.ChannelApprovalOut
    const risk = schema.properties.risk_level
    expect(risk, 'ChannelApprovalOut 应有 risk_level').toBeTruthy()
    const values = risk.enum ?? risk.anyOf?.flatMap((x: { enum?: string[] }) => x.enum ?? [])
    expect(values).toEqual(expect.arrayContaining(['read_only', 'business_write', 'privileged', '']))
    expect(schema.properties.pending_tool_calls, '应有 pending_tool_calls（逐条含 risk_level）').toBeTruthy()
  })
})

// ---------------------------------------------------------------------------
// P3-1 风险级文案（权威 risk_level 映射）
// ---------------------------------------------------------------------------
describe('P3-1 风险级文案：按后端权威 risk_level 映射，不低估风险', () => {
  it('approvalInbox 应导出 channelRiskLevel（权威风险级判定）', async () => {
    await requireExport('@/utils/approvalInbox', 'channelRiskLevel')
  })
  it('三档映射：privileged=高危/danger、business_write=中危/warning、read_only=低危/info', async () => {
    const channelRiskLevel = await requireExport('@/utils/approvalInbox', 'channelRiskLevel') as (a: ChannelApproval) => string
    const mod = await import('@/utils/approvalInbox') as Record<string, unknown>
    const labels = mod.RISK_LEVEL_LABELS as Record<string, string>
    const tags = mod.RISK_LEVEL_TAGS as Record<string, string>
    expect(labels, '应导出 RISK_LEVEL_LABELS').toBeTruthy()
    expect(tags, '应导出 RISK_LEVEL_TAGS').toBeTruthy()
    expect(channelRiskLevel(mkApproval({ risk_level: 'privileged' }))).toBe('privileged')
    expect(channelRiskLevel(mkApproval({ risk_level: 'business_write' }))).toBe('business_write')
    expect(channelRiskLevel(mkApproval({ risk_level: 'read_only' }))).toBe('read_only')
    expect(labels.privileged).toBe('高危（privileged）')
    expect(tags.privileged).toBe('danger')
    expect(labels.business_write).toBe('中危（business_write）')
    expect(tags.business_write).toBe('warning')
    expect(labels.read_only).toBe('低危（read_only）')
    expect(tags.read_only).toBe('info')
  })
  it('空串（无待执行调用/历史数据）→ 未评级，不得当 business_write 展示', async () => {
    const channelRiskLevel = await requireExport('@/utils/approvalInbox', 'channelRiskLevel') as (a: ChannelApproval) => string
    const mod = await import('@/utils/approvalInbox') as Record<string, unknown>
    const labels = mod.RISK_LEVEL_LABELS as Record<string, string>
    expect(channelRiskLevel(mkApproval({ risk_level: '' }))).toBe('')
    expect(labels['']).toBe('未评级（无待执行调用）')
    expect((mod.RISK_LEVEL_TAGS as Record<string, string>)['']).toBe('info')
    const item = fromChannelApproval(mkApproval({ risk_level: '' }), CHAN_WECOM)
    expect(item.riskLabel).toBe('未评级（无待执行调用）')
    expect(item.riskLabel).not.toContain('业务写')
  })
  it('stored 无效/缺失 → pending_tool_calls 最高档回填；工具项缺风险级 → privileged（fail-closed）', async () => {
    const channelRiskLevel = await requireExport('@/utils/approvalInbox', 'channelRiskLevel') as (a: ChannelApproval) => string
    // stored 无效 → 按待执行调用最高档
    expect(channelRiskLevel(mkApproval({
      risk_level: BOGUS_RISK,
      pending_tool_calls: [{ name: 'a', risk_level: 'business_write' }, { name: 'b', risk_level: 'privileged' }],
    }))).toBe('privileged')
    expect(channelRiskLevel(mkApproval({
      risk_level: BOGUS_RISK, pending_tool_calls: [{ name: 'a', risk_level: 'read_only' }],
    }))).toBe('read_only')
    // stored 缺失 + 工具项缺风险级 → privileged（绝不降级成业务写）
    expect(channelRiskLevel(mkApproval({
      risk_level: '', pending_tool_calls: [{ name: 'credit.limit.update' }],
    }))).toBe('privileged')
    // 无 pending 且 stored 无效 → 空串（未评级）
    expect(channelRiskLevel(mkApproval({ risk_level: BOGUS_RISK, pending_tool_calls: [] }))).toBe('')
  })
  it('fromChannelApproval：privileged 单显示 高危（privileged）/danger，不再硬编码业务写', () => {
    const item = fromChannelApproval(mkApproval({ risk_level: 'privileged' }), CHAN_WECOM)
    expect(item.riskLabel).toBe('高危（privileged）')
    expect(item.riskTag).toBe('danger')
    const bw = fromChannelApproval(mkApproval({ risk_level: 'business_write' }), CHAN_WECOM)
    expect(bw.riskLabel).toBe('中危（business_write）')
    expect(bw.riskTag).toBe('warning')
  })
  it('历史数据（无 risk_level/pending_tool_calls 字段）→ 未评级，不臆造分级', () => {
    const legacy = mkApproval()
    delete (legacy as Record<string, unknown>).risk_level
    delete (legacy as Record<string, unknown>).pending_tool_calls
    const item = fromChannelApproval(legacy, CHAN_WECOM)
    expect(item.riskLabel).toBe('未评级（无待执行调用）')
    expect(item.riskLabel).not.toContain('业务写')
  })
  it('确认单风险文案不受影响（高风险四眼/danger）', () => {
    const c: Confirmation = {
      id: 'cfm-x', action: 'secret.rotate', target_type: 'secret', target_id: 'sec-1',
      status: 'pending', requested_by: 'zhang.san', requested_at: '2026-12-01T00:00:00Z',
      expires_at: '2026-12-01T01:00:00Z', reason: '轮换', confirmed_by: null,
      intent_sha256: 'x',
    } as unknown as Confirmation
    const item = fromConfirmation(c)
    expect(item.riskLabel).toBe('高风险（四眼原则：审批人 ≠ 发起人）')
    expect(item.riskTag).toBe('danger')
  })
  it('DOM 决策框：privileged 种子 apr-wecom-007 → 高危（privileged）/danger', async () => {
    const item = fromChannelApproval(approvalOut(seedApproval('apr-wecom-007')), CHAN_WECOM)
    await mountDialog(item)
    const tag = q('[data-test="decision-risk"]')
    expect(tag, '决策框应有风险级标签').toBeTruthy()
    expect(tag!.textContent!.trim()).toBe('高危（privileged）')
    expect(tag!.className).toContain('el-tag--danger')
  })
  it('DOM 决策框：business_write 种子 apr-wecom-006 → 中危（business_write）/warning', async () => {
    const item = fromChannelApproval(approvalOut(seedApproval('apr-wecom-006')), CHAN_WECOM)
    await mountDialog(item)
    const tag = q('[data-test="decision-risk"]')
    expect(tag!.textContent!.trim()).toBe('中危（business_write）')
    expect(tag!.className).toContain('el-tag--warning')
  })
})

// ---------------------------------------------------------------------------
// P3-2 卡片态标注（Console 已决策，企微卡片态以通道回帧为准）
// ---------------------------------------------------------------------------
describe('P3-2 卡片态：Console 决策后不得仍显示「待点击」', () => {
  it('wecomConnection 应导出 cardStateDisplay / consoleDecidedCardState', async () => {
    await requireExport('@/utils/wecomConnection', 'cardStateDisplay')
    await requireExport('@/utils/wecomConnection', 'consoleDecidedCardState')
  })
  it('Console 已决策 + 卡片滞后 → 标注；企微自决/已回帧/未决策 → 原卡片态（不伪造回帧）', async () => {
    const cardStateDisplay = await requireExport('@/utils/wecomConnection', 'cardStateDisplay') as (a: ChannelApproval) => { label: string; tag: string; line: string } | null
    const consoleDecided = await requireExport('@/utils/wecomConnection', 'consoleDecidedCardState') as (a: ChannelApproval) => boolean
    const mod = await import('@/utils/wecomConnection') as Record<string, unknown>
    expect(mod.CONSOLE_DECIDED_CARD_LINE).toBe('Console 已决策（企微卡片态以通道回帧为准）')
    const consolePending = mkApproval({
      status: 'executed', executed: true, decided_via: 'console',
      decided_at: '2026-12-01T00:01:00Z', decided_by: 'admin', card_state: 'pending',
    })
    expect(consoleDecided(consolePending)).toBe(true)
    const d = cardStateDisplay(consolePending)!
    expect(d.label).toBe('Console 已决策')
    expect(d.label).not.toBe('待点击')
    expect(d.tag).toBe('info')
    expect(d.line).toBe('Console 已决策（企微卡片态以通道回帧为准）')
    // processing 滞后同样标注
    expect(consoleDecided(mkApproval({
      decided_via: 'console', decided_at: '2026-12-01T00:01:00Z', card_state: 'processing',
    }))).toBe(true)
    // 企微自身决策（卡片已回帧）→ 原卡片态
    const wecomDecided = mkApproval({
      decided_via: 'wecom_card', decided_at: '2026-12-01T00:01:00Z',
      decided_actor: 'li.si', card_state: 'approved',
    })
    expect(consoleDecided(wecomDecided)).toBe(false)
    expect(cardStateDisplay(wecomDecided)!.label).toBe(CARD_STATE_LABELS.approved)
    // Console 决策但卡片已回帧 approved → 不标注
    expect(consoleDecided(mkApproval({
      decided_via: 'console', decided_at: '2026-12-01T00:01:00Z', card_state: 'approved',
    }))).toBe(false)
    // 未决策 pending → 原「待点击」
    const pending = mkApproval()
    expect(consoleDecided(pending)).toBe(false)
    expect(cardStateDisplay(pending)!.label).toBe('待点击')
    expect(cardStateDisplay(pending)!.line).toBe(CARD_STATUS_LINES.pending)
    // 历史数据 via=null 但已决策 → 兼容推断 Console（与 decisionViaLabel 同口径）
    expect(consoleDecided(mkApproval({
      decided_via: null, decided_at: '2026-12-01T00:01:00Z', card_state: 'pending',
    }))).toBe(true)
    // card_state=null（卡片从未发出）→ null（不臆造）
    expect(cardStateDisplay(mkApproval({ card_state: null }))).toBeNull()
  })
  it('DOM 全链路：Console 批准 apr-wecom-001 后卡片态列标注「Console 已决策」（通道页 + 工作台）', async () => {
    await mountView(ChannelApprovalsView, '/channels/:id', '/channels/chan-wecom')
    await waitUntil(() => rowByText('帮我把本月报销汇总提交给财务共享中心') !== null, '审批列表载入')
    const row = rowByText('帮我把本月报销汇总提交给财务共享中心')!
    const cardBefore = q('[data-test="card-apr-wecom-001"]')
    expect(cardBefore, '卡片态列应存在').toBeTruthy()
    expect(cardBefore!.textContent!.trim()).toBe('待点击')
    await approveViaDialog(row)
    await waitUntil(() => rowByText('帮我把本月报销汇总提交给财务共享中心')?.textContent?.includes('已执行') === true, 'Console 批准后行状态=已执行')
    const cardAfter = q('[data-test="card-apr-wecom-001"]')!
    expect(cardAfter.textContent!.trim(), 'Console 已决策后卡片态不得仍「待点击」').toBe('Console 已决策')
    expect(cardAfter.textContent!.trim()).not.toBe('待点击')
    // tooltip 明示语义（hover 触发 popper）
    cardAfter.dispatchEvent(new MouseEvent('mouseenter', { bubbles: true }))
    await flush(20)
    expect(document.body.textContent).toContain('Console 已决策（企微卡片态以通道回帧为准）')
    // 统一工作台同一行同样标注（db 已落库 console 决策 + 卡片滞后）
    app?.unmount(); app = null; host?.remove(); host = null; document.body.innerHTML = ''
    await mountView(ApprovalWorkbenchView, '/approvals', '/approvals')
    await chooseOption('inbox-status-filter', '全部状态')
    await waitUntil(() => rowByText('帮我把本月报销汇总提交给财务共享中心') !== null, '工作台载入该行')
    const inboxCard = q('[data-test="inbox-card-apr-wecom-001"]')
    expect(inboxCard, '工作台卡片态列应存在').toBeTruthy()
    expect(inboxCard!.textContent!.trim()).toBe('Console 已决策')
  })
})

// ---------------------------------------------------------------------------
// P3-4 unresolved_tool_intent 标注（fail-closed 拦截 ≠ 产品故障）
// ---------------------------------------------------------------------------
describe('P3-4 unresolved 标注：警示色「未解析工具意图（已拦截）」', () => {
  it('stateMachine 应导出 isUnresolvedIntercept / testStatusDisplay', async () => {
    await requireExport('@/utils/stateMachine', 'isUnresolvedIntercept')
    await requireExport('@/utils/stateMachine', 'testStatusDisplay')
  })
  it('判定口径：finish_reason/stop_reason 命中；普通失败/成功/无 result 不命中', async () => {
    const isUnresolved = await requireExport('@/utils/stateMachine', 'isUnresolvedIntercept') as (t: { status: string; result?: Record<string, unknown> | null }) => boolean
    expect(isUnresolved({ status: 'failed', result: UNRESOLVED_RESULT })).toBe(true)
    expect(isUnresolved({ status: 'failed', result: { stop_reason: 'unresolved_tool_intent' } })).toBe(true)
    expect(isUnresolved({ status: 'failed', result: NORMAL_FAILED_RESULT })).toBe(false)
    expect(isUnresolved({ status: 'succeeded', result: { finish_reason: 'stop' } })).toBe(false)
    expect(isUnresolved({ status: 'failed', result: null })).toBe(false)
    expect(isUnresolved({ status: 'running' })).toBe(false)
  })
  it('展示映射：unresolved → 未解析工具意图（已拦截）/warning；普通 failed 仍 失败/danger', async () => {
    const testStatusDisplay = await requireExport('@/utils/stateMachine', 'testStatusDisplay') as (t: { status: string; result?: Record<string, unknown> | null }) => { label: string; tag: string }
    const mod = await import('@/utils/stateMachine') as Record<string, unknown>
    expect(mod.UNRESOLVED_FINISH_LABEL).toBe('未解析工具意图（fail-closed 拦截）')
    const d = testStatusDisplay({ status: 'failed', result: UNRESOLVED_RESULT })
    expect(d.label).toBe('未解析工具意图（已拦截）')
    expect(d.tag).toBe('warning')
    expect(d.tag).not.toBe('danger')
    const normal = testStatusDisplay({ status: 'failed', result: NORMAL_FAILED_RESULT })
    expect(normal.label).toBe(TEST_DISPLAY.failed.label)
    expect(normal.tag).toBe('danger')
    expect(testStatusDisplay({ status: 'succeeded' }).label).toBe(TEST_DISPLAY.succeeded.label)
  })
  it('DOM 列表：unresolved 行显示警示标注而非红色「失败」；详情 alert 同口径', async () => {
    setTestResult('test-seed-05', UNRESOLVED_RESULT)
    await mountView(TestCenterView, '/tests', '/tests')
    await chooseOption('test-runtime-filter', 'finance-assistant-02', '.fa-toolbar .el-select')
    // rt-fin-02 仅 test-seed-05 一条（表格无 ID 列，按唯一行定位）
    await waitUntil(() => host?.querySelector('tbody tr') != null, '测试列表载入 rt-fin-02 唯一行')
    const row = host!.querySelector('tbody tr') as HTMLElement
    expect(row.textContent, 'unresolved 行应标注「未解析工具意图（已拦截）」').toContain('未解析工具意图（已拦截）')
    const statusTag = q('[data-test="test-status-test-seed-05"] .el-tag')
    expect(statusTag, '状态列应有可断言标签').toBeTruthy()
    expect(statusTag!.className).toContain('el-tag--warning')
    expect(statusTag!.className).not.toContain('el-tag--danger')
    // 详情：结果 alert 警示色 + 结束原因中文标注
    btnByText(row, '详情')!.click()
    await waitUntil(() => document.body.textContent?.includes('结束原因') === true, '详情结果 alert 载入')
    const alert = Array.from(document.querySelectorAll('.el-alert'))
      .find((a) => a.textContent?.includes('结束原因')) as HTMLElement | undefined
    expect(alert, '详情应有结果 alert').toBeTruthy()
    expect(alert!.textContent).toContain('未解析工具意图（已拦截）')
    expect(alert!.textContent).toContain('结束原因：未解析工具意图（fail-closed 拦截）')
    expect(alert!.textContent).not.toContain('测试失败')
    expect(alert!.className).toContain('el-alert--warning')
    expect(alert!.className).not.toContain('el-alert--error')
  })
  it('DOM 防过度修正：普通失败仍红色「失败」/「测试失败」（列表 + 详情）', async () => {
    setTestResult('test-seed-05', NORMAL_FAILED_RESULT)
    await mountView(TestCenterView, '/tests', '/tests')
    await chooseOption('test-runtime-filter', 'finance-assistant-02', '.fa-toolbar .el-select')
    await waitUntil(() => host?.querySelector('tbody tr') != null, '测试列表载入 rt-fin-02 唯一行')
    const row = host!.querySelector('tbody tr') as HTMLElement
    expect(row.textContent).toContain('失败')
    expect(row.textContent).not.toContain('未解析工具意图')
    const statusTag = q('[data-test="test-status-test-seed-05"] .el-tag')
    expect(statusTag, '状态列应有可断言标签').toBeTruthy()
    expect(statusTag!.className).toContain('el-tag--danger')
    btnByText(row, '详情')!.click()
    await waitUntil(() => document.body.textContent?.includes('结束原因') === true, '详情结果 alert 载入')
    const alert = Array.from(document.querySelectorAll('.el-alert'))
      .find((a) => a.textContent?.includes('结束原因')) as HTMLElement | undefined
    expect(alert!.textContent).toContain('测试失败')
    expect(alert!.className).toContain('el-alert--error')
  })
  it('演示种子 test-seed-07（rt-fin-01 unresolved）列表即见拦截标注', async () => {
    await mountView(TestCenterView, '/tests', '/tests')
    await chooseOption('test-runtime-filter', 'finance-assistant-01', '.fa-toolbar .el-select')
    await waitUntil(() => (host?.querySelectorAll('tbody tr').length ?? 0) >= 4, 'rt-fin-01 测试列表载入')
    // rt-fin-01 的 L4 Agent E2E 两条：seed-04 通过、seed-07 unresolved（表格无 ID 列，按级别+非通过定位）
    const row = Array.from(host!.querySelectorAll('tbody tr'))
      .find((tr) => tr.textContent?.includes('L4 Agent E2E') && !tr.textContent?.includes('通过')) as HTMLElement | undefined
    expect(row, '应有 unresolved 演示种子 test-seed-07（L4 Agent E2E 非通过行）').toBeTruthy()
    expect(row!.textContent).toContain('未解析工具意图（已拦截）')
  })
})
