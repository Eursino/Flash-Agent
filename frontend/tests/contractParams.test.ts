// @vitest-environment jsdom
/**
 * 第 2 轮契约参数护栏（B-11 / B-12 / N-M1 / N-M2 防再犯）。
 *
 * 第 1 轮护栏（src/api/contract.ts）只校验 method+path，不校验 query/body 取值域，
 * 因此没拦住 page_size=200（契约 le=100）与 timeout=600（契约 le=300）。本文件补齐：
 *  1. B-11：Artifact 发布 URL 必须命中契约真实路径（/profiles/{pid}/artifacts/{aid}:publish）。
 *  2. B-12：源码静态扫描——所有 page_size 字面量 ≤100；apiList 超限截断；apiListAll 逐页取全。
 *  3. B-12：MSW mock paginate 上限镜像契约 100（超限抛 400，而非旧 mock 的宽容 200）。
 *  4. N-M1：测试超时上限 300（validateTestTimeout + 表单 :max 静态断言）。
 *  5. N-M2：runtime-groups members handler 已注册（POST/DELETE）。
 */
import { readFileSync, readdirSync } from 'node:fs'
import { resolve } from 'node:path'
import { setActivePinia, createPinia } from 'pinia'
import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'
import { apiList, apiListAll, MAX_PAGE_SIZE } from '@/api/client'
import { matchContractPath } from '@/api/contract'
import { profilesApi } from '@/api/modules/profiles'
import { paginate } from '@/mocks/helpers'
import { validateTestTimeout, LIMITS } from '@/utils/validation'

vi.mock('@/views/LoginView.vue', () => ({ default: { render: () => null } }))

const server = setupServer()
beforeAll(() => server.listen({ onUnhandledRequest: 'error' }))
afterEach(() => { server.resetHandlers(); vi.unstubAllEnvs() })
afterAll(() => server.close())
beforeEach(() => setActivePinia(createPinia()))

const SRC = resolve(process.cwd(), 'src')
function walk(dir: string, exts: string[]): string[] {
  const out: string[] = []
  for (const e of readdirSync(dir, { withFileTypes: true })) {
    const p = `${dir}/${e.name}`
    if (e.isDirectory()) out.push(...walk(p, exts))
    else if (exts.some((x) => e.name.endsWith(x))) out.push(p)
  }
  return out
}

describe('B-11 Artifact 发布路径命中契约', () => {
  it('publish URL 归一化到 /profiles/{profile_id}/artifacts/{artifact_id}:publish', () => {
    expect(matchContractPath('post', '/profiles/p1/artifacts/a1:publish'))
      .toBe('/api/v1/profiles/{profile_id}/artifacts/{artifact_id}:publish')
  })

  it('旧的臆造路径 POST /profile-artifacts/{id}:publish 不命中契约（仅 GET 存在）', () => {
    expect(matchContractPath('post', '/profile-artifacts/a1:publish')).toBeNull()
    expect(matchContractPath('get', '/profile-artifacts/a1'))
      .toBe('/api/v1/profile-artifacts/{artifact_id}')
  })

  it('profilesApi.publishArtifact 实际发出的请求命中契约路径', async () => {
    let captured = ''
    server.use(
      http.post('*/api/v1/profiles/:pid/artifacts/:aid', ({ request }) => {
        captured = new URL(request.url).pathname
        return HttpResponse.json({ data: { id: 'a1', status: 'published' }, request_id: 'r' })
      }),
    )
    await profilesApi.publishArtifact('p1', 'a1')
    expect(captured).toBe('/api/v1/profiles/p1/artifacts/a1:publish')
  })
})

