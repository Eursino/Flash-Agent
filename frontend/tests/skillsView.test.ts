// @vitest-environment jsdom
/**
 * W2-5 技能库列表视图效果级测试（真实 SFC × Element Plus × 真实 MSW handlers）。
 * 覆盖：列表计算字段渲染、搜索/状态筛选、新建（slug 校验+成功跳详情）、
 * 删除守卫 409 友好提示（SKILL_IN_USE / SKILL_PUBLISHED_IMMUTABLE 逐字+引用方明细）、
 * 删除成功、取消不发请求、viewer 只读。
 * 挂载范式与 secretsViewReferrers.test.ts 一致：createApp + 真实路由 + 真实登录。
 */
import { describe, it, expect, beforeAll, afterAll, beforeEach, afterEach, vi } from 'vitest'
import { createApp, nextTick, type App } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { createRouter, createMemoryHistory, type Router } from 'vue-router'
import ElementPlus from 'element-plus'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import * as ElementPlusIconsVue from '@element-plus/icons-vue'
import { setupServer } from 'msw/node'
import SkillsView from '@/views/SkillsView.vue'
import { skillsApi } from '@/api/modules/skills'
import { useAuthStore } from '@/stores/auth'
import { authHandlers } from '@/mocks/handlers/auth'
import { skillHandlers } from '@/mocks/handlers/skills'
import { initDb, DEMO_PASSWORD } from '@/mocks/db'
import { initSkillDb, resetSkillDb } from '@/mocks/skillDb'

vi.mock('@/views/LoginView.vue', () => ({ default: { render: () => null } }))

/** jsdom 无 ResizeObserver（el-table 依赖）——最小替身 */
class ResizeObserverStub {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}
vi.stubGlobal('ResizeObserver', ResizeObserverStub)

const server = setupServer(...authHandlers, ...skillHandlers)

beforeAll(async () => {
  await initDb()
  server.listen({ onUnhandledRequest: 'error' })
})
afterAll(() => server.close())

beforeEach(async () => {
  resetSkillDb()
  await initSkillDb()
})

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
function nameCount(): number {
  return qa('[data-test^="skill-name-"]').length
}

function setInputValue(input: HTMLInputElement | HTMLTextAreaElement, value: string): void {
  const proto = input instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype
  Object.getOwnPropertyDescriptor(proto, 'value')!.set!.call(input, value)
  input.dispatchEvent(new Event('input', { bubbles: true }))
}

async function click(sel: string): Promise<void> {
  const el = q(sel)
  expect(el, `元素 ${sel} 应存在`).toBeTruthy()
  el!.click()
  await flush()
}

async function mountView(username = 'admin'): Promise<void> {
  const pinia = createPinia()
  setActivePinia(pinia)
  // 真实登录：服务端会话 + store 权限同源（viewer 无 profiles:write）
  await useAuthStore().login(username, DEMO_PASSWORD)
  router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/skills', name: 'skills', component: { render: () => null } },
      { path: '/skills/:id', name: 'skill-detail', component: { render: () => null } },
    ],
  })
  await router.push('/skills')
  await router.isReady()
  host = document.createElement('div')
  document.body.appendChild(host)
  app = createApp(SkillsView)
  app.use(pinia)
  app.use(router)
  app.use(ElementPlus, { locale: zhCn })
  for (const [name, component] of Object.entries(ElementPlusIconsVue)) {
    app.component(name, component)
  }
  app.mount(host)
  await flush()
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

describe('SkillsView —— 列表渲染与筛选', () => {
  it('4 个种子技能；最新/最新已发布/被引用计数列如实渲染', async () => {
    await mountView()
    expect(nameCount()).toBe(4)
    expect(text('[data-test="skill-latest-skill-invoice"]')).toBe('v2')
    expect(text('[data-test="skill-published-skill-invoice"]')).toBe('v1')
    expect(text('[data-test="skill-binding-count-skill-invoice"]')).toBe('1')
    // report 只有草稿：最新已发布为空占位
    expect(text('[data-test="skill-latest-skill-report"]')).toBe('v1')
    expect(text('[data-test="skill-published-skill-report"]')).toBe('—')
    expect(text('[data-test="skill-binding-count-skill-report"]')).toBe('0')
    expect(text('[data-test="skill-name-skill-legacy"]')).toBe('legacy-helper')
  })

  it('搜索命中 name/display_name/description；状态筛选 archived 只剩 legacy', async () => {
    await mountView()
    // el-input inheritAttrs=false：data-test 落在内部 <input> 本身
    setInputValue(q('[data-test="skill-search-input"]') as HTMLInputElement, '发票')
    await click('[data-test="skill-search-btn"]')
    expect(nameCount()).toBe(1)
    expect(q('[data-test="skill-name-skill-invoice"]')).toBeTruthy()

    // el-select 下拉在 jsdom 下不稳：置 v-model 并触发同一 change 处理器（等效用户选择）
    const setup = (app as unknown as {
      _instance: { setupState: { keyword: string; statusFilter: string; applyFilter: () => void } }
    })._instance.setupState
    setup.keyword = ''
    setup.statusFilter = 'archived'
    setup.applyFilter()
    await flush()
    expect(nameCount()).toBe(1)
    expect(q('[data-test="skill-name-skill-legacy"]')).toBeTruthy()
  })
})

