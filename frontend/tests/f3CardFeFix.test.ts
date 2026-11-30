// @vitest-environment jsdom
/**
 * v1.3.1 F3 P1 R1 MINOR 修净（t_917f0edb）证伪回归。
 *
 * 证伪基线 = 审查对象 97a703d（v1.3.1/f3-card-fe，F3 功能已在）：
 * 下列断言在基线上按缺陷行为红，修复分支 v1.3.1/f3-card-fe-fix 全绿。
 * 范式同 wecomCardP1.test.ts：真实 SFC × Element Plus × 真实 MSW handlers，
 * 不打 API spy 替身；请求计数走 MSW server.events 线级观测。
 *
 * 覆盖（审查报告 §八 4 MINOR）：
 *  FIX-1 表格横向溢出截断时效列：列宽总和 ≤1136（1440 视宽容器实测）+
 *        无 fixed 悬浮覆盖列 + 时效列 min-width ≥128 完整承接。
 *  FIX-2 mock 状态 token 越界：连接状态只用 BE manager.py:64-72 的 8 个
 *        STATUS_*（disconnected 非 BE 产出）；离线通道展示「重连中」。
 *  FIX-3 pending 来源标签空态：未决策（decided_at=null）展示「—」，
 *        不误标 Console 审批；已决策空 via 才是 Console 审批。
 *  FIX-4 /status 重复请求：页面单一数据源 —— 挂载/页刷新/横幅刷新
 *        各只消费一次 GET /channels/{id}/status（线级计数证伪）。
 */
import { createApp, nextTick, type App } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { createRouter, createMemoryHistory, type Router } from 'vue-router'
import { afterEach, beforeAll, afterAll, beforeEach, describe, expect, it, vi } from 'vitest'
import ElementPlus from 'element-plus'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import * as ElementPlusIconsVue from '@element-plus/icons-vue'
import { setupServer } from 'msw/node'
import ApprovalWorkbenchView from '@/views/ApprovalWorkbenchView.vue'
import ChannelApprovalsView from '@/views/ChannelApprovalsView.vue'
import ChannelView from '@/views/ChannelView.vue'
import { decisionViaLabel } from '@/utils/wecomConnection'
import { authHandlers } from '@/mocks/handlers/auth'
import { resourceHandlers } from '@/mocks/handlers/resources'
import { confirmationHandlers } from '@/mocks/handlers/confirmations'
import {
  initDb, channelApprovals, wecomConnections, wecomChannelSnapshot, DEMO_PASSWORD,
  type MockChannelApproval, type MockWecomConnection,
} from '@/mocks/db'
import { apiGet, apiPost } from '@/api/client'
import { useAuthStore } from '@/stores/auth'
import type { Channel, WecomConnectionState } from '@/api/types'
import type { Permission } from '@/utils/permissions'

vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
vi.stubGlobal('IntersectionObserver', class { observe() {} unobserve() {} disconnect() {} })
vi.stubGlobal('matchMedia', vi.fn().mockImplementation((query: string) => ({
  matches: false, media: query, onchange: null,
  addListener: vi.fn(), removeListener: vi.fn(),
  addEventListener: vi.fn(), removeEventListener: vi.fn(), dispatchEvent: vi.fn(),
})))

const server = setupServer(...authHandlers, ...resourceHandlers, ...confirmationHandlers)
beforeAll(() => server.listen({ onUnhandledRequest: 'error' }))
afterAll(() => server.close())

let app: App<Element> | null = null
let host: HTMLElement
let router: Router

async function flush(times = 14): Promise<void> {
  for (let i = 0; i < times; i++) { await nextTick(); await new Promise((r) => setTimeout(r, 0)) }
}
async function loginAs(username: string): Promise<void> {
  await apiPost('/auth/login', { username, password: DEMO_PASSWORD })
}
function rows(): Element[] {
  return [...host.querySelectorAll('.el-table__row')]
}
function q(testId: string): HTMLElement | null {
  return (host.querySelector(`[data-test="${testId}"]`)
    ?? document.querySelector(`[data-test="${testId}"]`)) as HTMLElement | null
}

