// @vitest-environment jsdom
/**
 * BUG-001（v1.1.2）证伪用例：配置发布页内「刷新」必须重载 Runtime 引用（applied_version_id）。
 *
 * 缺陷（docs/test_report_v112_verify.md BUG-001，P2）：
 *   ConfigPublishView 页内「刷新」只触发版本列表 list.reload()，不重载 loadRefs() 的 runtimes；
 *   灰度/回滚改变 applied 版本后，版本列表「生效中」徽标滞后（须 F5 才正确）。
 *
 * 范式 ≡ configVersionDeleteUi.test.ts（真实 SFC × Element Plus 挂载 + API spy 替身，可变种子）：
 *   1. 核心证伪：模拟服务端「灰度 v27 成功 → 回滚到 v25」后点页内「刷新」——
 *      runtimes 引用必须被再次拉取，「生效中」徽标从 v26 迁移到 v25，状态列同步更新。
 *      基线（32950e6）红：listAll 仅挂载时 1 次、徽标停在 v26；修复后绿。
 *   2. 双向护栏：刷新仍须重载版本列表（防「只 reload refs」变异）；连续刷新幂等。
 *   3. 旅程补全：刷新后 SPA 导航至 Runtime 详情（非 F5），概览徽标 + 生效配置面板高亮随 applied。
 */
import { createApp, nextTick, type App } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { createRouter, createMemoryHistory, type Router } from 'vue-router'
import ElementPlus from 'element-plus'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import * as ElementPlusIconsVue from '@element-plus/icons-vue'
import { afterEach, beforeEach, describe, expect, it, vi, type MockInstance } from 'vitest'
import ConfigPublishView from '@/views/ConfigPublishView.vue'
import RuntimeDetailView from '@/views/RuntimeDetailView.vue'
import { configApi } from '@/api/modules/config'
import { runtimesApi } from '@/api/modules/runtimes'
import { operationsApi } from '@/api/modules/operations'
import { providersApi } from '@/api/modules/providers'
import { profilesApi } from '@/api/modules/profiles'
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
  id: 'tpl-b1', name: 'BUG-001 全局模板', scope_type: 'global', scope_id: '', schema_version: '1.0',
  body: VALID_BODY as ConfigTemplate['body'], created_at: TS, updated_at: TS, created_by: 'admin',
} as ConfigTemplate]

function mkVer(id: string, no: number, status: ConfigVersion['status'], applyStatus: string, summary: string): ConfigVersion {
  return {
    id, template_id: 'tpl-b1', version_no: no, status,
    change_summary: summary, body: VALID_BODY as ConfigVersion['body'],
    body_sha256: 'sha256:mock', etag: '"e1"', apply_status: applyStatus,
    created_at: TS, created_by: 'admin', published_at: status === 'draft' || status === 'validated' ? null : TS,
  } as ConfigVersion
}

/** 可变种子：spy 每次调用读最新值，模拟服务端状态演进（非本地假改） */
let versions: ConfigVersion[] = []
let runtimeRows: RuntimeInfo[] = []
function resetSeeds(): void {
  versions = [
    mkVer('ver-25', 25, 'published', '', '回滚目标版本'),
    mkVer('ver-26', 26, 'applied', 'applied', '灰度前生效版本'),
    mkVer('ver-27', 27, 'published', '', '灰度新版本'),
  ]
  runtimeRows = [
    { id: 'rt-a', name: 'runtime-甲', status: 'online', applied_version_id: 'ver-26', group_ids: [] },
  ] as unknown as RuntimeInfo[]
}

/** 模拟 BUG-001 重现步骤 2：灰度 v27 成功，随后把 rt-a 回滚到 v25（服务端已变，页面未 F5） */
function simulateCanaryThenRollback(): void {
  versions = versions.map((v) => {
    if (v.id === 'ver-25') return { ...v, status: 'applied', apply_status: 'applied' } as ConfigVersion
    if (v.id === 'ver-26') return { ...v, status: 'published', apply_status: '' } as ConfigVersion
    if (v.id === 'ver-27') return { ...v, status: 'rolled_back', apply_status: 'rolled_back' } as ConfigVersion
    return v
  })
  runtimeRows = runtimeRows.map((r) => ({ ...r, applied_version_id: 'ver-25' }) as RuntimeInfo)
}

