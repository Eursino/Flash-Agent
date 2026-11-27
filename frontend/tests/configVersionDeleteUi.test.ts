// @vitest-environment jsdom
/**
 * D10（v1.1.2）视图级证伪用例：配置版本删除入口 + 当前生效版本标识。
 *
 * 范式 ≡ configPublishDef017.test.ts（真实 SFC × Element Plus 挂载 + API spy 替身）：
 *  A. 删除入口：可删态（draft/validated/retired）显示可用删除按钮；受保护态置灰；
 *     二次确认取消不调用 / 确认才调用 DELETE；成功刷新列表；
 *     409 VERSION_DELETE_PROTECTED → 弹窗如实展示后端 blockers/guidance（含 Runtime 引用清单）。
 *  B. 生效标识（解「多版本中哪个真正在跑」困惑）：
 *     版本列表仅 Runtime applied_version_id 真正引用的版本标「生效中」（生命周期态 ≠ 实时生效态）；
 *     Runtime 详情概览 applied 徽标 + 生效配置面板 applied 行高亮/徽标 + 应用下拉「· 生效中」。
 * wire 契约/保护规则单源由 configVersionDelete.test.ts（msw/node）覆盖，两层互补。
 */
import { createApp, nextTick, type App } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { createRouter, createMemoryHistory, type Router } from 'vue-router'
import ElementPlus from 'element-plus'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import * as ElementPlusIconsVue from '@element-plus/icons-vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import ConfigPublishView from '@/views/ConfigPublishView.vue'
import RuntimeDetailView from '@/views/RuntimeDetailView.vue'
import { configApi } from '@/api/modules/config'
import { runtimesApi } from '@/api/modules/runtimes'
import { operationsApi } from '@/api/modules/operations'
import { providersApi } from '@/api/modules/providers'
import { profilesApi } from '@/api/modules/profiles'
import { ApiError } from '@/api/client'
import { useAuthStore } from '@/stores/auth'
import { defaultRuntimeConfig } from '@/utils/configSchema'
import type { ConfigTemplate, ConfigVersion, Profile, ProviderPreset, RuntimeInfo } from '@/api/types'

/** jsdom 无 ResizeObserver（el-table/el-select 依赖）——最小替身 */
class ResizeObserverStub {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}
vi.stubGlobal('ResizeObserver', ResizeObserverStub)

const TS = '2026-11-27T00:00:00Z'
const VALID_BODY = defaultRuntimeConfig()

const TEMPLATES = [{
  id: 'tpl-d10', name: 'D10 全局模板', scope_type: 'global', scope_id: '', schema_version: '1.0',
  body: VALID_BODY as ConfigTemplate['body'], created_at: TS, updated_at: TS, created_by: 'admin',
} as ConfigTemplate]

function mkVer(id: string, no: number, status: ConfigVersion['status'], applyStatus: string, summary: string): ConfigVersion {
  return {
    id, template_id: 'tpl-d10', version_no: no, status,
    change_summary: summary, body: VALID_BODY as ConfigVersion['body'],
    body_sha256: 'sha256:mock', etag: '"e1"', apply_status: applyStatus,
    created_at: TS, created_by: 'admin', published_at: status === 'draft' || status === 'validated' ? null : TS,
  } as ConfigVersion
}

/** 可变种子：remove spy 真实 splice，验证「成功刷新列表」不是本地假删 */
let versions: ConfigVersion[] = []
function resetVersions(): void {
  versions = [
    mkVer('ver-d1', 1, 'draft', '', '草稿待删'),
    mkVer('ver-v1', 2, 'validated', '', '已校验待删'),
    mkVer('ver-r1', 3, 'retired', '', '已停用待删'),
    mkVer('ver-p1', 4, 'published', '', '已发布未应用'),
    mkVer('ver-a1', 5, 'applied', 'applied', '当前生效版本'),
  ]
}

const RUNTIMES = [
  { id: 'rt-a', name: 'runtime-甲', status: 'online', applied_version_id: 'ver-a1', group_ids: [] },
] as unknown as RuntimeInfo[]