async function mountView(view: unknown, permissions: Permission[], path = '/'): Promise<void> {
  host = document.createElement('div')
  document.body.appendChild(host)
  const pinia = createPinia()
  setActivePinia(pinia)
  useAuthStore().permissions = permissions
  router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/channels', name: 'channels', component: { render: () => null } },
      { path: '/channels/:id/approvals', name: 'channel-approvals', component: { render: () => null } },
      { path: '/:pathMatch(.*)*', component: { render: () => null } },
    ],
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

async function chooseOption(testId: string, label: string): Promise<void> {
  const wrapper = host.querySelector(`[data-test="${testId}"] .el-select__wrapper`) as HTMLElement
  expect(wrapper, `筛选器 ${testId} 应存在`).toBeTruthy()
  wrapper.dispatchEvent(new MouseEvent('mousedown', { bubbles: true }))
  await flush()
  const items = [...document.querySelectorAll('.el-select-dropdown__item')] as HTMLElement[]
  const target = items.find((el) => el.textContent?.trim() === label)
  expect(target, `下拉选项「${label}」应可见`).toBeTruthy()
  target!.click()
  await flush()
}

const ADMIN_PERMS: Permission[] = ['audit:read', 'channels:read', 'channels:write']
const APPROVALS_PATH = '/channels/chan-wecom/approvals'

// initDb 幂等（不重置）：快照 + 原位恢复，保证每个用例从种子态出发
let approvalsSnapshot: MockChannelApproval[] = []
let connSnapshot: Record<string, MockWecomConnection> = {}
beforeAll(async () => {
  await initDb()
  approvalsSnapshot = JSON.parse(JSON.stringify(channelApprovals)) as MockChannelApproval[]
  connSnapshot = JSON.parse(JSON.stringify(wecomConnections)) as Record<string, MockWecomConnection>
})
beforeEach(async () => {
  await initDb()
  channelApprovals.splice(0, channelApprovals.length, ...JSON.parse(JSON.stringify(approvalsSnapshot)))
  for (const [id, conn] of Object.entries(connSnapshot)) {
    Object.assign(wecomConnections[id] ?? (wecomConnections[id] = {} as MockWecomConnection),
      JSON.parse(JSON.stringify(conn)))
  }
  await loginAs('admin')
})
afterEach(() => {
  server.events.removeAllListeners()
  app?.unmount()
  app = null
  host?.remove()
  document.body.innerHTML = ''
})

/** 原地变异长连接运行态（chan-wecom 在线通道） */
function setConnection(status: string, connected: boolean): void {
  const c = wecomConnections['chan-wecom']
  c.status = status
  c.connected = connected
  c.subscribed = connected
  c.last_error = connected ? null : '长连接已断开，等待重连'
}

/** 线级计数：GET /channels/chan-wecom/status 的真实请求次数（MSW request:start） */
function countStatusRequests(): { hits: () => number } {
  let n = 0
  server.events.on('request:start', ({ request }) => {
    if (new URL(request.url).pathname.endsWith('/channels/chan-wecom/status')) n++
  })
  return { hits: () => n }
}

