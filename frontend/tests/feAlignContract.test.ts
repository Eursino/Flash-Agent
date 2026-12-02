// @vitest-environment jsdom
/**
 * v1.3.1 FE-ALIGN（t_02cb8669）契约对齐证伪回归。
 *
 * 证伪基线 = 53515c7（v1.3.1 P1，契约快照 md5 69798ce3…）：
 * 下列断言在基线上按缺陷行为红，对齐分支 v1.3.1/fe-align 全绿。
 * 范式同 f3CardFeFix.test.ts：真实 SFC × Element Plus × 真实 MSW handlers，
 * 不打 API spy 替身；线级观测走 server.events / http 直读。
 *
 * 覆盖（卡面 5 项范围）：
 *  ALIGN-1 契约同步：快照 md5 9dd557e3…（113 paths，v1.3.5 conversation-approval @da61ce5）≡ 项目真源；
 *          channel-decisions:audit 端点入 CONTRACT_ROUTES；
 *          ChannelApprovalOut.executed_at（string|null）。
 *  ALIGN-2 FE 镜像 ≡ 契约：wecom bot_secret_ref（secret_reference/max_length 128/
 *          labels 机器人密钥引用）逐字镜像 + 全量漂移护栏 + normalize 三态。
 *  ALIGN-3 决策来源真值：console 标签不再靠 decided_at 推断；mock 种子/线级/
 *          Console approve·reject 旅程落 decided_via=console + executed_at。
 *  ALIGN-4 executed_at 展示：审批列表「决策人 / 时间」列内执行时间行（不新增列，
 *          守 FIX-1 11 列/1136px 预算）+ 决策框执行时间行 + 工作台来源真值。
 *  ALIGN-5 bot_secret_ref 配置旅程：编辑回显密钥库名 + 新建从密钥库选择提交
 *          （线级 POST settings.bot_secret_ref）+ 超长 128 拦截。
 */
import { readFileSync, existsSync } from 'node:fs'
import { resolve } from 'node:path'
import { createHash } from 'node:crypto'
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
import { decisionViaLabel, DECISION_VIA_LABELS } from '@/utils/wecomConnection'
import {
  CHANNEL_SETTINGS_CONTRACT, channelSettingsSchemaPayload, normalizeChannelSettings,
  channelDefaults, channelCreationDefaults, ChannelSettingError,
} from '@/utils/channelContract'
import { CONTRACT_ROUTES } from '@/api/generated/contract-routes'
import { authHandlers } from '@/mocks/handlers/auth'
import { resourceHandlers } from '@/mocks/handlers/resources'
import { confirmationHandlers } from '@/mocks/handlers/confirmations'
import {
  initDb, channels, channelApprovals, approvalOut, DEMO_PASSWORD,
  type MockChannelApproval,
} from '@/mocks/db'
import { apiPost, http } from '@/api/client'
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

/** 打开下拉并返回该选择器自己的选项。
 *  EP 关闭的下拉残留在 DOM（jsdom 里 popper 不展开），全局 querySelectorAll 会
 *  串台拿到别的选择器的选项；用 input[aria-controls] → listbox 精确归属。 */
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

/** 按序号点下拉选项（0 起；用于标签动态拼接的选择器） */
async function chooseOptionByIndex(testId: string, index: number): Promise<void> {
  const items = await openDropdownItems(testId)
  expect(items.length, `选择器 ${testId} 应有选项`).toBeGreaterThan(index)
  items[index].click()
  await flush()
}

/** el-input 受控赋值（native setter + input 事件，镜像真实键入） */
function setInput(el: HTMLInputElement, value: string): void {
  const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value')!.set!
  setter.call(el, value)
  el.dispatchEvent(new Event('input', { bubbles: true }))
}

