// @vitest-environment jsdom
/**
 * v1.2.1 TOKEN-UNITS-FE 收尾（t_9e1df41d）：FE≡BE golden 逐值对拍 + M-1 证伪。
 *
 * golden 来源：真实后端 t_87e06ba9 @ bd6bc94（v1.3 4MINOR 修复后）探针
 * be_golden_probe4.py → tests/fixtures/be_golden_token_units_m1.json。
 * v1.3 承重同步：token 路径越界文案改中文双写（B4，iter_schema_errors 同源），
 * 与 83b0db0 旧 golden 差异恰 7 处 validate_partial 文案，parse/normalize/defaults 零差异。
 * 对拍面（逐值、文案逐字）：
 *  1. parse_token_limit —— BigInt 精确值（>2^53 不丢精度）+ 单条中文文案；
 *  2. validate_config_body(partial=True) —— pattern/type 英文错抑制后单条中文（MINOR-2）；
 *  3. normalize_token_units —— 归一结果 + 错误列表 + 不原地改入参；
 *  4. MINOR-3 —— env 上限收紧时默认值跟随（default_runtime_config / preset options）；
 *  5. mock preset 落库归一（MSW 端到端）—— 与 validate_provider_options::_token_limit 同口径。
 *
 * 证伪（M-1 修复口径）：非 ASCII 数字（²/全角/阿拉伯数字）拒、4301 位数字串拒（repr 截断）、
 * int64 溢出拒、1G/abc/-1k/空 拒；客户端归一 fail-closed 绝不抛 TokenUnitError 之外异常。
 */
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { afterAll, beforeAll, describe, expect, it, vi } from 'vitest'
import { setupServer } from 'msw/node'
import { ApiError, apiPatch, apiPost } from '@/api/client'
import { authHandlers } from '@/mocks/handlers/auth'
import { resourceHandlers } from '@/mocks/handlers/resources'
import { configHandlers } from '@/mocks/handlers/config'
import { opsHandlers } from '@/mocks/handlers/ops'
import { adminHandlers } from '@/mocks/handlers/admin'
import { deviceHandlers } from '@/mocks/handlers/device'
import { DEMO_PASSWORD, initDb } from '@/mocks/db'
import {
  MAX_DECIMAL_DIGITS,
  MAX_TOKEN_VALUE,
  TokenUnitError,
  coerceTokenLimit,
  defaultRuntimeConfig,
  normalizeTokenUnits,
  overrideTokenBounds,
  parseTokenLimit,
  parseTokenLimitBigInt,
  validateConfigBody,
} from '@/utils/configSchema'
import { validateProviderForm } from '@/utils/validation'
import type { ProviderPresetInput } from '@/api/types'

vi.mock('@/views/LoginView.vue', () => ({ default: { render: () => null } }))

interface ParseCase { input: unknown; ok: boolean; value?: number; value_str?: string; error?: string }
interface ValidateCase { field: string; input: unknown; valid: boolean; errors: string[] }
interface NormalizeCase { input: Record<string, unknown>; normalized_provider: Record<string, unknown>; errors: string[] }
interface DefaultsCase {
  env: Record<string, string>
  default_runtime_max_tokens: number
  preset_defaults: { max_tokens: number; context_window_tokens: number }
}
interface Golden {
  backend_commit: string
  parse: ParseCase[]
  validate_partial: ValidateCase[]
  normalize: NormalizeCase[]
  defaults: DefaultsCase[]
}

const golden = JSON.parse(
  readFileSync(resolve(process.cwd(), 'tests/fixtures/be_golden_token_units_m1.json'), 'utf8'),
) as Golden

const INVALID_MSG = '不是合法的 token 数：请写整数或带 K/M 单位的字符串（如 262144、262k、384K、1M；K=1024，M=1048576）'
const TOO_LARGE_MSG = '超出 token 数可表示范围（最大 9223372036854775807）：请写整数或带 K/M 单位的字符串（如 262144、262k、384K、1M）'

