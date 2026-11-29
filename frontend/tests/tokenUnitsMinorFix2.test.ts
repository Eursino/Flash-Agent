// @vitest-environment jsdom
/**
 * v1.2.1 TOKEN-UNITS-FE-FIX2（t_5743161e）R2 残留 2 MINOR 证伪（基线 9dfe7b9 红 → 修复绿）。
 *
 * MINOR-1：publish 归一被 inlined 门控 —— 基线 config.ts publish 仅在 inlineRes.inlined
 *   为真时归一；非内联路径（无 profile 引用的普通配置）存量/边缘写入的字符串单位原样发布，
 *   与真实后端 publish_version（normalize_token_units 无条件执行，config_service.py:833-834）
 *   不同源。修复：归一前置（normalizeWriteBody，与 create/update 同源），仅「值变化」
 *   （镜像 `if inlined != body:` 值相等）才重新校验 + 刷新 sha。
 *
 * MINOR-2：18 位 >2^53 归一精度损失 —— 基线 normalizeTokenUnits 经 parseTokenLimit 的
 *   Number 出口，'111111111111111111' → 111111111111111100（末位丢失），即使随后被范围
 *   守卫拒绝，中间态/错误文案/sha 均已失真。修复：归一内核 BigInt 全程（parseTokenLimitBigInt），
 *   输出边界 |v| ≤ MAX_SAFE_INTEGER → number（无损往返），超出保留 BigInt；
 *   jsonStringifyExact 序列化为精确整数字面量（镜像 json.dumps），typeOk/walk/pyRepr 同源。
 *
 * 期望值全部由 13_probe_minor2_bigint.py 对真实后端 83b0db0 实算锁定（非手写期望）：
 *   SHA_BIG_CREATE  = 16b16c…（精确 int 归一后 canonical_json+sha256）
 *   SHA_BIG_ROUNDED = 555962…（基线 FE Number 舍入中间态口径 —— 证伪对照）
 *   SHA_BIG_PATCH   = e8f60e…（PATCH 18 位值归一后）
 *   SHA_NORMALIZED / SHA_RAW 沿用前卡 probe_major1_body.py（384K/1M）。
 */
import { afterAll, beforeAll, describe, expect, it, vi } from 'vitest'
import { setupServer } from 'msw/node'
import { apiPatch, apiPost, ApiError } from '@/api/client'
import { authHandlers } from '@/mocks/handlers/auth'
import { resourceHandlers } from '@/mocks/handlers/resources'
import { configHandlers } from '@/mocks/handlers/config'
import { opsHandlers } from '@/mocks/handlers/ops'
import { adminHandlers } from '@/mocks/handlers/admin'
import { deviceHandlers } from '@/mocks/handlers/device'
import { configVersions, DEMO_PASSWORD, initDb, sha256Hex } from '@/mocks/db'
import {
  canonicalJsonString, jsonStringifyExact, normalizeTokenUnits, validateConfigBody,
} from '@/utils/configSchema'
import { diffJson, formatDiffValue } from '@/utils/diff'
import type { ConfigBody } from '@/api/types'

vi.mock('@/views/LoginView.vue', () => ({ default: { render: () => null } }))

// 384K/1M 字符串 body（前卡 MAJOR-1 探针同源）
const RAW_BODY = {
  provider: {
    base_url: 'https://mock.local/v1',
    model: 'mock-small',
    max_tokens: '384K',
    context_window: '1M',
  },
}
const SHA_RAW = '049208026b2b3f21a812e0198bbac19583f9510a69fba181197098c17deaaadc'
const SHA_NORMALIZED = '90f444bef944e0e63f91b57e5f19a9300dc2b6291f51c2fd33c2d44f632fc3dd'

// 18 位 >2^53 精确值 body（BE 探针 13_probe_minor2_bigint.py 锁定）
const BIG_BODY = {
  provider: {
    base_url: 'https://mock.local/v1',
    model: 'mock-small',
    max_tokens: '111111111111111111',
    context_window: '999999999999999999',
  },
}
const PATCH_BIG_BODY = {
  provider: { ...BIG_BODY.provider, max_tokens: '999999999999999999', context_window: '1M' },
}
const SHA_BIG_CREATE = '16b16c53497b6e5158580d98e1bee30e89086f399959f577780e56c1cb619186' // BE 精确 int 归一后
const SHA_BIG_ROUNDED = '5559629e4591d78fe464ce9cb202f2f961ac477d184e589785ae03afd41f95c5' // 基线 Number 舍入口径（证伪对照）
const SHA_BIG_PATCH = 'e8f60e2edaa53163a25cc986d6417ef619a08ea762b8de022dd95d1790ec6654' // BE PATCH 归一后

