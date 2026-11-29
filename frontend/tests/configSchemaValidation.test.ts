/**
 * DEF-017 配置 body schema 校验镜像单测。
 * 全部错误消息取自真实后端 golden 探针（shared/protocols/config_schema.py +
 * validate_config_body(body, partial=True)，经真实 jsonschema 求值）：
 * scratch/def017_golden_validate.json / def017_golden_validate2.json。
 * 覆盖：const/enum/类型/范围/未知键（additionalProperties:false）/多错误排序/
 * partial 语义/canonical JSON/python repr 镜像/默认 body 合法。
 */
import { describe, expect, it } from 'vitest'
import {
  CONFIG_BODY_FORBIDDEN_KEYS,
  CONFIG_BODY_GUIDE,
  CONFIG_SCHEMA_VERSION,
  MAX_CHANNELS,
  canonicalJsonString,
  defaultRuntimeConfig,
  pyRepr,
  validateConfigBody,
} from '@/utils/configSchema'
import { CONFIG_VERSION_DISPLAY, CONFIG_VERSION_TRANSITIONS } from '@/utils/stateMachine'

/** golden 用例：body → 逐字错误列表（与真实后端输出完全一致） */
const GOLDEN: Array<{ name: string; body: unknown; errors: string[] }> = [
  { name: 'schema_version const', body: { schema_version: '2.0' }, errors: ["schema_version: '1.0' was expected"] },
  {
    name: 'schema_version 类型+const 双错误',
    body: { schema_version: 1 },
    errors: ["schema_version: 1 is not of type 'string'", "schema_version: '1.0' was expected"],
  },
  { name: 'runner/mode enum', body: { runner: { mode: 'turbo' } }, errors: ["runner/mode: 'turbo' is not one of ['direct', 'fast_tool', 'complex']"] },
  { name: 'max_model_calls 下限', body: { runner: { max_model_calls: 0 } }, errors: ['runner/max_model_calls: 0 is less than the minimum of 1'] },
  { name: 'max_model_calls 上限', body: { runner: { max_model_calls: 99 } }, errors: ['runner/max_model_calls: 99 is greater than the maximum of 64'] },
  { name: 'max_model_calls 字符串', body: { runner: { max_model_calls: '8' } }, errors: ["runner/max_model_calls: '8' is not of type 'integer'"] },
  { name: 'timeout_seconds 下限', body: { runner: { timeout_seconds: 0 } }, errors: ['runner/timeout_seconds: 0 is less than the minimum of 1'] },
  { name: 'runner/engine enum', body: { runner: { engine: 'other' } }, errors: ["runner/engine: 'other' is not one of ['flash', 'native']"] },
  { name: 'runner 非对象', body: { runner: 'x' }, errors: ["runner: 'x' is not of type 'object'"] },
  { name: 'base_url 空串', body: { provider: { base_url: '' } }, errors: ["provider/base_url: '' should be non-empty"] },
  { name: 'temperature 上限', body: { provider: { temperature: 3 } }, errors: ['provider/temperature: 3 is greater than the maximum of 2'] },
  { name: 'reasoning_effort enum', body: { provider: { reasoning_effort: 'ultra' } }, errors: ["provider/reasoning_effort: 'ultra' is not one of ['none', 'low', 'medium', 'high']"] },
  { name: 'context_window 下限', body: { provider: { context_window: 0 } }, errors: ['provider/context_window: 0 is less than the minimum of 1024'] },
  { name: 'max_tokens 下限', body: { provider: { max_tokens: 0 } }, errors: ['provider/max_tokens: 0 is less than the minimum of 1'] },
  { name: 'preset_ref 非法顶层键', body: { preset_ref: 'p' }, errors: ["<root>: Additional properties are not allowed ('preset_ref' was unexpected)"] },
  { name: 'profile_ref 非法顶层键', body: { profile_ref: 'p' }, errors: ["<root>: Additional properties are not allowed ('profile_ref' was unexpected)"] },
  { name: 'session 非法顶层键', body: { session: {} }, errors: ["<root>: Additional properties are not allowed ('session' was unexpected)"] },
  { name: 'memory 非法顶层键', body: { memory: {} }, errors: ["<root>: Additional properties are not allowed ('memory' was unexpected)"] },
  { name: 'tools/allowed 非数组', body: { tools: { allowed: 'x' } }, errors: ["tools/allowed: 'x' is not of type 'array'"] },
  { name: 'tools/allowed 项类型', body: { tools: { allowed: [1] } }, errors: ["tools/allowed/0: 1 is not of type 'string'"] },
  { name: 'channels 必须是数组（对象非法）', body: { channels: { wecom: {} } }, errors: ["channels: {'wecom': {}} is not of type 'array'"] },
  {
    name: '多错误按 absolute_path 稳定排序',
    body: { schema_version: '2.0', runner: { mode: 'turbo', max_model_calls: 0 }, profile_ref: 'p' },
    errors: [
      "<root>: Additional properties are not allowed ('profile_ref' was unexpected)",
      'runner/max_model_calls: 0 is less than the minimum of 1',
      "runner/mode: 'turbo' is not one of ['direct', 'fast_tool', 'complex']",
      "schema_version: '1.0' was expected",
    ],
  },
  { name: 'bool 不是 integer（True）', body: { runner: { max_model_calls: true } }, errors: ['runner/max_model_calls: True is not of type \'integer\''] },
  { name: 'float 不是 integer', body: { runner: { max_model_calls: 1.5 } }, errors: ["runner/max_model_calls: 1.5 is not of type 'integer'"] },
  { name: '工具名空串', body: { tools: { allowed: [''] } }, errors: ["tools/allowed/0: '' should be non-empty"] },
  { name: 'channels 项未知键', body: { channels: [{ bogus: 1 }] }, errors: ["channels/0: Additional properties are not allowed ('bogus' was unexpected)"] },
  { name: 'channel_type enum', body: { channels: [{ channel_type: 'slack' }] }, errors: ["channels/0/channel_type: 'slack' is not one of ['wecom', 'web', 'cli', 'other']"] },
  { name: '多个未知顶层键合并提示', body: { aaa: 1, zzz: 2 }, errors: ["<root>: Additional properties are not allowed ('aaa', 'zzz' were unexpected)"] },
  { name: 'runner 未知键', body: { runner: { bogus: 1 } }, errors: ["runner: Additional properties are not allowed ('bogus' was unexpected)"] },
  { name: 'provider 多未知键', body: { provider: { aaa: 1, bogus: 2 } }, errors: ["provider: Additional properties are not allowed ('aaa', 'bogus' were unexpected)"] },
  { name: 'vendor enum', body: { provider: { vendor: 'azure' } }, errors: ["provider/vendor: 'azure' is not one of ['llama_cpp', 'vllm', 'strata', 'openai_compatible', 'generic']"] },
  { name: 'temperature 字符串', body: { provider: { temperature: '0.5' } }, errors: ["provider/temperature: '0.5' is not of type 'number'"] },
  { name: 'stream 字符串', body: { provider: { stream: 'yes' } }, errors: ["provider/stream: 'yes' is not of type 'boolean'"] },
  { name: 'finalize 非 bool', body: { runner: { finalize_on_exhaustion: 1 } }, errors: ["runner/finalize_on_exhaustion: 1 is not of type 'boolean'"] },
  { name: 'max_tool_rounds 上限', body: { runner: { max_tool_rounds: 17 } }, errors: ['runner/max_tool_rounds: 17 is greater than the maximum of 16'] },
  { name: 'max_recovery_calls 上限', body: { runner: { max_recovery_calls: 9 } }, errors: ['runner/max_recovery_calls: 9 is greater than the maximum of 8'] },
  { name: 'timeout_seconds 上限', body: { runner: { timeout_seconds: 601 } }, errors: ['runner/timeout_seconds: 601 is greater than the maximum of 600'] },
  { name: 'max_tools_per_request 上限', body: { tools: { max_tools_per_request: 33 } }, errors: ['tools/max_tools_per_request: 33 is greater than the maximum of 32'] },
  { name: 'context_window 上限', body: { provider: { context_window: 1048577 } }, errors: ['provider/context_window: 1048577 is greater than the maximum of 1048576'] },
  { name: 'max_tokens 上限', body: { provider: { max_tokens: 393217 } }, errors: ['provider/max_tokens: 393217 is greater than the maximum of 393216'] },
  { name: "python repr 双引号分支（含 '）", body: { runner: { mode: "it's" } }, errors: ["runner/mode: \"it's\" is not one of ['direct', 'fast_tool', 'complex']"] },
]

