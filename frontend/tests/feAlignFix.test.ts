// @vitest-environment jsdom
/**
 * v1.3.1 FE-ALIGN-FIX（t_84b0d9fa）审查 R1 5 MINOR 修净证伪回归。
 *
 * 证伪基线 = 6977c6b（v1.3.1/fe-align，审查 approved 但余 5 MINOR）：
 * 下列断言在基线上按缺陷行为红，修复分支 v1.3.1/fe-align-fix 全绿。
 * 范式同 feAlignContract.test.ts：真实 SFC × Element Plus × 真实 MSW handlers，
 * 不打 API spy 替身；线级观测走 server.events / http 直读。
 *
 * 覆盖（审查报告 docs/code_review_report_v131_fe_align_r1.md 5 MINOR）：
 *  FIX-M1 bot_secret_ref 存在性校验：FE 提交前校验（密钥库名称或 id）+
 *         mock 写入侧镜像后端 validate_channel_secret_refs（400 SECRET_REF_NOT_FOUND，
 *         文案逐字同源）+ 引导文案（新引用名需先在密钥库创建）。
 *  FIX-M2 ALIGN-4 工作台用例判别力加强：非 console 真值（wecom_card）+ 未知值透传，
 *         不靠 decided_at 推断（legacy fallback 会误标 Console 审批）。
 *  FIX-M3 字段级错误文案去重：同一字段错误全 DOM 只渲染一次（:error 与自定义 div 二选一）。
 *  FIX-M4 工作台「决策人」列可见：取消 fixed=right 悬浮覆盖 + 列宽总和 ≤1115（1440 容器）。
 *  FIX-M5 决策框 executed_at 正向分支可达：终态行只读「详情」入口（审批列表 + 工作台），
 *         只读态不渲染决策区/确认按钮。
 */
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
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
import { validateChannelForm } from '@/utils/validation'
import { authHandlers } from '@/mocks/handlers/auth'
import { resourceHandlers } from '@/mocks/handlers/resources'
import { confirmationHandlers } from '@/mocks/handlers/confirmations'
import {
  initDb, channels, channelApprovals, approvalOut, DEMO_PASSWORD,
  type MockChannelApproval,
} from '@/mocks/db'
import { apiPost, http, ApiError } from '@/api/client'
import { useAuthStore } from '@/stores/auth'
import type { Channel } from '@/api/types'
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

/** 直接挂载决策框（props 驱动；用于只读态结构断言） */
async function mountDialog(props: Record<string, unknown>): Promise<void> {
  host = document.createElement('div')
  document.body.appendChild(host)
  const pinia = createPinia()
  setActivePinia(pinia)
  useAuthStore().permissions = ADMIN_PERMS
  app = createApp(ApprovalDecisionDialog as never, props)
  app.use(pinia)
  app.use(ElementPlus, { locale: zhCn })
  for (const [name, comp] of Object.entries(ElementPlusIconsVue)) app.component(name, comp)
  app.mount(host)
  await flush()
}

async function openDropdownItems(testId: string): Promise<HTMLElement[]> {
  const selRoot = host.querySelector(`[data-test="${testId}"]`) as HTMLElement
  expect(selRoot, `选择器 ${testId} 应存在`).toBeTruthy()
  const wrapper = selRoot.querySelector('.el-select__wrapper') as HTMLElement
  expect(wrapper, `选择器 ${testId} 应有 wrapper`).toBeTruthy()
  wrapper.dispatchEvent(new MouseEvent('mousedown', { bubbles: true }))
  await flush()
  const listboxId = selRoot.querySelector('input')?.getAttribute('aria-controls')
  const listbox = listboxId ? document.getElementById(listboxId) : null
  const scope: ParentNode = listbox ?? document
  return [...scope.querySelectorAll('.el-select-dropdown__item')] as HTMLElement[]
}

async function chooseOption(testId: string, label: string): Promise<void> {
  const items = await openDropdownItems(testId)
  const target = items.find((el) => el.textContent?.trim() === label)
  expect(target, `下拉选项「${label}」应可见`).toBeTruthy()
  target!.click()
  await flush()
}

function setInput(el: HTMLInputElement, value: string): void {
  const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value')!.set!
  setter.call(el, value)
  el.dispatchEvent(new Event('input', { bubbles: true }))
}

