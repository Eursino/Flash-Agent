// @vitest-environment jsdom
/**
 * v1.2.1 TOKEN-UNITS-FE-FIX3（t_a27c4c9f）R3 残留 MINOR-3 证伪（基线 d6a6bba 红 → 修复绿）。
 *
 * MINOR-3：归一内核不幂等 —— parseTokenLimitCore 对 typeof bigint 落 rejectTokenValue，
 *   对「已含 BigInt（已归一）的 body」二次归一（validateConfigBody 校验前再归一 / publish
 *   归一前置）会多出 2 条后端不会产生的「不是合法的 token 数」错误。后端 parse_token_limit
 *   对 int 原样返回（isinstance(value, int) → _bounded(value, value)，providers.py:385），
 *   normalize_token_units 对已 int body 恒等零错误 —— FE BigInt 即 Python int 的镜像，
 *   必须同口径幂等。修复：parseTokenLimitCore 增加 bigint 分支（走 boundedTokenValue，
 *   int64 量级守卫不变），四态（已 int/已 BigInt/字符串单位/纯数字串）归一全路径幂等。
 *
 * 期望值全部由 t_a27c4c9f_probe_be_idempotent.py 对真实后端 83b0db0 实算锁定（非手写）：
 *   BE_PARTIAL_ERRORS   = validate_config_body(int body, partial=True) 的 2 条范围文案（逐字）
 *   BE_I64_OVERFLOW_MSG = parse_token_limit(int64+1) 的「超出可表示范围」文案（逐字）
 *   SHA_BIG/SHA_UNIT/SHA_DIGIT = normalize 后 canonical_json+sha256（16b16c/90f444/04576e）
 *
 * 同类闭合自查：归一调用点 create_template/update_template/create_version/update_version/
 *   publish（mocks/handlers/config.ts normalizeWriteBody）+ validate（validateConfigBody
 *   内部归一）全部经 parseTokenLimitCore 单点 —— 内核幂等即全路径幂等。UI 校验
 *   （utils/validation.ts / ProviderView.vue parseTokenLimit）同源受益，判定不放宽。
 */
import { afterAll, beforeAll, describe, expect, it, vi } from 'vitest'
import { setupServer } from 'msw/node'
import { apiPatch, apiPost } from '@/api/client'
import { authHandlers } from '@/mocks/handlers/auth'
import { resourceHandlers } from '@/mocks/handlers/resources'
import { configHandlers } from '@/mocks/handlers/config'
import { opsHandlers } from '@/mocks/handlers/ops'
import { adminHandlers } from '@/mocks/handlers/admin'
import { deviceHandlers } from '@/mocks/handlers/device'
import { configVersions, DEMO_PASSWORD, initDb, sha256Hex } from '@/mocks/db'
import {
  canonicalJsonString, coerceTokenLimit, normalizeTokenUnits, parseTokenLimit,
  parseTokenLimitBigInt, TokenUnitError, tokenValueErrorMessage, validateConfigBody,
} from '@/utils/configSchema'

vi.mock('@/views/LoginView.vue', () => ({ default: { render: () => null } }))

const P = { base_url: 'https://mock.local/v1', model: 'mock-small' }
// 四态 body（已 int / 已 BigInt / 字符串单位 / 纯数字串）
const INT_SMALL_BODY = { provider: { ...P, max_tokens: 393216, context_window: 1048576 } }
const BIG_NORM_BODY = { provider: { ...P, max_tokens: BigInt('111111111111111111'), context_window: BigInt('999999999999999999') } }
const BIG_SAFE_BODY = { provider: { ...P, max_tokens: BigInt('393216'), context_window: BigInt('1048576') } }
const UNIT_BODY = { provider: { ...P, max_tokens: '384K', context_window: '1M' } }
const DIGIT_BODY = { provider: { ...P, max_tokens: '262144', context_window: '1048576' } }
const BIG_STR_BODY = { provider: { ...P, max_tokens: '111111111111111111', context_window: '999999999999999999' } }

