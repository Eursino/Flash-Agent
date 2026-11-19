// @vitest-environment jsdom
/**
 * 统一 HTTP 客户端契约单测（需求 §7.2）：
 * - 成功信封 {data, request_id} 解包；错误信封 {error, request_id} → ApiError
 * - Idempotency-Key / If-Match / X-CSRF-Token 头规则
 * - 401 会话过期联动 auth store
 * - Mock/真实后端一键切换（VITE_USE_MOCK / VITE_API_BASE_URL）
 * 用 MSW node 拦截器模拟服务端，不触真实网络。
 */
import { setActivePinia, createPinia } from 'pinia'
import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'
import {
  ApiError,
  apiDelete,
  apiGet,
  apiList,
  apiPatch,
  apiPost,
  setCsrfToken,
  useMock,
} from '@/api/client'
import { useAuthStore } from '@/stores/auth'

// 401 跳转 /login 时避免懒加载真实 LoginView 的重依赖（element-plus 全量）导致导航中断
vi.mock('@/views/LoginView.vue', () => ({ default: { render: () => null } }))

const server = setupServer()

beforeAll(() => server.listen({ onUnhandledRequest: 'error' }))
afterEach(() => {
  server.resetHandlers()
  setCsrfToken(null)
  vi.unstubAllEnvs()
})
afterAll(() => server.close())
beforeEach(() => setActivePinia(createPinia()))

describe('成功信封解包（§7.2）', () => {
  // M-03 契约护栏在 test 模式生效：以下均使用真实契约路径（臆造路径会被护栏拒绝）
  it('apiGet 返回 data 字段而非整个信封', async () => {
    server.use(
      http.get('*/api/v1/auth/me', () =>
        HttpResponse.json({ data: { ok: true, n: 42 }, request_id: 'req-1' }),
      ),
    )
    expect(await apiGet<{ ok: boolean; n: number }>('/auth/me')).toEqual({ ok: true, n: 42 })
  })

  it('apiPost/apiPatch/apiDelete 同样解包', async () => {
    server.use(
      http.post('*/api/v1/auth/logout', () => HttpResponse.json({ data: { id: 't1' }, request_id: 'r' })),
      http.patch('*/api/v1/users/u1', () => HttpResponse.json({ data: { id: 't1', v: 2 }, request_id: 'r' })),
      http.delete('*/api/v1/secrets/s1', () => HttpResponse.json({ data: null, request_id: 'r' })),
    )
    expect(await apiPost('/auth/logout', {})).toEqual({ id: 't1' })
    expect(await apiPatch('/users/u1', { display_name: 'y' })).toEqual({ id: 't1', v: 2 })
    expect(await apiDelete('/secrets/s1')).toBeNull()
  })

  it('apiList 平铺信封归一化为 Page<T>（B-01）', async () => {
    server.use(
      http.get('*/api/v1/runtimes', () =>
        HttpResponse.json({ items: [{ id: 'r1' }], total: 1, page: 1, page_size: 20, request_id: 'r' }),
      ),
    )
    const page = await apiList<{ id: string }>('/runtimes')
    expect(page.items).toEqual([{ id: 'r1' }])
    expect(page.total).toBe(1)
    expect(page.page).toBe(1)
    expect(page.page_size).toBe(20)
  })

  it('apiList 缺失/非数组 items 防御为空列表（B-09 空指针防护）', async () => {
    server.use(http.get('*/api/v1/channels', () => HttpResponse.json({ request_id: 'r' })))
    const page = await apiList('/channels')
    expect(page.items).toEqual([])
    expect(page.total).toBe(0)
  })

  it('GET 查询参数透传（分页/筛选）', async () => {
    let seenUrl = ''
    server.use(
      http.get('*/api/v1/runtimes', ({ request }) => {
        seenUrl = request.url
        return HttpResponse.json({ data: { items: [], total: 0 }, request_id: 'r' })
      }),
    )
    await apiGet('/runtimes', { page: 2, page_size: 20, status: 'online' })
    const u = new URL(seenUrl)
    expect(u.searchParams.get('page')).toBe('2')
    expect(u.searchParams.get('page_size')).toBe('20')
    expect(u.searchParams.get('status')).toBe('online')
  })
})

describe('写操作头规则（Idempotency-Key / If-Match / CSRF）', () => {
  it('POST 携带幂等键与 If-Match，写操作附带 CSRF', async () => {
    let seen: Headers | null = null
    server.use(
      http.post('*/api/v1/auth/logout', ({ request }) => {
        seen = request.headers
        return HttpResponse.json({ data: { id: 't1' }, request_id: 'r' })
      }),
    )
    setCsrfToken('csrf-abc')
    await apiPost('/auth/logout', {}, { idempotencyKey: 'idem-1', ifMatch: 'W/"v3"' })
    expect(seen!.get('idempotency-key')).toBe('idem-1')
    expect(seen!.get('if-match')).toBe('W/"v3"')
    expect(seen!.get('x-csrf-token')).toBe('csrf-abc')
  })

  it('GET 不附带 CSRF token', async () => {
    let seen: Headers | null = null
    server.use(
      http.get('*/api/v1/auth/me', ({ request }) => {
        seen = request.headers
        return HttpResponse.json({ data: 1, request_id: 'r' })
      }),
    )
    setCsrfToken('csrf-abc')
    await apiGet('/auth/me')
    expect(seen!.get('x-csrf-token')).toBeNull()
  })

  it('未设置 CSRF 时写操作不带该头', async () => {
    let seen: Headers | null = null
    server.use(
      http.post('*/api/v1/auth/logout', ({ request }) => {
        seen = request.headers
        return HttpResponse.json({ data: null, request_id: 'r' })
      }),
    )
    await apiPost('/auth/logout', {})
    expect(seen!.get('x-csrf-token')).toBeNull()
  })
})