interface ProviderBody { provider: Record<string, unknown> }
interface VersionOut { id: string; body: ProviderBody; body_sha256: string; etag: string; status: string }
interface PublishOut { affected_runtime_ids: string[]; version: VersionOut }

/** 模拟存量/边缘写入：把已创建版本的落库 body 换回未归一字符串口径（绕过写入归一的历史数据）。 */
function seedLegacyBody(versionId: string, rawBody: Record<string, unknown>, rawSha: string): void {
  const row = configVersions.find((v) => v.id === versionId)
  if (!row) throw new Error(`version ${versionId} not found`)
  row.body = JSON.parse(JSON.stringify(rawBody)) as ConfigBody
  row.body_sha256 = rawSha
  row.etag = rawSha
  row.status = 'validated'
}

describe('MINOR-1：publish 归一前置 ≡ 真实后端（不被 inlined 门控；证伪 红→绿）', () => {
  const server = setupServer(
    ...authHandlers, ...resourceHandlers, ...configHandlers, ...opsHandlers, ...adminHandlers, ...deviceHandlers,
  )
  beforeAll(async () => {
    await initDb()
    server.listen({ onUnhandledRequest: 'error' })
    await apiPost('/auth/login', { username: 'admin', password: DEMO_PASSWORD })
  })
  afterAll(() => server.close())

  const mkVersion = async (name: string, body: Record<string, unknown>) => {
    const tpl = await apiPost<{ id: string }>('/config-templates', { name, scope_type: 'global', body: RAW_BODY })
    return apiPost<VersionOut>('/config-versions', { template_id: tpl.id, body, change_summary: 't_5743161e' })
  }

  it('publish：非内联存量字符串单位版本 → 落库恒 int + sha/etag=90f444（基线：inlined=false 跳过归一 → 红）', async () => {
    const ver = await mkVersion('minor1-publish-legacy', RAW_BODY)
    seedLegacyBody(ver.id, RAW_BODY, SHA_RAW)
    const out = await apiPost<PublishOut>(`/config-versions/${ver.id}/publish`, {})
    // 归一无条件执行（与 create/update 同源 normalizeWriteBody）：384K→393216、1M→1048576
    expect(out.version.body.provider.max_tokens).toBe(393216)
    expect(out.version.body.provider.context_window).toBe(1048576)
    expect(typeof out.version.body.provider.max_tokens).toBe('number')
    // sha/etag 按归一后口径刷新 = 真实后端探针值；绝非未归一的 049208
    expect(out.version.body_sha256).toBe(SHA_NORMALIZED)
    expect(out.version.body_sha256).not.toBe(SHA_RAW)
    expect(out.version.etag).toBe(SHA_NORMALIZED)
    expect(out.version.status).toBe('published')
    // 落库行独立复核（mock DB 中间态）
    const row = configVersions.find((v) => v.id === ver.id)!
    const rowProvider = row.body.provider as Record<string, unknown>
    expect(rowProvider.max_tokens).toBe(393216)
    expect(row.body_sha256).toBe(await sha256Hex(canonicalJsonString(row.body)))
  })

  it('publish：int body 值未变 → 保留原 sha（镜像后端 `if inlined != body:` 值相等跳过；承重回归）', async () => {
    const ver = await mkVersion('minor1-publish-intact', RAW_BODY) // create 已归一 → sha=90f444
    expect(ver.body_sha256).toBe(SHA_NORMALIZED)
    const validated = await apiPost<{ valid: boolean }>(`/config-versions/${ver.id}/validate`, {})
    expect(validated.valid).toBe(true)
    const out = await apiPost<PublishOut>(`/config-versions/${ver.id}/publish`, {})
    expect(out.version.body_sha256).toBe(SHA_NORMALIZED) // 值未变 → 不重算（后端同源）
    expect(out.version.etag).toBe(SHA_NORMALIZED)
    expect(out.version.body.provider.max_tokens).toBe(393216)
    expect(out.version.status).toBe('published')
  })

  it('publish：存量 18 位字符串版本 → 400 CONFIG_INVALID 且错误文案携带精确数字（MINOR-1+2 联合证伪）', async () => {
    const ver = await mkVersion('minor1-publish-big', RAW_BODY)
    const bigRawSha = await sha256Hex(canonicalJsonString(BIG_BODY)) // 字符串 body（无 BigInt）
    seedLegacyBody(ver.id, BIG_BODY, bigRawSha)
    // 基线：inlined=false → 不归一不校验 → 字符串 body 直接发布（200）→ 本用例红。
    // 修复：归一前置 → BigInt 精确中间态 → 范围守卫拒绝 → 400，文案含精确 18 位值。
    let err: ApiError | null = null
    try {
      await apiPost<PublishOut>(`/config-versions/${ver.id}/publish`, {})
    } catch (e) {
      expect(e).toBeInstanceOf(ApiError)
      err = e as ApiError
    }
    expect(err).not.toBeNull()
    expect(err!.status).toBe(400)
    expect(err!.code).toBe('CONFIG_INVALID')
    const errors = (err!.details.errors ?? []) as string[]
    expect(errors.some((m) => m.includes('111111111111111111 is greater than the maximum of'))).toBe(true)
    // 拒绝后落库行未被污染（写操作前拒绝）
    const row = configVersions.find((v) => v.id === ver.id)!
    expect(row.status).toBe('validated')
    expect(row.body_sha256).toBe(bigRawSha)
  })
})