const ADMIN_PERMS: Permission[] = ['audit:read', 'channels:read', 'channels:write']
const APPROVALS_PATH = '/channels/chan-wecom/approvals'
/** 后端 resource_service.validate_channel_secret_refs 文案逐字同源（602775a） */
const REF_NOT_FOUND_MSG = (ref: string) =>
  `bot_secret_ref: 密钥引用 ${ref} 不存在（请在 Console → 密钥管理先创建该密钥；引用可填密钥名称或密钥 id）`

let approvalsSnapshot: MockChannelApproval[] = []
let channelsSnapshot: Channel[] = []
beforeAll(async () => {
  await initDb()
  approvalsSnapshot = JSON.parse(JSON.stringify(channelApprovals)) as MockChannelApproval[]
  channelsSnapshot = JSON.parse(JSON.stringify(channels)) as Channel[]
})
beforeEach(async () => {
  await initDb()
  channelApprovals.splice(0, channelApprovals.length, ...JSON.parse(JSON.stringify(approvalsSnapshot)))
  channels.splice(0, channels.length, ...JSON.parse(JSON.stringify(channelsSnapshot)))
  await loginAs('admin')
})
afterEach(() => {
  server.events.removeAllListeners()
  app?.unmount()
  app = null
  host?.remove()
  document.body.innerHTML = ''
})

/** 观测写请求（PATCH/POST /channels…），用于「拦截即不发请求」断言 */
function captureChannelWrites(method: 'PATCH' | 'POST') {
  const bodies: Record<string, unknown>[] = []
  server.events.on('request:start', async ({ request }) => {
    const url = new URL(request.url)
    if (request.method === method && /\/api\/v1\/channels(\/[^/]+)?$/.test(url.pathname)) {
      bodies.push((await request.clone().json()) as Record<string, unknown>)
    }
  })
  return { bodies: () => bodies }
}

// ---------------------------------------------------------------------------
// FIX-M1 bot_secret_ref 存在性校验（R1 MINOR-1）
// ---------------------------------------------------------------------------

