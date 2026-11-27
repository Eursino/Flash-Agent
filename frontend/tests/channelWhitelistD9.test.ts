// @vitest-environment jsdom
/**
 * v1.1.1 D9（t_606b3823）证伪回归：通道用户白名单「留空=允许所有人」。
 *
 * 人类裁决 2026-11-27 覆盖 AUD-004/需求 §6.4 的 fail-closed 默认：
 *   allowed_users 留空 = 允许所有人入站；一旦添加用户 = 仅白名单内用户可访问。
 *   高危审批 approvers 限制不受影响（F3，不在本卡）。
 *
 * 证伪目标（基线 25b96e8 上 RED —— 旧语义文案/契约镜像仍在）：
 *   ① settings-schema 契约（真实 MSW × 真实 client）与 channelContract 镜像的
 *      allowed_users.description 仍为「留空 = 未配置（fail-closed）拒绝全部入站」；
 *   ② ChannelView 页面描述 / 编辑表单提示 / 列表 tooltip 仍展示「拒绝全部入站」误导文案。
 * 回归守卫（基线即 GREEN —— 写端行为本就正确，仅文案误导，防修复引入回归）：
 *   ③ 写端无必填校验：显式空列表被接受并落库 []（UI 编辑清空 / API 创建）；
 *   ④ 非空白名单展示与契约形状约束（default [] / max_items 500）不变。
 *
 * 挂载范式与 runtimeDetailView.test.ts 一致：createApp + 真实路由 + 真实登录 + 真实 MSW。
 */
import { describe, it, expect, beforeAll, afterAll, beforeEach, afterEach, vi } from 'vitest'
import { createApp, nextTick, type App } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { createRouter, createMemoryHistory, type Router } from 'vue-router'
import ElementPlus from 'element-plus'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import * as ElementPlusIconsVue from '@element-plus/icons-vue'
import { setupServer } from 'msw/node'
import ChannelView from '@/views/ChannelView.vue'
import { channelsApi } from '@/api/modules/channels'
import { apiGet } from '@/api/client'
import { useAuthStore } from '@/stores/auth'
import { authHandlers } from '@/mocks/handlers/auth'
import { resourceHandlers } from '@/mocks/handlers/resources'
import { configHandlers } from '@/mocks/handlers/config'
import { opsHandlers } from '@/mocks/handlers/ops'
import { adminHandlers } from '@/mocks/handlers/admin'
import { deviceHandlers } from '@/mocks/handlers/device'
import { channels, DEMO_PASSWORD, initDb } from '@/mocks/db'
import { CHANNEL_SETTINGS_CONTRACT } from '@/utils/channelContract'
import { validateChannelForm } from '@/utils/validation'
import type { Channel } from '@/api/types'

vi.mock('@/views/LoginView.vue', () => ({ default: { render: () => null } }))

/** jsdom 无 ResizeObserver（el-table 依赖）——最小替身 */
class ResizeObserverStub {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}
vi.stubGlobal('ResizeObserver', ResizeObserverStub)

const server = setupServer(
  ...authHandlers,
  ...resourceHandlers,
  ...configHandlers,
  ...opsHandlers,
  ...adminHandlers,
  ...deviceHandlers,
)

/** 种子通道深快照：创建/编辑会原地修改，用例间必须还原 */
let channelsSnapshot: Channel[] = []

beforeAll(async () => {
  await initDb()
  server.listen({ onUnhandledRequest: 'error' })
})
afterAll(() => server.close())
beforeEach(() => {
  channelsSnapshot = JSON.parse(JSON.stringify(channels)) as Channel[]
})
afterEach(() => {
  app?.unmount()
  app = null
  document.body.innerHTML = ''
  channels.splice(0, channels.length, ...JSON.parse(JSON.stringify(channelsSnapshot)))
})

let app: App<Element> | null = null
let host: HTMLDivElement
let router: Router

async function flush(): Promise<void> {
  await nextTick()
  await new Promise((r) => setTimeout(r, 0))
  await nextTick()
  await new Promise((r) => setTimeout(r, 0))
}

