// @vitest-environment jsdom
/**
 * P2-1（v1.2 W4-R2）证伪：已注销 Runtime 列表可达（t_9307e9af）。
 *
 * 现象（docs/test_report_v12_integration_r2.md §P2-1，人类测试真实浏览器复现）：
 *   RuntimeListView 默认过滤 revoked，且状态筛选不提供「已注销」选项（v1.1.1 D1）
 *   → 软注销后没有任何 UI 路径进入详情执行「清理容器 / 物理删除」，容量无法通过 UI
 *   释放，与设计 docs/design/v1.2/01_node_provisioning.md:288「先软注销再 deprovision」冲突。
 *
 * 后端已就绪（t_3b72b81b，无需后端再改）：
 *   - GET /runtimes?include_revoked=true → 含 revoked；?status=revoked 同样视为查看意图
 *     （两者互不依赖，total 同口径）；默认（不带参数）仍隐藏 revoked（FIX-BE-D1b）。
 *   - GET /runtimes/{id} revoked 详情 200；:deprovision（pending/offline/revoked）；
 *     :purge（pending/revoked）。P1-1 修复后 revoked 为终态，不会被心跳写回 online。
 *
 * 修复（本卡）：
 *   1. 状态筛选恢复「已注销」选项；选中时以服务端 status=revoked 拉列表（跨越 revoked
 *      边界 → 重置第 1 页重拉；其余状态仍为当前页本地过滤 M-04，不上送服务端）；
 *   2. 「已注销」筛选下不再剔除 revoked 行（默认口径不变：D1 死行仍不出现）；
 *   3. revoked 行操作入口「清理容器 / 物理删除」→ 详情页执行 deprovision/:purge
 *      （详情页已有完整确认/幂等/人工出口机制，列表只提供可达性）；revoked 行隐藏「删除」；
 *   4. Mock GET /runtimes 镜像 fleet.py：默认排除 revoked；include_revoked=true 与
 *      status 含 revoked 为两条独立查看通道；status 多值 OR（_multi_values 口径）。
 *
 * 证伪协议：基线 6dafed9 实测 15 红 / 4 绿 —— A1/A3/A4/A5/A6/A7（契约查看通道、
 * api 层参数转发）与 B1/B2/B4-B8/B10（视图可达性）、C1（集成旅程）红 → 修复绿；
 * A2/B3/B9/B11 为基线即绿的防回归守卫。
 * D1 原 C4「状态筛选不提供已注销选项」由本卡显式推翻（runtimePurgeD1.test.ts C4 同步更新）。
 */
import { createApp, type App } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { createRouter, createWebHistory, type Router } from 'vue-router'
import { afterEach, beforeAll, afterAll, beforeEach, describe, expect, it, vi } from 'vitest'
import { setupServer } from 'msw/node'
import ElementPlus from 'element-plus'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import * as ElementPlusIconsVue from '@element-plus/icons-vue'
import { runtimesApi } from '@/api/modules/runtimes'
import { runtimeTagsApi } from '@/api/modules/runtime-tags'
import { nodesApi } from '@/api/modules/nodes'
import { apiDelete, apiGet, apiList, apiPost } from '@/api/client'
import type { AuthMe, Page, RuntimeInfo } from '@/api/types'
import type { Permission } from '@/utils/permissions'
import { useAuthStore } from '@/stores/auth'
import { authHandlers } from '@/mocks/handlers/auth'
import { resourceHandlers } from '@/mocks/handlers/resources'
import { DEMO_PASSWORD, initDb, resetRuntimeTags, runtimes } from '@/mocks/db'
import RuntimeListView from '@/views/RuntimeListView.vue'

/** jsdom 无 ResizeObserver（el-table 依赖）——最小替身（同 runtimeDetailView.test.ts） */
class ResizeObserverStub {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}
vi.stubGlobal('ResizeObserver', ResizeObserverStub)

const flush = async (times = 12): Promise<void> => { for (let i = 0; i < times; i++) await new Promise((r) => setTimeout(r, 0)) }
function page<T>(items: T[]): Page<T> { return { items, total: items.length, page: 1, page_size: 20 } }