describe('FIX-1 审批表横向溢出截断时效列（R1 MINOR-1）', () => {
  it('列宽总和 ≤1136（1440 容器）且无 fixed 悬浮覆盖列；时效列 min-width ≥128', async () => {
    await mountView(ChannelApprovalsView, ADMIN_PERMS, APPROVALS_PATH)
    await chooseOption('status-filter', '全部状态')
    const table = host.querySelector('[data-test="approval-table"]') as HTMLElement
    expect(table, '审批表应渲染').toBeTruthy()
    // colgroup 逐列实宽（EP 表头/表体各一份，取首份）：总和不得超出 1440 视宽容器 1136px
    const cols = [...table.querySelector('colgroup')!.querySelectorAll('col')] as HTMLElement[]
    expect(cols.length, '应有 11 列').toBe(11)
    const widths = cols.map((c) => Number(c.getAttribute('width') ?? (parseFloat(c.style.width) || 0)))
    const sum = widths.reduce((a, b) => a + b, 0)
    expect(sum, `列宽总和 ${sum}px 应 ≤1136px（1440 视宽容器），否则横向溢出`).toBeLessThanOrEqual(1136)
    // fixed 操作列悬浮覆盖是时效列截断根因：不得再有右固定列
    expect(table.querySelectorAll('th.el-table-fixed-column--right').length,
      '不应存在 fixed=right 悬浮列（覆盖时效列）').toBe(0)
    // 时效列（第 8 列）min-width 承接：实宽 ≥128，窗口文案/离线提示完整可读
    const headers = [...table.querySelectorAll('.el-table__header th')] as HTMLElement[]
    const ttlIdx = headers.findIndex((th) => th.textContent?.includes('卡片时效'))
    expect(ttlIdx, '应有「卡片时效」列').toBeGreaterThanOrEqual(0)
    expect(widths[ttlIdx], '时效列实宽应 ≥128px').toBeGreaterThanOrEqual(128)
    // 时效单元格不得是 tooltip 截断形态（show-overflow-tooltip 会单行省略）
    const firstRow = rows()[0]
    const ttlCell = firstRow?.querySelectorAll('td')[ttlIdx] as HTMLElement
    expect(ttlCell.querySelector('.el-tooltip'), '时效列不应单行省略截断').toBeNull()
  })
})

describe('FIX-2 mock 连接状态 token 对齐 BE 真实状态集（R1 MINOR-2）', () => {
  // 逐字镜像 backend runtime/channels/manager.py:64-72 的 8 个 STATUS_*
  const BE_STATUS_TOKENS = [
    'disabled', 'idle', 'connecting', 'connected',
    'reconnecting', 'credential_missing', 'error', 'kicked',
  ]

  it('mock 种子/兜底快照/线级 /status 均只产出 BE 真实 token（无 disconnected）', async () => {
    for (const [id, conn] of Object.entries(wecomConnections)) {
      expect(BE_STATUS_TOKENS, `通道 ${id} 的 mock status=${conn.status} 越界`).toContain(conn.status)
    }
    // 兜底快照（无连接记录的 wecom 通道）同样不得越界
    const fake = { id: 'chan-wecom-unseeded', channel_type: 'wecom', settings: {} } as unknown as Channel
    const snap = wecomChannelSnapshot(fake) as { status: string }
    expect(BE_STATUS_TOKENS, `兜底快照 status=${snap.status} 越界`).toContain(snap.status)
    // 线级：在线 runtime 通道断线态 /status 返回 reconnecting（BE 真实 token），而非 disconnected
    setConnection('reconnecting', false)
    const res = await apiGet<{ channel: WecomConnectionState }>('/channels/chan-wecom/status')
    expect(res.channel.status).toBe('reconnecting')
    expect(res.channel.connected).toBe(false)
  })

  it('通道页行内连接标签消费种子态：展示「重连中」，不露 disconnected 原词', async () => {
    // 同源证伪：把在线通道（runtime 在线，/status 可达）的连接态置为离线通道的种子态。
    // 基线种子 status='disconnected'（BE 不产出）→ 标签原词透传红；
    // 修复种子 status='reconnecting' → 「重连中」绿。
    const offlineSeed = wecomConnections['chan-wecom-offline']
    const c = wecomConnections['chan-wecom']
    c.status = offlineSeed.status
    c.connected = offlineSeed.connected
    c.subscribed = offlineSeed.subscribed
    c.last_error = offlineSeed.last_error
    await mountView(ChannelView, ADMIN_PERMS, '/channels')
    const tag = q('conn-chan-wecom')
    expect(tag, '通道行内连接标签应可见').toBeTruthy()
    expect(tag!.textContent?.trim()).toBe('重连中')
    expect(host.textContent).not.toContain('disconnected')
  })
})

