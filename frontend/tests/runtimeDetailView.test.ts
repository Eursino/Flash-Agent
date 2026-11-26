// @vitest-environment jsdom
/**
 * R6-P3-1 Runtime 标签 UI 效果级测试（真实 SFC × Element Plus × 真实 MSW handlers）。
 * 覆盖：标签查看（回读）/ 打标（草稿→PUT→回读）/ 非法字符与超长/重复拒绝 /
 * 单标签删除（确认框）/ 点击标签跳列表 ?tag= 服务端 AND 过滤 / viewer 只读。
 * 挂载范式与 skillDetailView.test.ts 一致：createApp + 真实路由 + 真实登录。
 */
import { describe, it, expect, beforeAll, afterAll, beforeEach, afterEach, vi } from 'vitest'
import { createApp, nextTick, type App, type Component } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { createRouter, createMemoryHistory, type Router } from 'vue-router'
import ElementPlus from 'element-plus'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import * as ElementPlusIconsVue from '@element-plus/icons-vue'
import { setupServer } from 'msw/node'
import RuntimeDetailView from '@/views/RuntimeDetailView.vue'
import RuntimeListView from '@/views/RuntimeListView.vue'
import { runtimeTagsApi } from '@/api/modules/runtime-tags'
import { useAuthStore } from '@/stores/auth'
import { authHandlers } from '@/mocks/handlers/auth'
import { resourceHandlers } from '@/mocks/handlers/resources'
import { opsHandlers } from '@/mocks/handlers/ops'
import { initDb, resetRuntimeTags, DEMO_PASSWORD } from '@/mocks/db'
import type { RuntimeInfo } from '@/api/types'
import type { Page } from '@/api/types'

vi.mock('@/views/LoginView.vue', () => ({ default: { render: () => null } }))

/** jsdom 无 ResizeObserver（el-table 依赖）——最小替身 */
class ResizeObserverStub {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}
vi.stubGlobal('ResizeObserver', ResizeObserverStub)

const server = setupServer(...authHandlers, ...resourceHandlers, ...opsHandlers)

beforeAll(async () => {
  await initDb()
  server.listen({ onUnhandledRequest: 'error' })
})
afterAll(() => server.close())
beforeEach(() => resetRuntimeTags())

let app: App<Element> | null = null
let host: HTMLDivElement
let router: Router

afterEach(() => {
  app?.unmount()
  app = null
  document.body.innerHTML = ''
})

async function flush(): Promise<void> {
  await nextTick()
  await new Promise((r) => setTimeout(r, 0))
  await nextTick()
  await new Promise((r) => setTimeout(r, 0))
}

function q(sel: string): HTMLElement | null {
  return host.querySelector(sel)
}
function qa(sel: string): HTMLElement[] {
  return [...host.querySelectorAll(sel)] as HTMLElement[]
}
function text(sel: string): string {
  return q(sel)?.textContent?.trim() ?? ''
}

function setInputValue(input: HTMLInputElement, value: string): void {
  Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(input, value)
  input.dispatchEvent(new Event('input', { bubbles: true }))
}

async function click(sel: string): Promise<void> {
  const el = q(sel)
  expect(el, `元素 ${sel} 应存在`).toBeTruthy()
  el!.click()
  await flush()
}

/** 挂载真实视图：detail=true 挂详情页（/runtimes/:id），否则挂列表页（/runtimes） */
async function mountView(
  component: Component,
  path: string,
  username = 'admin',
): Promise<void> {
  const pinia = createPinia()
  setActivePinia(pinia)
  await useAuthStore().login(username, DEMO_PASSWORD)
  router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/runtimes', name: 'runtimes', component: component === RuntimeListView ? RuntimeListView : { render: () => null } },
      { path: '/runtimes/:id', name: 'runtime-detail', component: component === RuntimeDetailView ? RuntimeDetailView : { render: () => null } },
      { path: '/login', name: 'login', component: { render: () => null } },
    ],
  })
  await router.push(path)
  await router.isReady()
  host = document.createElement('div')
  document.body.appendChild(host)
  app = createApp(component)
  app.use(pinia)
  app.use(router)
  app.use(ElementPlus, { locale: zhCn })
  for (const [name, comp] of Object.entries(ElementPlusIconsVue)) {
    app.component(name, comp)
  }
  app.mount(host)
  await flush()
}

async function mountDetail(runtimeId: string, username = 'admin'): Promise<void> {
  await mountView(RuntimeDetailView, `/runtimes/${runtimeId}`, username)
}