/** data-test 可能落在 el-input 内层 input 自身或外层包装：统一解析出真实 input */
function inputOf(testId: string): HTMLInputElement {
  const el = q(testId)
  expect(el, `输入控件 ${testId} 应存在`).toBeTruthy()
  const input = el!.tagName === 'INPUT' ? el : el!.querySelector('input')
  expect(input, `${testId} 应能解析出 input`).toBeTruthy()
  return input as HTMLInputElement
}

const ADMIN_PERMS: Permission[] = ['audit:read', 'channels:read', 'channels:write']
const APPROVALS_PATH = '/channels/chan-wecom/approvals'
const TARGET_MD5 = '9dd557e32ef5cece35080c45bb331577' // v1.3.5/conversation-approval @da61ce5（t_8f643fc8 同步，原 42d6b6df）

// initDb 幂等（不重置）：快照 + 原位恢复，保证每个用例从种子态出发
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

// ---------------------------------------------------------------------------
// ALIGN-1 契约同步（fs 直读，三方 md5 对账）
// ---------------------------------------------------------------------------

const SNAPSHOT_PATH = resolve(process.cwd(), 'tests/contract-snapshot/openapi.json')
/** 项目真源候选：worktree 内副本 / 主仓布局 / worktree 布局的 monorepo 根 */
const SOURCE_CANDIDATES = [
  resolve(process.cwd(), 'docs/contracts/openapi.json'),
  resolve(process.cwd(), '../../docs/contracts/openapi.json'),
  resolve(process.cwd(), '../../../docs/contracts/openapi.json'),
]
function md5(path: string): string {
  return createHash('md5').update(readFileSync(path)).digest('hex')
}
function contractJson(path: string): Record<string, any> {
  return JSON.parse(readFileSync(path, 'utf-8')) as Record<string, any>
}
function settingsExt(spec: Record<string, any>): Record<string, any> {
  return spec.paths['/api/v1/channels/settings-schema'].get['x-channel-settings-contract']
}

describe('ALIGN-1 契约同步（md5 9dd557e3 / 113 paths / audit 端点 / executed_at）', () => {
  it('快照 md5 = 9dd557e3… 且与项目真源逐字节一致', () => {
    expect(md5(SNAPSHOT_PATH), '测试快照应为后端最新契约').toBe(TARGET_MD5)
    const source = SOURCE_CANDIDATES.find((p) => existsSync(p))
    expect(source, '应能定位项目契约真源 docs/contracts/openapi.json').toBeTruthy()
    expect(md5(source!), '快照 ≡ 真源（三方对账）').toBe(TARGET_MD5)
  })

  it('113 paths + channel-decisions:audit 内部端点入 CONTRACT_ROUTES', () => {
    const spec = contractJson(SNAPSHOT_PATH)
    expect(Object.keys(spec.paths).length).toBe(113)
    const methods = ['get', 'post', 'put', 'patch', 'delete', 'head', 'options']
    const expected = Object.values(spec.paths as Record<string, Record<string, unknown>>)
      .reduce((n, p) => n + methods.filter((m) => m in p).length, 0)
    expect(CONTRACT_ROUTES.length, '生成路由数 ≡ 契约 path+method 总数').toBe(expected)
    expect(CONTRACT_ROUTES.some((r) =>
      r.path === '/api/v1/runtimes/self/channel-decisions:audit' && r.method === 'post'),
    'Runtime 决策审计上报端点应已注册').toBe(true)
  })

  it('ChannelApprovalOut.executed_at（string|null，可选）', () => {
    const spec = contractJson(SNAPSHOT_PATH)
    const prop = spec.components.schemas.ChannelApprovalOut.properties.executed_at
    expect(prop, '契约应含 executed_at').toBeTruthy()
    expect(prop.anyOf.map((s: any) => s.type).sort()).toEqual(['null', 'string'])
  })

  it('wecom settings 契约含 bot_secret_ref（secret_reference / max_length 128 / 空默认）', () => {
    const ext = settingsExt(contractJson(SNAPSHOT_PATH))
    const key = ext.channel_types.wecom.keys.bot_secret_ref
    expect(key, '契约应含 bot_secret_ref').toBeTruthy()
    expect(key.type).toBe('string')
    expect(key.default).toBe('')
    expect(key.max_length).toBe(128)
    expect(key.secret_reference).toBe(true)
    expect(key.schema['x-labels']).toEqual({ title: '机器人密钥引用' })
    expect(ext.channel_types.wecom.defaults.bot_secret_ref).toBe('')
    expect(ext.channel_types.wecom.creation_defaults.bot_secret_ref).toBe('')
  })
})