// BE 83b0db0 探针锁定（t_a27c4c9f_probe_be_idempotent.py，真函数实算）
const BE_PARTIAL_ERRORS = [
  'provider/context_window: 999999999999999999 is greater than the maximum of 1048576',
  'provider/max_tokens: 111111111111111111 is greater than the maximum of 393216',
]
const BE_I64_OVERFLOW_MSG = '9223372036854775808 超出 token 数可表示范围（最大 9223372036854775807）：请写整数或带 K/M 单位的字符串（如 262144、262k、384K、1M）'
const SHA_BIG = '16b16c53497b6e5158580d98e1bee30e89086f399959f577780e56c1cb619186'
const SHA_UNIT = '90f444bef944e0e63f91b57e5f19a9300dc2b6291f51c2fd33c2d44f632fc3dd'
const SHA_DIGIT = '04576e7045ff0a94866aaa0e6fc2fcc8fc65276e534adc534493e5cb0d35a1b8'

interface ProviderBody { provider: Record<string, unknown> }
interface VersionOut { id: string; body: ProviderBody; body_sha256: string; etag: string; status: string }
interface PublishOut { affected_runtime_ids: string[]; version: VersionOut }
interface ValidateOut { valid: boolean; errors: string[]; issues: unknown[] }

describe('MINOR-3 内核：parseTokenLimitCore 接受已归一 BigInt（≡ 后端 int 原样返回；证伪 红→绿）', () => {
  it('parseTokenLimitBigInt：已归一 BigInt 再解析恒等（小值/18位/MAX_SAFE/int64 上界；基线拒绝 BigInt → 红）', () => {
    for (const s of ['393216', '111111111111111111', '9007199254740991', '9223372036854775807']) {
      expect(parseTokenLimitBigInt(BigInt(s))).toBe(BigInt(s))
    }
  })

  it('parseTokenLimitBigInt：超 int64 的 BigInt → 「超出可表示范围」文案与后端逐字同源（基线误报「不是合法的 token 数」→ 红）', () => {
    let err: TokenUnitError | null = null
    try {
      parseTokenLimitBigInt(BigInt('9223372036854775808'))
    } catch (e) {
      expect(e).toBeInstanceOf(TokenUnitError)
      err = e as TokenUnitError
    }
    expect(err).not.toBeNull()
    expect(err!.message).toBe(BE_I64_OVERFLOW_MSG)
  })

  it('parseTokenLimit/coerceTokenLimit：BigInt 走 int 路径（基线 Number 出口抛错 / coerce 回落 fallback → 红）', () => {
    expect(parseTokenLimit(BigInt('1048576'))).toBe(1048576)
    expect(coerceTokenLimit(BigInt('393216'), 0)).toBe(393216)
    // >2^53 的 Number 出口舍入是已文档化边界（≡ JSON.parse 消费真实后端）；承重断言：不回落 fallback
    expect(coerceTokenLimit(BigInt('111111111111111111'), 0)).toBe(Number(BigInt('111111111111111111')))
    expect(coerceTokenLimit(BigInt('111111111111111111'), 0)).not.toBe(0)
  })

  it('非整数态仍 fail-closed 拒绝（回归守卫：bool/非整数 float/null/对象/1G；基线本就绿）', () => {
    for (const v of [true, false, 1.5, null, undefined, {}, '1G']) {
      let err: TokenUnitError | null = null
      try {
        parseTokenLimitBigInt(v)
      } catch (e) {
        expect(e).toBeInstanceOf(TokenUnitError)
        err = e as TokenUnitError
      }
      expect(err).not.toBeNull()
    }
    // bool 文案同源（pyRepr 镜像 Python repr）
    let boolMsg = ''
    try {
      parseTokenLimitBigInt(true)
    } catch (e) {
      boolMsg = (e as TokenUnitError).message
    }
    expect(boolMsg).toBe(tokenValueErrorMessage(true))
  })
})