const RT_PENDING: RuntimeInfo = {
  id: 'rt-dev-02', node_id: 'node-a', name: '待注册机', status: 'pending',
  runtime_version: '', protocol_version: '1.0', config_status: 'pending', in_flight_tasks: 0,
  desired_version_id: null, applied_version_id: null, last_good_version_id: null,
  effective_config_sha256: null, tags: [],
  created_at: '2026-11-26T00:00:00Z', updated_at: '2026-11-26T00:00:00Z',
}
const RT_REVOKED: RuntimeInfo = { ...RT_PENDING, id: 'rt-old-01', name: '已注销机', status: 'revoked' }
const RT_ONLINE: RuntimeInfo = { ...RT_PENDING, id: 'rt-fin-01', name: '在线机', status: 'online', runtime_version: '0.1.0' }
const FULL_PERMS: Permission[] = ['runtimes:read', 'runtimes:operate', 'runtimes:write', 'nodes:read']

function adminUser(): AuthMe {
  return {
    id: 'user-admin', username: 'admin', display_name: '管理员', status: 'active',
    roles: ['system_admin'],
    grants: [{ role: 'system_admin', scope_type: 'global', scope_id: '' }],
    permissions: [...FULL_PERMS],
  }
}

// ============================================================================
// A. 契约层：真实 MSW handlers × 真实 api client（mock 镜像 fleet.py 查看通道）
// ============================================================================
const server = setupServer(...authHandlers, ...resourceHandlers)
/** wire 级请求 URL 记录（A7 断言参数真的上送，而非仅停留在 api 模块入参） */
const wireUrls: string[] = []
server.events.on('request:start', ({ request }) => { wireUrls.push(request.url) })

let runtimesSnap: RuntimeInfo[]