// ---------------------------------------------------------------------------
// ALIGN-2 FE 镜像 ≡ 契约
// ---------------------------------------------------------------------------

describe('ALIGN-2 FE 契约镜像（bot_secret_ref + 漂移护栏 + normalize）', () => {
  it('WECOM_KEYS.bot_secret_ref 逐字镜像契约（经 specAsDict 序列化对账）', () => {
    const ext = settingsExt(contractJson(SNAPSHOT_PATH))
    const mirror = (channelSettingsSchemaPayload() as any).channel_types.wecom
    expect(mirror.keys.bot_secret_ref, 'FE 镜像应含 bot_secret_ref').toBeTruthy()
    expect(mirror.keys.bot_secret_ref).toEqual(ext.channel_types.wecom.keys.bot_secret_ref)
    expect(CHANNEL_SETTINGS_CONTRACT.wecom.bot_secret_ref.max_length).toBe(128)
  })

  it('全量漂移护栏：channelSettingsSchemaPayload ≡ 契约扩展（逐字 deep-equal）', () => {
    const ext = settingsExt(contractJson(SNAPSHOT_PATH))
    expect(channelSettingsSchemaPayload()).toEqual(ext)
  })

  it('normalizeChannelSettings：bot_secret_ref 透传 / 超长报错 / 未知键仍拒绝', () => {
    const ok = normalizeChannelSettings('wecom', { bot_secret_ref: 'wecom-bot-secret' })
    expect(ok.bot_secret_ref).toBe('wecom-bot-secret')
    const empty = normalizeChannelSettings('wecom', { bot_secret_ref: '' })
    expect(empty.bot_secret_ref).toBe('')
    expect(() => normalizeChannelSettings('wecom', { bot_secret_ref: 'x'.repeat(129) }))
      .toThrow(ChannelSettingError)
    try {
      normalizeChannelSettings('wecom', { bot_secret_ref: 'x'.repeat(129) })
    } catch (e) {
      expect((e as Error).message).toContain('bot_secret_ref')
      expect((e as Error).message).toContain('过长')
    }
    expect(() => normalizeChannelSettings('wecom', { no_such_key: 1 }))
      .toThrow(ChannelSettingError)
  })

  it('运行期/创建期默认层均含 bot_secret_ref 空串（留空回落 secret_env）', () => {
    expect(channelDefaults('wecom').bot_secret_ref).toBe('')
    expect(channelCreationDefaults('wecom').bot_secret_ref).toBe('')
  })
})

// ---------------------------------------------------------------------------
// ALIGN-3 决策来源真值（console 不再推断）
// ---------------------------------------------------------------------------