describe('MINOR-3 归一幂等：四态二次/三次归一恒等 + 零额外文案（证伪 红→绿）', () => {
  it.each([
    ['已 int', INT_SMALL_BODY],
    ['已 BigInt（>2^53）', BIG_NORM_BODY],
    ['已 BigInt（≤MAX_SAFE）', BIG_SAFE_BODY],
    ['字符串单位', UNIT_BODY],
    ['纯数字串', DIGIT_BODY],
  ])('normalizeTokenUnits：%s 态 n1≡n2≡n3 且各遍 errors=[]（基线 BigInt 态首遍即多 2 条 → 红）', (_name, body) => {
    const inputCanonical = canonicalJsonString(body)
    const n1 = normalizeTokenUnits(body)
    const n2 = normalizeTokenUnits(n1.normalized)
    const n3 = normalizeTokenUnits(n2.normalized)
    expect(n1.errors).toEqual([])
    expect(n2.errors).toEqual([])
    expect(n3.errors).toEqual([])
    expect(canonicalJsonString(n2.normalized)).toBe(canonicalJsonString(n1.normalized))
    expect(canonicalJsonString(n3.normalized)).toBe(canonicalJsonString(n1.normalized))
    // 不原地改入参（镜像后端）
    expect(canonicalJsonString(body)).toBe(inputCanonical)
  })

  it('错误路径也幂等：非法值保留原值，二次归一错误清单逐字稳定（回归守卫：基线本就绿）', () => {
    const bad = { provider: { ...P, max_tokens: '1G', context_window: 'abc' } }
    const n1 = normalizeTokenUnits(bad)
    expect(n1.errors).toHaveLength(2)
    const n2 = normalizeTokenUnits(n1.normalized)
    expect(n2.errors).toEqual(n1.errors)
    expect((n2.normalized as ProviderBody).provider.max_tokens).toBe('1G')
    expect((n2.normalized as ProviderBody).provider.context_window).toBe('abc')
  })
})

describe('MINOR-3 校验文案对拍：已归一 body 再校验 ≡ 后端 config_errors（证伪 红→绿）', () => {
  it('validateConfigBody(partial=true)：已 BigInt body → 仅 2 条范围错误，与后端逐字同序（基线多 2 条单位文案 → 红）', () => {
    const outcome = validateConfigBody(BIG_NORM_BODY, true)
    expect(outcome.valid).toBe(false)
    expect(outcome.errors).toEqual(BE_PARTIAL_ERRORS)
  })

  it('validateConfigBody(partial=false)：provider 段零「不是合法的 token 数」（config_errors 同口径；基线多 2 条 → 红）', () => {
    const outcome = validateConfigBody(BIG_NORM_BODY, false)
    expect(outcome.valid).toBe(false)
    expect(outcome.errors.filter((m) => m.startsWith('provider/'))).toEqual(BE_PARTIAL_ERRORS)
    expect(outcome.errors.some((m) => m.includes('不是合法的 token 数'))).toBe(false)
  })

  it('二次校验恒等：字符串 body 首遍校验 ≡ 归一后 body 二遍校验（基线二遍多 2 条 → 红）', () => {
    const first = validateConfigBody(BIG_STR_BODY, true)
    const second = validateConfigBody(normalizeTokenUnits(BIG_STR_BODY).normalized, true)
    expect(first.errors).toEqual(BE_PARTIAL_ERRORS)
    expect(second.errors).toEqual(first.errors)
    expect(second.valid).toBe(first.valid)
  })
})