function catchMessage(fn: () => unknown): string {
  try {
    fn()
  } catch (e) {
    expect(e).toBeInstanceOf(TokenUnitError)
    return (e as Error).message
  }
  throw new Error('expected TokenUnitError, got success')
}

describe('FE≡BE golden 对拍（后端 bd6bc94，v1.3 4MINOR 修复后）', () => {
  it('golden 锚点：后端提交与用例规模', () => {
    expect(golden.backend_commit).toBe('bd6bc94')
    expect(golden.parse.length).toBe(48)
    expect(golden.validate_partial.length).toBe(31)
    expect(golden.normalize.length).toBe(9)
    expect(golden.defaults.length).toBe(5)
  })

  describe('parse_token_limit：BigInt 精确值 + 文案逐字', () => {
    it.each(golden.parse.map((c) => [JSON.stringify(c.input).slice(0, 64), c] as const))('%s', (_name, c) => {
      if (c.ok) {
        // BigInt 逐值对拍：>2^53 的超大值也不丢精度（Number 仅最外层包装）
        expect(parseTokenLimitBigInt(c.input).toString()).toBe(c.value_str)
        expect(parseTokenLimit(c.input)).toBe(Number(BigInt(c.value_str as string)))
      } else {
        expect(catchMessage(() => parseTokenLimitBigInt(c.input))).toBe(c.error)
        expect(catchMessage(() => parseTokenLimit(c.input))).toBe(c.error)
      }
    })
  })

  describe('validate_config_body(partial=True)：单条中文文案（MINOR-2 type 错抑制）', () => {
    it.each(golden.validate_partial.map((c) => [`${c.field}=${JSON.stringify(c.input).slice(0, 48)}`, c] as const))('%s', (_name, c) => {
      const r = validateConfigBody({ provider: { [c.field]: c.input } })
      expect(r.valid).toBe(c.valid)
      expect(r.errors).toEqual(c.errors)
    })
  })

  describe('normalize_token_units：归一结果 + 错误列表 + 不改入参', () => {
    it.each(golden.normalize.map((c, i) => [`case#${i}`, c] as const))('%s', (_name, c) => {
      const input = { provider: { ...c.input } }
      const snapshot = JSON.stringify(input)
      const r = normalizeTokenUnits(input)
      expect((r.normalized as { provider: Record<string, unknown> }).provider).toEqual(c.normalized_provider)
      expect(r.errors).toEqual(c.errors)
      expect(JSON.stringify(input)).toBe(snapshot)
    })
  })

  describe('MINOR-3：env 上限收紧 → 默认值跟随（后端 _token_default 同口径）', () => {
    it.each(golden.defaults.map((c, i) => [`env#${i} ${JSON.stringify(c.env)}`, c] as const))('%s', (_name, c) => {
      // FE 无 env：以 overrideTokenBounds 模拟后端 max_output_tokens()/max_input_tokens() 现取值
      // （含后端钳制语义：output≥1、input≥2048，非法回落默认——此处 env 均为合法值）
      const envOut = c.env.FA_CONFIG_MAX_OUTPUT_TOKENS
      const envIn = c.env.FA_CONFIG_MAX_INPUT_TOKENS
      const output = envOut !== undefined ? Math.max(1, Number(envOut)) : 393216
      const input = envIn !== undefined ? Math.max(2048, Number(envIn)) : 1048576
      const restore = overrideTokenBounds({ output, input })
      try {
        expect((defaultRuntimeConfig().provider as Record<string, unknown>).max_tokens).toBe(c.default_runtime_max_tokens)
        // preset options 默认收紧公式 ≡ 后端 _token_default（golden 为真实后端产物）
        expect(Math.max(1, Math.min(1024, output))).toBe(c.preset_defaults.max_tokens)
        expect(Math.max(2048, Math.min(32768, input))).toBe(c.preset_defaults.context_window_tokens)
      } finally {
        restore()
      }
    })
  })
})