describe('validateConfigBody —— golden 逐字镜像（partial=true）', () => {
  for (const c of GOLDEN) {
    it(c.name, () => {
      const out = validateConfigBody(c.body, true)
      expect(out.valid).toBe(false)
      expect(out.errors).toEqual(c.errors)
    })
  }
})

describe('partial 语义与合法 body', () => {
  it('partial=true：空对象合法（required 递归剥离，模板/版本允许只写覆盖字段）', () => {
    expect(validateConfigBody({}, true)).toEqual({ valid: true, errors: [] })
  })
  it('partial=false：空对象缺 required（schema_version/runner）', () => {
    const out = validateConfigBody({}, false)
    expect(out.valid).toBe(false)
    expect(out.errors.length).toBeGreaterThan(0)
    expect(out.errors.some((e) => e.includes('schema_version'))).toBe(true)
    expect(out.errors.some((e) => e.includes('runner'))).toBe(true)
  })
  it('defaultRuntimeConfig() 通过完整 schema（partial=false）', () => {
    expect(validateConfigBody(defaultRuntimeConfig(), false)).toEqual({ valid: true, errors: [] })
  })
  it('defaultRuntimeConfig() 与后端默认值逐键一致', () => {
    expect(defaultRuntimeConfig()).toEqual({
      schema_version: '1.0',
      runner: {
        engine: 'flash', mode: 'fast_tool', max_model_calls: 2, max_tool_rounds: 1,
        max_recovery_calls: 0, finalize_on_exhaustion: false, max_visible_tools: 16, timeout_seconds: 60,
      },
      provider: { base_url: 'http://mock-llm:8090/v1', model: 'mock-small', temperature: 0.2, max_tokens: 1024 },
      tools: { allowed: [], denied: [], max_tools_per_request: 16 },
    })
  })
  it('合法覆盖片段（partial=true）：仅 provider 段', () => {
    expect(validateConfigBody({ provider: { base_url: 'http://x/v1', model: 'm', api_key_ref: 'sec-1' } }, true).valid).toBe(true)
  })
  it('channels 上限 16：第 17 项报错', () => {
    const out = validateConfigBody({ channels: Array.from({ length: MAX_CHANNELS + 1 }, () => ({})) }, true)
    expect(out.valid).toBe(false)
    expect(out.errors[0]).toContain('channels')
  })
})