/** 轮询等待条件成立（MSW 响应跨多个宏任务，避免时序抖动） */
async function waitFor(cond: () => boolean, what: string, tries = 40): Promise<void> {
  for (let i = 0; i < tries; i++) {
    if (cond()) return
    await flush()
  }
  throw new Error(`等待「${what}」超时`)
}

/** 挂载真实 ChannelView（真实登录 admin） */
async function mountChannels(): Promise<void> {
  const pinia = createPinia()
  setActivePinia(pinia)
  await useAuthStore().login('admin', DEMO_PASSWORD)
  router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/channels', name: 'channels', component: ChannelView },
      { path: '/login', name: 'login', component: { render: () => null } },
    ],
  })
  await router.push('/channels')
  await router.isReady()
  host = document.createElement('div')
  document.body.appendChild(host)
  app = createApp(ChannelView)
  app.use(pinia)
  app.use(router)
  app.use(ElementPlus, { locale: zhCn })
  for (const [name, comp] of Object.entries(ElementPlusIconsVue)) {
    app.component(name, comp)
  }
  app.mount(host)
  await waitFor(() => host.querySelectorAll('.el-table__row').length >= 3, '通道列表 3 行种子加载')
}

/** 按名称定位表格行 */
function rowOf(name: string): HTMLTableRowElement {
  const rows = [...host.querySelectorAll('.el-table__row')] as HTMLTableRowElement[]
  const row = rows.find((r) => r.textContent?.includes(name))
  expect(row, `应存在通道行「${name}」`).toBeTruthy()
  return row!
}

/** 行内白名单 tooltip 的 content（沿组件父链取 el-tooltip props；兜底 hover 读 popper） */
async function whitelistTooltip(row: HTMLTableRowElement): Promise<string> {
  const span = [...row.querySelectorAll('span')].find((s) => /个身份\s*$/.test(s.textContent ?? ''))
  expect(span, '行内应有「N 个身份」白名单展示').toBeTruthy()
  let comp = (span as unknown as { __vueParentComponent?: { props?: Record<string, unknown>; parent?: unknown } })
    .__vueParentComponent
  for (let i = 0; comp && i < 20; i++) {
    const content = comp.props?.content
    if (typeof content === 'string' && content.includes('用户：')) return content
    comp = comp.parent as typeof comp
  }
  // 兜底：hover 触发 popper 渲染后读文本
  span!.dispatchEvent(new MouseEvent('mouseenter', { bubbles: true }))
  await flush()
  const poppers = [...document.body.querySelectorAll('.el-popper')]
  const hit = poppers.find((p) => p.textContent?.includes('用户：'))
  expect(hit, 'tooltip popper 应渲染').toBeTruthy()
  return hit!.textContent ?? ''
}

/** 打开指定通道的编辑对话框，返回白名单文本域 */
async function openEdit(name: string): Promise<HTMLTextAreaElement> {
  const row = rowOf(name)
  const editBtn = [...row.querySelectorAll('button')].find((b) => b.textContent?.trim() === '编辑')
  expect(editBtn, '行内应有编辑按钮').toBeTruthy()
  editBtn!.click()
  await flush()
  return waitForEl(
    () => document.body.querySelector<HTMLTextAreaElement>('textarea[placeholder="每行一个用户 ID，如 zhang.san"]'),
    '编辑对话框白名单文本域',
  )
}

/** 等待编辑对话框出现（waitFor 的 null 轮询变体） */
async function waitForEl<T>(fn: () => T | null, what: string, tries = 40): Promise<T> {
  for (let i = 0; i < tries; i++) {
    const el = fn()
    if (el) return el
    await flush()
  }
  throw new Error(`等待「${what}」超时`)
}

function setTextarea(ta: HTMLTextAreaElement, value: string): void {
  Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(ta, value)
  ta.dispatchEvent(new Event('input', { bubbles: true }))
}

