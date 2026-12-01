// @vitest-environment jsdom
/**
 * D8 审批 UX 统一 inbox + 决策框 + 批准反馈/历史（v1.1.1 FIX-D8）证伪回归。
 *
 * 范式同 sec007AuditWorkbench.test.ts：真实 SFC × Element Plus × 真实 MSW handlers，
 * 不打 API spy 替身；断言 mock 库内副作用真实发生。
 * 本文件**不 import 任何 D8 新增模块** —— 基线 25b96e8 上按选择器/行为断言失败（红），
 * 修复分支全绿，构成 RED→GREEN 证伪。
 *
 * 覆盖（对应任务卡范围 1/2/3）：
 *  D8-1 统一 inbox：确认单 + 通道写审批聚合、按来源标注、agent 通道审批可见可决策、
 *       默认 pending / 全部状态查历史、来源筛选、单通道 503 不阻塞（来源级明示）。
 *  D8-2 通道决策框：详情 → 选同意/拒绝 → 确认；executed/rejected 明确反馈；
 *       记录原位保留（不再被 pending 过滤瞬间吞掉）；409 已被他处决策 → 明示 + 刷新。
 *  D8-3 确认单决策框：参数键名摘要可见 / 参数值永不渲染；拒绝=不批准（无服务端拒绝
 *       接口，不做假拒绝，明示到期自动失效）。
 *  D8-4 通道审批页：操作列仅「审批」单入口（无预设立场批准/拒绝双按钮）+ 决策后保留。
 *  D8-5 权限降级：非全局 channels:write → 通道审批按钮禁用（确认单不受影响）。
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
import { authHandlers } from '@/mocks/handlers/auth'
import { resourceHandlers } from '@/mocks/handlers/resources'
import { confirmationHandlers } from '@/mocks/handlers/confirmations'
import { initDb, confirmations, channelApprovals, DEMO_PASSWORD, type MockChannelApproval } from '@/mocks/db'
import { apiPost } from '@/api/client'
import { confirmationsApi } from '@/api/modules/confirmations'
import { channelsApi } from '@/api/modules/channels'
import { useAuthStore } from '@/stores/auth'
import type { Permission } from '@/utils/permissions'
import type { AuthMe } from '@/api/types'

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
function buttonsOf(scope: ParentNode): HTMLButtonElement[] {
  return [...scope.querySelectorAll('button')] as HTMLButtonElement[]
}
function btnByText(scope: ParentNode, text: string): HTMLButtonElement | undefined {
  return buttonsOf(scope).find((b) => b.textContent?.trim() === text)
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

async function mountView(
  view: unknown,
  permissions: Permission[],
  opts: { path?: string; user?: Partial<AuthMe> } = {},
): Promise<void> {
  host = document.createElement('div')
  document.body.appendChild(host)
  const pinia = createPinia()
  setActivePinia(pinia)
  // 权限须在 mount 前就位：视图 onMounted 按 canView 决定是否 load
  useAuthStore().permissions = permissions
  if (opts.user) useAuthStore().user = opts.user as AuthMe
  router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/channels', name: 'channels', component: { render: () => null } },
      { path: '/channels/:id/approvals', name: 'channel-approvals', component: { render: () => null } },
      { path: '/:pathMatch(.*)*', component: { render: () => null } },
    ],
  })
  await router.push(opts.path ?? '/')
  await router.isReady()
  app = createApp(view as never)
  app.use(pinia)
  app.use(router)
  app.use(ElementPlus, { locale: zhCn })
  for (const [name, comp] of Object.entries(ElementPlusIconsVue)) app.component(name, comp)
  app.mount(host)
  await flush()
}

/** 真实用户路径：mousedown 打开下拉 → 点选目标选项。
 *  jsdom 中 EP popper 不做布局（恒 display:none），按唯一文案定位候选即可。 */
async function chooseOption(testId: string, label: string): Promise<void> {
  const wrapper = host.querySelector(`[data-test="${testId}"] .el-select__wrapper`) as HTMLElement
  expect(wrapper, `筛选器 ${testId} 应存在`).toBeTruthy()
  wrapper.dispatchEvent(new MouseEvent('mousedown', { bubbles: true }))
  await flush()
  const items = [...document.querySelectorAll('.el-select-dropdown__item')] as HTMLElement[]
  const target = items.find((el) => el.textContent?.trim() === label)
  expect(target, `下拉选项「${label}」应可见（候选：${items.map((i) => i.textContent?.trim()).join('|')}）`).toBeTruthy()
  target!.click()
  await flush()
}

