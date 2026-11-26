// @vitest-environment jsdom
/**
 * R3-M1 回归：Mock 演示模式列表信封必须与真实后端同构（平铺 page()）。
 *
 * 根因复盘（第 3 轮审查 §6.1）：mock 列表 handler 曾用 ok() 包成 {data:{items}}，
 * 而 apiList 按 B-01 契约读平铺 {items,total,page,page_size}，导致 Mock 演示模式
 * 所有列表页静默为空。两轮审查漏检的根因是没有任何测试覆盖
 * 「真实 src/mocks handlers × 真实 apiList」这一组合——本文件补齐：
 *  1. 注册全部真实 handler，走真实 /auth/login 建立会话；
 *  2. 对契约全部 19 个列表端点 + logs（PageEnvelope_RuntimeLogOut_）逐一断言
 *     apiList 读到非空 items（种子数据保证每个列表都有数据）；
 *  3. wire 级断言响应顶层键为平铺信封（无 data 包裹）；
 *  4. apiListAll / 分页语义 / 单资源 {data} 信封不受影响。
 */
import { setActivePinia, createPinia } from 'pinia'
import { afterAll, beforeAll, describe, expect, it, vi } from 'vitest'
import { setupServer } from 'msw/node'
import { apiGet, apiList, apiListAll, apiPost, http } from '@/api/client'
import { authHandlers } from '@/mocks/handlers/auth'
import { resourceHandlers } from '@/mocks/handlers/resources'
import { configHandlers } from '@/mocks/handlers/config'
import { opsHandlers } from '@/mocks/handlers/ops'
import { adminHandlers } from '@/mocks/handlers/admin'
import { deviceHandlers } from '@/mocks/handlers/device'
import { DEMO_PASSWORD, initDb } from '@/mocks/db'
import type { RuntimeInfo } from '@/api/types'

// 401 跳转 /login 时避免懒加载真实 LoginView 的重依赖（与 apiClient.test.ts 一致）
vi.mock('@/views/LoginView.vue', () => ({ default: { render: () => null } }))

const server = setupServer(
  ...authHandlers,
  ...resourceHandlers,
  ...configHandlers,
  ...opsHandlers,
  ...adminHandlers,
  ...deviceHandlers,
)

beforeAll(async () => {
  await initDb()
  server.listen({ onUnhandledRequest: 'error' })
  setActivePinia(createPinia())
  // 真实登录 handler：会话写入 sessions + document.cookie（MSW SW 合成响应
  // Set-Cookie 不持久化的已知限制，handler 已做页面上下文补偿）
  await apiPost('/auth/login', { username: 'admin', password: DEMO_PASSWORD })
})
afterAll(() => server.close())

/** 契约 18 个带 page_size 的列表端点 + logs（同为 PageEnvelope 平铺信封）。
 * 种子数据保证每个列表非空；url 使用种子中真实存在的资源 id。 */
const LIST_ENDPOINTS: Array<{ name: string; url: string }> = [
  { name: 'GET /runtimes', url: '/runtimes' },
  { name: 'GET /nodes', url: '/nodes' },
  { name: 'GET /runtime-groups', url: '/runtime-groups' },
  { name: 'GET /runtime-tags', url: '/runtime-tags' },
  { name: 'GET /provider-presets', url: '/provider-presets' },
  { name: 'GET /profiles', url: '/profiles' },
  { name: 'GET /profiles/{pid}/artifacts', url: '/profiles/prof-finance/artifacts' },
  { name: 'GET /mcp-servers', url: '/mcp-servers' },
  { name: 'GET /channels', url: '/channels' },
  { name: 'GET /secrets', url: '/secrets' },
  { name: 'GET /secret-bindings', url: '/secret-bindings' },
  { name: 'GET /config-templates', url: '/config-templates' },
  { name: 'GET /config-versions', url: '/config-versions' },
  { name: 'GET /operations', url: '/operations' },
  { name: 'GET /runtimes/{id}/tests', url: '/runtimes/rt-fin-01/tests' },
  { name: 'GET /runtimes/{id}/metrics', url: '/runtimes/rt-fin-01/metrics' },
  { name: 'GET /users', url: '/users' },
  { name: 'GET /audit-events', url: '/audit-events' },
  { name: 'GET /backups', url: '/backups' },
  { name: 'GET /runtimes/{id}/logs', url: '/runtimes/rt-fin-01/logs' },
]

describe('R3-M1 Mock 模式列表渲染数据链路（真实 handlers × 真实 apiList）', () => {
  it.each(LIST_ENDPOINTS)('$name：apiList 读到非空列表（不再静默为空）', async ({ url }) => {
    const page = await apiList<Record<string, unknown>>(url, { page: 1, page_size: 20 })
    expect(page.items.length).toBeGreaterThan(0)
    expect(page.total).toBeGreaterThanOrEqual(page.items.length)
    expect(page.page).toBe(1)
    expect(page.page_size).toBe(20)
  })

  it('wire 级信封为平铺：顶层键 items/total/page/page_size/request_id，无 data 包裹', async () => {
    const res = await http.get('/runtimes', { params: { page_size: 20 } })
    expect(Object.keys(res.data).sort()).toEqual(['items', 'page', 'page_size', 'request_id', 'total'])
    expect(res.data.data).toBeUndefined()
    expect(Array.isArray(res.data.items)).toBe(true)
  })

  it('apiListAll 在 Mock 模式逐页取全（与 apiList total 一致）', async () => {
    const first = await apiList<RuntimeInfo>('/runtimes', { page: 1, page_size: 100 })
    const all = await apiListAll<RuntimeInfo>('/runtimes')
    expect(all.length).toBe(first.total)
    expect(all.length).toBeGreaterThan(0)
    expect(new Set(all.map((r) => r.id)).size).toBe(all.length)
  })

  it('分页语义镜像后端：page=2 与 page=1 不重叠；page_size=100 边界可用', async () => {
    const p1 = await apiList<RuntimeInfo>('/runtimes', { page: 1, page_size: 3 })
    const p2 = await apiList<RuntimeInfo>('/runtimes', { page: 2, page_size: 3 })
    expect(p1.items).toHaveLength(3)
    expect(p2.items.length).toBeGreaterThan(0)
    const ids1 = new Set(p1.items.map((r) => r.id))
    for (const r of p2.items) expect(ids1.has(r.id)).toBe(false)
    const p100 = await apiList<RuntimeInfo>('/runtimes', { page: 1, page_size: 100 })
    expect(p100.page_size).toBe(100)
  })

  it('apiList 超限截断在 Mock 模式端到端可用（page_size=200 → 实际请求 100，列表有数据）', async () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {})
    const page = await apiList<RuntimeInfo>('/runtimes', { page: 1, page_size: 200 })
    expect(page.page_size).toBe(100)
    expect(page.items.length).toBeGreaterThan(0)
    warn.mockRestore()
  })

  it('单资源端点仍为 {data} 信封（ok() 语义不变，详情类页面不受影响）', async () => {
    const rt = await apiGet<RuntimeInfo>('/runtimes/rt-fin-01')
    expect(rt.id).toBe('rt-fin-01')
    const res = await http.get('/runtimes/rt-fin-01')
    expect(Object.keys(res.data).sort()).toEqual(['data', 'request_id'])
  })
})
