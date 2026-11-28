// @vitest-environment jsdom
/**
 * D1（v1.1.1）证伪回归：已注销/待注册 Runtime 删除入口 + 状态展示（t_ba7b1e77）。
 *
 * 根因（FIX-BE t_d24c703d 取证，前端侧镜像纠偏）：
 *  1. DELETE /runtimes/{id} 语义一直是「软注销」（status→revoked + 撤销凭证/注册令牌，
 *     返回 RuntimeOut），系统此前没有物理删除端点；revoked 又是状态机终态
 *     （stateMachine.ts revoked: []）→ 预登记(pending)→点「删除」(实为注销)→行永远
 *     滞留显示「已注销」，且无任何后续动作入口。
 *  2. 前端旧 mock 三重漂移掩盖缺陷：物理 splice、返回 {ok:true}、自造 RUNNING 409
 *     门槛（后端 DELETE 无状态限制）——demo 里「删除成功」，真实后端里行滞留。
 *  3. 旧 UI 全状态一律「删除」文案（确认框还声称「仅离线/已注销可删除」，与按钮
 *     全状态可见自相矛盾），pending/revoked 无真正的物理删除入口。
 *
 * 修复（人类方向修正，lead 2026-11-27）：软删除保留——列表「删除」统一调 DELETE 软注销，
 * 成功后即时刷新；revoked 行默认不展示（后端 GET /runtimes 默认排除 revoked，FIX-BE-D1b；
 * 前端 filteredItems 兜底过滤 status=revoked，旧后端过渡期亦不显示）。
 * :purge 物理删除端点非主删除入口——仅保留 API 封装 + Mock 镜像对齐 109 paths 契约。
 *
 * P2-1 后续修正（v1.2 W4-R2，t_9307e9af）：「状态筛选去掉已注销选项」被推翻——
 * 恢复「已注销」选项（选中时服务端 status=revoked 拉取），revoked 行提供「清理容器/物理删除」
 * 入口进详情执行，形成注销→清理→删除闭环；默认口径（不筛选）仍不出 revoked 死行。
 * C1/C3 守卫口径收窄到表格行（页头说明文案含「已注销」字样）；C2 文案断言同步新确认文案；
 * C4 反转为「提供已注销选项」。可达性全量用例见 tests/runtimeRevokedReach.test.ts。
 *
 * 证伪协议：B1-B8（契约镜像）与 C1-C4（视图）在基线 25b96e8 隔离 worktree 红→修复绿；
 * A 段与 C5-C7 为基线即绿的防回归守卫。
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
import { nodesApi } from '@/api/modules/nodes'
import { apiDelete, apiGet, apiPost, ApiError } from '@/api/client'
import type { Operation, Page, RuntimeInfo, RuntimePurgeResult, TestRun } from '@/api/types'
import type { Permission } from '@/utils/permissions'
import { useAuthStore } from '@/stores/auth'
import { authHandlers } from '@/mocks/handlers/auth'
import { resourceHandlers } from '@/mocks/handlers/resources'
import { configHandlers } from '@/mocks/handlers/config'
import { opsHandlers } from '@/mocks/handlers/ops'
import { adminHandlers } from '@/mocks/handlers/admin'
import { deviceHandlers, enrollmentTokens, registerEnrollmentToken } from '@/mocks/handlers/device'
import { confirmationHandlers } from '@/mocks/handlers/confirmations'
import {
  auditEvents, DEMO_PASSWORD, initDb, nodes, nowIso, operations, runtimeGroups,
  runtimes, runtimeTags, secretBindings, tests,
} from '@/mocks/db'
import { DEVICE_STATUS_DISPLAY, DEVICE_TRANSITIONS, deviceStatusDisplay } from '@/utils/stateMachine'
import RuntimeListView from '@/views/RuntimeListView.vue'

vi.mock('@/views/LoginView.vue', () => ({ default: { render: () => null } }))

const flush = async (times = 12): Promise<void> => { for (let i = 0; i < times; i++) await new Promise((r) => setTimeout(r, 0)) }
function page<T>(items: T[]): Page<T> { return { items, total: items.length, page: 1, page_size: 20 } }

/** released 回执 11 类键（键序镜像后端 purge_runtime） */
const RELEASED_KEYS = [
  'operations', 'operation_events', 'test_runs', 'metric_samples', 'config_assignments',
  'group_memberships', 'tags', 'credentials', 'enrollment_tokens', 'secret_bindings', 'control_messages',
] as const