/** 点击对话框「保存」并等待成功消息 */
async function saveDialog(successText: string): Promise<void> {
  const dialog = await waitForEl(
    () => [...document.body.querySelectorAll('.el-dialog')].find((d) => d.textContent?.includes('用户白名单')) ?? null,
    '通道编辑对话框',
  )
  const saveBtn = [...dialog.querySelectorAll('button')].find((b) => b.textContent?.trim() === '保存')
  expect(saveBtn, '对话框应有保存按钮').toBeTruthy()
  saveBtn!.click()
  await waitFor(
    () => [...document.body.querySelectorAll('.el-message')].some((m) => m.textContent?.includes(successText)),
    `成功消息「${successText}」`,
  )
}

const NEW_SEMANTICS = '留空=允许所有人；添加用户=仅白名单内用户可访问'
const OLD_MISLEADING = ['拒绝全部入站', '通道未配置允许用户', '生产必须显式配置', '未配置（fail-closed）']
/**
 * 集成对齐（t_dd9adf08）：契约 description 以后端 main 227ea8a 权威 openapi.json 逐字为准
 * （「留空 = 不限制用户（允许所有人入站）」/「仅白名单内用户」可触发），与 ChannelView UI
 * 文案（NEW_SEMANTICS）措辞不同但语义一致。权威描述以否定语境引用旧回执文案
 * （「不再回执『通道未配置允许用户』」），故契约层零残留检查剔除该项；UI 层仍全量检查。
 */
const CONTRACT_NEW_MARKERS = ['留空 = 不限制用户（允许所有人入站）', '仅白名单内用户']
const OLD_MISLEADING_CONTRACT = OLD_MISLEADING.filter((s) => s !== '通道未配置允许用户')

// ---------------------------------------------------------------------------
// A. 契约 / MSW 镜像（证伪①：description 语义）
// ---------------------------------------------------------------------------
describe('A. D9 契约语义：settings-schema allowed_users 留空=允许所有人', () => {
  it('① 真实 MSW × 真实 client：wecom/web/other description 均为新语义，旧 fail-closed 文案清零', async () => {
    setActivePinia(createPinia())
    await useAuthStore().login('admin', DEMO_PASSWORD)
    const payload = await apiGet<Record<string, any>>('/channels/settings-schema')
    for (const t of ['wecom', 'web', 'other']) {
      const spec = payload.channel_types[t].keys.allowed_users
      for (const marker of CONTRACT_NEW_MARKERS) {
        expect(spec.description, `${t} allowed_users description`).toContain(marker)
      }
      for (const old of OLD_MISLEADING_CONTRACT) {
        expect(spec.description, `${t} 不应再含旧误导文案「${old}」`).not.toContain(old)
      }
      // 形状约束不变（D9 只改语义，不改 schema）
      expect(payload.channel_types[t].defaults.allowed_users).toEqual([])
      expect(spec.max_items).toBe(500)
      expect(spec.schema.maxItems).toBe(500)
    }
    // cli 无白名单键（不受 D9 影响）
    expect(payload.channel_types.cli.keys.allowed_users).toBeUndefined()
  })

  it('① 镜像单元：CHANNEL_SETTINGS_CONTRACT description 与 MSW 同源新语义', () => {
    for (const t of ['wecom', 'web', 'other'] as const) {
      const desc = CHANNEL_SETTINGS_CONTRACT[t].allowed_users.description
      for (const marker of CONTRACT_NEW_MARKERS) expect(desc).toContain(marker)
      for (const old of OLD_MISLEADING_CONTRACT) expect(desc).not.toContain(old)
    }
  })
})