describe('ALIGN-3 决策来源真值（decided_via=console / executed_at）', () => {
  it('DECISION_VIA_LABELS 含 console；未决策「—」；历史空 via 回落保留', () => {
    expect(DECISION_VIA_LABELS.console).toBe('Console 审批')
    expect(decisionViaLabel('console', '2026-11-30T09:00:00Z')).toBe('Console 审批')
    expect(decisionViaLabel(null, null)).toBe('—')
    // 历史数据（P3-2 前 Console 决策未落 via）：已决策 + 空 via 仍回落 Console 审批
    expect(decisionViaLabel(null, '2026-11-29T09:00:00Z')).toBe('Console 审批')
    expect(decisionViaLabel('wecom_card', '2026-11-29T09:00:00Z')).toBe('企微卡片审批')
    expect(decisionViaLabel('wecom_command', null)).toBe('企微文本指令')
  })

  it('mock 种子真值：004 via=console；003/006 executed_at 真值；未执行项 null', () => {
    const byId = Object.fromEntries(channelApprovals.map((a) => [a.id, a]))
    expect(byId['apr-wecom-004'].decided_via, 'Console 拒绝应落 decided_via=console').toBe('console')
    expect(byId['apr-wecom-003'].executed_at, '已执行项应有执行时间').toBeTruthy()
    expect(byId['apr-wecom-006'].executed_at, '已执行项应有执行时间').toBeTruthy()
    expect(byId['apr-wecom-004'].executed_at).toBeNull()
    expect(byId['apr-wecom-005'].executed_at).toBeNull()
    expect(byId['apr-wecom-001'].executed_at).toBeNull()
  })

  it('线级 approval_payload 含 executed_at（wire 键集同源）', async () => {
    const raw = (await http.get('/channels/chan-wecom/approvals')).data as Record<string, unknown>
    const items = raw.items as Record<string, unknown>[]
    expect(items.length).toBeGreaterThan(0)
    for (const item of items) {
      expect(Object.keys(item), '每个审批项 wire 应含 executed_at').toContain('executed_at')
    }
    const byId = Object.fromEntries(items.map((a) => [a.id as string, a]))
    expect(byId['apr-wecom-003'].executed_at).toBeTruthy()
    expect(byId['apr-wecom-004'].decided_via).toBe('console')
    expect(byId['apr-wecom-004'].executed_at).toBeNull()
  })

  it('Console approve/reject 旅程：落 decided_via=console + 执行时间（真实 MSW）', async () => {
    const approve = await apiPost<any>('/channels/chan-wecom/approve', {
      approval_id: 'apr-wecom-001', approved: true, timeout_seconds: 30,
    })
    expect(approve.status).toBe('executed')
    expect(approve.approval.decided_via, 'Console 批准应落来源真值').toBe('console')
    expect(approve.approval.executed_at, '执行成功应落执行时间').toBeTruthy()
    expect(approve.approval.decided_by).toBe('admin')

    const reject = await apiPost<any>('/channels/chan-wecom/approve', {
      approval_id: 'apr-wecom-002', approved: false,
    })
    expect(reject.status).toBe('rejected')
    expect(reject.approval.decided_via, 'Console 拒绝应落来源真值').toBe('console')
    expect(reject.approval.executed_at, '拒绝不执行 → 无执行时间').toBeNull()
  })
})

// ---------------------------------------------------------------------------
// ALIGN-4 executed_at / 来源真值展示（真实 SFC）
// ---------------------------------------------------------------------------