/** D8 决策框：行内点「审批」→ 弹框 → 选同意/拒绝 → 确认决策 */
async function openDecisionDialog(row: Element): Promise<HTMLElement> {
  const btn = btnByText(row, '审批')
  expect(btn, '行内应有「审批」入口').toBeTruthy()
  btn!.click()
  await flush()
  const dlg = document.querySelector('[data-test="approval-decision-dialog"]') as HTMLElement | null
  expect(dlg, '审批决策框应可见').toBeTruthy()
  return dlg!
}
async function chooseDecision(dlg: HTMLElement, choice: 'approve' | 'reject'): Promise<void> {
  const input = dlg.querySelector(`[data-test="decision-${choice}"] input`) as HTMLInputElement | null
  expect(input, `决策选项「${choice}」应存在`).toBeTruthy()
  input!.click()
  await flush()
}
function submitDecisionBtn(): HTMLButtonElement {
  const btn = btnByText(document, '确认决策')
  expect(btn, '「确认决策」按钮应可见').toBeTruthy()
  return btn!
}
async function submitDecision(): Promise<void> {
  submitDecisionBtn().click()
  await flush()
}

const ADMIN_PERMS: Permission[] = ['audit:read', 'channels:read', 'channels:write']

// initDb 幂等（不重置）：同 channelApprovals.test.ts 范式，快照 + splice 恢复，
// 保证每个用例从种子态出发（决策副作用不跨用例污染）
let approvalsSnapshot: MockChannelApproval[] = []
beforeAll(async () => {
  await initDb()
  approvalsSnapshot = JSON.parse(JSON.stringify(channelApprovals)) as MockChannelApproval[]
})

beforeEach(async () => {
  await initDb()
  channelApprovals.splice(0, channelApprovals.length, ...JSON.parse(JSON.stringify(approvalsSnapshot)))
  confirmations.splice(0, confirmations.length)
  await loginAs('admin')
})
afterEach(() => {
  app?.unmount()
  app = null
  host?.remove()
  document.body.innerHTML = ''
})