const PRESETS = [{
  id: 'prov-1', name: 'Mock LLM', model_id: 'mock-small',
  base_url: 'http://mock-llm:8090/v1', vendor: 'openai_compatible',
  provider_kind: 'llm', secret_configured: true, secret_ref_id: 'sec-1',
  capabilities: {}, options: { temperature: 0.2, max_tokens: 2048 },
  created_at: TS, updated_at: TS,
} as ProviderPreset]
const PROFILES = [{ id: 'prof-1', name: '客服 Profile', slug: 'support' } as Profile]

function page<T>(items: T[]) {
  return { items, total: items.length, page: 1, page_size: 100, request_id: 'req-d10' }
}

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

function installCommonSpies(): void {
  vi.spyOn(configApi.templates, 'list').mockImplementation(async () => page([...TEMPLATES]))
  vi.spyOn(configApi.versions, 'list').mockImplementation(async () => page([...versions]))
  vi.spyOn(configApi.versions, 'listAll').mockImplementation(async () => [...versions])
  vi.spyOn(runtimesApi, 'listAll').mockResolvedValue([...RUNTIMES])
  vi.spyOn(runtimesApi.groups, 'list').mockImplementation(async () => page([]))
  vi.spyOn(providersApi, 'list').mockImplementation(async () => page([...PRESETS]))
  vi.spyOn(profilesApi, 'list').mockImplementation(async () => page([...PROFILES]))
}

async function mountAt(component: Parameters<typeof createApp>[0], path: string): Promise<void> {
  const pinia = createPinia()
  setActivePinia(pinia)
  useAuthStore().permissions = ['configs:read', 'configs:write', 'configs:publish', 'runtimes:read', 'runtimes:operate']
  router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/config-publish', name: 'config-publish', component: { render: () => null } },
      { path: '/runtimes/:id', name: 'runtime-detail', component: { render: () => null } },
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
  for (const [name, component2] of Object.entries(ElementPlusIconsVue)) {
    app.component(name, component2)
  }
  app.mount(host)
  await flush()
}