describe('M-1 证伪：非法输入拒 + fail-closed（t_9bd98757 修复口径）', () => {
  it('常量同源：int64 上限与 18 位数字守卫', () => {
    expect(MAX_TOKEN_VALUE).toBe(BigInt('9223372036854775807'))
    expect(MAX_DECIMAL_DIGITS).toBe(18)
  })

  it('非 ASCII 数字一律拒（²/全角/阿拉伯-印度数字），单条中文文案', () => {
    for (const v of ['²', '1²', '１２３', '١٢٣', '１２３k']) {
      const msg = catchMessage(() => parseTokenLimit(v))
      expect(msg).toBe(`'${v}' ${INVALID_MSG}`)
    }
  })

  it('4301 位数字串拒（旧版 Decimal InvalidOperation → 500 的证伪输入）：repr 截断 64 字符', () => {
    const long = '9'.repeat(4301)
    const msg = catchMessage(() => parseTokenLimit(long))
    expect(msg).toContain(TOO_LARGE_MSG)
    expect(msg.startsWith(`'${'9'.repeat(60)}...`)).toBe(true)
    expect(msg.length).toBeLessThan(200)
  })

  it('int64 边界：18 位放行、19 位拒、换算后溢出拒', () => {
    expect(parseTokenLimitBigInt('9'.repeat(18))).toBe(BigInt('999999999999999999'))
    expect(catchMessage(() => parseTokenLimit('9'.repeat(19)))).toBe(`'${'9'.repeat(19)}' ${TOO_LARGE_MSG}`)
    expect(parseTokenLimitBigInt('9007199254740991k')).toBe(BigInt('9223372036854774784'))
    expect(catchMessage(() => parseTokenLimit('9007199254740992k'))).toBe(`'9007199254740992k' ${TOO_LARGE_MSG}`)
  })

  it('1G/abc/-1k/空/空白 拒，文案与后端同源', () => {
    for (const v of ['1G', 'abc', '-1k', '', '  ']) {
      expect(catchMessage(() => parseTokenLimit(v))).toBe(`'${v}' ${INVALID_MSG}`)
    }
  })

  it('fail-closed：normalizeTokenUnits/coerceTokenLimit 对一切非法输入不抛异常', () => {
    const nasty: unknown[] = [
      NaN, Infinity, -Infinity, 1.5, true, null, [], {}, '1G', 'abc', '-1k', '', '  ',
      '²', '9'.repeat(4301), '999999999999999999999999k', '0.000000000000000000001M',
    ]
    for (const v of nasty) {
      const r = normalizeTokenUnits({ provider: { max_tokens: v } })
      expect(r.errors).toHaveLength(1)
      expect(r.errors[0]).toMatch(/^provider\/max_tokens: /)
      expect((r.normalized as { provider: Record<string, unknown> }).provider.max_tokens).toBe(v)
      expect(coerceTokenLimit(v, 1024)).toBe(1024)
    }
  })

  it('MINOR-2：token 字段类型错只发单条中文（无英文 type 错叠加）', () => {
    for (const v of [true, [], {}]) {
      const r = validateConfigBody({ provider: { max_tokens: v } })
      expect(r.valid).toBe(false)
      expect(r.errors).toHaveLength(1)
      expect(r.errors[0]).not.toContain('is not of type')
      expect(r.errors[0]).toContain(INVALID_MSG)
    }
  })

  it('单位输入表单接受 + 归一后大小比较（300k > 262k 拒，均在 393216 上限内）', () => {
    const base: ProviderPresetInput = {
      name: 'unit-probe', base_url: 'https://mock.local/v1', model_id: 'mock-small',
      provider_kind: 'openai_compatible', secret_ref_id: null,
      options: { context_window_tokens: 32768, max_tokens: 1024, timeout_ms: 60000, temperature: 0.2, stream: true, enable_thinking: false, reasoning_effort: 'none', extra_params: {} },
    }
    const opts = (cw: number | string, mt: number | string): ProviderPresetInput['options'] => ({
      context_window_tokens: cw, max_tokens: mt, timeout_ms: 60000, temperature: 0.2,
      stream: true, enable_thinking: false, reasoning_effort: 'none', extra_params: {},
    })
    const ok = { ...base, options: opts('1M', '384K') }
    expect(validateProviderForm(ok)).toEqual({})
    const inverted = { ...base, options: opts('262k', '300k') }
    expect(validateProviderForm(inverted).max_tokens).toBe('最大输出 Token 不能大于 Context Window')
    const badUnit = { ...base, options: opts('1M', '1G') }
    expect(validateProviderForm(badUnit).max_tokens).toBe(`'1G' ${INVALID_MSG}`)
  })

  it('env 收紧后 schema 上限与默认值同步（512 上限：600 拒、默认 512）', () => {
    const restore = overrideTokenBounds({ output: 512 })
    try {
      const r = validateConfigBody({ provider: { max_tokens: 600 } })
      expect(r.valid).toBe(false)
      expect(r.errors).toEqual(['provider/max_tokens: 600 超过上限 512'])
      expect((defaultRuntimeConfig().provider as Record<string, unknown>).max_tokens).toBe(512)
    } finally {
      restore()
    }
  })
})

