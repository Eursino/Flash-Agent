// @vitest-environment jsdom
/**
 * B1 探针 2（临时）：真实 ElMessageBox（不 spy）——点真实「取消」按钮 / X 关闭，
 * 观察主「确认发布」按钮状态。
 */
import { afterEach, describe, expect, it, vi } from 'vitest'
import { createApp, nextTick, type App } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { createRouter, createMemoryHistory, type Router } from 'vue-router'
import ElementPlus from 'element-plus'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import * as ElementPlusIconsVue from '@element-plus/icons-vue'
import ConfigPublishView from '@/views/ConfigPublishView.vue'
import { configApi } from '@/api/modules/config'
import { runtimesApi } from '@/api/modules/runtimes'
import { providersApi } from '@/api/modules/providers'
import { profilesApi } from '@/api/modules/profiles'
import { ApiError } from '@/api/client'
import { useAuthStore } from '@/stores/auth'
import { defaultRuntimeConfig } from '@/utils/configSchema'
import type { ConfigTemplate, ConfigVersion, Profile, ProviderPreset, Runtime, RuntimeGroup } from '@/api/types'

class ResizeObserverStub { observe(): void {} unobserve(): void {} disconnect(): void {} }
vi.stubGlobal('ResizeObserver', ResizeObserverStub)

const TS = '2026-11-29T00:00:00Z'
const VALID_BODY = defaultRuntimeConfig()
const TEMPLATES = [{
  id: 'tpl-rt1', name: 'Runtime 模板', description: '', scope_type: 'runtime', scope_id: 'rt-1',
  body: VALID_BODY, version_count: 1, created_at: TS, updated_at: TS,
} as ConfigTemplate]
const RUNTIMES = [{
  id: 'rt-1', name: 'runtime-甲', status: 'active', enrollment_status: 'enrolled', group_ids: [],
} as Runtime]
const GROUPS: RuntimeGroup[] = []
const VERSIONS = [{
  id: 'ver-1', template_id: 'tpl-rt1', version_no: 1, status: 'validated', body: VALID_BODY,
  created_at: TS, updated_at: TS,
} as ConfigVersion]
const PRESETS = [{ id: 'prov-1', name: 'Mock LLM', model_id: 'mock-small' } as ProviderPreset]
const PROFILES = [{ id: 'prof-1', name: '客服', slug: 'support' } as Profile]

function page<T>(items: T[]) {
  return { items, total: items.length, page: 1, page_size: 100, request_id: 'req-b1probe2' }
}

let app: App<Element> | null = null
let host: HTMLDivElement
let router: Router

async function flush(): Promise<void> {
  for (let i = 0; i < 10; i++) {
    await nextTick()
    await new Promise((r) => setTimeout(r, 10))
  }
  await nextTick()
}

function installCommonSpies(): void {
  vi.spyOn(configApi.templates, 'list').mockImplementation(async () => page([...TEMPLATES]))
  vi.spyOn(configApi.versions, 'list').mockImplementation(async () => page([...VERSIONS]))
  vi.spyOn(runtimesApi, 'listAll').mockResolvedValue([...RUNTIMES])
  vi.spyOn(runtimesApi.groups, 'list').mockImplementation(async () => page([...GROUPS]))
  vi.spyOn(providersApi, 'list').mockImplementation(async () => page([...PRESETS]))
  vi.spyOn(profilesApi, 'list').mockImplementation(async () => page([...PROFILES]))
}

async function mountView(): Promise<void> {
  const pinia = createPinia()
  setActivePinia(pinia)
  useAuthStore().permissions = ['configs:read', 'configs:write', 'configs:publish', 'runtimes:read', 'runtimes:operate']
  router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/config-publish', name: 'config-publish', component: { render: () => null } },
      { path: '/runtimes/:id', name: 'runtime-detail', component: { render: () => null } },
      { path: '/profiles', name: 'profiles', component: { render: () => null } },
    ],
  })
  await router.push('/config-publish')
  await router.isReady()
  host = document.createElement('div')
  document.body.appendChild(host)
  app = createApp(ConfigPublishView)
  app.use(pinia)
  app.use(router)
  app.use(ElementPlus, { locale: zhCn })
  for (const [name, comp] of Object.entries(ElementPlusIconsVue)) app.component(name, comp)
  app.mount(host)
  await flush()
}

function privilegedError(): ApiError {
  return new ApiError(409, {
    code: 'SKILL_PRIVILEGED_ACK_REQUIRED',
    message: '配置引用了 privileged 技能，需显式确认',
    details: { skills: [{ slug: 'privileged-shell', version: '1.0.0', risk_level: 'privileged' }] },
  }, 'req-b1')
}

afterEach(() => {
  app?.unmount()
  app = null
  host?.remove()
  document.body.innerHTML = ''
  vi.restoreAllMocks()
})

async function openPublishDialog(): Promise<void> {
  installCommonSpies()
  await mountView()
  vi.spyOn(configApi.versions, 'publish').mockRejectedValue(privilegedError())
  const publishRowBtn = [...host.querySelectorAll('button')].find((b) => b.textContent?.trim() === '发布')
  publishRowBtn!.click()
  await flush()
}

function confirmBtn(): HTMLButtonElement {
  return document.querySelector('[data-test="publish-confirm"]') as HTMLButtonElement
}

function msgBox(): HTMLElement | null {
  return [...document.querySelectorAll('.el-message-box')].find((b) =>
    b.textContent?.includes('privileged 技能发布确认')) ?? null
}

describe('B1 探针 2：真实 ElMessageBox 取消/关闭', () => {
  it('真实取消按钮 → 主按钮状态', async () => {
    await openPublishDialog()
    confirmBtn().click()
    await flush()
    const box = msgBox()
    expect(box, 'privileged 确认框应出现').toBeTruthy()
    const cancelBtn = [...box!.querySelectorAll('button')].find((b) => b.textContent?.includes('取消'))
    expect(cancelBtn).toBeTruthy()
    cancelBtn!.click()
    await flush()
    const btn = confirmBtn()
    console.log('B1-PROBE2 cancel: disabled=', btn.disabled, 'class=', btn.className)
    expect(btn.disabled, '真实取消后主按钮不应 disabled').toBe(false)
    expect(btn.className).not.toContain('is-loading')
  })

  it('真实 X 关闭 → 主按钮状态', async () => {
    await openPublishDialog()
    confirmBtn().click()
    await flush()
    const box = msgBox()
    expect(box).toBeTruthy()
    const closeBtn = box!.querySelector('.el-message-box__headerbtn') as HTMLElement
    expect(closeBtn, 'X 关闭按钮应存在').toBeTruthy()
    closeBtn.click()
    await flush()
    const btn = confirmBtn()
    console.log('B1-PROBE2 close: disabled=', btn.disabled, 'class=', btn.className)
    expect(btn.disabled, 'X 关闭后主按钮不应 disabled').toBe(false)
    expect(btn.className).not.toContain('is-loading')
  })
})