describe('ALIGN-4 展示：执行时间 + 来源真值（列表/决策框/工作台）', () => {
  it('审批列表全状态历史：执行时间行（003/006）+ Console 来源（004）不显企微 userid', async () => {
    await mountView(ChannelApprovalsView, ADMIN_PERMS, APPROVALS_PATH)
    await chooseOption('status-filter', '全部状态')
    const ex3 = q('executed-at-apr-wecom-003')
    const ex6 = q('executed-at-apr-wecom-006')
    expect(ex3, '已执行项应展示执行时间').toBeTruthy()
    expect(ex6, '已执行项应展示执行时间').toBeTruthy()
    expect(ex3!.textContent).toContain('2026')
    expect(ex6!.textContent).toContain('2026')
    // 未执行项不渲染执行时间行
    expect(q('executed-at-apr-wecom-004')).toBeNull()
    expect(q('executed-at-apr-wecom-005')).toBeNull()
    // 来源真值：004 种子 via=console → 直接标签（不再靠 decided_at 推断）
    expect(q('via-apr-wecom-004')!.textContent!.trim()).toBe('Console 审批')
    expect(q('actor-apr-wecom-004'), 'Console 决策不展示企微 userid 伴生行').toBeNull()
    expect(q('via-apr-wecom-003')!.textContent!.trim()).toBe('企微文本指令')
    expect(q('actor-apr-wecom-003')!.textContent!.trim()).toBe('zhang.san')
  })

  it('决策框：执行时间行 + 来源真值（003 企微文本指令 / 004 Console 审批）', async () => {
    const chan = channels.find((c) => c.id === 'chan-wecom')!
    const seed003 = channelApprovals.find((a) => a.id === 'apr-wecom-003')!
    const seed004 = channelApprovals.find((a) => a.id === 'apr-wecom-004')!
    for (const [seed, via, actor, hasExecuted] of [
      [seed003, '企微文本指令', 'zhang.san', true],
      [seed004, 'Console 审批', null, false],
    ] as const) {
      host = document.createElement('div')
      document.body.appendChild(host)
      const pinia = createPinia()
      setActivePinia(pinia)
      useAuthStore().permissions = ADMIN_PERMS
      const item = fromChannelApproval(approvalOut(seed), chan)
      const dlgApp = createApp(ApprovalDecisionDialog, { item })
      dlgApp.use(pinia)
      dlgApp.use(ElementPlus, { locale: zhCn })
      for (const [name, comp] of Object.entries(ElementPlusIconsVue)) dlgApp.component(name, comp)
      dlgApp.mount(host)
      app = dlgApp
      await flush()
      expect(q('decision-via')!.textContent!.trim()).toBe(via)
      if (actor) expect(q('decision-actor')!.textContent!.trim()).toBe(actor)
      else expect(q('decision-actor')).toBeNull()
      const ex = q('decision-executed-at')
      expect(ex, '决策框应有执行时间行').toBeTruthy()
      if (hasExecuted) expect(ex!.textContent).toContain('2026')
      else expect(ex!.textContent!.trim()).toBe('—')
      dlgApp.unmount()
      app = null
      host.remove()
      document.body.innerHTML = ''
    }
  })

  it('统一工作台：来源列消费种子真值（004 Console；003/006 企微真值判别推断）', async () => {
    await mountView(ApprovalWorkbenchView, ADMIN_PERMS, '/approvals')
    await flush(20)
    // 工作台默认「待办（pending）」：历史决策（004 rejected）需切「全部状态」
    await chooseOption('inbox-status-filter', '全部状态')
    await flush(20)
    const via = q('inbox-via-apr-wecom-004')
    expect(via, '工作台应展示通道审批来源').toBeTruthy()
    expect(via!.textContent!.trim()).toBe('Console 审批')
    // R1 MINOR-2 判别力加强：003/006 为 wecom 真值行 ——「有 decided_at → Console 审批」
    // 的 legacy 推断无法产出企微标签，断言真值透传即可判别推断回归。
    expect(q('inbox-via-apr-wecom-003')?.textContent?.trim(),
      '003 应展示企微文本指令真值（推断会误标 Console 审批）').toBe('企微文本指令')
    expect(q('inbox-via-apr-wecom-006')?.textContent?.trim(),
      '006 应展示企微卡片审批真值（推断会误标 Console 审批）').toBe('企微卡片审批')
  })
})

// ---------------------------------------------------------------------------
// ALIGN-5 bot_secret_ref 配置旅程（ChannelView 真实 SFC × MSW）
// ---------------------------------------------------------------------------

/** 线级捕获 POST /channels 请求体 */
function captureChannelPosts(): { bodies: () => Record<string, unknown>[] } {
  const bodies: Record<string, unknown>[] = []
  server.events.on('request:start', ({ request }) => {
    const url = new URL(request.url)
    if (request.method === 'POST' && /\/api\/v1\/channels\/?$/.test(url.pathname)) {
      void request.clone().json().then((b) => bodies.push(b as Record<string, unknown>)).catch(() => {})
    }
  })
  return { bodies: () => bodies }
}