async function clickMessageBoxButton(btnText: string): Promise<void> {
  await flush()
  const boxes = document.body.querySelectorAll('.el-message-box')
  const box = boxes[boxes.length - 1]
  expect(box, 'MessageBox 应已弹出').toBeTruthy()
  const btn = [...box.querySelectorAll('.el-message-box__btns button')].find(
    (b) => b.textContent?.trim() === btnText,
  )
  expect(btn, `MessageBox 应有「${btnText}」按钮`).toBeTruthy()
  ;(btn as HTMLButtonElement).click()
  await flush()
}

function lastMessage(): string {
  const msgs = document.body.querySelectorAll('.el-message')
  return msgs[msgs.length - 1]?.textContent ?? ''
}

/** MSW 响应跨多个宏任务：轮询等待目标消息出现（避免时序抖动） */
async function waitForMessage(substr: string): Promise<string> {
  for (let i = 0; i < 25; i++) {
    const texts = [...document.body.querySelectorAll('.el-message')].map((m) => m.textContent ?? '')
    if (texts.some((t) => t.includes(substr))) return texts.join('|')
    await flush()
  }
  throw new Error(`等待消息「${substr}」超时；现有消息：${lastMessage()}`)
}

/** 进入编辑态并输入一个草稿标签（el-input inheritAttrs:false → data-test 落在内层 input） */
async function typeDraftTag(value: string): Promise<void> {
  const input = q('input[data-test="tag-input"]') as HTMLInputElement
  expect(input, '编辑态应有标签输入框').toBeTruthy()
  setInputValue(input, value)
  await flush()
  await click('[data-test="tag-add-btn"]')
}

describe('R6-P3-1 标签查看（回读）', () => {
  it('详情页展示种子标签（GET /runtimes/{id}/tags 权威来源）+ 编辑入口', async () => {
    await mountDetail('rt-fin-01')
    expect(q('[data-test="tag-item-生产"]'), '应展示「生产」标签').toBeTruthy()
    expect(q('[data-test="tag-item-金融"]'), '应展示「金融」标签').toBeTruthy()
    expect(q('[data-test="tags-edit-btn"]'), 'admin 应有编辑入口').toBeTruthy()
  })

  it('无标签 Runtime 展示空态（不虚构）', async () => {
    await mountDetail('rt-old-01')
    expect(text('[data-test="tags-panel"]')).toContain('暂无标签')
  })

  it('viewer 只读：可见标签，无编辑入口、无删除叉', async () => {
    await mountDetail('rt-fin-01', 'viewer')
    expect(q('[data-test="tag-item-生产"]')).toBeTruthy()
    expect(q('[data-test="tags-edit-btn"]'), 'viewer 不应有编辑入口').toBeNull()
    expect(qa('[data-test="tags-panel"] .el-tag__close').length, 'viewer 不应有删除叉').toBe(0)
  })
})

describe('R6-P3-1 打标（草稿 → PUT 整体覆盖 → 回读）', () => {
  it('添加标签保存后：面板展示 + 服务端回读一致', async () => {
    await mountDetail('rt-fin-01')
    await click('[data-test="tags-edit-btn"]')
    expect(q('[data-test="draft-tag-生产"]'), '编辑态应预填现有标签').toBeTruthy()
    await typeDraftTag('灰度')
    expect(q('[data-test="draft-tag-灰度"]'), '草稿应含新标签').toBeTruthy()
    await click('[data-test="tags-save-btn"]')
    await waitForMessage('标签已保存')
    expect(q('[data-test="tag-item-灰度"]'), '保存后面板应展示新标签').toBeTruthy()
    // 服务端回读（真实 MSW 存储，非本地状态）
    const readback = await runtimeTagsApi.get('rt-fin-01')
    expect(readback.tags).toContain('灰度')
    expect(readback.tags).toContain('生产')
  })

  it('编辑态移除草稿标签后保存 = 删除（PUT 覆盖语义）', async () => {
    await mountDetail('rt-fin-01')
    await click('[data-test="tags-edit-btn"]')
    await click('[data-test="draft-tag-金融"] .el-tag__close')
    expect(q('[data-test="draft-tag-金融"]')).toBeNull()
    await click('[data-test="tags-save-btn"]')
    await waitForMessage('标签已保存')
    const readback = await runtimeTagsApi.get('rt-fin-01')
    expect(readback.tags).toEqual(['生产'])
  })

  it('取消编辑不落库', async () => {
    await mountDetail('rt-fin-01')
    await click('[data-test="tags-edit-btn"]')
    await typeDraftTag('临时标签')
    await click('[data-test="tags-cancel-btn"]')
    const readback = await runtimeTagsApi.get('rt-fin-01')
    expect(readback.tags).not.toContain('临时标签')
  })
})