describe('A. GET /runtimes revoked 查看通道（默认隐藏 / include_revoked / status=revoked）', () => {
  beforeAll(async () => {
    await initDb()
    server.listen({ onUnhandledRequest: 'error' })
    setActivePinia(createPinia())
    await apiPost('/auth/login', { username: 'admin', password: DEMO_PASSWORD })
    runtimesSnap = JSON.parse(JSON.stringify(runtimes)) as RuntimeInfo[]
  })
  afterAll(() => server.close())
  beforeEach(async () => {
    runtimes.splice(0, runtimes.length, ...JSON.parse(JSON.stringify(runtimesSnap)))
    resetRuntimeTags()
    wireUrls.length = 0
    await apiPost('/auth/login', { username: 'admin', password: DEMO_PASSWORD })
  })

  it('A1 默认（不带参数）隐藏 revoked（FIX-BE-D1b）：rt-old-01 不在列表，total 不含 revoked', async () => {
    const p = await apiList<RuntimeInfo>('/runtimes', { page: 1, page_size: 100 })
    expect(p.items.some((r) => r.id === 'rt-old-01'), '默认列表不得出现 revoked 死行').toBe(false)
    expect(p.items.every((r) => r.status !== 'revoked')).toBe(true)
    expect(p.total).toBe(runtimes.filter((r) => r.status !== 'revoked').length)
  })

  it('A2 include_revoked=true → 列表含 revoked，total 为全量口径（守卫）', async () => {
    const p = await runtimesApi.list({ page: 1, page_size: 100, include_revoked: true })
    expect(p.items.some((r) => r.id === 'rt-old-01' && r.status === 'revoked')).toBe(true)
    expect(p.total).toBe(runtimes.length)
  })

  it('A3 status=revoked 即查看意图（无需 include_revoked）：仅 revoked 行，total 同口径（守卫）', async () => {
    const p = await runtimesApi.list({ page: 1, page_size: 100, status: 'revoked' })
    expect(p.items.length).toBeGreaterThan(0)
    expect(p.items.every((r) => r.status === 'revoked')).toBe(true)
    expect(p.items.some((r) => r.id === 'rt-old-01')).toBe(true)
    expect(p.total).toBe(runtimes.filter((r) => r.status === 'revoked').length)
  })

  it('A4 total 分区不变量：默认 total + revoked total = include_revoked total（同口径）', async () => {
    const def = await apiList<RuntimeInfo>('/runtimes', { page: 1, page_size: 100 })
    const rev = await apiList<RuntimeInfo>('/runtimes', { page: 1, page_size: 100, status: 'revoked' })
    const all = await apiList<RuntimeInfo>('/runtimes', { page: 1, page_size: 100, include_revoked: true })
    expect(def.total + rev.total).toBe(all.total)
  })

  it('A5 status 多值 OR（镜像 fleet.py::_multi_values）：online,revoked 两类行都可见', async () => {
    const p = await apiList<RuntimeInfo>('/runtimes', { page: 1, page_size: 100, status: 'online,revoked' })
    const statuses = new Set(p.items.map((r) => r.status))
    expect(statuses.has('online')).toBe(true)
    expect(statuses.has('revoked')).toBe(true)
    expect(p.items.every((r) => r.status === 'online' || r.status === 'revoked')).toBe(true)
    expect(p.total).toBe(runtimes.filter((r) => r.status === 'online' || r.status === 'revoked').length)
  })

  it('A6 软注销后可达：DELETE → 默认列表隐藏 / status=revoked 可见 / 详情 200（revoked 终态）', async () => {
    const revoked = await apiDelete<RuntimeInfo>('/runtimes/rt-fin-01')
    expect(revoked.status).toBe('revoked')
    const def = await apiList<RuntimeInfo>('/runtimes', { page: 1, page_size: 100 })
    expect(def.items.some((r) => r.id === 'rt-fin-01'), '注销后默认列表必须即时隐藏').toBe(false)
    const rev = await apiList<RuntimeInfo>('/runtimes', { page: 1, page_size: 100, status: 'revoked' })
    expect(rev.items.some((r) => r.id === 'rt-fin-01' && r.status === 'revoked')).toBe(true)
    const detail = await apiGet<RuntimeInfo>('/runtimes/rt-fin-01')
    expect(detail.status, 'revoked 详情 200，不因状态 404/403').toBe('revoked')
  })

  it('A7 wire 级参数转发：list({status}) → ?status=；list({include_revoked}) → ?include_revoked=true；默认不带', async () => {
    await runtimesApi.list({ page: 1, page_size: 20, status: 'revoked' })
    const u1 = new URL(wireUrls[wireUrls.length - 1])
    expect(u1.pathname).toBe('/api/v1/runtimes')
    expect(u1.searchParams.get('status')).toBe('revoked')

    await runtimesApi.list({ page: 1, page_size: 20, include_revoked: true })
    const u2 = new URL(wireUrls[wireUrls.length - 1])
    expect(u2.searchParams.get('include_revoked')).toBe('true')

    await runtimesApi.list({ page: 1, page_size: 20 })
    const u3 = new URL(wireUrls[wireUrls.length - 1])
    expect(u3.searchParams.has('status'), '默认口径不得上送 status').toBe(false)
    expect(u3.searchParams.has('include_revoked'), '默认口径不得上送 include_revoked').toBe(false)
  })
})

// ============================================================================
// B. 视图层：RuntimeListView「已注销」筛选可达 + 行清理入口（spy 范式，同 D1 C 段）
// ============================================================================
let app: App | null = null
let host: HTMLElement
let router: Router