describe('D8-1 统一审批 inbox（聚合 + 来源标注 + 历史）', () => {
  it('确认单 + 通道写审批聚合同一视图：按来源标注，agent 通道审批可见且可决策', async () => {
    await confirmationsApi.create({
      action: 'runtime.recreate', target_type: 'runtime', target_id: 'rt-fin-01',
      intent: { params: { reason: 'D8 聚合验证', grace_period_seconds: 30, require_healthy_after: true } },
      reason: 'D8 聚合验证',
    })
    await mountView(ApprovalWorkbenchView, ADMIN_PERMS)
    // 来源 1：SEC-007 确认单
    const confRow = rowByText('rt-fin-01')
    expect(confRow, '确认单行应在统一 inbox 可见').toBeTruthy()
    expect(confRow!.textContent).toContain('确认单')
    expect(confRow!.textContent).toContain('容器重建（recreate）')
    // 来源 2：WC-006 通道写审批（chan-wecom 两条 pending 种子）—— 不再「找不到」
    const chRow1 = rowByText('帮我把本月报销汇总提交给财务共享中心')
    const chRow2 = rowByText('删除测试发票记录 INV-2026-0001')
    expect(chRow1, 'agent 通道写审批应在工作台可见（D8 核心）').toBeTruthy()
    expect(chRow2).toBeTruthy()
    expect(chRow1!.textContent).toContain('通道写审批')
    expect(chRow1!.textContent).toContain('企微财务机器人')
    // 通道审批行有「审批」决策入口
    expect(btnByText(chRow1!, '审批'), '通道审批行应可决策').toBeTruthy()
    // 默认 pending：已执行历史种子不在待办视图
    expect(rowByText('把季度报表发送到管理群')).toBeUndefined()
  })

  it('默认 pending 只列待办；切「全部状态」可见 executed/rejected 历史', async () => {
    await mountView(ApprovalWorkbenchView, ADMIN_PERMS)
    expect(rowByText('把季度报表发送到管理群')).toBeUndefined()
    await chooseOption('inbox-status-filter', '全部状态')
    const executedRow = rowByText('把季度报表发送到管理群')
    const rejectedRow = rowByText('修改供应商付款账户信息')
    expect(executedRow, '全部状态应可见已执行历史').toBeTruthy()
    expect(executedRow!.textContent).toContain('已执行')
    expect(rejectedRow, '全部状态应可见已拒绝历史').toBeTruthy()
    expect(rejectedRow!.textContent).toContain('已拒绝')
  })

  it('来源筛选「通道写审批」：确认单隐藏、通道审批保留', async () => {
    await confirmationsApi.create({
      action: 'runtime.recreate', target_type: 'runtime', target_id: 'rt-fin-01',
      intent: { params: { reason: 'D8 来源筛选', grace_period_seconds: 30, require_healthy_after: true } },
      reason: 'D8 来源筛选',
    })
    await mountView(ApprovalWorkbenchView, ADMIN_PERMS)
    expect(rowByText('rt-fin-01')).toBeTruthy()
    await chooseOption('inbox-source-filter', '通道写审批（WC-006）')
    expect(rowByText('rt-fin-01'), '来源筛选后确认单应隐藏').toBeUndefined()
    expect(rowByText('帮我把本月报销汇总提交给财务共享中心')).toBeTruthy()
  })

  it('单通道离线（503）不阻塞 inbox：来源级明示，其余来源正常载入', async () => {
    await confirmationsApi.create({
      action: 'runtime.recreate', target_type: 'runtime', target_id: 'rt-fin-01',
      intent: { params: { reason: 'D8 离线降级', grace_period_seconds: 30, require_healthy_after: true } },
      reason: 'D8 离线降级',
    })
    await mountView(ApprovalWorkbenchView, ADMIN_PERMS)
    const notes = host.querySelector('[data-test="inbox-source-notes"]')
    expect(notes, '离线通道应有来源级提示').toBeTruthy()
    expect(host.textContent).toContain('CHANNEL_RUNTIME_OFFLINE')
    expect(host.textContent).toContain('写审批未载入')
    // 其余来源不受影响
    expect(rowByText('rt-fin-01')).toBeTruthy()
    expect(rowByText('帮我把本月报销汇总提交给财务共享中心')).toBeTruthy()
  })
})