describe('ALIGN-5 bot_secret_ref 配置旅程（密钥库选择 + 引导 + 超长拦截）', () => {
  it('编辑 chan-wecom：bot_secret_ref 回显密钥库名 + 引导文案（回落 secret_env 兼容）', async () => {
    await mountView(ChannelView, ADMIN_PERMS, '/channels')
    const editBtn = q('edit-btn-chan-wecom')
    expect(editBtn, '通道行应有编辑入口').toBeTruthy()
    editBtn!.click()
    await flush()
    const sel = q('bot-secret-ref-select')
    expect(sel, '企微表单应有 bot_secret_ref 选择器').toBeTruthy()
    expect(sel!.textContent, '应回显种子密钥库名').toContain('wecom-bot-secret')
    const hint = q('bot-secret-ref-hint')
    expect(hint, '应有引导文案').toBeTruthy()
    expect(hint!.textContent).toContain('密钥库')
    expect(hint!.textContent).toContain('secret_env')
  })

  it('新建企微通道：从密钥库选择 → POST settings.bot_secret_ref 线级真值 + 回读', async () => {
    const posts = captureChannelPosts()
    await mountView(ChannelView, ADMIN_PERMS, '/channels')
    q('channel-create-btn')!.click()
    await flush()
    setInput(inputOf('channel-name-input'), 'wecom-align-e2e')
    await chooseOption('channel-type-select', '企业微信（wecom）')
    setInput(inputOf('channel-bot-id-input'), 'bot-align-e2e')
    // 归属 Runtime：显式选第一个具体 runtime（auto 在多 runtime 时 400）
    await chooseOptionByIndex('runtime-select', 1)
    // bot_secret_ref：下拉可见密钥库选项（值=密钥名），点选 wecom-bot-secret
    await chooseOption('bot-secret-ref-select', 'wecom-bot-secret')
    q('channel-submit-btn')!.click()
    await flush(20)
    const bodies = posts.bodies()
    expect(bodies.length, '应发出一次 POST /channels').toBe(1)
    const settings = bodies[0].settings as Record<string, unknown>
    expect(settings.bot_secret_ref, '提交应携带密钥库引用名').toBe('wecom-bot-secret')
    // 回读：GET 列表含新通道且 settings 回显
    const raw = (await http.get('/channels')).data as { items: Channel[] }
    const created = raw.items.find((c) => c.name === 'wecom-align-e2e')
    expect(created, '新通道应已创建').toBeTruthy()
    expect((created!.settings as Record<string, unknown>).bot_secret_ref).toBe('wecom-bot-secret')
  })

  it('bot_secret_ref 超长（>128）→ 字段级错误拦截提交（不发 POST）', async () => {
    const posts = captureChannelPosts()
    await mountView(ChannelView, ADMIN_PERMS, '/channels')
    q('edit-btn-chan-wecom')!.click()
    await flush()
    const longValue = 'k'.repeat(129)
    const input = q('bot-secret-ref-select')!.querySelector('input') as HTMLInputElement
    setInput(input, longValue)
    await flush()
    // allow-create：键入值成为可选项，点选后提交
    const items = [...document.querySelectorAll('.el-select-dropdown__item')] as HTMLElement[]
    const created = items.find((el) => el.textContent?.trim() === longValue)
    expect(created, 'allow-create 应产生键入值选项').toBeTruthy()
    created!.click()
    await flush()
    q('channel-submit-btn')!.click()
    await flush(20)
    // EP 2.14.8 错误展示经 refDebounced(validateState, 100) —— 需真实等待 >100ms
    await new Promise((r) => setTimeout(r, 160))
    expect(posts.bodies().length, '超长应被前端拦截，不发 POST').toBe(0)
    // R1 MINOR-3 修净后错误仅经 el-form-item :error 渲染一次（自定义 div 已移除）
    const formItem = q('bot-secret-ref-select')!.closest('.el-form-item')!
    const err = formItem.querySelector('.el-form-item__error')
    expect(err, '应展示字段级错误').toBeTruthy()
    expect(err!.textContent).toContain('过长')
  })
})