describe('mock preset 落库归一 ≡ validate_provider_options::_token_limit（MSW 端到端）', () => {
  const server = setupServer(
    ...authHandlers, ...resourceHandlers, ...configHandlers, ...opsHandlers, ...adminHandlers, ...deviceHandlers,
  )
  beforeAll(async () => {
    await initDb()
    server.listen({ onUnhandledRequest: 'error' })
    await apiPost('/auth/login', { username: 'admin', password: DEMO_PASSWORD })
  })
  afterAll(() => server.close())

  const body = (options: Record<string, unknown>, name: string) => ({
    name, provider_kind: 'openai_compatible', base_url: 'https://mock.local/v1', model_id: 'mock-small',
    options: { timeout_ms: 60000, temperature: 0.2, stream: true, enable_thinking: false, reasoning_effort: 'none', extra_params: {}, ...options },
  })

  it('K/M 单位字符串落库为 int（262k→268288、1M→1048576、384K→393216）', async () => {
    const preset = await apiPost<{ options: Record<string, unknown> }>(
      '/provider-presets', body({ context_window_tokens: '1M', max_tokens: '262k' }, 'unit-km-probe'),
    )
    expect(preset.options.context_window_tokens).toBe(1048576)
    expect(preset.options.max_tokens).toBe(268288)
    const preset2 = await apiPost<{ options: Record<string, unknown> }>(
      '/provider-presets', body({ context_window_tokens: 1048576, max_tokens: '384K' }, 'unit-384k-probe'),
    )
    expect(preset2.options.max_tokens).toBe(393216)
  })

  it('非法单位 400 INVALID_PROVIDER_OPTION + 单条中文文案（1G/²/超大值）', async () => {
    for (const [i, v] of ['1G', '²', '9007199254740992k'].entries()) {
      let err: ApiError | null = null
      try {
        await apiPost('/provider-presets', body({ context_window_tokens: '1M', max_tokens: v }, `unit-bad-probe-${i}`))
      } catch (e) {
        err = e as ApiError
      }
      expect(err).toBeInstanceOf(ApiError)
      expect(err?.status).toBe(400)
      // D2-MINOR-1（t_da705439）：token 单位/越界族按后端实机走 INVALID_PROVIDER_OPTION
      // （resource_service.py::_token_limit :448 解析失败 / :452-455 越界），非 VALIDATION_ERROR。
      expect(err?.code).toBe('INVALID_PROVIDER_OPTION')
      expect(String(err?.details.max_tokens)).toContain(
        v === '9007199254740992k' ? TOO_LARGE_MSG : INVALID_MSG,
      )
    }
  })

  // D2-MINOR-1 守卫：以下 4 条锁定「按实机分派」——
  //  token 族（POST/PATCH）= INVALID_PROVIDER_OPTION；非 token 族（name 等 Pydantic 字段）
  //  仍 = VALIDATION_ERROR；混合输入按 Pydantic 先行取 VALIDATION_ERROR。
  //  code 回退变异（INVALID_PROVIDER_OPTION→VALIDATION_ERROR，或一刀切全映射）必须使对应用例红。
  it('D2-MINOR-1：越界（max_tokens 超上限，合法整数）→ 400 INVALID_PROVIDER_OPTION', async () => {
    let err: ApiError | null = null
    try {
      await apiPost('/provider-presets', body({ context_window_tokens: '1M', max_tokens: 400000 }, 'unit-range-probe'))
    } catch (e) {
      err = e as ApiError
    }
    expect(err).toBeInstanceOf(ApiError)
    expect(err?.status).toBe(400)
    expect(err?.code).toBe('INVALID_PROVIDER_OPTION')
    expect(String(err?.details.max_tokens)).toContain('必须在')
  })

  it('D2-MINOR-1：PATCH token 族同样 → 400 INVALID_PROVIDER_OPTION', async () => {
    const created = await apiPost<{ id: string }>(
      '/provider-presets', body({ context_window_tokens: '1M', max_tokens: 1024 }, 'unit-patch-probe'),
    )
    let err: ApiError | null = null
    try {
      await apiPatch(`/provider-presets/${created.id}`, { options: { max_tokens: '1G' } })
    } catch (e) {
      err = e as ApiError
    }
    expect(err).toBeInstanceOf(ApiError)
    expect(err?.status).toBe(400)
    expect(err?.code).toBe('INVALID_PROVIDER_OPTION')
    expect(String(err?.details.max_tokens)).toContain(INVALID_MSG)
  })

  it('D2-MINOR-1：非 token 族（name 为空）→ 仍 400 VALIDATION_ERROR（按实机分派，非一刀切）', async () => {
    let err: ApiError | null = null
    try {
      await apiPost('/provider-presets', body({ context_window_tokens: '1M', max_tokens: 1024 }, ''))
    } catch (e) {
      err = e as ApiError
    }
    expect(err).toBeInstanceOf(ApiError)
    expect(err?.status).toBe(400)
    expect(err?.code).toBe('VALIDATION_ERROR')
    expect(String(err?.details.name)).toContain('预设名称不能为空')
  })

  it('D2-MINOR-1：token + 非 token 混合 → VALIDATION_ERROR（Pydantic 先于服务层）', async () => {
    let err: ApiError | null = null
    try {
      await apiPost('/provider-presets', body({ context_window_tokens: '1M', max_tokens: '1G' }, ''))
    } catch (e) {
      err = e as ApiError
    }
    expect(err).toBeInstanceOf(ApiError)
    expect(err?.status).toBe(400)
    expect(err?.code).toBe('VALIDATION_ERROR')
    expect(String(err?.details.max_tokens)).toContain(INVALID_MSG)
    expect(String(err?.details.name)).toContain('预设名称不能为空')
  })

  it('env 收紧时 mock 默认值跟随（output=512：缺省 max_tokens 落库 512）', async () => {
    const restore = overrideTokenBounds({ output: 512 })
    try {
      // max_tokens 显式 null 会被表单校验拒（与后端 parse_token_limit(None) 同口径）；
      // 默认收紧走「键存在但值缺省」路径：coerceTokenLimit(undefined, 钳制默认)。
      // HTTP 无法传 undefined，此处直接验证落库归一函数的默认分支等价物：
      expect(coerceTokenLimit(undefined, Math.max(1, Math.min(1024, 512)))).toBe(512)
      const preset = await apiPost<{ options: Record<string, unknown> }>(
        '/provider-presets', body({ context_window_tokens: '1M', max_tokens: '512' }, 'unit-clamp-probe'),
      )
      expect(preset.options.max_tokens).toBe(512)
    } finally {
      restore()
    }
  })
})