function makeRouter(): Router {
  return createRouter({
    history: createWebHistory(),
    routes: [
      { path: '/runtimes', name: 'runtimes', component: { render: () => null } },
      { path: '/runtimes/:id', name: 'runtime-detail', component: { render: () => null } },
    ],
  })
}
async function mountAt(path: string, permissions: Permission[], asAdmin = false): Promise<void> {
  const pinia = createPinia()
  setActivePinia(pinia)
  const auth = useAuthStore()
  auth.permissions = permissions
  if (asAdmin) auth.user = adminUser()
  router = makeRouter()
  await router.push(path)
  await router.isReady()
  host = document.createElement('div')
  document.body.appendChild(host)
  app = createApp(RuntimeListView)
  app.use(pinia)
  app.use(router)
  app.use(ElementPlus, { locale: zhCn })
  for (const [name, c] of Object.entries(ElementPlusIconsVue)) app.component(name, c)
  app.mount(host)
  await flush()
}
function buttonsOf(el: Element): HTMLElement[] { return [...el.querySelectorAll('button')] as HTMLElement[] }
function btnByText(scope: Element, text: string): HTMLElement | undefined {
  return buttonsOf(scope).find((b) => b.textContent?.trim() === text)
}
function rowByName(name: string): HTMLElement {
  const row = [...host.querySelectorAll('.el-table__row')].find((r) => r.textContent?.includes(name))
  expect(row, `行「${name}」应存在`).toBeTruthy()
  return row as HTMLElement
}
/** 打开状态筛选（第一个 el-select）并点选指定选项 */
async function selectStatusOption(label: string): Promise<void> {
  const select = host.querySelector('.el-select') as HTMLElement
  select.click()
  await flush()
  const option = [...document.body.querySelectorAll('.el-select-dropdown__item')]
    .find((o) => o.textContent?.trim() === label) as HTMLElement | undefined
  expect(option, `状态筛选应提供「${label}」选项`).toBeTruthy()
  option!.click()
  await flush()
}

