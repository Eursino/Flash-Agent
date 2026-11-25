// @vitest-environment jsdom
/**
 * W2-fe-fix-R1（t_1481f7bb）MAJOR-1 回归：SKILL-006 挂载面板行内技能名一键跳转 Skill 详情页。
 *
 * R1 缺陷（code_review_report_v11_w2_fe_r1.md §4 MAJOR-1）：ProfileEditorView 挂载表格
 * 「技能」列仅 <strong> 文本，无 router 跳转 —— 需求 SKILL-006「点击技能名进入 Skill 编辑页」缺失。
 *
 * 修复后行为（真实 SFC × Element Plus × 真实 MSW handlers × 真实 api client × 真实登录）：
 *  J1. 挂载行技能名为可点链接（a[href="/skills/<skill_id>"]），data-test=mount-detail-<skill_id>；
 *  J2. 点击 → SPA 路由跳转，pathname == /skills/<skill_id>（不整页刷新）；
 *  J3. 行级/对话框测试钩子（INFO-1 一并补齐）：mount-row-<id> 行类名、mount-dialog。
 */
import { createApp, nextTick, type App } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { createRouter, createMemoryHistory, type Router } from 'vue-router'
import ElementPlus from 'element-plus'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import * as ElementPlusIconsVue from '@element-plus/icons-vue'
import { describe, it, expect, beforeAll, afterAll, beforeEach, afterEach, vi } from 'vitest'
import { setupServer } from 'msw/node'
import ProfileEditorView from '@/views/ProfileEditorView.vue'
import { apiPost } from '@/api/client'
import { useAuthStore } from '@/stores/auth'
import { authHandlers } from '@/mocks/handlers/auth'
import { resourceHandlers } from '@/mocks/handlers/resources'
import { skillHandlers, initSkillDb } from '@/mocks/handlers/skills'
import { resetSkillDb } from '@/mocks/skillDb'
import { DEMO_PASSWORD, initDb } from '@/mocks/db'

vi.mock('@/views/LoginView.vue', () => ({ default: { render: () => null } }))
vi.stubGlobal('matchMedia', vi.fn().mockImplementation((query: string) => ({
  matches: false, media: query, onchange: null,
  addListener: vi.fn(), removeListener: vi.fn(),
  addEventListener: vi.fn(), removeEventListener: vi.fn(), dispatchEvent: vi.fn(),
})))
class ResizeObserverStub {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}
vi.stubGlobal('ResizeObserver', ResizeObserverStub)

const server = setupServer(...authHandlers, ...resourceHandlers, ...skillHandlers)

let app: App<Element> | null = null
let host: HTMLDivElement
let router: Router

async function flush(): Promise<void> {
  for (let i = 0; i < 3; i++) {
    await nextTick()
    await new Promise((r) => setTimeout(r, 0))
  }
  await nextTick()
}

/** MSW 响应跨多个宏任务：轮询等待断言成立（避免时序抖动） */
async function waitFor(check: () => boolean, label: string): Promise<void> {
  for (let i = 0; i < 40; i++) {
    if (check()) return
    await flush()
  }
  expect(check(), `等待超时：${label}`).toBe(true)
}

function q(selector: string): Element | null {
  return document.body.querySelector(selector)
}

async function mountView(): Promise<void> {
  const pinia = createPinia()
  setActivePinia(pinia)
  useAuthStore().permissions = ['profiles:read', 'profiles:write']
  router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/profiles', name: 'profiles', component: { render: () => null } },
      { path: '/skills/:id', name: 'skill-detail', component: { render: () => null } },
    ],
  })
  await router.push('/profiles')
  await router.isReady()
  host = document.createElement('div')
  document.body.appendChild(host)
  app = createApp(ProfileEditorView)
  app.use(pinia)
  app.use(router)
  app.use(ElementPlus, { locale: zhCn })
  for (const [name, component] of Object.entries(ElementPlusIconsVue)) {
    app.component(name, component)
  }
  app.mount(host)
  await flush()
}

/** 切到「Skill（绑定技能）」页签并等待 prof-finance 的挂载行渲染 */
async function openSkillTab(): Promise<void> {
  // el-select 下拉 jsdom 下不稳：置 v-model 触发同一 watch（与 skillsView 既有口径一致）
  const setup = (app as unknown as {
    _instance: { setupState: { selectedProfileId: string | null } }
  })._instance.setupState
  setup.selectedProfileId = 'prof-finance'
  await flush()
  const radio = [...document.body.querySelectorAll('.el-radio-button')]
    .find((el) => el.textContent?.includes('Skill（绑定技能）'))
  expect(radio, '应有「Skill（绑定技能）」页签').toBeTruthy()
  ;(radio as HTMLElement).click()
  await waitFor(() => q('[data-test="mount-detail-skill-invoice"]') !== null, '挂载行技能名链接渲染')
}

beforeAll(async () => {
  server.listen({ onUnhandledRequest: 'error' })
  initDb()
  await initSkillDb()
  await apiPost('/auth/login', { username: 'admin', password: DEMO_PASSWORD })
})
afterAll(() => server.close())
beforeEach(async () => {
  server.resetHandlers()
  resetSkillDb()
  await initSkillDb()
})
afterEach(() => {
  app?.unmount()
  app = null
  host?.remove()
  document.body.innerHTML = ''
  vi.restoreAllMocks()
})

describe('ProfileEditorView —— MAJOR-1 挂载面板技能名跳转（SKILL-006）', () => {
  it('J1/J2：技能名为 a[href=/skills/<id>] 链接，点击 → pathname==/skills/skill-invoice', async () => {
    await mountView()
    await openSkillTab()

    const link = q('[data-test="mount-detail-skill-invoice"]') as HTMLAnchorElement
    expect(link, 'data-test=mount-detail-skill-invoice 应存在').toBeTruthy()
    expect(link.tagName).toBe('A')
    expect(link.getAttribute('href')).toBe('/skills/skill-invoice')
    expect(link.textContent).toContain('发票')
    expect(router.currentRoute.value.path).toBe('/profiles')

    link.click()
    await waitFor(() => router.currentRoute.value.path === '/skills/skill-invoice', '路由跳转完成')
    expect(router.currentRoute.value.path).toBe('/skills/skill-invoice')
    expect(String(router.currentRoute.value.params.id)).toBe('skill-invoice')
  })

  it('J3：行级钩子 mount-row-<id> 与挂载对话框钩子 mount-dialog 存在（INFO-1）', async () => {
    await mountView()
    await openSkillTab()
    expect(q('.mount-row-skill-invoice'), '挂载行应有 mount-row-<skill_id> 类名钩子').toBeTruthy()

    const mountBtn = [...document.body.querySelectorAll('button')]
      .find((b) => b.textContent?.includes('挂载技能'))
    expect(mountBtn, '应有「挂载技能」按钮').toBeTruthy()
    ;(mountBtn as HTMLButtonElement).click()
    await waitFor(() => q('[data-test="mount-dialog"]') !== null, '挂载对话框打开')
    expect(q('[data-test="mount-dialog"]')).toBeTruthy()
  })
})