function q(sel: string): HTMLElement | null {
  return host.querySelector(sel)
}
function qa(sel: string): HTMLElement[] {
  return [...host.querySelectorAll(sel)] as HTMLElement[]
}
/** 版本表格中含指定文案的行 */
function versionRow(summary: string): HTMLElement {
  const rows = qa('.el-table__row')
  const row = rows.find((r) => r.textContent?.includes(summary))
  expect(row, `版本行「${summary}」应存在`).toBeTruthy()
  return row!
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
async function waitForMessage(substr: string): Promise<void> {
  for (let i = 0; i < 25; i++) {
    const texts = [...document.body.querySelectorAll('.el-message')].map((m) => m.textContent ?? '')
    if (texts.some((t) => t.includes(substr))) return
    await flush()
  }
  throw new Error(`等待消息「${substr}」超时`)
}

afterEach(() => {
  app?.unmount()
  app = null
  host?.remove()
  document.body.innerHTML = ''
  vi.restoreAllMocks()
})

// ============================================================================
describe('A. D10 删除入口（ConfigPublishView 版本列表）', () => {
  beforeEach(async () => {
    resetVersions()
    installCommonSpies()
    await mountAt(ConfigPublishView, '/config-publish')
  })

  it('可删态（draft/validated/retired）显示可用删除；受保护态（published/applied）置灰', () => {
    expect(qa('[data-test="version-delete"]').length, '3 个可删态版本应有可用删除按钮').toBe(3)
    const protectedBtns = qa('[data-test="version-delete-protected"]')
    expect(protectedBtns.length, '2 个受保护版本应置灰删除').toBe(2)
    for (const b of protectedBtns) expect((b as HTMLButtonElement).disabled).toBe(true)
    expect(versionRow('已发布未应用').querySelector('[data-test="version-delete"]')).toBeNull()
    expect(versionRow('当前生效版本').querySelector('[data-test="version-delete"]')).toBeNull()
  })

  it('二次确认取消 → 不调用 DELETE，版本仍在', async () => {
    const removeSpy = vi.spyOn(configApi.versions, 'remove')
    ;(versionRow('草稿待删').querySelector('[data-test="version-delete"]') as HTMLElement).click()
    await flush()
    const box = document.body.querySelectorAll('.el-message-box')
    expect(box[box.length - 1]?.textContent).toContain('确定删除配置版本 v1')
    await clickMessageBoxButton('取消')
    expect(removeSpy).not.toHaveBeenCalled()
    expect(versionRow('草稿待删')).toBeTruthy()
  })

  it('二次确认确认 → DELETE 调用 + 成功提示 + 列表刷新（服务端真删）', async () => {
    const removeSpy = vi.spyOn(configApi.versions, 'remove').mockImplementation(async (id: string) => {
      const idx = versions.findIndex((v) => v.id === id)
      if (idx >= 0) versions.splice(idx, 1)
    })
    const listSpy = vi.spyOn(configApi.versions, 'list').mockImplementation(async () => page([...versions]))
    ;(versionRow('草稿待删').querySelector('[data-test="version-delete"]') as HTMLElement).click()
    await flush()
    await clickMessageBoxButton('删除')
    await waitForMessage('版本 v1 已删除')
    expect(removeSpy).toHaveBeenCalledWith('ver-d1')
    expect(listSpy.mock.calls.length, '成功后应重新拉取列表').toBeGreaterThanOrEqual(2)
    expect(qa('.el-table__row').some((r) => r.textContent?.includes('草稿待删')), '删除后行应消失').toBe(false)
  })

  it('409 VERSION_DELETE_PROTECTED → 弹窗如实展示 blockers/guidance（Runtime 引用清单），版本不删', async () => {
    vi.spyOn(configApi.versions, 'remove').mockRejectedValue(new ApiError(409, {
      code: 'VERSION_DELETE_PROTECTED',
      message: '配置版本 v3 不能删除：该版本仍被 Runtime 的 desired/applied/last_good 引用，不能删除',
      details: {
        version_id: 'ver-r1', template_id: 'tpl-d10', version_no: 3, status: 'retired',
        blockers: [{
          code: 'RUNTIME_REFERENCED',
          message: '该版本仍被 Runtime 的 desired/applied/last_good 引用，不能删除',
          guidance: '先把这些 Runtime 切到其他版本（发布/回滚）并确认应用完成，再删除',
          runtime_ids: ['rt-a'], runtime_count: 1,
        }],
        guidance: ['先把这些 Runtime 切到其他版本（发布/回滚）并确认应用完成，再删除'],
      },
    }, 'req-d10'))
    // retired 可删态但被引用：按钮可用，真实拒删原因以后端 409 为准
    ;(versionRow('已停用待删').querySelector('[data-test="version-delete"]') as HTMLElement).click()
    await flush()
    await clickMessageBoxButton('删除')
    await flush()
    const dialog = [...document.querySelectorAll('.el-dialog')].find((d) => d.textContent?.includes('VERSION_DELETE_PROTECTED'))
    expect(dialog, '应弹出拒删指引弹窗').toBeTruthy()
    expect(dialog!.textContent).toContain('配置版本 v3 不能删除')
    expect(dialog!.textContent).toContain('Runtime 引用') // blocker code 中文化标签
    expect(dialog!.textContent).toContain('该版本仍被 Runtime 的 desired/applied/last_good 引用，不能删除')
    expect(dialog!.textContent).toContain('先把这些 Runtime 切到其他版本（发布/回滚）并确认应用完成，再删除')
    expect(dialog!.textContent).toContain('rt-a') // 引用清单
    expect(versionRow('已停用待删'), '拒删后版本仍在列表').toBeTruthy()
  })
})

// ============================================================================
describe('B. D10 生效标识（生命周期态 ≠ Runtime 实时生效态）', () => {
  beforeEach(() => {
    resetVersions()
    installCommonSpies()
  })

  it('版本列表：仅 applied_version_id 真正引用的版本标「生效中」，其余 published 不标', async () => {
    await mountAt(ConfigPublishView, '/config-publish')
    const badges = qa('[data-test="version-applied-badge"]')
    expect(badges.length, '只有 ver-a1 被 rt-a 实际应用').toBe(1)
    expect(badges[0].textContent).toContain('生效中')
    expect(versionRow('当前生效版本').querySelector('[data-test="version-applied-badge"]')).toBeTruthy()
    expect(versionRow('已发布未应用').querySelector('[data-test="version-applied-badge"]'), 'published 未应用 ≠ 生效中').toBeNull()
    // tooltip 明示生效于哪个 Runtime
    badges[0].dispatchEvent(new MouseEvent('mouseenter', { bubbles: true }))
    await flush()
    const poppers = [...document.querySelectorAll('.el-popper')].map((p) => p.textContent ?? '')
    expect(poppers.some((t) => t.includes('当前生效于 Runtime：runtime-甲')), `tooltip 应含 Runtime 名（现有：${poppers.join('|')}）`).toBe(true)
  })

  it('Runtime 详情：概览 applied 徽标 + 生效配置面板 applied 行高亮/徽标 + 应用下拉「· 生效中」', async () => {
    vi.spyOn(runtimesApi, 'get').mockResolvedValue(RUNTIMES[0])
    vi.spyOn(operationsApi, 'list').mockImplementation(async () => page([]))
    vi.spyOn(runtimesApi, 'configDiff').mockResolvedValue({ left: null, right: null, changes: {} } as never)
    vi.spyOn(runtimesApi, 'effectiveConfig').mockResolvedValue({
      runtime_id: 'rt-a', sha256: 'sha256:mock', body: VALID_BODY,
      layers: [
        { scope_type: 'global', scope_id: '', version_id: 'ver-a1', version_no: 5, name: 'D10 全局模板' },
        { scope_type: 'runtime', scope_id: 'rt-a', version_id: 'ver-other', version_no: 2, name: 'runtime 覆盖' },
      ],
    } as never)
    await mountAt(RuntimeDetailView, '/runtimes/rt-a')
    // 概览：已应用版本 = 生效中徽标 + sha
    const overviewBadge = q('[data-test="applied-version-badge"]')
    expect(overviewBadge, '概览应标注当前 applied_version 生效中').toBeTruthy()
    expect(overviewBadge!.textContent).toContain('生效中')
    // 切到配置 tab
    const tab = qa('.el-tabs__item').find((t) => t.textContent?.trim() === '配置') as HTMLElement
    tab.click()
    await flush()
    // 生效配置面板：仅 applied 版本行有徽标 + 高亮类
    const effBadges = qa('[data-test="effective-applied-badge"]')
    expect(effBadges.length, '只有 applied_version_id 对应继承层标生效中').toBe(1)
    const highlighted = qa('.effective-applied-row')
    expect(highlighted.length).toBe(1)
    expect(highlighted[0].textContent).toContain('v5')
    expect(highlighted[0].textContent).not.toContain('runtime 覆盖')
    // 口径提示：生命周期态 ≠ 实时生效态
    expect(host.textContent).toContain('「生效中」= 本 Runtime 实时应用的版本（applied_version）')
    // 应用下拉：当前生效版本选项带「· 生效中」后缀（data-test 钩子定位，placeholder 渲染随 EP 状态变化）
    const wrapper = q('[data-test="apply-version-select"] .el-select__wrapper') as HTMLElement
    expect(wrapper, '配置应用面板应有版本下拉').toBeTruthy()
    wrapper.dispatchEvent(new MouseEvent('mousedown', { bubbles: true }))
    await flush()
    const items = [...document.querySelectorAll('.el-select-dropdown__item')].map((i) => i.textContent?.trim() ?? '')
    expect(items.some((t) => t.startsWith('v5') && t.includes('· 生效中')), `生效版本选项应标注（候选：${items.join('|')}）`).toBe(true)
    expect(items.some((t) => t.startsWith('v4') && t.includes('生效中')), '未应用版本不应标生效中').toBe(false)
  })
})