describe('FIX-M1 bot_secret_ref 存在性校验（R1 MINOR-1）', () => {
  it('mock 写入侧镜像后端：PATCH 不存在引用 → 400 SECRET_REF_NOT_FOUND（文案逐字）', async () => {
    const cur = ((await http.get('/channels/chan-wecom')).data as { data: Channel }).data
    const settings = { ...(cur.settings as Record<string, unknown>), bot_secret_ref: 'no-such-secret-ref' }
    let err: ApiError | null = null
    try {
      await http.patch('/channels/chan-wecom', { settings })
    } catch (e) {
      err = e as ApiError
    }
    expect(err, '不存在引用应被写入侧 400 拒绝（基线放行 200）').toBeTruthy()
    expect(err!.status).toBe(400)
    expect(err!.code).toBe('SECRET_REF_NOT_FOUND')
    expect(err!.message).toBe(REF_NOT_FOUND_MSG('no-such-secret-ref'))
  })

  it('mock 写入侧镜像后端：POST 新建携带不存在引用 → 400 SECRET_REF_NOT_FOUND', async () => {
    let err: ApiError | null = null
    try {
      await http.post('/channels', {
        name: 'wecom-m1-create-probe',
        channel_type: 'wecom',
        settings: { bot_id: 'bot-m1-probe', bot_secret_ref: 'no-such-secret-ref' },
      })
    } catch (e) {
      err = e as ApiError
    }
    expect(err, '新建携带不存在引用应 400（基线放行 200）').toBeTruthy()
    expect(err!.status).toBe(400)
    expect(err!.code).toBe('SECRET_REF_NOT_FOUND')
    expect(err!.message).toBe(REF_NOT_FOUND_MSG('no-such-secret-ref'))
  })

  it('存在性判定同后端 find_secret_by_ref：名称或 id 命中均放行', async () => {
    const cur = ((await http.get('/channels/chan-wecom')).data as { data: Channel }).data
    // 名称命中
    const byName = await http.patch('/channels/chan-wecom', {
      settings: { ...(cur.settings as Record<string, unknown>), bot_secret_ref: 'wecom-bot-secret' },
    })
    expect(byName.status).toBe(200)
    // id 命中（后端 find_secret_by_ref 先名称后 id，两者皆可）
    const byId = await http.patch('/channels/chan-wecom', {
      settings: { ...(cur.settings as Record<string, unknown>), bot_secret_ref: 'sec-wecom' },
    })
    expect(byId.status).toBe(200)
    // 留空 → 不触发存在性校验（200 放行；UI 清空走 undefined 剥键，显式 '' 归一化保留空值）
    const cleared = await http.patch('/channels/chan-wecom', {
      settings: { ...(cur.settings as Record<string, unknown>), bot_secret_ref: '' },
    })
    expect(cleared.status).toBe(200)
    const after = ((await http.get('/channels/chan-wecom')).data as { data: Channel }).data
    expect((after.settings as Record<string, unknown>).bot_secret_ref ?? '',
      '留空后引用应为空（剥键或空串），不得残留旧引用').toBe('')
  })

  it('单元：validateChannelForm 携带密钥库时校验存在性（名称/id 命中放行，未命中字段级错误）', () => {
    const library = [
      { id: 'sec-wecom', name: 'wecom-bot-secret' },
      { id: 'sec-unused', name: 'unused-demo-secret' },
    ]
    const base = { bot_id: 'b' }
    // 未命中 → 字段级错误（文案同后端）
    const bad = validateChannelForm('c', { ...base, bot_secret_ref: 'no-such-ref' }, 'wecom', undefined, library)
    expect(bad.bot_secret_ref, '不存在引用应产生字段级错误').toBe(REF_NOT_FOUND_MSG('no-such-ref'))
    // 名称/id 命中 → 放行
    expect(validateChannelForm('c', { ...base, bot_secret_ref: 'wecom-bot-secret' }, 'wecom', undefined, library).bot_secret_ref).toBeUndefined()
    expect(validateChannelForm('c', { ...base, bot_secret_ref: 'sec-wecom' }, 'wecom', undefined, library).bot_secret_ref).toBeUndefined()
    // 留空 → 不校验
    expect(validateChannelForm('c', { ...base, bot_secret_ref: '' }, 'wecom', undefined, library).bot_secret_ref).toBeUndefined()
    // 未提供密钥库（加载失败等）→ 不做存在性判定（写入侧仍兜底）
    expect(validateChannelForm('c', { ...base, bot_secret_ref: 'no-such-ref' }, 'wecom').bot_secret_ref).toBeUndefined()
  })

  it('UI：allow-create 键入不存在引用 → 字段级错误拦截，不发 PATCH；引导文案明示先建密钥', async () => {
    const writes = captureChannelWrites('PATCH')
    await mountView(ChannelView, ADMIN_PERMS, '/channels')
    q('edit-btn-chan-wecom')!.click()
    await flush()
    // 引导文案：新引用名需先在密钥库创建（基线文案只说「可直接输入新引用名」）
    const hint = q('bot-secret-ref-select')!.closest('.el-form-item')!.textContent ?? ''
    expect(hint, '引导文案应明示引用须已存在/先在密钥库创建').toContain('先在密钥库创建')
    const unknownRef = 'no-such-secret-ref'
    const input = q('bot-secret-ref-select')!.querySelector('input') as HTMLInputElement
    setInput(input, unknownRef)
    await flush()
    const items = await openDropdownItems('bot-secret-ref-select')
    const created = items.find((el) => el.textContent?.trim() === unknownRef)
    expect(created, 'allow-create 应产生键入值选项').toBeTruthy()
    created!.click()
    await flush()
    q('channel-submit-btn')!.click()
    await flush(20)
    // EP 2.14.8 错误展示经 refDebounced(validateState, 100) —— 需真实等待 >100ms
    await new Promise((r) => setTimeout(r, 160))
    expect(writes.bodies().length, '不存在引用应被前端拦截，不发 PATCH').toBe(0)
    const formItem = q('bot-secret-ref-select')!.closest('.el-form-item')!
    const errEl = formItem.querySelector('.el-form-item__error')
    expect(errEl, '应展示字段级错误').toBeTruthy()
    expect(errEl!.textContent).toContain('不存在')
    expect(errEl!.textContent).toContain('密钥管理')
  })
})

// ---------------------------------------------------------------------------
// FIX-M2 ALIGN-4 工作台用例判别力加强（R1 MINOR-2）
// ---------------------------------------------------------------------------