describe('canonicalJsonString —— 镜像 canonical_json（sort_keys+紧凑+ensure_ascii=False）', () => {
  it('键排序 + 紧凑分隔', () => {
    expect(canonicalJsonString({ b: 1, a: { d: 2, c: 3 } })).toBe('{"a":{"c":3,"d":2},"b":1}')
  })
  it('中文不转义（ensure_ascii=False）', () => {
    expect(canonicalJsonString({ 名: '值' })).toBe('{"名":"值"}')
  })
  it('数组保持顺序，元素内对象仍排序', () => {
    expect(canonicalJsonString([{ b: 1, a: 2 }, 'x'])).toBe('[{"a":2,"b":1},"x"]')
  })
  it('键序不同的等价 body 产出同一字符串（sha 稳定前提）', () => {
    const a = { runner: { mode: 'direct', engine: 'flash' }, schema_version: '1.0' }
    const b = { schema_version: '1.0', runner: { engine: 'flash', mode: 'direct' } }
    expect(canonicalJsonString(a)).toBe(canonicalJsonString(b))
  })
})

describe('pyRepr —— python repr 镜像', () => {
  it('None/True/False', () => {
    expect(pyRepr(null)).toBe('None')
    expect(pyRepr(true)).toBe('True')
    expect(pyRepr(false)).toBe('False')
  })
  it("含单引号不含双引号 → 双引号包裹", () => {
    expect(pyRepr("it's")).toBe('"it\'s"')
  })
  it('普通字符串单引号包裹', () => {
    expect(pyRepr('turbo')).toBe("'turbo'")
  })
})

describe('UI 引导常量', () => {
  it('CONFIG_SCHEMA_VERSION / MAX_CHANNELS 与后端一致', () => {
    expect(CONFIG_SCHEMA_VERSION).toBe('1.0')
    expect(MAX_CHANNELS).toBe(16)
  })
  it('schema 面板覆盖顶层键（含 profile/vision/providers）且 channels 明示自动下发', () => {
    // v1.2 F2（t_59fa6533）：tools.http_request 引导键插入 tools 与 channels 之间
    expect(CONFIG_BODY_GUIDE.map((g) => g.key)).toEqual([
      'schema_version', 'runner', 'provider', 'provider.vision', 'profile', 'tools', 'tools.http_request', 'channels', 'providers',
    ])
    expect(CONFIG_BODY_GUIDE.find((g) => g.key === 'channels')?.desc).toContain('自动下发')
    expect(CONFIG_BODY_GUIDE.find((g) => g.key === 'profile')?.desc).toContain('内联进 body.profile')
    // t_70312917：vision 能力声明 + 双 provider 组合说明同步到引导面板
    expect(CONFIG_BODY_GUIDE.find((g) => g.key === 'provider.vision')?.desc).toContain('不支持图片输入')
    expect(CONFIG_BODY_GUIDE.find((g) => g.key === 'providers')?.desc).toContain('看图走视觉模型')
  })
  it('禁止键清单含 preset_ref/profile_ref/session/memory/container', () => {
    for (const k of ['preset_ref', 'profile_ref', 'session', 'memory', 'container']) {
      expect(CONFIG_BODY_FORBIDDEN_KEYS).toContain(k)
    }
  })
})

describe('stateMachine —— retired 终态补齐（DB CHECK 口径）', () => {
  it('retired 为终态（无出边）', () => {
    expect(CONFIG_VERSION_TRANSITIONS.retired).toEqual([])
  })
  it('retired 展示为「已停用」', () => {
    expect(CONFIG_VERSION_DISPLAY.retired.label).toBe('已停用')
    expect(CONFIG_VERSION_DISPLAY.retired.tag).toBe('info')
  })
})