describe('SkillsView —— 新建技能', () => {
  it('slug 非法阻断提交；合法创建成功后跳转详情路由', async () => {
    await mountView()
    await click('[data-test="skill-create-btn"]')
    expect(q('[data-test="skill-create-dialog"]')).toBeTruthy()

    const nameInput = q('[data-test="skill-create-name"]') as HTMLInputElement
    setInputValue(nameInput, 'Bad_Slug')
    await flush()
    expect((q('[data-test="skill-create-submit"]') as HTMLButtonElement).disabled).toBe(true)
    expect(text('.field-error')).toContain('slug')
    // W2-fe-fix M4：提示文案与 SKILL_NAME_PATTERN 一致（下划线合法、2-63 位、仅首字符约束）
    expect(text('.field-error')).toBe('slug 需小写字母/数字/下划线/连字符，2-63 位，首字符为字母或数字')

    setInputValue(nameInput, 'my-new-skill')
    setInputValue(q('[data-test="skill-create-display-name"]') as HTMLInputElement, '我的新技能')
    await flush()
    await click('[data-test="skill-create-submit"]')
    expect(router.currentRoute.value.name).toBe('skill-detail')
    expect(String(router.currentRoute.value.params.id)).toMatch(/^skill-/)
    expect(lastMessage()).toContain('已创建')
  })
})

describe('SkillsView —— 删除守卫（409 友好提示含引用方）', () => {
  it('SKILL_IN_USE：后端 message 逐字 + Profile 挂载/技能依赖明细，技能未被删除', async () => {
    await mountView()
    await click('[data-test="skill-delete-skill-invoice"]')
    await clickMessageBoxButton('删除')

    expect(q('[data-test="skill-ref-block-dialog"]')).toBeTruthy()
    expect(text('[data-test="ref-block-message"]')).toBe('技能仍被 Profile 挂载或被其他技能依赖，禁止删除')
    const profiles = q('[data-test="ref-block-profiles"]')!
    expect(profiles.querySelectorAll('.el-table__row')).toHaveLength(1)
    expect(profiles.textContent).toContain('跟随最新发布')
    const deps = q('[data-test="ref-block-dependencies"]')!
    expect(deps.textContent).toContain('ticket-triage')
    expect(deps.textContent).toContain('>=:1')
    // 关闭提示后技能仍在列表（绝不宣称可安全删除）
    await click('[data-test="skill-ref-block-dialog"] .el-dialog__footer button')
    expect(q('[data-test="skill-name-skill-invoice"]')).toBeTruthy()
    expect(nameCount()).toBe(4)
  })

  it('SKILL_PUBLISHED_IMMUTABLE：已发布版本清单 + 下架替代路径提示', async () => {
    await mountView()
    await click('[data-test="skill-delete-skill-legacy"]')
    await clickMessageBoxButton('删除')

    const dialog = q('[data-test="skill-ref-block-dialog"]')!
    expect(dialog).toBeTruthy()
    const msg = text('[data-test="ref-block-message"]')
    expect(msg).toContain('历史不可物理删除')
    expect(msg).toContain('PATCH status=archived / revoked')
    expect(dialog.textContent).toContain('已发布版本（发布后不可删除）')
    expect(dialog.textContent).toContain('v1')
    expect(q('[data-test="skill-name-skill-legacy"]')).toBeTruthy()
  })

  it('仅草稿且无引用的技能可物理删除；取消确认不发 DELETE', async () => {
    await mountView()
    const removeSpy = vi.spyOn(skillsApi, 'remove')

    // 取消：不产生请求
    await click('[data-test="skill-delete-skill-report"]')
    await clickMessageBoxButton('取消')
    expect(removeSpy).not.toHaveBeenCalled()
    expect(nameCount()).toBe(4)

    // 确认：真实删除成功
    await click('[data-test="skill-delete-skill-report"]')
    await clickMessageBoxButton('删除')
    expect(removeSpy).toHaveBeenCalledTimes(1)
    expect(lastMessage()).toContain('已删除')
    expect(q('[data-test="skill-name-skill-report"]')).toBeNull()
    expect(nameCount()).toBe(3)
    removeSpy.mockRestore()
  })
})

describe('SkillsView —— 权限口径', () => {
  it('viewer 可读列表，但无新建/编辑/删除入口', async () => {
    await mountView('viewer')
    expect(nameCount()).toBe(4)
    expect(q('[data-test="skill-create-btn"]')).toBeNull()
    expect(q('[data-test="skill-edit-skill-invoice"]')).toBeNull()
    expect(q('[data-test="skill-delete-skill-invoice"]')).toBeNull()
    expect(q('[data-test="skill-detail-skill-invoice"]')).toBeTruthy()
  })
})