describe('B. RuntimeListView：「已注销」筛选 → 服务端拉取 → 行可达清理入口', () => {
  let listSpy: ReturnType<typeof vi.spyOn>
  let tagsSpy: ReturnType<typeof vi.spyOn>

  beforeEach(async () => {
    // 镜像服务端口径：status=revoked → 仅 revoked 行；默认 → 不含 revoked
    listSpy = vi.spyOn(runtimesApi, 'list').mockImplementation((q) =>
      Promise.resolve(q?.status === 'revoked' ? page([RT_REVOKED]) : page([RT_PENDING, RT_ONLINE])),
    )
    tagsSpy = vi.spyOn(runtimeTagsApi, 'listByTags').mockImplementation((_tags, q) =>
      Promise.resolve(q?.status === 'revoked' ? page([RT_REVOKED]) : page([RT_ONLINE])),
    )
    vi.spyOn(runtimesApi.groups, 'list').mockResolvedValue(page([]))
    vi.spyOn(nodesApi, 'listAll').mockResolvedValue([])
    vi.spyOn(runtimesApi, 'remove').mockResolvedValue({ ...RT_ONLINE, status: 'revoked' })
    await mountAt('/runtimes', FULL_PERMS, true)
  })
  afterEach(() => {
    app?.unmount()
    app = null
    host?.remove()
    document.body.innerHTML = ''
    vi.restoreAllMocks()
  })

  it('B1 状态筛选提供「已注销」选项（P2-1 推翻 D1 旧限制；保留待注册/在线等）', async () => {
    const select = host.querySelector('.el-select') as HTMLElement
    select.click()
    await flush()
    const options = [...document.body.querySelectorAll('.el-select-dropdown__item')].map((o) => o.textContent?.trim() ?? '')
    expect(options.length, '状态下拉应展开').toBeGreaterThan(0)
    expect(options).toContain('已注销')
    expect(options).toContain('待注册')
    expect(options).toContain('在线')
  })

  it('B2 选「已注销」→ 服务端 status=revoked 拉取 + revoked 行渲染（不再被兜底过滤剔除）', async () => {
    await selectStatusOption('已注销')
    const last = listSpy.mock.calls[listSpy.mock.calls.length - 1][0] as Record<string, unknown>
    expect(last, '选中已注销必须以 status=revoked 上送服务端').toMatchObject({ status: 'revoked', page: 1 })
    expect(host.textContent).toContain('已注销机')
    expect(rowByName('已注销机').textContent).toContain('已注销')
    expect(host.textContent, '服务端已按状态过滤，在线行不应出现').not.toContain('在线机')
  })

  it('B3 默认口径守卫：不带 status/include_revoked 拉取，revoked 行仍被剔除（D1 语义不破坏）', () => {
    const first = listSpy.mock.calls[0][0] as Record<string, unknown>
    expect(first.status).toBeUndefined()
    expect(first.include_revoked).toBeUndefined()
    expect(host.textContent).not.toContain('已注销机')
    expect(host.querySelectorAll('.el-table__row')).toHaveLength(2)
  })

  it('B4 从「已注销」切回「在线」→ 恢复默认口径拉取（不再上送 status=revoked）', async () => {
    await selectStatusOption('已注销')
    await selectStatusOption('在线')
    const last = listSpy.mock.calls[listSpy.mock.calls.length - 1][0] as Record<string, unknown>
    expect(last.status, '离开 revoked 边界后必须回到默认口径').toBeUndefined()
    expect(host.textContent).not.toContain('已注销机')
    expect(host.textContent).toContain('在线机')
  })

  it('B5 revoked 行入口：清理容器 + 物理删除（超管）；无删除/重启/重建；点清理容器 → 详情页', async () => {
    await selectStatusOption('已注销')
    const row = rowByName('已注销机')
    expect(btnByText(row, '清理容器'), 'revoked 行应有清理容器入口（runtimes:write）').toBeTruthy()
    expect(btnByText(row, '物理删除'), 'revoked 行应有物理删除入口（write+system_admin）').toBeTruthy()
    expect(btnByText(row, '删除'), 'revoked 行不应再有软注销入口').toBeUndefined()
    expect(btnByText(row, '重启')).toBeUndefined()
    expect(btnByText(row, '重建')).toBeUndefined()
    btnByText(row, '清理容器')!.click()
    await flush()
    expect(router.currentRoute.value.path, '清理容器入口应可达详情页执行 deprovision').toBe('/runtimes/rt-old-01')
  })

  it('B6 角色闸门：write 但非 system_admin → 仅清理容器，无物理删除（后端 PURGE_FORCE_FORBIDDEN 同口径）', async () => {
    app?.unmount()
    host?.remove()
    await mountAt('/runtimes?status=revoked', FULL_PERMS, false)
    const row = rowByName('已注销机')
    expect(btnByText(row, '清理容器')).toBeTruthy()
    expect(btnByText(row, '物理删除')).toBeUndefined()
  })

  it('B7 深链 ?status=revoked + 只读权限：服务端拉取 + 行可见，但无任何写入口', async () => {
    app?.unmount()
    host?.remove()
    await mountAt('/runtimes?status=revoked', ['runtimes:read'])
    const last = listSpy.mock.calls[listSpy.mock.calls.length - 1][0] as Record<string, unknown>
    expect(last).toMatchObject({ status: 'revoked' })
    const row = rowByName('已注销机')
    expect(btnByText(row, '清理容器')).toBeUndefined()
    expect(btnByText(row, '物理删除')).toBeUndefined()
    expect(btnByText(row, '删除')).toBeUndefined()
  })

  it('B8 标签筛选 + 已注销：listByTags 同样上送 status=revoked（服务端 AND 交集口径不变）', async () => {
    app?.unmount()
    host?.remove()
    // beforeEach 的默认挂载已产生一次 list 调用；清空计数后再以标签深链重挂载
    listSpy.mockClear()
    tagsSpy.mockClear()
    await mountAt('/runtimes?tag=生产&status=revoked', FULL_PERMS, true)
    expect(tagsSpy).toHaveBeenCalled()
    const [tags, query] = tagsSpy.mock.calls[tagsSpy.mock.calls.length - 1] as [string[], Record<string, unknown>]
    expect(tags).toEqual(['生产'])
    expect(query).toMatchObject({ status: 'revoked', page: 1 })
    expect(listSpy, '标签模式不应走普通 list').not.toHaveBeenCalled()
    expect(host.textContent).toContain('已注销机')
  })

  it('B9 非 revoked 行不出现清理容器/物理删除入口（守卫）', () => {
    for (const name of ['待注册机', '在线机']) {
      const row = rowByName(name)
      expect(btnByText(row, '清理容器')).toBeUndefined()
      expect(btnByText(row, '物理删除')).toBeUndefined()
    }
  })

  it('B10 删除确认文案如实：默认列表不再展示 + 引导「已注销」筛选查看/清理', async () => {
    btnByText(rowByName('在线机'), '删除')!.click()
    await flush()
    const box = document.body.querySelector('.el-message-box')
    expect(box, '确认框应弹出').toBeTruthy()
    expect(box!.textContent).toContain('将被注销')
    expect(box!.textContent).toContain('默认列表不再展示')
    expect(box!.textContent, '应引导用户通过已注销筛选进入清理').toContain('已注销')
  })

  it('B11 标签模式默认口径守卫：listByTags 不上送 status/include_revoked', async () => {
    app?.unmount()
    host?.remove()
    await mountAt('/runtimes?tag=生产', FULL_PERMS)
    const [, query] = tagsSpy.mock.calls[tagsSpy.mock.calls.length - 1] as [string[], Record<string, unknown>]
    expect(query.status).toBeUndefined()
    expect(query.include_revoked).toBeUndefined()
  })
})