// ============================================================================
// A. 单元层：状态展示同源（基线即绿，防回归守卫）
describe('A. Runtime 状态展示同源（pending=待注册 / revoked=已注销）', () => {
  it('DEVICE_STATUS_DISPLAY：pending=待注册(info)、revoked=已注销(info)，不得混淆', () => {
    expect(DEVICE_STATUS_DISPLAY.pending).toEqual({ label: '待注册', tag: 'info' })
    expect(DEVICE_STATUS_DISPLAY.revoked).toEqual({ label: '已注销', tag: 'info' })
    expect(deviceStatusDisplay('pending').label).toBe('待注册')
    expect(deviceStatusDisplay('revoked').label).toBe('已注销')
  })
  it('revoked 为状态机终态（无出边）——正是需要物理删除入口的根因', () => {
    expect(DEVICE_TRANSITIONS.revoked).toEqual([])
    expect(DEVICE_TRANSITIONS.pending).toContain('revoked')
  })
})

// ============================================================================
// B. 契约层：真实 MSW handlers × 真实 api client（mock 镜像后端事实）
const server = setupServer(...authHandlers, ...resourceHandlers, ...configHandlers, ...opsHandlers, ...adminHandlers, ...deviceHandlers, ...confirmationHandlers)

type Snapshot = {
  runtimes: RuntimeInfo[]
  operations: Operation[]
  tests: TestRun[]
  tags: [string, string[]][]
  bindings: typeof secretBindings
  tokens: [string, { kind: 'runtime' | 'node'; target_id: string; expires_at: number }][]
  groups: typeof runtimeGroups
  nodes: typeof nodes
  audit: typeof auditEvents
}
let snap: Snapshot

function takeSnapshot(): Snapshot {
  return {
    runtimes: JSON.parse(JSON.stringify(runtimes)) as RuntimeInfo[],
    operations: JSON.parse(JSON.stringify(operations)) as Operation[],
    tests: JSON.parse(JSON.stringify(tests)) as TestRun[],
    tags: [...runtimeTags.entries()].map(([k, v]) => [k, [...v]]),
    bindings: JSON.parse(JSON.stringify(secretBindings)) as typeof secretBindings,
    tokens: [...enrollmentTokens.entries()].map(([k, v]) => [k, { ...v }]),
    groups: JSON.parse(JSON.stringify(runtimeGroups)) as typeof runtimeGroups,
    nodes: JSON.parse(JSON.stringify(nodes)) as typeof nodes,
    audit: JSON.parse(JSON.stringify(auditEvents)) as typeof auditEvents,
  }
}
function restoreSnapshot(s: Snapshot): void {
  runtimes.splice(0, runtimes.length, ...JSON.parse(JSON.stringify(s.runtimes)))
  operations.splice(0, operations.length, ...JSON.parse(JSON.stringify(s.operations)))
  tests.splice(0, tests.length, ...JSON.parse(JSON.stringify(s.tests)))
  runtimeTags.clear()
  for (const [k, v] of s.tags) runtimeTags.set(k, [...v])
  secretBindings.splice(0, secretBindings.length, ...JSON.parse(JSON.stringify(s.bindings)))
  enrollmentTokens.clear()
  for (const [k, v] of s.tokens) enrollmentTokens.set(k, { ...v })
  runtimeGroups.splice(0, runtimeGroups.length, ...JSON.parse(JSON.stringify(s.groups)))
  nodes.splice(0, nodes.length, ...JSON.parse(JSON.stringify(s.nodes)))
  auditEvents.splice(0, auditEvents.length, ...JSON.parse(JSON.stringify(s.audit)))
}

async function expectApiError(p: Promise<unknown>, status: number, code: string): Promise<ApiError> {
  const err = (await p.catch((e: unknown) => e)) as ApiError
  expect(err).toBeInstanceOf(ApiError)
  expect(err.status).toBe(status)
  expect(err.code).toBe(code)
  return err
}

