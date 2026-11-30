// @vitest-environment jsdom
/**
 * v1.3.1 F3 P1（t_25c04358）证伪回归：审批中心卡片来源展示 + 长连接断开标识。
 *
 * 范式同 approvalInboxD8.test.ts：真实 SFC × Element Plus × 真实 MSW handlers，
 * 不打 API spy 替身。本文件**不 import 任何 F3 P1 新增模块**（wecomConnection /
 * useWecomConnection / WecomConnectionBanner 均不 import）——基线 8c3bc32 上
 * 按选择器/文案断言失败（红），修复分支全绿，构成 RED→GREEN 证伪。
 *
 * 覆盖（任务卡范围 2/3/4）：
 *  F3-1 卡片来源：decided_via=wecom_card / wecom_command / Console 全状态历史，
 *       决策人 userid（decided_actor）展示；决策框同源。
 *  F3-2 四眼自批拒绝态 SELF_APPROVAL_FORBIDDEN：card_state=self_forbidden 醒目
 *       danger 标签 + 决策框四眼告警；审批单保持待审批（决策未落库）。
 *  F3-3 长连接断开醒目标识（取证约束4）：审批页/通道页「企微离线，卡片点击可能
 *       丢失」+ 离线不可点提示 + 决策框提示；kicked 变体；重连刷新即恢复。
 *  F3-4 卡片时效：pyRound 窗口文案（约 N 分钟内有效 / 已过期）。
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
import ApprovalDecisionDialog from '@/components/ApprovalDecisionDialog.vue'
import { fromChannelApproval } from '@/utils/approvalInbox'
import type { ChannelApproval } from '@/api/types'
import { authHandlers } from '@/mocks/handlers/auth'
import { resourceHandlers } from '@/mocks/handlers/resources'
import { confirmationHandlers } from '@/mocks/handlers/confirmations'
import {
  initDb, channelApprovals, channels, wecomConnections, DEMO_PASSWORD,
  type MockChannelApproval, type MockWecomConnection,
} from '@/mocks/db'
import { apiPost } from '@/api/client'
import { useAuthStore } from '@/stores/auth'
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
function rowByText(text: string): Element | undefined {
  return rows().find((r) => r.textContent?.includes(text))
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

async function openDecisionDialog(row: Element): Promise<HTMLElement> {
  const btn = [...row.querySelectorAll('button')].find((b) => b.textContent?.trim() === '审批') as HTMLButtonElement
  expect(btn, '行内应有「审批」入口').toBeTruthy()
  btn.click()
  await flush()
  const dlg = document.querySelector('[data-test="approval-decision-dialog"]') as HTMLElement | null
  expect(dlg, '审批决策框应可见').toBeTruthy()
  return dlg!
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
  app?.unmount()
  app = null
  host?.remove()
  document.body.innerHTML = ''
})

/** 原地变异长连接运行态（chan-wecom 在线通道；chan-wecom-offline 是 Runtime 离线语义，勿混用） */
function setConnection(status: string, connected: boolean): void {
  const c = wecomConnections['chan-wecom']
  c.status = status
  c.connected = connected
  c.subscribed = connected
  c.last_error = connected ? null : '长连接已断开，等待重连'
}