// ============================================================================
// C. 视图 × 真实 MSW 集成：注销 → 已注销筛选 → 行可见 → 清理入口可达（无 list spy）
// ============================================================================
const server2 = setupServer(...authHandlers, ...resourceHandlers)
let runtimesSnap2: RuntimeInfo[]

describe('C. 真实 handler 集成：在线 Runtime 注销后经「已注销」筛选可达清理入口', () => {
  beforeAll(async () => {
    await initDb()
    server2.listen({ onUnhandledRequest: 'error' })
    runtimesSnap2 = JSON.parse(JSON.stringify(runtimes)) as RuntimeInfo[]
  })
  afterAll(() => server2.close())
  beforeEach(async () => {
    runtimes.splice(0, runtimes.length, ...JSON.parse(JSON.stringify(runtimesSnap2)))
    resetRuntimeTags()
    setActivePinia(createPinia())
    await apiPost('/auth/login', { username: 'admin', password: DEMO_PASSWORD })
  })
  afterEach(() => {
    app?.unmount()
    app = null
    host?.remove()
    document.body.innerHTML = ''
    vi.restoreAllMocks()
  })

  it('C1 注销 → toast → 默认列表消失 → 已注销筛选行可见 → 清理容器入口进详情', async () => {
    await mountAt('/runtimes', FULL_PERMS, true)
    expect(host.textContent).toContain('finance-assistant-01')
    expect(host.textContent, '默认口径不得出现种子 revoked 行').not.toContain('legacy-assistant-01')

    // 列表「删除」→ 确认 → 软注销
    btnByText(rowByName('finance-assistant-01'), '删除')!.click()
    await flush()
    const box = document.body.querySelector('.el-message-box')
    expect(box!.textContent).toContain('将被注销')
    const confirm = [...box!.querySelectorAll('.el-message-box__btns button')]
      .find((b) => b.textContent?.trim() === '删除') as HTMLElement
    confirm.click()
    await flush()
    const msgs = [...document.body.querySelectorAll('.el-message')].map((m) => m.textContent ?? '')
    expect(msgs.some((t) => t.includes('已删除（已注销）'))).toBe(true)
    expect(host.textContent, '注销后默认列表即时隐藏').not.toContain('finance-assistant-01')

    // 「已注销」筛选 → 服务端 status=revoked → 刚注销的行 + 种子 revoked 行均可见
    await selectStatusOption('已注销')
    const revokedRow = rowByName('finance-assistant-01')
    expect(revokedRow.textContent).toContain('已注销')
    expect(host.textContent).toContain('legacy-assistant-01')
    expect(host.textContent, '已注销筛选下不应出现在线行').not.toContain('dev-assistant-01')

    // 清理容器入口 → 详情页（deprovision/:purge 在详情页执行）
    btnByText(revokedRow, '清理容器')!.click()
    await flush()
    expect(router.currentRoute.value.path).toBe('/runtimes/rt-fin-01')
  })
})