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
  apiPost,
  apiPut,
  setCsrfToken,
  useMock,
} from '@/api/client'
import { useAuthStore } from '@/stores/auth'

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
  it('apiGet 返回 data 字段而非整个信封', async () => {
    server.use(
      http.get('*/api/v1/ping', () =>
        HttpResponse.json({ data: { ok: true, n: 42 }, request_id: 'req-1' }),
      ),
    )
    expect(await apiGet<{ ok: boolean; n: number }>('/ping')).toEqual({ ok: true, n: 42 })
  })

  it('apiPost/apiPut/apiDelete 同样解包', async () => {
    server.use(
      http.post('*/api/v1/things', () => HttpResponse.json({ data: { id: 't1' }, request_id: 'r' })),
      http.put('*/api/v1/things/t1', () => HttpResponse.json({ data: { id: 't1', v: 2 }, request_id: 'r' })),
      http.delete('*/api/v1/things/t1', () => HttpResponse.json({ data: null, request_id: 'r' })),
    )
    expect(await apiPost('/things', { name: 'x' })).toEqual({ id: 't1' })
    expect(await apiPut('/things/t1', { name: 'y' })).toEqual({ id: 't1', v: 2 })
    expect(await apiDelete('/things/t1')).toBeNull()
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
      http.post('*/api/v1/things', ({ request }) => {
        seen = request.headers
        return HttpResponse.json({ data: { id: 't1' }, request_id: 'r' })
      }),
    )
    setCsrfToken('csrf-abc')
    await apiPost('/things', { name: 'x' }, { idempotencyKey: 'idem-1', ifMatch: 'W/"v3"' })
    expect(seen!.get('idempotency-key')).toBe('idem-1')
    expect(seen!.get('if-match')).toBe('W/"v3"')
    expect(seen!.get('x-csrf-token')).toBe('csrf-abc')
  })

  it('GET 不附带 CSRF token', async () => {
    let seen: Headers | null = null
    server.use(
      http.get('*/api/v1/ping', ({ request }) => {
        seen = request.headers
        return HttpResponse.json({ data: 1, request_id: 'r' })
      }),
    )
    setCsrfToken('csrf-abc')
    await apiGet('/ping')
    expect(seen!.get('x-csrf-token')).toBeNull()
  })

  it('未设置 CSRF 时写操作不带该头', async () => {
    let seen: Headers | null = null
    server.use(
      http.post('*/api/v1/things', ({ request }) => {
        seen = request.headers
        return HttpResponse.json({ data: null, request_id: 'r' })
      }),
    )
    await apiPost('/things', {})
    expect(seen!.get('x-csrf-token')).toBeNull()
  })
})

describe('错误信封 → ApiError（§7.2）', () => {
  it('409 冲突：code/message/details/request_id 全保留', async () => {
    server.use(
      http.put('*/api/v1/config/x', () =>
        HttpResponse.json(
          {
            error: { code: 'CONFLICT', message: '版本冲突', details: { current_version: 3 } },
            request_id: 'req-9',
          },
          { status: 409 },
        ),
      ),
    )
    const err = await apiPut('/config/x', {}).catch((e: unknown) => e)
    expect(err).toBeInstanceOf(ApiError)
    const apiErr = err as ApiError
    expect(apiErr.status).toBe(409)
    expect(apiErr.code).toBe('CONFLICT')
    expect(apiErr.message).toBe('版本冲突')
    expect(apiErr.requestId).toBe('req-9')
    expect(apiErr.details).toEqual({ current_version: 3 })
    expect(apiErr.userMessage).toContain('req-9')
  })

  it('body 无 request_id 时回退 x-request-id 响应头', async () => {
    server.use(
      http.get('*/api/v1/boom', () =>
        HttpResponse.json(
          { error: { code: 'INTERNAL', message: '内部错误' } },
          { status: 500, headers: { 'x-request-id': 'hdr-7' } },
        ),
      ),
    )
    const err = (await apiGet('/boom').catch((e: unknown) => e)) as ApiError
    expect(err.requestId).toBe('hdr-7')
    expect(err.code).toBe('INTERNAL')
  })

  it('非 JSON 信封错误降级为 UNKNOWN，不抛原始异常', async () => {
    server.use(http.get('*/api/v1/gw', () => new HttpResponse('bad gateway', { status: 502 })))
    const err = (await apiGet('/gw').catch((e: unknown) => e)) as ApiError
    expect(err).toBeInstanceOf(ApiError)
    expect(err.status).toBe(502)
    expect(err.code).toBe('UNKNOWN')
    expect(err.message).toContain('502')
  })
})

describe('401 会话过期联动', () => {
  it('401 清空登录态并跳转 /login?expired=1', async () => {
    const auth = useAuthStore()
    auth.user = {
      id: 'u1',
      username: 'admin',
      display_name: '管理员',
      status: 'active',
      roles: [{ role: 'system_admin', scope_type: 'global', scope_id: '' }],
      last_login_at: null,
      created_at: '',
      updated_at: '',
    }
    auth.permissions = ['overview:view']
    auth.ready = true
    setCsrfToken('old-token')

    server.use(
      http.get('*/api/v1/protected', () =>
        HttpResponse.json({ error: { code: 'UNAUTHORIZED', message: '会话已过期' }, request_id: 'r' }, { status: 401 }),
      ),
    )
    const err = (await apiGet('/protected').catch((e: unknown) => e)) as ApiError
    expect(err.status).toBe(401)
    // 拦截器内动态 import + 路由跳转为异步链路
    await vi.waitFor(() => {
      expect(auth.user).toBeNull()
      expect(auth.permissions).toEqual([])
    })
    const { default: router } = await import('@/router')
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