describe('B. D1 契约镜像：DELETE=软注销 / :purge=物理删除（仅 pending/revoked）', () => {
  beforeAll(async () => {
    await initDb()
    server.listen({ onUnhandledRequest: 'error' })
    setActivePinia(createPinia())
    await apiPost('/auth/login', { username: 'admin', password: DEMO_PASSWORD })
    snap = takeSnapshot()
  })
  afterAll(() => server.close())
  beforeEach(async () => {
    restoreSnapshot(snap)
    await apiPost('/auth/login', { username: 'admin', password: DEMO_PASSWORD })
  })

  it('B1 DELETE 在线 Runtime = 软注销：返回 RuntimeOut(status=revoked)，行保留（旧 mock 409 RUNNING/物理删除均漂移）', async () => {
    const data = await apiDelete<RuntimeInfo>('/runtimes/rt-fin-01')
    expect(data.id).toBe('rt-fin-01')
    expect(data.status).toBe('revoked')
    const row = runtimes.find((r) => r.id === 'rt-fin-01')
    expect(row, '软注销后行必须保留（物理删除走 :purge）').toBeTruthy()
    expect(row!.status).toBe('revoked')
    expect(auditEvents.some((a) => a.action === 'runtime.revoke' && a.target_id === 'rt-fin-01')).toBe(true)
  })

  it('B2 DELETE 待注册 Runtime：行保留为 revoked + 未消费注册令牌作废（审计记 revoked_enrollment_tokens）', async () => {
    registerEnrollmentToken('fa-enroll-d1-pending', 'runtime', 'rt-dev-02', 3600)
    const data = await apiDelete<RuntimeInfo>('/runtimes/rt-dev-02')
    expect(data.status).toBe('revoked')
    expect(runtimes.some((r) => r.id === 'rt-dev-02')).toBe(true)
    expect(enrollmentTokens.has('fa-enroll-d1-pending')).toBe(false)
    const audit = auditEvents.find((a) => a.action === 'runtime.revoke' && a.target_id === 'rt-dev-02')
    expect(audit).toBeTruthy()
    expect((audit!.detail as Record<string, unknown>).revoked_enrollment_tokens).toBe(1)
  })

  it('B3 purge 待注册：200 回执 {id,name,status_before,deleted,released(11键)}，行消失，GET 404，审计保留', async () => {
    const receipt = await apiPost<RuntimePurgeResult>('/runtimes/rt-dev-02:purge')
    expect(receipt.id).toBe('rt-dev-02')
    expect(receipt.status_before).toBe('pending')
    expect(receipt.deleted).toBe(true)
    expect(Object.keys(receipt.released!).sort()).toEqual([...RELEASED_KEYS].sort())
    expect(runtimes.some((r) => r.id === 'rt-dev-02')).toBe(false)
    await expectApiError(apiGet('/runtimes/rt-dev-02'), 404, 'NOT_FOUND')
    expect(auditEvents.some((a) => a.action === 'runtime.purge' && a.target_id === 'rt-dev-02')).toBe(true)
  })

  it('B4 purge 已注销（带从属行）：released 计数正确 + 标签/分组/令牌/绑定/操作/测试连带清理 + 节点派生同步', async () => {
    runtimeTags.set('rt-old-01', ['残留', '待清理'])
    const grp = runtimeGroups.find((g) => g.id === 'grp-support')!
    grp.member_ids = [...grp.member_ids, 'rt-old-01']
    grp.member_count = grp.member_ids.length
    registerEnrollmentToken('fa-enroll-d1-old', 'runtime', 'rt-old-01', 3600)
    secretBindings.push({ id: 'bind-d1-old', secret_id: 'sec-provider', resource_type: 'runtime', resource_id: 'rt-old-01', purpose: 'api_key', created_at: nowIso() })
    operations.push({
      id: 'op-d1-done', runtime_id: 'rt-old-01', node_id: 'node-c', operation_type: 'restart',
      params: {}, status: 'succeeded', phase: '', progress: 100, message: '', requested_by: 'user-admin',
      created_at: nowIso(), updated_at: nowIso(),
      events: [
        { phase: 'draining', message: '排空', created_at: nowIso() },
        { phase: 'done', message: '完成', created_at: nowIso() },
      ],
    } as unknown as Operation)
    tests.push({ id: 'tr-d1-old', runtime_id: 'rt-old-01', status: 'passed', created_at: nowIso() } as unknown as TestRun)

    const receipt = await apiPost<RuntimePurgeResult>('/runtimes/rt-old-01:purge')
    expect(receipt.status_before).toBe('revoked')
    expect(receipt.released!).toMatchObject({
      operations: 1, operation_events: 2, test_runs: 1, group_memberships: 1,
      tags: 2, enrollment_tokens: 1, secret_bindings: 1,
      metric_samples: 0, config_assignments: 0, credentials: 0, control_messages: 0,
    })
    expect(runtimes.some((r) => r.id === 'rt-old-01')).toBe(false)
    expect(runtimeTags.has('rt-old-01')).toBe(false)
    expect(grp.member_ids).not.toContain('rt-old-01')
    expect(enrollmentTokens.has('fa-enroll-d1-old')).toBe(false)
    expect(secretBindings.some((b) => b.resource_id === 'rt-old-01')).toBe(false)
    expect(operations.some((o) => o.runtime_id === 'rt-old-01')).toBe(false)
    expect(tests.some((t) => t.runtime_id === 'rt-old-01')).toBe(false)
    const node = nodes.find((n) => n.id === 'node-c')!
    expect(node.runtime_ids ?? []).not.toContain('rt-old-01')
    expect(node.runtime_count).toBe((node.runtime_ids ?? []).length)
    // 审计留痕保留：purge 审计在库（fa_audit_events 无 FK，按 target_id 记账）
    const audit = auditEvents.find((a) => a.action === 'runtime.purge' && a.target_id === 'rt-old-01')
    expect(audit).toBeTruthy()
    expect((audit!.detail as Record<string, unknown>).deleted).toBe(true)
  })

  it('B5 purge 在线 Runtime → 409 RUNTIME_NOT_PURGEABLE（details.allowed=[pending,revoked]），行不受影响', async () => {
    const err = await expectApiError(apiPost('/runtimes/rt-fin-01:purge'), 409, 'RUNTIME_NOT_PURGEABLE')
    expect(err.details.allowed).toEqual(['pending', 'revoked'])
    expect(err.details.status).toBe('online')
    expect(runtimes.find((r) => r.id === 'rt-fin-01')!.status).toBe('online')
  })

  it('B6 purge 已注销但有在途操作 → 409 RUNTIME_BUSY；操作终态后可删', async () => {
    operations.push({
      id: 'op-d1-open', runtime_id: 'rt-old-01', node_id: 'node-c', operation_type: 'restart',
      params: {}, status: 'running', phase: '', progress: 50, message: '', requested_by: 'user-admin',
      created_at: nowIso(), updated_at: nowIso(),
    } as unknown as Operation)
    const err = await expectApiError(apiPost('/runtimes/rt-old-01:purge'), 409, 'RUNTIME_BUSY')
    expect(err.details.open_operations).toBe(1)
    expect(runtimes.some((r) => r.id === 'rt-old-01')).toBe(true)
    operations.find((o) => o.id === 'op-d1-open')!.status = 'succeeded'
    const receipt = await apiPost<RuntimePurgeResult>('/runtimes/rt-old-01:purge')
    expect(receipt.deleted).toBe(true)
    expect(receipt.released!.operations).toBe(1)
  })

  it('B7 purge 不存在 → 404 RUNTIME_NOT_FOUND', async () => {
    await expectApiError(apiPost('/runtimes/rt-nonexistent:purge'), 404, 'RUNTIME_NOT_FOUND')
  })

  it('B8 purge 权限闸门：viewer（无 runtimes:write）→ 403', async () => {
    await apiPost('/auth/login', { username: 'viewer', password: DEMO_PASSWORD })
    await expectApiError(apiPost('/runtimes/rt-dev-02:purge'), 403, 'FORBIDDEN')
    expect(runtimes.some((r) => r.id === 'rt-dev-02')).toBe(true)
  })
})