describe('契约漂移护栏（M-03）', () => {
  it('臆造端点被护栏拒绝，错误原样抛出（不包装成 HTTP 0）', async () => {
    await expect(apiGet('/no-such-endpoint')).rejects.toThrow('contract-drift')
    await expect(apiPost('/made/up', {})).rejects.toThrow('contract-drift')
  })

  it('写操作未显式传幂等键时客户端自动生成（B-10）', async () => {
    let seen: Headers | null = null
    server.use(
      http.post('*/api/v1/auth/logout', ({ request }) => {
        seen = request.headers
        return HttpResponse.json({ data: null, request_id: 'r' })
      }),
    )
    await apiPost('/auth/logout', {})
    expect(seen!.get('idempotency-key')).toBeTruthy()
  })
})

describe('错误信封 → ApiError（§7.2）', () => {
  it('409 冲突：code/message/details/request_id 全保留', async () => {
    server.use(
      http.patch('*/api/v1/config-versions/cv-1', () =>
        HttpResponse.json(
          {
            error: { code: 'ETAG_MISMATCH', message: '版本冲突', details: { current_version: 3 } },
            request_id: 'req-9',
          },
          { status: 409 },
        ),
      ),
    )
    const err = await apiPatch('/config-versions/cv-1', {}, { ifMatch: 'W/"old"' }).catch((e: unknown) => e)
    expect(err).toBeInstanceOf(ApiError)
    const apiErr = err as ApiError
    expect(apiErr.status).toBe(409)
    expect(apiErr.code).toBe('ETAG_MISMATCH')
    expect(apiErr.message).toBe('版本冲突')
    expect(apiErr.requestId).toBe('req-9')
    expect(apiErr.details).toEqual({ current_version: 3 })
    expect(apiErr.userMessage).toContain('req-9')
  })

  it('body 无 request_id 时回退 x-request-id 响应头', async () => {
    server.use(
      http.get('*/api/v1/nodes', () =>
        HttpResponse.json(
          { error: { code: 'INTERNAL', message: '内部错误' } },
          { status: 500, headers: { 'x-request-id': 'hdr-7' } },
        ),
      ),
    )
    const err = (await apiGet('/nodes').catch((e: unknown) => e)) as ApiError
    expect(err.requestId).toBe('hdr-7')
    expect(err.code).toBe('INTERNAL')
  })

  it('非 JSON 信封错误降级为 UNKNOWN，不抛原始异常', async () => {
    server.use(http.get('*/api/v1/backups', () => new HttpResponse('bad gateway', { status: 502 })))
    const err = (await apiGet('/backups').catch((e: unknown) => e)) as ApiError
    expect(err).toBeInstanceOf(ApiError)
    expect(err.status).toBe(502)
    expect(err.code).toBe('UNKNOWN')
    expect(err.message).toContain('502')
  })
})

describe('401 会话过期联动', () => {
  it('401 清空登录态并跳转 /login?expired=1', async () => {
    // N-m5：路由适配器在 router 模块加载时注入（main.ts 启动即 import router）。
    // 测试须在触发 401 前加载 router，镜像真实应用的初始化顺序，适配器才已绑定。
    const { default: router } = await import('@/router')
    const auth = useAuthStore()
    auth.user = {
      id: 'u1',
      username: 'admin',
      display_name: '管理员',
      status: 'active',
      roles: ['system_admin'],
      grants: [{ role: 'system_admin', scope_type: 'global', scope_id: '' }],
      permissions: ['runtimes:read'],
    }
    auth.permissions = ['runtimes:read']
    auth.ready = true
    setCsrfToken('old-token')

    server.use(
      http.get('*/api/v1/auth/me', () =>
        HttpResponse.json({ error: { code: 'UNAUTHORIZED', message: '会话已过期' }, request_id: 'r' }, { status: 401 }),
      ),
    )
    const err = (await apiGet('/auth/me').catch((e: unknown) => e)) as ApiError
    expect(err.status).toBe(401)
    // 拦截器回调 → auth.handleSessionExpired → 路由跳转为异步链路
    await vi.waitFor(() => {
      expect(auth.user).toBeNull()
      expect(auth.permissions).toEqual([])
    })
    await vi.waitFor(() => {
      expect(router.currentRoute.value.path).toBe('/login')
      expect(router.currentRoute.value.query.expired).toBe('1')
    })
  })
})

describe('Mock / 真实后端一键切换（VITE_USE_MOCK / VITE_API_BASE_URL）', () => {
  it('VITE_USE_MOCK=true 显式启用 Mock（即使配置了真实基址）', () => {
    vi.stubEnv('VITE_USE_MOCK', 'true')
    vi.stubEnv('VITE_API_BASE_URL', 'https://real.example.com')
    expect(useMock()).toBe(true)
  })
  it('VITE_USE_MOCK=false 显式关闭 Mock', () => {
    vi.stubEnv('VITE_USE_MOCK', 'false')
    expect(useMock()).toBe(false)
  })
  it('未显式指定时：有 VITE_API_BASE_URL → 真实后端', () => {
    vi.stubEnv('VITE_USE_MOCK', '')
    vi.stubEnv('VITE_API_BASE_URL', 'https://real.example.com')
    expect(useMock()).toBe(false)
  })
  it('未显式指定且无基址 → 默认 Mock', () => {
    vi.stubEnv('VITE_USE_MOCK', '')
    vi.stubEnv('VITE_API_BASE_URL', '')
    expect(useMock()).toBe(true)
  })
})