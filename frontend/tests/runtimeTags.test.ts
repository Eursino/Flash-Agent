// @vitest-environment jsdom
/**
 * R6-P3-1 Runtime 标签：规范化镜像 × MSW 全链路 × 服务端 AND 过滤。
 *
 * 契约单源 backend console/api/routes/fleet.py（R6 D3/D4/D5 实测通过，D6 前端缺入口）：
 * - 规范化：空白压缩 → 非空 → ≤32 字符 → 字符集 [\w .:+-]（含 CJK）→
 *   大小写不敏感去重保留首个写法 → ≤20 个；错误码 INVALID_TAG / TOO_MANY_TAGS。
 * - GET /runtimes?tag=a&tag=b：重复键 AND 交集（大小写不敏感）；非法字符集 400。
 * - PUT 整体覆盖幂等（空数组=清空）；DELETE 未命中 404 TAG_NOT_FOUND。
 *
 * 本文件走真实 src/mocks handlers × 真实 apiList/apiGet/apiPut/apiDelete × 真实登录，
 * 与 mockListEnvelope.test.ts 同一组合口径（R3-M1 教训：不测组合就会漏信封/链路缺陷）。
 */
import { setActivePinia, createPinia } from 'pinia'
import { afterAll, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'
import { setupServer } from 'msw/node'
import { apiGet, apiList, apiPost, apiPut, http } from '@/api/client'
import {
  MAX_TAGS_PER_RUNTIME,
  TAG_MAX_LEN,
  normalizeTags,
  runtimeTagsApi,
  sortTags,
  tagFilterQuery,
  validateTag,
} from '@/api/modules/runtime-tags'
import { authHandlers } from '@/mocks/handlers/auth'
import { resourceHandlers } from '@/mocks/handlers/resources'
import { DEMO_PASSWORD, initDb, resetRuntimeTags, runtimeTags } from '@/mocks/db'
import type { RuntimeInfo, RuntimeTagSummary } from '@/api/types'

vi.mock('@/views/LoginView.vue', () => ({ default: { render: () => null } }))

const server = setupServer(...authHandlers, ...resourceHandlers)

beforeAll(async () => {
  await initDb()
  server.listen({ onUnhandledRequest: 'error' })
  setActivePinia(createPinia())
  await apiPost('/auth/login', { username: 'admin', password: DEMO_PASSWORD })
})
afterAll(() => server.close())
// 每个用例从种子标签出发（写操作互不污染）
beforeEach(() => resetRuntimeTags())

describe('normalizeTags：逐字镜像 fleet.py::_normalize_tags', () => {
  it('空白压缩 + 大小写不敏感去重保留首个写法', () => {
    const r = normalizeTags(['  生产   环境 ', 'Prod', 'prod', 'PROD'])
    expect(r).toEqual({ ok: true, tags: ['生产 环境', 'Prod'] })
  })

  it('CJK / 数字 / 下划线 / 空格与 . : + - 合法（Python \\w 含 CJK）', () => {
    const r = normalizeTags(['生产', 'canary-1', 'v2.0', 'a_b', 'x:y', 'k+z', '带 空格'])
    expect(r.ok).toBe(true)
  })

  it('空标签 → INVALID_TAG「标签不能为空」', () => {
    expect(normalizeTags(['   '])).toEqual({
      ok: false,
      error: { code: 'INVALID_TAG', message: '标签不能为空' },
    })
  })

  it('超 32 字符 → INVALID_TAG（数码位，与 Python len 同口径）', () => {
    const long = 'a'.repeat(TAG_MAX_LEN + 1)
    const r = normalizeTags([long])
    expect(r.ok).toBe(false)
    if (!r.ok) {
      expect(r.error.code).toBe('INVALID_TAG')
      expect(r.error.message).toBe('标签长度不能超过 32 个字符')
    }
    expect(normalizeTags(['a'.repeat(TAG_MAX_LEN)]).ok).toBe(true)
  })

  it.each(['/ ,', '"', "'", '<', '>', '`', 'a/b', 'env=canary'])(
    '非法字符集 %j → INVALID_TAG（R6 D5：env=canary 实测 400）',
    (bad) => {
      const r = normalizeTags([bad])
      expect(r.ok).toBe(false)
      if (!r.ok) {
        expect(r.error.code).toBe('INVALID_TAG')
        expect(r.error.message).toBe('标签只能包含字母、数字、下划线、空格与 . : + -')
      }
    },
  )

  it('超 20 个 → TOO_MANY_TAGS', () => {
    const many = Array.from({ length: MAX_TAGS_PER_RUNTIME + 1 }, (_, i) => `t${i}`)
    const r = normalizeTags(many)
    expect(r.ok).toBe(false)
    if (!r.ok) {
      expect(r.error.code).toBe('TOO_MANY_TAGS')
      expect(r.error.message).toBe('单台 Runtime 最多 20 个标签')
    }
    expect(normalizeTags(many.slice(0, MAX_TAGS_PER_RUNTIME)).ok).toBe(true)
  })

  it('空白压缩先于字符集校验：tab/换行归一为空格后合法（镜像 split/join）', () => {
    expect(normalizeTags(['a\tb'])).toEqual({ ok: true, tags: ['a b'] })
  })

  it('validateTag 单标签预检 / sortTags 回读排序（lower 主序 + 码位次序，镜像 SQL ORDER BY）', () => {
    expect(validateTag('生产')).toBeNull()
    expect(validateTag('bad/tag')?.code).toBe('INVALID_TAG')
    expect(sortTags(['b', 'A', 'B', 'a'])).toEqual(['A', 'a', 'B', 'b'])
    // CJK：lower() 不变，按码位排序（生 U+751F < 金 U+91D1）
    expect(sortTags(['金融', '生产', 'Canary', 'alpha'])).toEqual([
      'alpha',
      'Canary',
      '生产',
      '金融',
    ])
  })

  it('tagFilterQuery：重复键（无 [] 后缀），CJK 正确编码（空格为 +，URLSearchParams 口径）', () => {
    const qs = tagFilterQuery(['生产', '金融 环境'])
    expect(qs).toBe(`tag=${encodeURIComponent('生产')}&tag=${encodeURIComponent('金融 环境').replace(/%20/g, '+')}`)
    expect(qs).not.toContain('[]')
    // 服务端解码等价性：+ 与 %20 均还原为空格
    expect([...new URLSearchParams(qs).getAll('tag')]).toEqual(['生产', '金融 环境'])
  })
})

describe('标签 CRUD：真实 MSW handlers × 真实 API 客户端', () => {
  it('回读：GET /runtimes/rt-fin-01/tags → 种子标签（服务端排序）', async () => {
    const res = await runtimeTagsApi.get('rt-fin-01')
    expect(res.runtime_id).toBe('rt-fin-01')
    expect(res.tags).toEqual(sortTags(['生产', '金融']))
  })

  it('打标：PUT 整体覆盖 → 回读一致（幂等重放同结果）', async () => {
    const put = await runtimeTagsApi.replace('rt-dev-02', ['灰度', 'canary'])
    expect(put.tags).toEqual(sortTags(['灰度', 'canary']))
    const readback = await runtimeTagsApi.get('rt-dev-02')
    expect(readback.tags).toEqual(put.tags)
    const again = await runtimeTagsApi.replace('rt-dev-02', ['灰度', 'canary'])
    expect(again.tags).toEqual(put.tags)
  })

  it('PUT 非法字符集 → 400 INVALID_TAG，原标签不变（R6 D5 口径）', async () => {
    const before = await runtimeTagsApi.get('rt-fin-01')
    await expect(runtimeTagsApi.replace('rt-fin-01', ['env=canary'])).rejects.toMatchObject({
      status: 400,
      code: 'INVALID_TAG',
    })
    const after = await runtimeTagsApi.get('rt-fin-01')
    expect(after.tags).toEqual(before.tags)
  })

  it('PUT 21 个 → 400（pydantic max_length=20 先于规范化）；非数组 → 400 同形', async () => {
    // 后端 RuntimeTagsUpdate.tags 有 max_length=20：pydantic 层先拒，实机由 errors.py:151-161
    // 统一映射 400 VALIDATION_ERROR（非 422）；_normalize_tags 的 TOO_MANY_TAGS 是纵深防御（见上方单元用例）。
    const many = Array.from({ length: 21 }, (_, i) => `t${i}`)
    await expect(runtimeTagsApi.replace('rt-fin-01', many)).rejects.toMatchObject({
      status: 400,
      code: 'VALIDATION_ERROR',
    })
    await expect(
      apiPut('/runtimes/rt-fin-01/tags', { tags: 'not-a-list' }),
    ).rejects.toMatchObject({ status: 400 })
  })

  it('PUT 空数组 = 清空（契约语义）', async () => {
    await runtimeTagsApi.replace('rt-sup-01', [])
    expect((await runtimeTagsApi.get('rt-sup-01')).tags).toEqual([])
  })

  it('DELETE 单个标签（大小写不敏感）→ 再删 404 TAG_NOT_FOUND', async () => {
    const res = await runtimeTagsApi.remove('rt-fin-01', '金融')
    expect(res.tags).toEqual(['生产'])
    await expect(runtimeTagsApi.remove('rt-fin-01', '金融')).rejects.toMatchObject({
      status: 404,
      code: 'TAG_NOT_FOUND',
    })
  })

  it('不存在的 Runtime → 404 RUNTIME_NOT_FOUND', async () => {
    await expect(runtimeTagsApi.get('rt-nope')).rejects.toMatchObject({
      status: 404,
      code: 'RUNTIME_NOT_FOUND',
    })
  })

  it('全量标签表：GET /runtime-tags 平铺信封 + runtime_count 聚合', async () => {
    const page = await runtimeTagsApi.vocabulary({ page: 1, page_size: 100 })
    expect(page.items.length).toBeGreaterThan(0)
    const prod = page.items.find((t: RuntimeTagSummary) => t.tag === '生产')
    expect(prod?.runtime_count).toBe(3) // rt-fin-01/02/03
    // wire 级平铺信封（B-01/R3-M1）：原始响应顶层即 items/total，无 data 包裹
    const raw = (await http.get('/runtime-tags?page=1&page_size=100')).data as Record<string, unknown>
    expect(raw).toHaveProperty('items')
    expect(raw).toHaveProperty('total')
    expect(raw).not.toHaveProperty('data')
  })
})

describe('服务端 ?tag= AND 过滤（R6 D4：跨页交集，大小写不敏感）', () => {
  it('单标签：生产 → 3 台（rt-fin-01/02/03）', async () => {
    const page = await runtimeTagsApi.listByTags(['生产'])
    expect(page.items.map((r: RuntimeInfo) => r.id).sort()).toEqual([
      'rt-fin-01',
      'rt-fin-02',
      'rt-fin-03',
    ])
    expect(page.total).toBe(3)
  })

  it('多标签 AND：生产+金融 → 仅 rt-fin-01/02（rt-fin-03 只有生产，被交集排除）', async () => {
    const page = await runtimeTagsApi.listByTags(['生产', '金融'])
    expect(page.items.map((r: RuntimeInfo) => r.id).sort()).toEqual(['rt-fin-01', 'rt-fin-02'])
    expect(page.total).toBe(2)
  })

  it('大小写不敏感：DEV 命中 dev', async () => {
    const page = await runtimeTagsApi.listByTags(['DEV'])
    expect(page.items.map((r: RuntimeInfo) => r.id)).toEqual(['rt-dev-01'])
  })

  it('逗号分隔多值与重复键等价（后端 _multi_values）', async () => {
    const page = await apiList<RuntimeInfo>('/runtimes', {
      page: 1,
      page_size: 20,
      tag: '生产,金融',
    })
    expect(page.items.map((r) => r.id).sort()).toEqual(['rt-fin-01', 'rt-fin-02'])
  })

  it('非法字符集 → 400 INVALID_TAG（R6 报告 env=canary 实测）', async () => {
    await expect(runtimeTagsApi.listByTags(['env=canary'])).rejects.toMatchObject({
      status: 400,
      code: 'INVALID_TAG',
    })
  })

  it('无匹配标签 → 空列表 total=0（非报错）', async () => {
    const page = await runtimeTagsApi.listByTags(['不存在的标签'])
    expect(page.items).toEqual([])
    expect(page.total).toBe(0)
  })

  it('列表/详情出参含 tags（CM-006：RuntimeOut 同口径）', async () => {
    const page = await apiList<RuntimeInfo>('/runtimes', { page: 1, page_size: 100 })
    const fin01 = page.items.find((r) => r.id === 'rt-fin-01')
    expect(fin01?.tags).toEqual(sortTags(['生产', '金融']))
    const detail = await apiGet<RuntimeInfo>('/runtimes/rt-fin-01')
    expect(detail.tags).toEqual(sortTags(['生产', '金融']))
    // 新建 Runtime 初始无标签
    expect(runtimeTags.get('rt-fin-01')).toBeDefined()
  })
})