describe('MINOR-2：归一内核 BigInt 全程 —— >2^53 精确值中间态无损（证伪 红→绿）', () => {
  it('normalizeTokenUnits：18 位精确值 → BigInt 无损（基线 Number → 111111111111111100 红）', () => {
    const { normalized, errors } = normalizeTokenUnits(BIG_BODY)
    expect(errors).toEqual([])
    const p = (normalized as ProviderBody).provider
    expect(typeof p.max_tokens).toBe('bigint')
    expect(p.max_tokens).toBe(BigInt('111111111111111111'))
    expect(typeof p.context_window).toBe('bigint')
    expect(p.context_window).toBe(BigInt('999999999999999999'))
    // 不原地改入参（镜像后端）
    expect(BIG_BODY.provider.max_tokens).toBe('111111111111111111')
  })

  it('normalizeTokenUnits：MAX_SAFE 边界 → number 无损往返；2^53 → BigInt 精确', () => {
    const safe = normalizeTokenUnits({ provider: { max_tokens: '9007199254740991' } })
    const sp = (safe.normalized as ProviderBody).provider
    expect(typeof sp.max_tokens).toBe('number')
    expect(sp.max_tokens).toBe(9007199254740991)
    const over = normalizeTokenUnits({ provider: { max_tokens: '9007199254740992' } })
    const op = (over.normalized as ProviderBody).provider
    expect(typeof op.max_tokens).toBe('bigint')
    expect(op.max_tokens).toBe(BigInt('9007199254740992'))
  })

  it('validateConfigBody：>2^53 被范围守卫拒绝，错误文案携带精确值（即使被拒中间态无损）', () => {
    const { normalized } = normalizeTokenUnits(BIG_BODY)
    const outcome = validateConfigBody(normalized, true)
    expect(outcome.valid).toBe(false)
    // BigInt 按 integer 对待（typeOk 同源）→ 命中的是范围错误而非类型错误；
    // pyRepr(BigInt) 精确十进制（基线：111111111111111100 红）
    expect(outcome.errors.some((m) => m.includes('111111111111111111 is greater than the maximum of'))).toBe(true)
    expect(outcome.errors.some((m) => m.includes('999999999999999999 is greater than the maximum of'))).toBe(true)
    expect(outcome.errors.some((m) => m.includes('is not of type'))).toBe(false)
  })

  it('canonicalJsonString：BigInt → 精确整数字面量（json.dumps 同源；基线 JSON.stringify 抛 TypeError 红）', () => {
    const body = { provider: { max_tokens: BigInt('111111111111111111') } }
    expect(canonicalJsonString(body)).toBe('{"provider":{"max_tokens":111111111111111111}}')
    // 键序无关（canonical sort_keys）
    expect(canonicalJsonString({ b: BigInt('999999999999999999'), a: 1 }))
      .toBe('{"a":1,"b":999999999999999999}')
  })

  it('jsonStringifyExact：无 BigInt 与 JSON.stringify 逐字节一致；有 BigInt 还原精确字面量（含缩进）', () => {
    const plain = { a: 1, b: 'x', c: [1, 2], d: { e: null } }
    expect(jsonStringifyExact(plain)).toBe(JSON.stringify(plain))
    expect(jsonStringifyExact(plain, 2)).toBe(JSON.stringify(plain, null, 2))
    expect(jsonStringifyExact({ n: BigInt('999999999999999999') })).toBe('{"n":999999999999999999}')
    expect(jsonStringifyExact({ n: BigInt('111111111111111111') }, 2)).toBe('{\n  "n": 111111111111111111\n}')
    // 业务字符串含相似前缀也不碰撞（标记每次调用唯一且最终输出不含标记）
    const tricky = { s: '__bigint_0_fake__', n: BigInt('123456789012345678') }
    expect(jsonStringifyExact(tricky)).toBe('{"s":"__bigint_0_fake__","n":123456789012345678}')
  })

  it('diffJson：两个不同 >2^53 精确值判 changed（基线 JSON.stringify 抛 TypeError / 舍入误判 unchanged 红）', () => {
    const a = { provider: { max_tokens: BigInt('111111111111111111') } }
    const b = { provider: { max_tokens: BigInt('111111111111111112') } }
    const entries = diffJson(a, b)
    const changed = entries.filter((e) => e.type === 'changed')
    expect(changed.some((e) => e.path === 'provider.max_tokens')).toBe(true)
    // 相同精确值 → unchanged
    const same = diffJson(a, { provider: { max_tokens: BigInt('111111111111111111') } })
    expect(same.every((e) => e.type === 'unchanged')).toBe(true)
  })

  it('formatDiffValue：BigInt 叶子/含 BigInt 子树精确展示（DiffViewer 承重；基线 JSON.stringify 抛 TypeError 红）', () => {
    expect(formatDiffValue(BigInt('111111111111111111'))).toBe('111111111111111111')
    // added/removed 子树（对象内含 BigInt）—— JSON.stringify 会抛 TypeError
    expect(formatDiffValue({ max_tokens: BigInt('999999999999999999') }))
      .toBe('{"max_tokens":999999999999999999}')
    // 无 BigInt 与 JSON.stringify 逐字节一致（回归承重）
    const plain = { a: 1, b: 'x' }
    expect(formatDiffValue(plain)).toBe(JSON.stringify(plain))
  })
})