describe('R6-P3-1 非法输入拒绝（写前预检镜像后端 _normalize_tags）', () => {
  it('非法字符集 bad/tag → 拒绝入草稿并展示后端同文案', async () => {
    await mountDetail('rt-fin-01')
    await click('[data-test="tags-edit-btn"]')
    await typeDraftTag('bad/tag')
    expect(text('[data-test="tag-input-error"]')).toBe('标签只能包含字母、数字、下划线、空格与 . : + -')
    expect(qa('[data-test="tags-edit"] .el-tag').length, '草稿数不变').toBe(2)
  })

  it('超 32 字符 → 拒绝', async () => {
    await mountDetail('rt-fin-01')
    await click('[data-test="tags-edit-btn"]')
    await typeDraftTag('a'.repeat(33))
    expect(text('[data-test="tag-input-error"]')).toBe('标签长度不能超过 32 个字符')
  })

  it('空标签 → 拒绝', async () => {
    await mountDetail('rt-fin-01')
    await click('[data-test="tags-edit-btn"]')
    await typeDraftTag('   ')
    expect(text('[data-test="tag-input-error"]')).toBe('标签不能为空')
  })

  it('大小写不敏感查重 → 拒绝重复', async () => {
    await mountDetail('rt-dev-01') // 种子含 dev
    await click('[data-test="tags-edit-btn"]')
    await typeDraftTag('DEV')
    expect(text('[data-test="tag-input-error"]')).toBe('标签已存在（大小写不敏感）')
  })
})

describe('R6-P3-1 单标签删除（确认框 → DELETE）', () => {
  it('点击 × → 确认删除 → 面板与服务端同步移除', async () => {
    await mountDetail('rt-fin-01')
    await click('[data-test="tag-item-金融"] .el-tag__close')
    await clickMessageBoxButton('删除')
    await waitForMessage('已删除标签')
    expect(q('[data-test="tag-item-金融"]')).toBeNull()
    expect(q('[data-test="tag-item-生产"]')).toBeTruthy()
    const readback = await runtimeTagsApi.get('rt-fin-01')
    expect(readback.tags).toEqual(['生产'])
  })
})

describe('R6-P3-1 过滤旅程：标签点击 → 列表 ?tag= 服务端 AND', () => {
  it('详情页点击标签 → 跳转 /runtimes?tag=生产', async () => {
    await mountDetail('rt-fin-01')
    await click('[data-test="tag-item-生产"]')
    expect(router.currentRoute.value.path).toBe('/runtimes')
    expect(router.currentRoute.value.query.tag).toBe('生产')
  })

  it('列表页带 ?tag=生产&tag=金融 → 仅交集 rt-fin-01/02（服务端过滤，跨页）', async () => {
    await mountView(RuntimeListView, '/runtimes?tag=生产&tag=金融')
    // 筛选芯片可见
    expect(q('[data-test="filter-tag-生产"]')).toBeTruthy()
    expect(q('[data-test="filter-tag-金融"]')).toBeTruthy()
    // setupState 直读列表数据（channelApprovalsFilter.test.ts 同范式）
    const setupState = (app as unknown as { _instance: { setupState: Record<string, unknown> } })
      ._instance.setupState
    const list = setupState.list as { data: { value: Page<RuntimeInfo> } }
    const ids = list.data.value.items.map((r) => r.id).sort()
    expect(ids).toEqual(['rt-fin-01', 'rt-fin-02'])
    expect(list.data.value.total).toBe(2)
  })

  it('列表页标签列点击 → 追加服务端筛选（query 更新 + 重拉）', async () => {
    await mountView(RuntimeListView, '/runtimes')
    await click('[data-test="row-tag-客服"]')
    expect(router.currentRoute.value.query.tag).toBe('客服')
    await flush()
    const setupState = (app as unknown as { _instance: { setupState: Record<string, unknown> } })
      ._instance.setupState
    const list = setupState.list as { data: { value: Page<RuntimeInfo> } }
    expect(list.data.value.items.map((r) => r.id)).toEqual(['rt-sup-01'])
  })
})