describe('D8-2 通道写审批决策框（同意/拒绝 + 反馈保留 + 409）', () => {
  it('同意：详情 → 选同意 → 确认 → 已执行反馈；记录原位保留不被 pending 过滤吞掉', async () => {
    await mountView(ApprovalWorkbenchView, ADMIN_PERMS)
    const row = rowByText('帮我把本月报销汇总提交给财务共享中心')!
    const dlg = await openDecisionDialog(row)
    // 决策框详情：来源 / 操作 / 风险级（通道审批无结构化参数）
    expect(dlg.textContent).toContain('通道写审批')
    expect(dlg.textContent).toContain('帮我把本月报销汇总提交给财务共享中心')
    // v1.3.4 P3-1：种子 001 权威 risk_level=privileged → 高危（不再硬编码业务写）
    expect(dlg.textContent).toContain('高危（privileged）')
    expect(dlg.textContent).toContain('无结构化参数')
    // 不预设立场：未选择前确认禁用
    expect(submitDecisionBtn().disabled).toBe(true)
    await chooseDecision(dlg, 'approve')
    expect(submitDecisionBtn().disabled).toBe(false)
    await submitDecision()
    // 明确的结果反馈（后端 message 逐字）
    expect(document.body.textContent).toContain('审批通过，任务已执行（只执行一次）')
    // 库内副作用：executed + decided_by 取登录用户名
    const rec = channelApprovals.find((a) => a.id === 'apr-wecom-001')!
    expect(rec.executed).toBe(true)
    expect(rec.decided_by).toBe('admin') // 服务端取登录用户名（body decided_by 不采信）
    // D8 保留：默认 pending 视图下该行仍可见，状态即时更新为已执行 + 决策人
    const rowAfter = rowByText('帮我把本月报销汇总提交给财务共享中心')
    expect(rowAfter, 'D8：决策后记录应原位保留（不被 pending 过滤瞬间吞掉）').toBeTruthy()
    expect(rowAfter!.textContent).toContain('已执行')
    expect(rowAfter!.textContent).toContain('admin')
    expect(btnByText(rowAfter!, '审批'), '终态行不应再有决策入口').toBeUndefined()
  })

  it('拒绝：选拒绝 → 确认 → 已拒绝反馈；记录原位保留且终态不可翻转', async () => {
    await mountView(ApprovalWorkbenchView, ADMIN_PERMS)
    const row = rowByText('删除测试发票记录 INV-2026-0001')!
    const dlg = await openDecisionDialog(row)
    await chooseDecision(dlg, 'reject')
    await submitDecision()
    expect(document.body.textContent).toContain('已拒绝该写任务，未执行业务写')
    const rec = channelApprovals.find((a) => a.id === 'apr-wecom-002')!
    expect(rec.status).toBe('rejected')
    expect(rec.executed ?? false).toBe(false)
    const rowAfter = rowByText('删除测试发票记录 INV-2026-0001')
    expect(rowAfter, 'D8：拒绝后记录应原位保留').toBeTruthy()
    expect(rowAfter!.textContent).toContain('已拒绝')
    expect(btnByText(rowAfter!, '审批')).toBeUndefined()
  })

  it('409 已被他处决策：明示错误码并刷新同步（对外部已执行项再拒绝）', async () => {
    await mountView(ApprovalWorkbenchView, ADMIN_PERMS)
    // 外部（另一会话）先批准 → executed；UI 仍是旧 pending 快照
    await channelsApi.approve('chan-wecom', { approval_id: 'apr-wecom-002', approved: true })
    const row = rowByText('删除测试发票记录 INV-2026-0001')!
    expect(row.textContent).toContain('待审批')
    const dlg = await openDecisionDialog(row)
    await chooseDecision(dlg, 'reject')
    await submitDecision()
    // 409 ALREADY_DECIDED 明示 + 刷新同步：默认 pending 不再含已执行项，
    // 切「全部状态」可见终态（历史可查，状态一致）
    expect(document.body.textContent).toContain('ALREADY_DECIDED')
    await flush()
    expect(rowByText('删除测试发票记录 INV-2026-0001'), '刷新后 pending 视图不应再含已执行项').toBeUndefined()
    await chooseOption('inbox-status-filter', '全部状态')
    const rowAfter = rowByText('删除测试发票记录 INV-2026-0001')
    expect(rowAfter, '全部状态应可见该记录（409 后状态一致）').toBeTruthy()
    expect(rowAfter!.textContent).toContain('已执行')
  })
})