describe('MINOR-3 端到端：真实 configHandlers 四态 create/validate/publish/PATCH 幂等（证伪 红→绿）', () => {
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
    const tpl = await apiPost<{ id: string }>('/config-templates', { name, scope_type: 'global', body: UNIT_BODY })
    return apiPost<VersionOut>('/config-versions', { template_id: tpl.id, body, change_summary: 't_a27c4c9f' })
  }

  it('create_version 18 位串 → 落库 BigInt + sha=16b16c；:validate 仅 2 条范围文案（基线 4 条 → 红）', async () => {
    const ver = await mkVersion('minor3-e2e-big', BIG_STR_BODY)
    expect(ver.body_sha256).toBe(SHA_BIG)
    const row = configVersions.find((v) => v.id === ver.id)!
    const rowProvider = row.body.provider as Record<string, unknown>
    expect(typeof rowProvider.max_tokens).toBe('bigint')
    expect(rowProvider.max_tokens).toBe(BigInt('111111111111111111'))
    // :validate 对已含 BigInt 的落库 body 二次归一 —— MINOR-3 的 UI 可达路径
    const outcome = await apiPost<ValidateOut>(`/config-versions/${ver.id}/validate`, {})
    expect(outcome.valid).toBe(false)
    expect(outcome.errors).toEqual(BE_PARTIAL_ERRORS)
    expect(outcome.errors.some((m) => m.includes('不是合法的 token 数'))).toBe(false)
    expect(row.status).toBe('draft') // 拒绝后状态不变
  })

  it.each([
    ['已 int', INT_SMALL_BODY, SHA_UNIT],
    ['字符串单位', UNIT_BODY, SHA_UNIT],
    ['纯数字串', DIGIT_BODY, SHA_DIGIT],
  ])('%s 态 create→validate→publish：sha 全程不变（归一幂等不抖 etag；回归守卫：基线本就绿）', async (_name, body, sha) => {
    const ver = await mkVersion(`minor3-e2e-${_name}`, body)
    expect(ver.body_sha256).toBe(sha)
    const validated = await apiPost<ValidateOut>(`/config-versions/${ver.id}/validate`, {})
    expect(validated.valid).toBe(true)
    const out = await apiPost<PublishOut>(`/config-versions/${ver.id}/publish`, {})
    expect(out.version.body_sha256).toBe(sha) // 值未变 → 不重校验不刷 sha（后端同源）
    expect(out.version.etag).toBe(sha)
    expect(out.version.status).toBe('published')
    const row = configVersions.find((v) => v.id === ver.id)!
    expect(row.body_sha256).toBe(await sha256Hex(canonicalJsonString(row.body)))
  })

  it('publish：已 BigInt 的 validated 版本二次归一恒等 → sha 不变、中间态无损（回归守卫：基线本就绿）', async () => {
    const ver = await mkVersion('minor3-e2e-big-publish', BIG_STR_BODY)
    const row = configVersions.find((v) => v.id === ver.id)!
    row.status = 'validated' // >2^53 无法经 :validate 转 validated（范围守卫）；镜像 R3 探针直置状态
    const out = await apiPost<PublishOut>(`/config-versions/${ver.id}/publish`, {})
    expect(out.version.body_sha256).toBe(SHA_BIG)
    expect(out.version.etag).toBe(SHA_BIG)
    expect(out.version.status).toBe('published')
    const rowProvider = row.body.provider as Record<string, unknown>
    expect(typeof rowProvider.max_tokens).toBe('bigint')
    expect(rowProvider.max_tokens).toBe(BigInt('111111111111111111'))
  })

  it('PATCH：18 位草稿同值重写 → sha 不变 + BigInt 无损（update 路径幂等；回归守卫：基线本就绿）', async () => {
    const ver = await mkVersion('minor3-e2e-big-patch', BIG_STR_BODY)
    const out = await apiPatch<VersionOut>(`/config-versions/${ver.id}`, { body: BIG_STR_BODY }, { ifMatch: ver.etag })
    expect(out.body_sha256).toBe(SHA_BIG)
    expect(out.etag).toBe(SHA_BIG)
    const row = configVersions.find((v) => v.id === ver.id)!
    const rowProvider = row.body.provider as Record<string, unknown>
    expect(typeof rowProvider.max_tokens).toBe('bigint')
    expect(rowProvider.max_tokens).toBe(BigInt('111111111111111111'))
  })
})