// ============================================================================
// C. 视图层：RuntimeListView revoked 不展示 + 删除=DELETE 软注销（spy 范式，同 r4AppliedRecreate）
let app: App | null = null
let host: HTMLElement
let router: Router

function makeRouter(): Router {
  return createRouter({
    history: createWebHistory(),
    routes: [
      { path: '/runtimes', name: 'runtimes', component: { render: () => null } },
      { path: '/runtimes/:id', name: 'runtime-detail', component: { render: () => null } },
      { path: '/operations', name: 'operations', component: { render: () => null } },
    ],
  })
}
async function mountAt(component: Parameters<typeof createApp>[0], path: string, permissions: Permission[]): Promise<void> {
  const pinia = createPinia()
  setActivePinia(pinia)
  useAuthStore().permissions = permissions
  router = makeRouter()
  await router.push(path)
  await router.isReady()
  host = document.createElement('div')
  document.body.appendChild(host)
  app = createApp(component)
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
/** ElMessageBox 确认/取消（teleport 到 body） */
async function clickMessageBoxButton(text: string): Promise<void> {
  await flush()
  const box = document.body.querySelector('.el-message-box')
  expect(box, '确认框应弹出').toBeTruthy()
  const btn = [...box!.querySelectorAll('.el-message-box__btns button')].find((b) => b.textContent?.trim() === text)
  expect(btn, `确认框按钮「${text}」应存在`).toBeTruthy()
  ;(btn as HTMLElement).click()
  await flush()
}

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

describe('C. RuntimeListView：D1 revoked 不再展示 + 删除=DELETE 软注销 + 即时刷新', () => {
  let listSpy: ReturnType<typeof vi.spyOn>
  let purgeSpy: ReturnType<typeof vi.spyOn>
  let removeSpy: ReturnType<typeof vi.spyOn>

  beforeEach(async () => {
    listSpy = vi.spyOn(runtimesApi, 'list').mockResolvedValue(page([RT_PENDING, RT_REVOKED, RT_ONLINE]))
    vi.spyOn(runtimesApi.groups, 'list').mockResolvedValue(page([]))
    vi.spyOn(nodesApi, 'listAll').mockResolvedValue([])
    purgeSpy = vi.spyOn(runtimesApi, 'purge').mockResolvedValue({
      id: 'x', name: 'x', status_before: 'pending', deleted: true, released: {},
    } as unknown as RuntimePurgeResult)
    removeSpy = vi.spyOn(runtimesApi, 'remove').mockResolvedValue({ ...RT_ONLINE, status: 'revoked' })
    await mountAt(RuntimeListView, '/runtimes', FULL_PERMS)
  })
  afterEach(() => {
    app?.unmount()
    app = null
    host?.remove()
    document.body.innerHTML = ''
    vi.restoreAllMocks()
  })

  it('C1 revoked 行不渲染（兜底过滤）；pending/online 行有「删除」；无「移除/注销」分流按钮', () => {
    expect(host.textContent).not.toContain('已注销机')
    // P2-1（t_9307e9af）后页头说明文案含「已注销」字样，守卫口径收窄到表格行
    const rowsText = [...host.querySelectorAll('.el-table__row')].map((r) => r.textContent ?? '').join('|')
    expect(rowsText, '默认列表不得再出现「已注销」状态行').not.toContain('已注销')
    expect(host.querySelectorAll('.el-table__row')).toHaveLength(2)
    const pending = rowByName('待注册机')
    expect(pending.textContent).toContain('待注册')
    expect(btnByText(pending, '删除'), 'pending 应有删除入口（DELETE 软注销）').toBeTruthy()
    expect(btnByText(pending, '注销')).toBeUndefined()
    expect(btnByText(pending, '移除')).toBeUndefined()
    const online = rowByName('在线机')
    expect(btnByText(online, '删除')).toBeTruthy()
    expect(btnByText(online, '注销')).toBeUndefined()
    expect(btnByText(online, '移除')).toBeUndefined()
  })

  it('C2 pending「删除」→ 确认文案如实（注销+不再展示）→ DELETE（非 purge）→ 即时刷新行消失', async () => {
    listSpy.mockResolvedValue(page([RT_REVOKED, RT_ONLINE]))
    btnByText(rowByName('待注册机'), '删除')!.click()
    await flush()
    const box = document.body.querySelector('.el-message-box')
    expect(box!.textContent).toContain('将被注销')
    // P2-1（t_9307e9af）文案升级：默认列表不再展示 + 引导「已注销」筛选/清理入口
    expect(box!.textContent).toContain('默认列表不再展示')
    expect(box!.textContent).toContain('已注销')
    await clickMessageBoxButton('删除')
    expect(removeSpy).toHaveBeenCalledTimes(1)
    expect(removeSpy.mock.calls[0][0]).toBe('rt-dev-02')
    expect(purgeSpy, '主删除入口不得调用 purge').not.toHaveBeenCalled()
    const msgs = [...document.body.querySelectorAll('.el-message')].map((m) => m.textContent ?? '')
    expect(msgs.some((t) => t.includes('已删除（已注销）'))).toBe(true)
    expect(listSpy.mock.calls.length).toBeGreaterThanOrEqual(2)
    expect(host.textContent).not.toContain('待注册机')
  })

  it('C3 online「删除」→ DELETE → 旧后端仍返回 revoked 行时兜底过滤，行即时消失（不滞留「已注销」）', async () => {
    // 模拟 FIX-BE-D1b 部署前的过渡期后端：DELETE 后 GET 仍返回该行（status=revoked）
    listSpy.mockResolvedValue(page([RT_PENDING, RT_REVOKED, { ...RT_ONLINE, status: 'revoked' }]))
    btnByText(rowByName('在线机'), '删除')!.click()
    await flush()
    await clickMessageBoxButton('删除')
    expect(removeSpy).toHaveBeenCalledTimes(1)
    expect(removeSpy.mock.calls[0][0]).toBe('rt-fin-01')
    expect(purgeSpy).not.toHaveBeenCalled()
    const rowsText = [...host.querySelectorAll('.el-table__row')].map((r) => r.textContent ?? '').join('|')
    expect(rowsText, 'revoked 行必须即时移出列表').not.toContain('在线机')
    expect(rowsText).not.toContain('已注销')
  })

  it('C4 状态筛选下拉提供「已注销」选项（P2-1 t_9307e9af 推翻 D1 旧限制；保留待注册/在线等）', async () => {
    // D1 原口径为「不提供已注销选项」；P2-1 要求软注销后可经筛选进入详情清理容器/物理删除，
    // 故恢复该选项（选中时服务端 status=revoked 拉取，见 runtimeRevokedReach.test.ts B1-B4）。
    const select = host.querySelector('.el-select') as HTMLElement
    select.click()
    await flush()
    const options = [...document.body.querySelectorAll('.el-select-dropdown__item')].map((o) => o.textContent?.trim() ?? '')
    expect(options.length, '状态下拉应展开').toBeGreaterThan(0)
    expect(options).toContain('已注销')
    expect(options).toContain('待注册')
    expect(options).toContain('在线')
  })

  it('C5 DELETE 失败（403）：后端 message 透传 ElMessage.error，行保留（守卫）', async () => {
    removeSpy.mockRejectedValue(new ApiError(403, {
      code: 'FORBIDDEN',
      message: '无权限删除该 Runtime',
    }, 'req-d1-403'))
    btnByText(rowByName('待注册机'), '删除')!.click()
    await flush()
    await clickMessageBoxButton('删除')
    const msgs = [...document.body.querySelectorAll('.el-message')].map((m) => m.textContent ?? '')
    expect(msgs.some((t) => t.includes('无权限删除该 Runtime')), `错误提示应透传后端 message（实际：${msgs.join('|')}）`).toBe(true)
    expect(host.textContent).toContain('待注册机')
  })

  it('C6 确认框取消 → remove/purge 零调用（守卫）', async () => {
    btnByText(rowByName('待注册机'), '删除')!.click()
    await flush()
    await clickMessageBoxButton('取消')
    expect(removeSpy).not.toHaveBeenCalled()
    expect(purgeSpy).not.toHaveBeenCalled()
    expect(host.textContent).toContain('待注册机')
  })

  it('C7 无 runtimes:write 权限：删除入口不可见（守卫）', async () => {
    app?.unmount()
    host?.remove()
    await mountAt(RuntimeListView, '/runtimes', ['runtimes:read', 'runtimes:operate', 'nodes:read'])
    for (const name of ['待注册机', '在线机']) {
      expect(btnByText(rowByName(name), '删除')).toBeUndefined()
    }
  })
})