describe('B-12 page_size 契约上限 100', () => {
  it('源码静态扫描：api/modules 与 views 中所有 page_size 字面量 ≤100', () => {
    const files = [
      ...walk(`${SRC}/api/modules`, ['.ts']),
      ...walk(`${SRC}/views`, ['.vue']),
    ]
    const offenders: string[] = []
    const re = /page_size\s*[:=]\s*(\d+)/g
    for (const f of files) {
      const text = readFileSync(f, 'utf8')
      let m: RegExpExecArray | null
      while ((m = re.exec(text)) !== null) {
        if (Number(m[1]) > 100) offenders.push(`${f.replace(SRC, 'src')}: page_size=${m[1]}`)
      }
    }
    expect(offenders).toEqual([])
  })

  it('MAX_PAGE_SIZE 常量等于契约上限 100', () => {
    expect(MAX_PAGE_SIZE).toBe(100)
  })

  it('apiList 对超限 page_size 截断到 100（真实后端会 400）', async () => {
    let seen = ''
    server.use(
      http.get('*/api/v1/runtimes', ({ request }) => {
        seen = new URL(request.url).searchParams.get('page_size') ?? ''
        return HttpResponse.json({ items: [], total: 0, page: 1, page_size: 100, request_id: 'r' })
      }),
    )
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {})
    await apiList('/runtimes', { page_size: 200 })
    expect(seen).toBe('100')
    warn.mockRestore()
  })

  it('apiListAll 按 100/页逐页取全（total=250 → 3 页 250 条）', async () => {
    const all = Array.from({ length: 250 }, (_, i) => ({ id: `rt-${i}` }))
    const sizes: string[] = []
    server.use(
      http.get('*/api/v1/runtimes', ({ request }) => {
        const u = new URL(request.url)
        const page = Number(u.searchParams.get('page') ?? 1)
        sizes.push(u.searchParams.get('page_size') ?? '')
        const start = (page - 1) * 100
        return HttpResponse.json({
          items: all.slice(start, start + 100), total: 250, page, page_size: 100, request_id: 'r',
        })
      }),
    )
    const items = await apiListAll<{ id: string }>('/runtimes')
    expect(items).toHaveLength(250)
    expect(sizes).toEqual(['100', '100', '100'])
  })
})

describe('B-12 MSW mock paginate 镜像契约上限 100', () => {
  const items = Array.from({ length: 5 }, (_, i) => ({ id: i }))
  it('page_size=100 正常', () => {
    const p = paginate(items, new URL('http://x/api/v1/runtimes?page_size=100'))
    expect(p.page_size).toBe(100)
  })
  it('page_size=200 抛 400 VALIDATION_ERROR（与真实后端一致，不再宽容）', async () => {
    let thrown: unknown
    try {
      paginate(items, new URL('http://x/api/v1/runtimes?page_size=200'))
    } catch (e) { thrown = e }
    expect(thrown).toBeInstanceOf(Response)
    const res = thrown as Response
    expect(res.status).toBe(400)
    const body = await res.json()
    expect(body.error.code).toBe('VALIDATION_ERROR')
    expect(body.error.details.fields[0].msg).toContain('less than or equal to 100')
  })
  it('page_size=0 抛 400', () => {
    expect(() => paginate(items, new URL('http://x/api/v1/runtimes?page_size=0'))).toThrow()
  })
})

describe('N-M1 测试超时上限 300（契约 TestCreate.timeout_seconds le=300）', () => {
  it('LIMITS.TEST_TIMEOUT_MAX === 300', () => {
    expect(LIMITS.TEST_TIMEOUT_MAX).toBe(300)
  })
  it('validateTestTimeout：300 通过，301/600 拒绝', () => {
    expect(validateTestTimeout(300)).toBeNull()
    expect(validateTestTimeout(301)).not.toBeNull()
    expect(validateTestTimeout(600)).not.toBeNull()
  })
  it('TestCenterView 表单 :max="300"，无残留 :max="600"', () => {
    const text = readFileSync(`${SRC}/views/TestCenterView.vue`, 'utf8')
    expect(text).toContain(':max="300"')
    expect(text).not.toContain(':max="600"')
  })
})

describe('N-M2 runtime-groups members handler 已注册', () => {
  it('resources.ts 注册 POST 与 DELETE /runtime-groups/:id/members', () => {
    const text = readFileSync(`${SRC}/mocks/handlers/resources.ts`, 'utf8')
    expect(text).toContain('http.post(`${API}/runtime-groups/:id/members`')
    expect(text).toContain('http.delete(`${API}/runtime-groups/:id/members`')
  })
})