describe('F3-1 卡片来源展示（decided_via / 决策人 userid / 全状态历史）', () => {
  it('全部状态历史：wecom_card / wecom_command / Console 三来源并列 + userid', async () => {
    await mountView(ChannelApprovalsView, ADMIN_PERMS, APPROVALS_PATH)
    await chooseOption('status-filter', '全部状态')
    // 006：卡片批准（executed）→ 企微卡片审批 + li.si
    expect(q('via-apr-wecom-006')?.textContent?.trim()).toBe('企微卡片审批')
    expect(q('actor-apr-wecom-006')?.textContent?.trim()).toBe('li.si')
    // 003：P0 文本指令批准（executed）→ 企微文本指令 + zhang.san（与卡片来源并列可查）
    expect(q('via-apr-wecom-003')?.textContent?.trim()).toBe('企微文本指令')
    expect(q('actor-apr-wecom-003')?.textContent?.trim()).toBe('zhang.san')
    // 004：Console 拒绝 → Console 审批（无企微 userid 行）
    expect(q('via-apr-wecom-004')?.textContent?.trim()).toBe('Console 审批')
    expect(q('actor-apr-wecom-004')).toBeNull()
    // 卡片运行态标签：006 已同意（success）/ 005 执行失败（danger）
    expect(q('card-apr-wecom-006')?.textContent?.trim()).toBe('已同意')
    expect(q('card-apr-wecom-006')?.className).toContain('el-tag--success')
    expect(q('card-apr-wecom-005')?.textContent?.trim()).toBe('执行失败')
    expect(q('card-apr-wecom-005')?.className).toContain('el-tag--danger')
  })

  it('决策框同源：卡片来源 + userid + 卡片状态行（006 直挂决策框）；pending 卡片时效（001）', async () => {
    // 006 已执行（终态无「审批」入口）→ 直挂基线决策框组件，item 由基线
    // fromChannelApproval 归一（不 import F3 新增模块，证伪仍成立）
    const seed006 = channelApprovals.find((a) => a.id === 'apr-wecom-006')!
    const chan = channels.find((c) => c.id === 'chan-wecom')!
    const item = fromChannelApproval(seed006 as unknown as ChannelApproval, chan)
    // 直挂基线决策框组件（真实 SFC × EP），item 即 006 归一结果
    host = document.createElement('div')
    document.body.appendChild(host)
    const pinia = createPinia()
    setActivePinia(pinia)
    useAuthStore().permissions = ADMIN_PERMS
    const dlgApp = createApp(ApprovalDecisionDialog, { item })
    dlgApp.use(pinia)
    dlgApp.use(ElementPlus, { locale: zhCn })
    for (const [name, comp] of Object.entries(ElementPlusIconsVue)) dlgApp.component(name, comp)
    dlgApp.mount(host)
    app = dlgApp
    await flush()
    const dlg = document.querySelector('[data-test="approval-decision-dialog"]') as HTMLElement
    expect(dlg, '决策框应可见').toBeTruthy()
    expect(dlg.querySelector('[data-test="decision-via"]')?.textContent?.trim()).toBe('企微卡片审批')
    expect(dlg.querySelector('[data-test="decision-actor"]')?.textContent?.trim()).toBe('li.si')
    expect(dlg.querySelector('[data-test="decision-card-state"]')?.textContent?.trim()).toBe('已同意')
    expect(dlg.querySelector('[data-test="decision-card-line"]')?.textContent)
      .toContain('已同意，审批通过（任务已/正在执行）。')
    dlgApp.unmount(); app = null; host.remove(); document.body.innerHTML = ''
    // pending 活卡片 001：真实视图路径打开决策框 → 时效窗口文案
    await mountView(ChannelApprovalsView, ADMIN_PERMS, APPROVALS_PATH)
    const row001 = rows().find((r) => r.contains(q('via-apr-wecom-001')!))
    expect(row001, '001 行应可见').toBeTruthy()
    const dlg2 = await openDecisionDialog(row001!)
    expect(dlg2.querySelector('[data-test="decision-ttl"]')?.textContent?.trim())
      .toMatch(/^约 \d+ 分钟内有效$/)
  })
})

describe('F3-2 四眼自批拒绝态（SELF_APPROVAL_FORBIDDEN）', () => {
  it('007：四眼拒绝 danger 标签 + 审批单保持待审批（决策未落库）', async () => {
    await mountView(ChannelApprovalsView, ADMIN_PERMS, APPROVALS_PATH)
    // 默认 pending 过滤即含 007（自批被拒不落库 → 仍待审批）
    const tag = q('card-apr-wecom-007')
    expect(tag?.textContent?.trim()).toBe('四眼拒绝')
    expect(tag?.className).toContain('el-tag--danger')
    expect(q('status-apr-wecom-007')?.textContent?.trim()).toBe('待审批')
    const dlg = await openDecisionDialog(rowByText('apr-wecom-007') ?? rows()[0])
    const fourEyes = dlg.querySelector('[data-test="decision-four-eyes"]')
    expect(fourEyes, '四眼告警应可见').toBeTruthy()
    expect(fourEyes!.textContent).toContain('四眼原则：发起人不能审批自己发起的任务')
    expect(fourEyes!.textContent).toContain('本次点击未执行')
    expect(dlg.querySelector('[data-test="decision-card-state"]')?.textContent?.trim()).toBe('四眼拒绝')
  })

  it('统一 inbox：四眼拒绝卡片态标签可见', async () => {
    await mountView(ApprovalWorkbenchView, ADMIN_PERMS)
    const tag = q('inbox-card-apr-wecom-007')
    expect(tag?.textContent?.trim()).toBe('四眼拒绝')
    expect(tag?.className).toContain('el-tag--danger')
  })
})