const PRESETS = [{
  id: 'prov-1', name: 'Mock LLM', model_id: 'mock-small',
  base_url: 'http://mock-llm:8090/v1', vendor: 'openai_compatible',
  provider_kind: 'llm', secret_configured: true, secret_ref_id: 'sec-1',
  capabilities: {}, options: { temperature: 0.2, max_tokens: 2048 },
  created_at: TS, updated_at: TS,
} as ProviderPreset]
const PROFILES = [{ id: 'prof-1', name: '客服 Profile', slug: 'support' } as Profile]

function page<T>(items: T[]) {
  return { items, total: items.length, page: 1, page_size: 100, request_id: 'req-bug001' }
}

let app: App<Element> | null = null
let host: HTMLDivElement
let router: Router
let listAllSpy: MockInstance
let versionsListSpy: MockInstance

async function flush(): Promise<void> {
  for (let i = 0; i < 3; i++) {
    await nextTick()
    await new Promise((r) => setTimeout(r, 0))
  }
  await nextTick()
}

async function waitFor(cond: () => boolean, msg: string): Promise<void> {
  for (let i = 0; i < 25; i++) {
    if (cond()) return
    await flush()
  }
  throw new Error(msg)
}

function installCommonSpies(): void {
  vi.spyOn(configApi.templates, 'list').mockImplementation(async () => page([...TEMPLATES]))
  versionsListSpy = vi.spyOn(configApi.versions, 'list').mockImplementation(async () => page([...versions]))
  vi.spyOn(configApi.versions, 'listAll').mockImplementation(async () => [...versions])
  listAllSpy = vi.spyOn(runtimesApi, 'listAll').mockImplementation(async () => [...runtimeRows])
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
/** 工具栏「刷新」按钮（按文案定位：基线无 data-test 钩子，证伪用例须能在基线运行） */
function refreshButton(): HTMLButtonElement {
  const btn = qa('.fa-toolbar button').find((b) => b.textContent?.trim() === '刷新')
  expect(btn, '工具栏应有「刷新」按钮').toBeTruthy()
  return btn as HTMLButtonElement
}
function badgeOn(summary: string): boolean {
  return versionRow(summary).querySelector('[data-test="version-applied-badge"]') !== null
}

afterEach(() => {
  app?.unmount()
  app = null
  host?.remove()
  document.body.innerHTML = ''
  vi.restoreAllMocks()
})

describe('BUG-001 页内刷新重载 Runtime 引用（生效徽标即时随 applied）', () => {
  beforeEach(() => {
    resetSeeds()
    installCommonSpies()
  })

  it('核心证伪：灰度+回滚改变 applied 后点「刷新」，徽标从 v26 迁移到 v25（基线滞后→修复即时）', async () => {
    await mountAt(ConfigPublishView, '/config-publish')
    // 初始：v26 被 rt-a 实际应用 → 仅 v26 标「生效中」
    expect(badgeOn('灰度前生效版本'), '初始 v26 应标生效中').toBe(true)
    expect(badgeOn('回滚目标版本'), '初始 v25 不应标生效中').toBe(false)
    expect(listAllSpy.mock.calls.length, '挂载时拉取一次 Runtime 引用').toBe(1)

    // 服务端演进（灰度 v27 成功 → 回滚到 v25），页面不 F5，仅点页内「刷新」
    simulateCanaryThenRollback()
    refreshButton().click()
    await waitFor(() => badgeOn('回滚目标版本'), '刷新后「生效中」徽标应迁移到 v25（applied_version_id 已变）')

    expect(listAllSpy.mock.calls.length, '刷新必须重载 Runtime 引用（applied_version_id 数据源）').toBeGreaterThanOrEqual(2)
    expect(badgeOn('灰度前生效版本'), 'v26 不再被引用，不应再标生效中').toBe(false)
    // 状态列同步（基线此部分本就更新——缺陷仅在徽标数据源）
    expect(versionRow('灰度新版本').textContent).toContain('已回滚')
    expect(versionRow('回滚目标版本').textContent).toContain('已应用')
    expect(versionsListSpy.mock.calls.length, '版本列表仍须重载').toBeGreaterThanOrEqual(2)
    // tooltip 数据源同步：生效于 runtime-甲
    const badge = versionRow('回滚目标版本').querySelector('[data-test="version-applied-badge"]') as HTMLElement
    badge.dispatchEvent(new MouseEvent('mouseenter', { bubbles: true }))
    await flush()
    const poppers = [...document.querySelectorAll('.el-popper')].map((p) => p.textContent ?? '')
    expect(poppers.some((t) => t.includes('当前生效于 Runtime：runtime-甲')), `tooltip 应含 Runtime 名（现有：${poppers.join('|')}）`).toBe(true)
  })

  it('双向护栏：刷新同时重载版本列表与引用；连续刷新幂等（徽标不漂移）', async () => {
    await mountAt(ConfigPublishView, '/config-publish')
    simulateCanaryThenRollback()
    refreshButton().click()
    await waitFor(() => badgeOn('回滚目标版本'), '第一次刷新后徽标应迁移到 v25')
    expect(versionsListSpy.mock.calls.length, '刷新不得丢弃版本列表重载（防「只 reload refs」变异）').toBeGreaterThanOrEqual(2)
    expect(listAllSpy.mock.calls.length).toBeGreaterThanOrEqual(2)

    // 第二次刷新：服务端未再变 → 徽标保持 v25，两路请求各再 +1
    refreshButton().click()
    await waitFor(() => listAllSpy.mock.calls.length >= 3, '第二次刷新应再次重载 Runtime 引用')
    expect(badgeOn('回滚目标版本'), '连续刷新后徽标仍在 v25').toBe(true)
    expect(badgeOn('灰度前生效版本'), '连续刷新后 v26 不应出现徽标').toBe(false)
    expect(versionsListSpy.mock.calls.length).toBeGreaterThanOrEqual(3)
  })

  it('旅程补全：刷新后 SPA 导航 Runtime 详情（非 F5），概览徽标 + 生效面板高亮随 applied', async () => {
    await mountAt(ConfigPublishView, '/config-publish')
    simulateCanaryThenRollback()
    refreshButton().click()
    await waitFor(() => badgeOn('回滚目标版本'), '刷新后版本列表徽标应先迁移到 v25')

    // SPA 导航（卸载发布页 → 挂载详情路由），Runtime 详情按最新 applied 渲染
    app!.unmount()
    host.remove()
    document.body.innerHTML = ''
    vi.spyOn(runtimesApi, 'get').mockImplementation(async () => ({ ...runtimeRows[0] }))
    vi.spyOn(operationsApi, 'list').mockImplementation(async () => page([]))
    vi.spyOn(runtimesApi, 'configDiff').mockResolvedValue({ left: null, right: null, changes: {} } as never)
    vi.spyOn(runtimesApi, 'effectiveConfig').mockResolvedValue({
      runtime_id: 'rt-a', sha256: 'sha256:mock', body: VALID_BODY,
      layers: [
        { scope_type: 'global', scope_id: '', version_id: 'ver-25', version_no: 25, name: 'BUG-001 全局模板' },
        { scope_type: 'runtime', scope_id: 'rt-a', version_id: 'ver-other', version_no: 2, name: 'runtime 覆盖' },
      ],
    } as never)
    await mountAt(RuntimeDetailView, '/runtimes/rt-a')

    const overviewBadge = q('[data-test="applied-version-badge"]')
    expect(overviewBadge, '概览「已应用版本」应标生效中（v25）').toBeTruthy()
    expect(overviewBadge!.textContent).toContain('生效中')
    const tab = qa('.el-tabs__item').find((t) => t.textContent?.trim() === '配置') as HTMLElement
    tab.click()
    await flush()
    const effBadges = qa('[data-test="effective-applied-badge"]')
    expect(effBadges.length, '只有 applied_version_id 对应继承层标生效中').toBe(1)
    const highlighted = qa('.effective-applied-row')
    expect(highlighted.length).toBe(1)
    expect(highlighted[0].textContent, '高亮行应为回滚后的 v25').toContain('v25')
    expect(highlighted[0].textContent).not.toContain('runtime 覆盖')
  })
})