describe('D8-3 确认单决策框（参数键名/值防泄漏 + 拒绝诚实语义）', () => {
  const SENSITIVE = 'D8-SENSITIVE-PARAM-VALUE-9f3k2'

  it('参数键名摘要可见、参数值永不渲染；批准后记录保留（已确认待执行）', async () => {
    // 敏感值放在 params.reason（参数值）：键名摘要可见、值永不渲染。
    // 用 runtime.recreate（ops 具 runtimes:operate；secret.rotate 需 secrets:write，ops 无）
    const created = await confirmationsApi.create({
      action: 'runtime.recreate', target_type: 'runtime', target_id: 'rt-fin-01',
      intent: { params: { reason: SENSITIVE, grace_period_seconds: 30, require_healthy_after: true } },
      reason: 'D8 参数值防泄漏验证',
    })
    // 第二位管理员审批（四眼）
    await loginAs('ops')
    await mountView(ApprovalWorkbenchView, ['audit:read'])
    const row = rowByText('rt-fin-01')!
    const dlg = await openDecisionDialog(row)
    expect(dlg.textContent).toContain('高风险确认单')
    expect(dlg.textContent).toContain('params.reason') // 键名摘要
    // 参数值与凭据明文永不渲染
    expect(document.body.textContent).not.toContain(SENSITIVE)
    expect(document.body.textContent).not.toContain(created.confirm_token)
    await chooseDecision(dlg, 'approve')
    await submitDecision()
    const rec = confirmations.find((r) => r.id === created.id)!
    expect(rec.status).toBe('confirmed')
    expect(rec.confirmed_by).toBe('usr-ops')
    const rowAfter = rowByText('rt-fin-01')
    expect(rowAfter, 'D8：确认后记录应原位保留').toBeTruthy()
    expect(rowAfter!.textContent).toContain('已确认（待执行）')
    expect(document.body.textContent).not.toContain(SENSITIVE)
  })

  it('确认单拒绝=不批准（无服务端拒绝接口）：不改 API 状态，明示到期自动失效', async () => {
    const created = await confirmationsApi.create({
      action: 'runtime.recreate', target_type: 'runtime', target_id: 'rt-fin-01',
      intent: { params: { reason: SENSITIVE, grace_period_seconds: 30, require_healthy_after: true } },
      reason: 'D8 拒绝语义验证',
    })
    await loginAs('ops')
    await mountView(ApprovalWorkbenchView, ['audit:read'])
    const row = rowByText('rt-fin-01')!
    const dlg = await openDecisionDialog(row)
    await chooseDecision(dlg, 'reject')
    // 拒绝语义明示（不做假拒绝）
    const note = dlg.querySelector('[data-test="decline-note"]')
    expect(note, '确认单拒绝应明示无服务端拒绝接口').toBeTruthy()
    expect(note!.textContent).toContain('自动失效')
    await submitDecision()
    expect(document.body.textContent).toContain('不批准')
    // 服务端状态不变（仍 pending，到期自动失效）
    expect(confirmations.find((r) => r.id === created.id)!.status).toBe('pending')
    const rowAfter = rowByText('rt-fin-01')
    expect(rowAfter!.textContent).toContain('待确认')
  })
})

describe('D8-4 通道审批页（ChannelApprovalsView）决策框 + 保留', () => {
  it('操作列仅「审批」单入口（无预设立场批准/拒绝双按钮）；决策后记录保留', async () => {
    await mountView(ChannelApprovalsView, ['channels:read', 'channels:write'], {
      path: '/channels/chan-wecom/approvals',
    })
    // 旧双按钮选择器不得再出现
    expect(host.querySelector('[data-test="approve-btn"]')).toBeNull()
    expect(host.querySelector('[data-test="reject-btn"]')).toBeNull()
    expect(host.querySelector('[data-test="retention-hint"]'), '应有保留/历史引导文案').toBeTruthy()
    const row = rowByText('帮我把本月报销汇总提交给财务共享中心')!
    expect(btnByText(row, '审批')).toBeTruthy()
    const dlg = await openDecisionDialog(row)
    expect(dlg.textContent).toContain('通道写审批')
    await chooseDecision(dlg, 'approve')
    await submitDecision()
    expect(document.body.textContent).toContain('审批通过，任务已执行（只执行一次）')
    // 默认 pending 筛选下记录原位保留（不再 reload 吞掉）
    const rowAfter = rowByText('帮我把本月报销汇总提交给财务共享中心')
    expect(rowAfter, 'D8：通道审批页决策后记录应原位保留').toBeTruthy()
    expect(rowAfter!.textContent).toContain('已执行')
  })
})

describe('D8-5 权限降级（非全局 channels:write）', () => {
  it('通道审批按钮禁用 + 提示；确认单审批不受影响', async () => {
    await confirmationsApi.create({
      action: 'runtime.recreate', target_type: 'runtime', target_id: 'rt-fin-01',
      intent: { params: { reason: 'D8 权限降级', grace_period_seconds: 30, require_healthy_after: true } },
      reason: 'D8 权限降级',
    })
    await mountView(ApprovalWorkbenchView, ['audit:read', 'channels:read'], {
      // runtime_admin 全局角色无 channels:write → 通道决策禁用
      user: { id: 'usr-ops', grants: [{ scope_type: 'global', scope_id: '', role: 'runtime_admin' }] },
    })
    const chRow = rowByText('帮我把本月报销汇总提交给财务共享中心')!
    const chBtn = btnByText(chRow, '审批')!
    expect(chBtn.disabled, '非全局 channels:write 通道审批应禁用').toBe(true)
    const confRow = rowByText('rt-fin-01')!
    const confBtn = btnByText(confRow, '审批')!
    expect(confBtn.disabled, '确认单审批（audit:read）不受 channels:write 影响').toBe(false)
  })
})