describe('FIX-M2 工作台来源真值判别力（R1 MINOR-2）', () => {
  it('非 console 真值（wecom_card）+ 未知值透传：不靠 decided_at 推断 Console 审批', async () => {
    // 种一条「decided_at 非空但 via=wecom_card」：legacy 推断（有 decided_at → Console 审批）
    // 与真值消费在此行上输出不同 → 用例可判别。另种未知 via 断言原样透传。
    const seed004 = channelApprovals.find((a) => a.id === 'apr-wecom-004')!
    seed004.decided_via = 'wecom_card'
    seed004.decided_actor = 'li.si'
    seed004.decided_by = 'admin'
    const seed006 = channelApprovals.find((a) => a.id === 'apr-wecom-006')!
    // 故意种契约外未知值（类型放宽写入）：验证 UI 原样透传、不推断不吞值
    ;(seed006 as unknown as { decided_via: string | null }).decided_via = 'mystery_channel'
    try {
      await mountView(ApprovalWorkbenchView, ADMIN_PERMS, '/approvals')
      await chooseOption('inbox-status-filter', '全部状态')
      expect(q('inbox-via-apr-wecom-004')?.textContent?.trim(),
        'wecom_card 真值应展示「企微卡片审批」（推断会误标 Console 审批）').toBe('企微卡片审批')
      expect(q('inbox-via-apr-wecom-006')?.textContent?.trim(),
        '未知来源应原样透传（不推断、不吞值）').toBe('mystery_channel')
      // 决策人列消费 decided_actor（wecom 真值），而非 decided_by
      const row = q('inbox-via-apr-wecom-004')!.closest('tr')!
      expect(row.textContent, 'wecom_card 决策人应展示卡片操作者 li.si').toContain('li.si')
    } finally {
      channelApprovals.splice(0, channelApprovals.length, ...JSON.parse(JSON.stringify(approvalsSnapshot)))
    }
  })
})

// ---------------------------------------------------------------------------
// FIX-M3 字段级错误文案去重（R1 MINOR-3）
// ---------------------------------------------------------------------------

describe('FIX-M3 bot_secret_ref 错误文案单次渲染（R1 MINOR-3）', () => {
  it('超长拦截错误全 DOM 只渲染一次（基线 :error + 自定义 div 双重渲染 ×2）', async () => {
    await mountView(ChannelView, ADMIN_PERMS, '/channels')
    q('edit-btn-chan-wecom')!.click()
    await flush()
    const longValue = 'k'.repeat(129)
    const input = q('bot-secret-ref-select')!.querySelector('input') as HTMLInputElement
    setInput(input, longValue)
    await flush()
    const items = await openDropdownItems('bot-secret-ref-select')
    const created = items.find((el) => el.textContent?.trim() === longValue)
    expect(created, 'allow-create 应产生键入值选项').toBeTruthy()
    created!.click()
    await flush()
    q('channel-submit-btn')!.click()
    await flush(20)
    // EP 2.14.8 错误展示经 refDebounced(validateState, 100) —— 需真实等待 >100ms
    await new Promise((r) => setTimeout(r, 160))
    // 全 DOM 叶子节点中含错误文案者只允许一个（同一字段错误只渲染一次）
    const leaves = [...document.querySelectorAll('*')].filter(
      (el) => el.children.length === 0 && el.textContent?.includes('bot_secret_ref 过长'))
    expect(leaves.length, `错误文案应只渲染一次（实测 ${leaves.length} 处）`).toBe(1)
    // 且错误挂在字段所属 el-form-item 内（字段级归属不漂移）
    const formItem = q('bot-secret-ref-select')!.closest('.el-form-item')!
    expect(formItem.querySelector('.el-form-item__error')?.textContent).toContain('过长')
  })
})

// ---------------------------------------------------------------------------
// FIX-M4 工作台「决策人」列可见（R1 MINOR-4，既存）
// ---------------------------------------------------------------------------