describe('MINOR-2 端到端：mock↔真实后端 sha 对拍（18 位精确值；证伪 红→绿）', () => {
  const server = setupServer(
    ...authHandlers, ...resourceHandlers, ...configHandlers, ...opsHandlers, ...adminHandlers, ...deviceHandlers,
  )
  beforeAll(async () => {
    await initDb()
    server.listen({ onUnhandledRequest: 'error' })
    await apiPost('/auth/login', { username: 'admin', password: DEMO_PASSWORD })
  })
  afterAll(() => server.close())

  it('create_version：18 位 body 落库 sha == BE 探针 16b16c…（绝非舍入 555962…）', async () => {
    const tpl = await apiPost<{ id: string }>('/config-templates', {
      name: 'minor2-big-create', scope_type: 'global', body: RAW_BODY,
    })
    const ver = await apiPost<VersionOut>('/config-versions', {
      template_id: tpl.id, body: BIG_BODY, change_summary: 'MINOR-2 证伪',
    })
    // 权威断言：sha = 真实后端 83b0db0 精确 int 归一后 canonical_json+sha256
    expect(ver.body_sha256).toBe(SHA_BIG_CREATE)
    expect(ver.body_sha256).not.toBe(SHA_BIG_ROUNDED)
    expect(ver.etag).toBe(SHA_BIG_CREATE)
    // 独立重算：FE canonicalJsonString(归一后 body) 的 sha == 落库 sha（BigInt 全程同源承重）
    const { normalized } = normalizeTokenUnits(BIG_BODY)
    expect(ver.body_sha256).toBe(await sha256Hex(canonicalJsonString(normalized)))
    // mock DB 中间态保留精确 BigInt（>2^53 无损）
    const row = configVersions.find((v) => v.id === ver.id)!
    const rowProvider = row.body.provider as Record<string, unknown>
    expect(rowProvider.max_tokens).toBe(BigInt('111111111111111111'))
    expect(rowProvider.context_window).toBe(BigInt('999999999999999999'))
    // 响应经 JSON 传输后客户端 JSON.parse 舍入（与真实后端 JSON 被 FE 消费一致，非缺陷）；
    // 响应本身必须成功序列化（基线 helpers HttpResponse.json 遇 BigInt 抛 TypeError → 500 红）
    expect(typeof ver.body.provider.max_tokens).toBe('number')
  })

  it('update_version：PATCH 18 位值 → sha == BE 探针 e8f60e…（If-Match 乐观锁）', async () => {
    const tpl = await apiPost<{ id: string }>('/config-templates', {
      name: 'minor2-big-patch', scope_type: 'global', body: RAW_BODY,
    })
    const ver = await apiPost<VersionOut>('/config-versions', { template_id: tpl.id, body: RAW_BODY })
    expect(ver.body_sha256).toBe(SHA_NORMALIZED)
    const updated = await apiPatch<VersionOut>(
      `/config-versions/${ver.id}`, { body: PATCH_BIG_BODY }, { ifMatch: ver.etag },
    )
    expect(updated.body_sha256).toBe(SHA_BIG_PATCH)
    expect(updated.etag).toBe(SHA_BIG_PATCH)
    const { normalized } = normalizeTokenUnits(PATCH_BIG_BODY)
    expect(updated.body_sha256).toBe(await sha256Hex(canonicalJsonString(normalized)))
    const row = configVersions.find((v) => v.id === ver.id)!
    const rowProvider = row.body.provider as Record<string, unknown>
    expect(rowProvider.max_tokens).toBe(BigInt('999999999999999999'))
    expect(rowProvider.context_window).toBe(1048576) // 1M ≤ MAX_SAFE → number
  })
})