describe('F3-3 长连接断开醒目标识（取证约束4）+ 重连恢复', () => {
  it('审批页：offline → 醒目横幅「企微离线，卡片点击可能丢失」+ 离线不可点提示 + 决策框提示', async () => {
    setConnection('disconnected', false)
    await mountView(ChannelApprovalsView, ADMIN_PERMS, APPROVALS_PATH)
    const alert = q('wecom-offline-alert')
    expect(alert, '离线横幅应可见').toBeTruthy()
    expect(alert!.textContent).toContain('企微离线，卡片点击可能丢失')
    expect(alert!.textContent).toContain('不会补投')
    expect(alert!.className).toContain('el-alert--error')
    // pending 行离线不可点提示
    expect(q('offline-card-hint'), '离线不可点提示应可见').toBeTruthy()
    expect(q('offline-card-hint')!.textContent).toContain('企微离线，卡片点击可能丢失')
    // 决策框内同样提示
    const dlg = await openDecisionDialog(rows()[0])
    expect(dlg.querySelector('[data-test="decision-offline-hint"]')?.textContent)
      .toContain('企微离线，卡片点击可能丢失')
  })

  it('重连恢复：connected 后刷新 → 横幅与离线提示消失', async () => {
    setConnection('disconnected', false)
    await mountView(ChannelApprovalsView, ADMIN_PERMS, APPROVALS_PATH)
    expect(q('wecom-offline-alert'), '离线态横幅应先可见').toBeTruthy()
    setConnection('connected', true)
    q('refresh-btn')!.click()
    await flush()
    expect(q('wecom-offline-alert'), '重连后横幅应消失').toBeNull()
    expect(q('offline-card-hint'), '重连后离线提示应消失').toBeNull()
  })

  it('kicked 变体：被踢下线同样醒目标识', async () => {
    setConnection('kicked', false)
    await mountView(ChannelApprovalsView, ADMIN_PERMS, APPROVALS_PATH)
    const alert = q('wecom-offline-alert')
    expect(alert, '被踢横幅应可见').toBeTruthy()
    expect(alert!.textContent).toContain('企微连接被踢，卡片点击可能丢失')
  })

  it('通道页：offline → 页面级横幅 + 行内 danger 连接标签；重连刷新恢复', async () => {
    setConnection('disconnected', false)
    await mountView(ChannelView, ADMIN_PERMS, '/channels')
    const banner = q('channels-offline-banner')
    expect(banner, '通道页离线横幅应可见').toBeTruthy()
    expect(banner!.textContent).toContain('企微离线，卡片点击可能丢失')
    const connTag = q('conn-chan-wecom')
    expect(connTag?.className).toContain('el-tag--danger')
    // 重连 → 刷新连接状态 → 横幅消失、标签恢复 success
    setConnection('connected', true)
    q('channels-connection-refresh')!.click()
    await flush()
    expect(q('channels-offline-banner'), '重连后通道页横幅应消失').toBeNull()
    expect(q('conn-chan-wecom')?.textContent?.trim()).toBe('已连接')
    expect(q('conn-chan-wecom')?.className).toContain('el-tag--success')
  })

  it('在线种子态：无离线横幅（不臆造告警）', async () => {
    await mountView(ChannelApprovalsView, ADMIN_PERMS, APPROVALS_PATH)
    expect(q('wecom-offline-alert')).toBeNull()
    expect(q('offline-card-hint')).toBeNull()
  })
})

describe('F3-4 卡片时效提示', () => {
  it('活卡片「约 N 分钟内有效」；过期卡片「已过期」', async () => {
    await mountView(ChannelApprovalsView, ADMIN_PERMS, APPROVALS_PATH)
    // 001：3 分钟前创建、TTL 900s → 剩余约 12 分钟
    expect(q('ttl-apr-wecom-001')?.textContent?.trim()).toMatch(/^约 \d+ 分钟内有效$/)
    // 002：95 分钟前创建 → 已过期
    expect(q('ttl-apr-wecom-002')?.textContent?.trim()).toBe('已过期')
    // 非 pending 行不渲染时效（—）
    await chooseOption('status-filter', '全部状态')
    expect(q('ttl-apr-wecom-006')).toBeNull()
  })
})