describe('FIX-M4 工作台决策人列不被固定操作列遮挡（R1 MINOR-4）', () => {
  it('无 fixed=right 悬浮列 + 列宽总和 ≤1115（1440 容器），决策人列完整可见', async () => {
    await mountView(ApprovalWorkbenchView, ADMIN_PERMS, '/approvals')
    await chooseOption('inbox-status-filter', '全部状态')
    const table = host.querySelector('[data-test="inbox-table"]') as HTMLElement
    expect(table, 'inbox 表应渲染').toBeTruthy()
    // fixed=right 悬浮覆盖是决策人列遮挡根因：不得再有右固定列
    expect(table.querySelectorAll('th.el-table-fixed-column--right').length,
      '不应存在 fixed=right 悬浮列（覆盖决策人列）').toBe(0)
    // colgroup 逐列实宽总和不得超出 1440 视宽容器 ~1115px（基线声明合计 1210）
    const cols = [...table.querySelector('colgroup')!.querySelectorAll('col')] as HTMLElement[]
    const widths = cols.map((c) => Number(c.getAttribute('width') ?? (parseFloat(c.style.width) || 0)))
    const sum = widths.reduce((a, b) => a + b, 0)
    expect(sum, `列宽总和 ${sum}px 应 ≤1115px（1440 视宽容器），否则决策人列被挤出/遮挡`).toBeLessThanOrEqual(1115)
    // 决策人列存在且有有效宽度
    const headers = [...table.querySelectorAll('.el-table__header th')] as HTMLElement[]
    const actorIdx = headers.findIndex((th) => th.textContent?.includes('决策人'))
    expect(actorIdx, '应有「决策人」列').toBeGreaterThanOrEqual(0)
    expect(widths[actorIdx], '决策人列实宽应 ≥100px').toBeGreaterThanOrEqual(100)
  })

  it('源码护栏：工作台模板不得再声明 fixed 列（防回归）', () => {
    const src = readFileSync(resolve(process.cwd(), 'src/views/ApprovalWorkbenchView.vue'), 'utf-8')
    expect(/fixed\s*=/.test(src), '工作台表格不得声明 fixed 列（悬浮覆盖根因）').toBe(false)
  })
})

// ---------------------------------------------------------------------------
// FIX-M5 决策框 executed_at 正向分支可达（R1 MINOR-5）
// ---------------------------------------------------------------------------

describe('FIX-M5 终态行只读详情入口 → executed_at 正向分支可达（R1 MINOR-5）', () => {
  it('审批列表：executed 行「详情」→ 决策框展示执行时间，只读无决策区', async () => {
    await mountView(ChannelApprovalsView, ADMIN_PERMS, APPROVALS_PATH)
    await chooseOption('status-filter', '全部状态')
    const btn = q('detail-btn-apr-wecom-003')
    expect(btn, 'executed 终态行应有只读「详情」入口（基线仅「终态」文本）').toBeTruthy()
    btn!.click()
    await flush()
    expect(q('decision-executed-at')?.textContent, '应展示真实执行时间').toContain('2026')
    expect(q('decision-via')?.textContent?.trim()).toBe('企微文本指令')
    expect(q('decision-group'), '只读态不得渲染决策选择区').toBeNull()
    expect(q('decision-submit'), '只读态不得渲染确认按钮').toBeNull()
  })

  it('工作台：executed 行「详情」→ 决策框展示执行时间（正向分支入口可达）', async () => {
    await mountView(ApprovalWorkbenchView, ADMIN_PERMS, '/approvals')
    await chooseOption('inbox-status-filter', '全部状态')
    const btn = q('inbox-detail-apr-wecom-003')
    expect(btn, '工作台 executed 行应有只读「详情」入口').toBeTruthy()
    btn!.click()
    await flush()
    expect(q('decision-executed-at')?.textContent).toContain('2026')
    expect(q('decision-group'), '只读态不得渲染决策选择区').toBeNull()
    expect(q('decision-submit'), '只读态不得渲染确认按钮').toBeNull()
  })

  it('决策框 readonly  prop：执行时间可见、决策区/确认隐藏；非只读态决策区仍在', async () => {
    const seed = channelApprovals.find((a) => a.id === 'apr-wecom-003')!
    const item = fromChannelApproval(approvalOut(seed), { id: 'chan-wecom', name: '企微通道' })
    await mountDialog({ item, readonly: true })
    expect(q('decision-executed-at')?.textContent).toContain('2026')
    expect(q('decision-group')).toBeNull()
    expect(q('decision-submit')).toBeNull()
    app!.unmount(); app = null; host.remove(); document.body.innerHTML = ''
    // 对照：非只读态决策区/确认按钮必须仍在（不得误伤决策旅程）
    await mountDialog({ item })
    expect(q('decision-group'), '非只读态决策区应存在').toBeTruthy()
    expect(q('decision-submit'), '非只读态确认按钮应存在').toBeTruthy()
  })
})