describe('FIX-3 pending 来源标签空态语义（R1 MINOR-3）', () => {
  it('decisionViaLabel 按 decided_at 门控：未决策「—」/ 已决策空 via = Console 审批', () => {
    expect(decisionViaLabel(null, null)).toBe('—')
    expect(decisionViaLabel(undefined, null)).toBe('—')
    expect(decisionViaLabel(null, '2026-11-30T06:00:00Z')).toBe('Console 审批')
    expect(decisionViaLabel('wecom_card', '2026-11-30T06:00:00Z')).toBe('企微卡片审批')
    expect(decisionViaLabel('wecom_command', null)).toBe('企微文本指令')
    expect(decisionViaLabel('future_via', null)).toBe('future_via')
  })

  it('审批页：pending 行（001/002/007）来源为「—」；已决策行来源不变', async () => {
    await mountView(ChannelApprovalsView, ADMIN_PERMS, APPROVALS_PATH)
    // 默认 pending 过滤：001/002/007 均未决策 → 不得误标 Console 审批
    expect(q('via-apr-wecom-001')?.textContent?.trim()).toBe('—')
    expect(q('via-apr-wecom-002')?.textContent?.trim()).toBe('—')
    expect(q('via-apr-wecom-007')?.textContent?.trim()).toBe('—')
    await chooseOption('status-filter', '全部状态')
    // 004：Console 拒绝（decided_at 非空、via=null）→ Console 审批
    expect(q('via-apr-wecom-004')?.textContent?.trim()).toBe('Console 审批')
    // 003/005/006：企微来源历史不变（003 文本指令；005/006 卡片按钮）
    expect(q('via-apr-wecom-003')?.textContent?.trim()).toBe('企微文本指令')
    expect(q('via-apr-wecom-005')?.textContent?.trim()).toBe('企微卡片审批')
    expect(q('via-apr-wecom-006')?.textContent?.trim()).toBe('企微卡片审批')
  })

  it('决策框与统一 inbox 同源：pending 项来源「—」', async () => {
    await mountView(ChannelApprovalsView, ADMIN_PERMS, APPROVALS_PATH)
    const btn = [...rows()[0].querySelectorAll('button')]
      .find((b) => b.textContent?.trim() === '审批') as HTMLButtonElement
    btn.click()
    await flush()
    const dlg = document.querySelector('[data-test="approval-decision-dialog"]') as HTMLElement
    expect(dlg.querySelector('[data-test="decision-via"]')?.textContent?.trim()).toBe('—')
    app?.unmount(); app = null; host.remove(); document.body.innerHTML = ''
    // 统一 inbox：pending 通道审批项来源同样「—」
    await mountView(ApprovalWorkbenchView, ADMIN_PERMS)
    expect(q('inbox-via-apr-wecom-001')?.textContent?.trim()).toBe('—')
  })
})

describe('FIX-4 /status 单一数据源（R1 MINOR-4）', () => {
  it('挂载与页面刷新各只消费一次 GET /channels/chan-wecom/status', async () => {
    const counter = countStatusRequests()
    await mountView(ChannelApprovalsView, ADMIN_PERMS, APPROVALS_PATH)
    expect(counter.hits(), '挂载应只请求一次 /status（页面+横幅各一次=2 为缺陷）').toBe(1)
    q('refresh-btn')!.click()
    await flush()
    expect(counter.hits(), '页面刷新应只 +1（联动横幅重复消费=+2 为缺陷）').toBe(2)
  })

  it('离线横幅「刷新连接状态」走同一实例：+1 且重连后横幅消失', async () => {
    setConnection('reconnecting', false)
    const counter = countStatusRequests()
    await mountView(ChannelApprovalsView, ADMIN_PERMS, APPROVALS_PATH)
    expect(counter.hits(), '离线态挂载也应只请求一次 /status').toBe(1)
    expect(q('wecom-offline-alert'), '离线横幅应可见').toBeTruthy()
    // 横幅刷新按钮 → emit 回页面唯一 composable（+1，而非自持实例再发一次）
    q('wecom-connection-refresh')!.click()
    await flush()
    expect(counter.hits(), '横幅刷新应只 +1').toBe(2)
    // 重连恢复：页面刷新一次即横幅消失（单一数据源联动）
    setConnection('connected', true)
    q('refresh-btn')!.click()
    await flush()
    expect(counter.hits(), '重连刷新应只 +1').toBe(3)
    expect(q('wecom-offline-alert'), '重连后横幅应消失').toBeNull()
  })
})
