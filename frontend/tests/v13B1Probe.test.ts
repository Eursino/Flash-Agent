// @vitest-environment jsdom
/**
 * B1 探针（临时）：privileged 二次确认取消后，主「确认发布」按钮是否恢复可用。
 * 真实 SFC 挂载 + API spy + ElMessageBox spy，模拟真实用户取消路径。
 */
import { afterEach, describe, expect, it, vi } from 'vitest'
import { createApp, nextTick, type App } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { createRouter, createMemoryHistory, type Router } from 'vue-router'
import ElementPlus, { ElMessageBox } from 'element-plus'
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
  return { items, total: items.length, page: 1, page_size: 100, request_id: 'req-b1probe' }
}

let app: App<Element> | null = null
let host: HTMLDivElement
let router: Router

async function flush(): Promise<void> {
  for (let i = 0; i < 6; i++) {
    await nextTick()
    await new Promise((r) => setTimeout(r, 0))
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

afterEach(() => {
  app?.unmount()
  app = null
  host?.remove()
  document.body.innerHTML = ''
  vi.restoreAllMocks()
})

describe('B1 探针：privileged 取消后主按钮状态', () => {
  it('取消二次确认 → publish-confirm 应恢复可用（不 disabled/loading）', async () => {
    installCommonSpies()
    await mountView()
    const publishSpy = vi.spyOn(configApi.versions, 'publish').mockRejectedValue(
      new ApiError(409, {
        code: 'SKILL_PRIVILEGED_ACK_REQUIRED',
        message: '配置引用了 privileged 技能，需显式确认',
        details: { skills: [{ slug: 'privileged-shell', version: '1.0.0', risk_level: 'privileged' }] },
      }, 'req-b1'),
    )
    const boxSpy = vi.spyOn(ElMessageBox, 'confirm').mockRejectedValue('cancel')
    const publishRowBtn = [...host.querySelectorAll('button')].find((b) => b.textContent?.trim() === '发布')
    expect(publishRowBtn, '版本行「发布」按钮应存在').toBeTruthy()
    publishRowBtn!.click()
    await flush()
    const confirmBtn = (): HTMLButtonElement =>
      document.querySelector('[data-test="publish-confirm"]') as HTMLButtonElement
    expect(confirmBtn()).toBeTruthy()
    confirmBtn().click()
    await flush()
    expect(publishSpy).toHaveBeenCalledTimes(1)
    expect(boxSpy).toHaveBeenCalledTimes(1)
    // 取消后：对话框仍在，主按钮应可用
    const btn = confirmBtn()
    console.log('B1-PROBE disabled=', btn.disabled, 'classList=', btn.className,
      'ariaDisabled=', btn.getAttribute('aria-disabled'))
    expect(btn.disabled, '取消后主按钮不应 disabled').toBe(false)
    expect(btn.className).not.toContain('is-disabled')
    expect(btn.className).not.toContain('is-loading')
  })
})