// ---------------------------------------------------------------------------
// B. UI 文案（证伪②：页面描述 / 表单提示 / 列表 tooltip）
// ---------------------------------------------------------------------------
describe('B. D9 UI 提示：留空=允许所有人；添加用户=仅白名单', () => {
  it('② 页面描述含新语义，不再出现「拒绝全部入站」误导', async () => {
    await mountChannels()
    const desc = host.querySelector('.fa-page-desc')
    expect(desc, '页面描述应存在').toBeTruthy()
    expect(desc!.textContent).toContain('留空=允许所有人')
    expect(desc!.textContent).toContain('仅白名单内用户可访问')
    for (const old of OLD_MISLEADING) expect(desc!.textContent).not.toContain(old)
  })

  it('② 编辑表单提示逐字：留空=允许所有人；添加用户=仅白名单内用户可访问', async () => {
    await mountChannels()
    await openEdit('企微财务机器人')
    const hint = await waitForEl(
      () => document.body.querySelector('[data-test="allowed-users-hint"]'),
      '白名单提示（data-test=allowed-users-hint）',
    )
    expect(hint.textContent).toContain(NEW_SEMANTICS)
    for (const old of OLD_MISLEADING) {
      expect(hint.textContent, `提示不应再含「${old}」`).not.toContain(old)
    }
  })

  it('② 列表 tooltip：空白名单通道展示「用户：允许所有人」（chan-wecom-offline）', async () => {
    await mountChannels()
    const content = await whitelistTooltip(rowOf('企微客服机器人'))
    expect(content).toBe('用户：允许所有人；群：不限制')
  })

  it('④ 非空白名单 tooltip 不变（守卫：zhang.san/li.si + finance-group-01）', async () => {
    await mountChannels()
    const content = await whitelistTooltip(rowOf('企微财务机器人'))
    expect(content).toBe('用户：zhang.san, li.si；群：finance-group-01')
  })
})

// ---------------------------------------------------------------------------
// C. 写端无必填校验（回归守卫③：空列表被接受并落库 []）
// ---------------------------------------------------------------------------
describe('C. D9 写端：空白名单无必填校验，显式 [] 落库', () => {
  it('③ UI 编辑清空白名单：保存成功、PATCH 落库 []、tooltip 转「允许所有人」', async () => {
    await mountChannels()
    const ta = await openEdit('企微财务机器人')
    expect(ta.value, '回填应含种子白名单').toContain('zhang.san')
    setTextarea(ta, '')
    await flush()
    await saveDialog('Channel 已更新')
    // 落库读回：显式空列表原样持久化（不注入默认值、不报必填）
    const saved = await channelsApi.get('chan-wecom')
    expect(saved.settings.allowed_users).toEqual([])
    // 列表刷新后 tooltip 语义同步
    await waitFor(() => {
      const rows = [...host.querySelectorAll('.el-table__row')]
      return rows.some((r) => r.textContent?.includes('企微财务机器人') && r.textContent?.includes('1 个身份'))
    }, '列表刷新（白名单清空后仅剩 1 个群身份）')
    const content = await whitelistTooltip(rowOf('企微财务机器人'))
    expect(content).toBe('用户：允许所有人；群：finance-group-01')
  })

  it('③ API 创建空白名单：MSW 镜像后端新语义，接受并落库 []', async () => {
    setActivePinia(createPinia())
    await useAuthStore().login('admin', DEMO_PASSWORD)
    const created = await channelsApi.create({
      name: 'D9 空白名单通道',
      channel_type: 'wecom',
      settings: { bot_id: 'd9-bot-empty-wl', allowed_users: [] },
      secret_ref_id: null,
      runtime_id: 'rt-fin-01',
    })
    expect(created.settings.allowed_users).toEqual([])
    const readback = await channelsApi.get(created.id)
    expect(readback.settings.allowed_users).toEqual([])
  })

  it('③ 单元：validateChannelForm 空白名单/未提交白名单均无必填错误', () => {
    expect(validateChannelForm('c', { bot_id: 'b', allowed_users: [] })).toEqual({})
    expect(validateChannelForm('c', { bot_id: 'b' })).toEqual({})
    // 非空仍走条目形状校验（语义收紧不影响形状约束）
    expect(validateChannelForm('c', { bot_id: 'b', allowed_users: [''] }).allowed_users).toBeTruthy()
  })
})