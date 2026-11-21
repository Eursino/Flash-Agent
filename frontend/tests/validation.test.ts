/**
 * 表单校验单测（需求 §6.4 全量关键项）。
 * 重点：max_model_calls 1~20、direct 时 max_tool_rounds 必须为 0、
 * base_url 协议/内网规则、企微白名单禁止任意用户、Secret 长度。
 */
import { describe, expect, it } from 'vitest'
import type { ChannelSettings, McpServerInput, ProviderPresetInput, RunnerPolicy } from '@/api/types'
import {
  LIMITS,
  transportWarning,
  validateAllowedTools,
  validateBaseUrl,
  validateChannelForm,
  validateContextWindow,
  validateMaxModelCalls,
  validateMaxRecoveryCalls,
  validateMaxToolRounds,
  validateMaxVisibleTools,
  validateMcpForm,
  validateModelId,
  validatePassword,
  validateProviderForm,
  validateRunnerPolicy,
  validateRuntimeName,
  validateSecretName,
  validateSecretValue,
  validateTemperature,
  validateTestTimeout,
  validateTimeoutMs,
  validateUsername,
} from '@/utils/validation'

// --- Runtime 名称 ---------------------------------------------------------------

describe('validateRuntimeName（§6.4：1~100 字、组内不重复）', () => {
  it('合法名称通过', () => {
    expect(validateRuntimeName('flash-runtime-01')).toBeNull()
    expect(validateRuntimeName('a')).toBeNull()
    expect(validateRuntimeName('x'.repeat(100))).toBeNull()
  })
  it('空/纯空白拒绝', () => {
    expect(validateRuntimeName('')).not.toBeNull()
    expect(validateRuntimeName('   ')).not.toBeNull()
  })
  it('超过 100 字拒绝', () => {
    expect(validateRuntimeName('x'.repeat(101))).not.toBeNull()
  })
  it('同组同名拒绝（忽略大小写与首尾空白）', () => {
    expect(validateRuntimeName('Agent-01', ['agent-01'])).not.toBeNull()
    expect(validateRuntimeName(' agent-01 ', ['agent-01'])).not.toBeNull()
    expect(validateRuntimeName('agent-02', ['agent-01'])).toBeNull()
  })
})

// --- Provider -------------------------------------------------------------------

describe('validateBaseUrl（DEF-007：镜像后端 url_policy，http(s) 放行 + SSRF 收敛）', () => {
  it('公网 HTTPS 通过', () => {
    expect(validateBaseUrl('https://api.example.com/v1')).toBeNull()
  })
  it('docker 服务名 / 内网 HTTP 通过（DEF-007 回归用例）', () => {
    expect(validateBaseUrl('http://mock-llm:8090/v1')).toBeNull()
    expect(validateBaseUrl('http://mock-llm:8090')).toBeNull()
    expect(validateBaseUrl('http://localhost:8000/v1')).toBeNull()
    expect(validateBaseUrl('http://127.0.0.1:8000')).toBeNull()
    expect(validateBaseUrl('http://10.1.2.3')).toBeNull()
    expect(validateBaseUrl('http://192.168.1.10')).toBeNull()
    expect(validateBaseUrl('http://172.16.0.1')).toBeNull()
    expect(validateBaseUrl('http://172.31.255.254')).toBeNull()
    expect(validateBaseUrl('http://service.local')).toBeNull()
  })
  it('公网 HTTP 同样放行（后端不强制 HTTPS，前端不得抢先拒绝）', () => {
    expect(validateBaseUrl('http://api.example.com')).toBeNull()
    expect(validateBaseUrl('http://8.8.8.8')).toBeNull()
    expect(validateBaseUrl('http://172.32.0.1')).toBeNull()
    expect(validateBaseUrl('http://172.15.0.1')).toBeNull()
  })
  it('非 http(s) 协议拒绝（file:// / ftp / ws 等）', () => {
    expect(validateBaseUrl('file:///etc/passwd')).not.toBeNull()
    expect(validateBaseUrl('ftp://example.com')).not.toBeNull()
    expect(validateBaseUrl('ws://example.com')).not.toBeNull()
  })
  it('空/非法 URL/无 host 拒绝', () => {
    expect(validateBaseUrl('')).not.toBeNull()
    expect(validateBaseUrl('not a url')).not.toBeNull()
    expect(validateBaseUrl('http://')).not.toBeNull()
  })
  it('错误文案与后端逐字一致（MINOR-01：http(s) 标签 + urlparse 宽松解析分支 + host 原始字面量）', () => {
    // scheme 分支：后端 validate_outbound_url 固定 http(s)，非 http/https
    expect(validateBaseUrl('ftp://mock-llm:8090/v1')).toBe('base_url 必须是 http(s) URL')
    expect(validateBaseUrl('ws://example.com')).toBe('base_url 必须是 http(s) URL')
    // 解析失败分支：urlparse 对无 scheme/无 host 输入不抛错 → scheme 文案
    expect(validateBaseUrl('not a url at all')).toBe('base_url 必须是 http(s) URL')
    expect(validateBaseUrl('http://')).toBe('base_url 必须是 http(s) URL')
    // SSRF 文案 host 取原始字面量（去方括号、不做 WHATWG IPv6 重序列化）
    expect(validateBaseUrl('http://[fe80::1]/v1'))
      .toBe('base_url 指向链路本地/云元数据地址（fe80::1），已拒绝')
    expect(validateBaseUrl('http://[::ffff:169.254.169.254]/v1'))
      .toBe('base_url 指向链路本地/云元数据地址（::ffff:169.254.169.254），已拒绝')
    expect(validateBaseUrl('http://169.254.169.254/latest/meta-data'))
      .toBe('base_url 指向链路本地/云元数据地址（169.254.169.254），已拒绝')
  })
  it('内嵌用户名/密码拒绝（凭据只走 secret_ref_id）', () => {
    expect(validateBaseUrl('https://user:pass@api.example.com/v1')).not.toBeNull()
    expect(validateBaseUrl('https://user@api.example.com/v1')).not.toBeNull()
  })
  it('query/fragment 拒绝（模型发现要拼 /models）', () => {
    expect(validateBaseUrl('https://api.example.com/v1?key=1')).not.toBeNull()
    expect(validateBaseUrl('https://api.example.com/v1#frag')).not.toBeNull()
  })
  it('链路本地/云元数据地址拒绝（SSRF）', () => {
    expect(validateBaseUrl('http://169.254.169.254/latest/meta-data')).not.toBeNull()
    expect(validateBaseUrl('http://169.254.1.1')).not.toBeNull()
    expect(validateBaseUrl('http://metadata')).not.toBeNull()
    expect(validateBaseUrl('http://metadata.google.internal')).not.toBeNull()
    expect(validateBaseUrl('http://metadata.google.internal.')).not.toBeNull()
    expect(validateBaseUrl('http://instance-data.ec2.internal')).not.toBeNull()
    expect(validateBaseUrl('http://[fe80::1]')).not.toBeNull()
    expect(validateBaseUrl('http://[::ffff:169.254.169.254]')).not.toBeNull()
  })
  it('超过 500 字符拒绝', () => {
    expect(validateBaseUrl(`https://api.example.com/${'a'.repeat(500)}`)).not.toBeNull()
  })
})

describe('Provider 字段校验', () => {
  it('model_id 1~200 字', () => {
    expect(validateModelId('gpt-4o-mini')).toBeNull()
    expect(validateModelId('')).not.toBeNull()
    expect(validateModelId('m'.repeat(200))).toBeNull()
    expect(validateModelId('m'.repeat(201))).not.toBeNull()
  })
  it('context_window_tokens 2048~1048576 整数（CR-002 上限 1M）', () => {
    expect(validateContextWindow(2048)).toBeNull()
    expect(validateContextWindow(262144)).toBeNull()
    expect(validateContextWindow(1048576)).toBeNull()
    expect(validateContextWindow(2047)).not.toBeNull()
    expect(validateContextWindow(1048577)).not.toBeNull()
    expect(validateContextWindow(4096.5)).not.toBeNull()
  })
  it('timeout_ms 1000~600000', () => {
    expect(validateTimeoutMs(1000)).toBeNull()
    expect(validateTimeoutMs(600000)).toBeNull()
    expect(validateTimeoutMs(999)).not.toBeNull()
    expect(validateTimeoutMs(600001)).not.toBeNull()
  })
  it('temperature 0~2', () => {
    expect(validateTemperature(0)).toBeNull()
    expect(validateTemperature(2)).toBeNull()
    expect(validateTemperature(0.7)).toBeNull()
    expect(validateTemperature(-0.1)).not.toBeNull()
    expect(validateTemperature(2.1)).not.toBeNull()
    expect(validateTemperature(Number.NaN)).not.toBeNull()
  })
})

/** 完整规范 options（BUG-001：openapi-typescript 将带默认值字段生成为必填） */
const BASE_OPTIONS: NonNullable<ProviderPresetInput['options']> = {
  timeout_ms: 30000,
  max_tokens: 4096,
  temperature: 0.7,
  context_window_tokens: 32768,
  stream: true,
  enable_thinking: false,
  reasoning_effort: 'none',
  extra_params: {},
}

function providerInput(overrides: Partial<ProviderPresetInput> = {}): ProviderPresetInput {
  return {
    name: 'mock-provider',
    base_url: 'https://mock.local/v1',
    model_id: 'mock-model',
    provider_kind: 'openai_compatible',
    options: { ...BASE_OPTIONS },
    secret_ref_id: null,
    ...overrides,
  }
}

describe('validateProviderForm（整体）', () => {
  it('合法输入无错误', () => {
    expect(validateProviderForm(providerInput())).toEqual({})
  })
  it('max_tokens 大于 context_window 报错', () => {
    const input = providerInput()
    // options 一等字段（BUG-001）：基于完整规范 options 整体替换
    input.options = { ...BASE_OPTIONS, max_tokens: 65536 }
    const errors = validateProviderForm(input)
    expect(errors.max_tokens).toBeTruthy()
  })
  it('max_tokens 契约上限 131072（BUG-001 契约对齐）', () => {
    const ok = providerInput()
    ok.options = { ...BASE_OPTIONS, context_window_tokens: 1048576, max_tokens: 131072 }
    expect(validateProviderForm(ok)).toEqual({})
    const bad = providerInput()
    bad.options = { ...BASE_OPTIONS, context_window_tokens: 1048576, max_tokens: 131073 }
    expect(validateProviderForm(bad).max_tokens).toBeTruthy()
  })
  it('无密钥 Provider 合法（CR-001：secret_ref_id 留空）', () => {
    expect(validateProviderForm(providerInput({ secret_ref_id: null }))).toEqual({})
  })
  it('多字段错误按 path 汇总', () => {
    const errors = validateProviderForm(
      providerInput({ name: '', base_url: 'file:///x', model_id: '' }),
    )
    expect(errors.name).toBeTruthy()
    expect(errors.base_url).toBeTruthy()
    expect(errors.model_id).toBeTruthy()
  })
})

// --- Runner 策略（核心预算规则） --------------------------------------------------

describe('validateMaxModelCalls（§6.4：1~20，不超组织上限）', () => {
  it('边界 1 与 20 通过', () => {
    expect(validateMaxModelCalls(1)).toBeNull()
    expect(validateMaxModelCalls(20)).toBeNull()
  })
  it('0 / 21 / 非整数拒绝（不允许无预算循环）', () => {
    expect(validateMaxModelCalls(0)).not.toBeNull()
    expect(validateMaxModelCalls(21)).not.toBeNull()
    expect(validateMaxModelCalls(3.5)).not.toBeNull()
  })
  it('组织级上限更低时以组织上限为准', () => {
    expect(validateMaxModelCalls(10, 8)).not.toBeNull()
    expect(validateMaxModelCalls(8, 8)).toBeNull()
  })
})

describe('validateMaxToolRounds（§6.4：0~10；direct 必须为 0）', () => {
  it('direct 模式只允许 0', () => {
    expect(validateMaxToolRounds(0, 'direct')).toBeNull()
    expect(validateMaxToolRounds(1, 'direct')).not.toBeNull()
    expect(validateMaxToolRounds(5, 'direct')).not.toBeNull()
  })
  it('fast_tool 模式上限 1（FR-003）', () => {
    expect(validateMaxToolRounds(0, 'fast_tool')).toBeNull()
    expect(validateMaxToolRounds(1, 'fast_tool')).toBeNull()
    expect(validateMaxToolRounds(2, 'fast_tool')).not.toBeNull()
  })
  it('complex 模式 0~10', () => {
    expect(validateMaxToolRounds(10, 'complex')).toBeNull()
    expect(validateMaxToolRounds(11, 'complex')).not.toBeNull()
    expect(validateMaxToolRounds(-1, 'complex')).not.toBeNull()
    expect(validateMaxToolRounds(2.5, 'complex')).not.toBeNull()
  })
})

describe('Runner 其余预算字段', () => {
  it('max_recovery_calls 0~5', () => {
    expect(validateMaxRecoveryCalls(0)).toBeNull()
    expect(validateMaxRecoveryCalls(5)).toBeNull()
    expect(validateMaxRecoveryCalls(6)).not.toBeNull()
  })
  it('max_visible_tools 0~50', () => {
    expect(validateMaxVisibleTools(0)).toBeNull()
    expect(validateMaxVisibleTools(50)).toBeNull()
    expect(validateMaxVisibleTools(51)).not.toBeNull()
  })
  it('测试超时 1~300 秒（N-M1：契约 TestCreate.timeout_seconds le=300）', () => {
    expect(validateTestTimeout(1)).toBeNull()
    expect(validateTestTimeout(300)).toBeNull()
    expect(validateTestTimeout(0)).not.toBeNull()
    expect(validateTestTimeout(301)).not.toBeNull()
    expect(validateTestTimeout(600)).not.toBeNull()
  })
})

function runnerPolicy(overrides: Partial<RunnerPolicy> = {}): RunnerPolicy {
  return {
    mode: 'complex',
    max_model_calls: 8,
    max_tool_rounds: 4,
    max_recovery_calls: 2,
    max_visible_tools: 20,
    enable_thinking: false,
    reasoning_effort: 'none',
    timeout_seconds: 120,
    max_output_tokens: 4096,
    temperature: 0.7,
    tool_policy: 'read_only',
    ...overrides,
  }
}

describe('validateRunnerPolicy（整体）', () => {
  it('合法 complex 策略无错误', () => {
    expect(validateRunnerPolicy(runnerPolicy())).toEqual({})
  })
  it('direct + 非零工具轮次 → 报错', () => {
    const errors = validateRunnerPolicy(runnerPolicy({ mode: 'direct', max_tool_rounds: 3 }))
    expect(errors.max_tool_rounds).toContain('direct')
  })
  it('direct + 0 工具轮次 → 通过', () => {
    expect(validateRunnerPolicy(runnerPolicy({ mode: 'direct', max_tool_rounds: 0 }))).toEqual({})
  })
  it('超预算 max_model_calls 与组织上限同时校验', () => {
    const errors = validateRunnerPolicy(runnerPolicy({ max_model_calls: 25 }), 10)
    expect(errors.max_model_calls).toBeTruthy()
  })
})

// --- MCP --------------------------------------------------------------------------

function mcpInput(overrides: Partial<McpServerInput> = {}): McpServerInput {
  return {
    name: 'mock-mcp',
    transport: 'http',
    endpoint: 'http://localhost:9100/mcp',
    settings: { connect_timeout_ms: 5000, call_timeout_ms: 30000 },
    risk_level: 'read_only',
    secret_ref_id: null,
    ...overrides,
  }
}

describe('validateMcpForm（§6.4）', () => {
  it('合法 http 输入无错误', () => {
    expect(validateMcpForm(mcpInput())).toEqual({})
  })
  it('V1 不交付 stdio：防御性拒绝（契约 enum 残留 stdio，前端表单仅 http/sse）', () => {
    const errors = validateMcpForm(mcpInput({ transport: 'stdio' as McpServerInput['transport'], endpoint: null }))
    expect(errors.command).toBeTruthy()
    const withCmd = validateMcpForm(mcpInput({ transport: 'stdio' as McpServerInput['transport'], endpoint: null, settings: { command: 'npx mock-mcp', connect_timeout_ms: 5000, call_timeout_ms: 30000 } }))
    expect(withCmd.command).toBeTruthy()
  })
  it('http/sse 必须填写合法 http(s) 端点', () => {
    expect(validateMcpForm(mcpInput({ endpoint: null })).endpoint).toBeTruthy()
    expect(validateMcpForm(mcpInput({ endpoint: 'not-a-url' })).endpoint).toBeTruthy()
    expect(validateMcpForm(mcpInput({ endpoint: 'file:///tmp/x' })).endpoint).toBeTruthy()
  })
  it('超时范围校验', () => {
    const errors = validateMcpForm(
      mcpInput({ settings: { connect_timeout_ms: 50, call_timeout_ms: 400000 } }),
    )
    expect(errors.connect_timeout_ms).toBeTruthy()
    expect(errors.call_timeout_ms).toBeTruthy()
  })
  it('allowed_tools 必须是已发现工具子集', () => {
    expect(validateAllowedTools(['search'], ['search', 'write'])).toBeNull()
    expect(validateAllowedTools(['search', 'drop_table'], ['search'])).not.toBeNull()
  })
  it('SSE 传输给出兼容性提示（§6.4）', () => {
    expect(transportWarning('sse')).toBeTruthy()
    expect(transportWarning('http')).toBeNull()
    expect(transportWarning('stdio')).toBeNull()
  })
})

// --- Channel / 企微（DEF-009：逐键对齐后端 channel settings 契约） -------------------

function channelSettings(overrides: Partial<ChannelSettings> = {}): ChannelSettings {
  return {
    bot_id: 'bot-001',
    secret_env: 'FA_WECOM_BOT_SECRET',
    long_connection_url: 'ws://mock-wecom:8091/ws',
    outbound_url: '',
    allowed_users: ['zhang.san', 'li.si'],
    allowed_groups: ['finance-group-01'],
    require_mention: true,
    ack_message: '收到，正在处理',
    max_segment_chars: 1200,
    write_approval_required: true,
    dedupe_ttl_seconds: 300,
    reconnect_max_seconds: 30,
    heartbeat_seconds: 15,
    ...overrides,
  }
}

describe('validateChannelForm（DEF-009：settings 逐键镜像后端契约）', () => {
  it('合法配置无错误', () => {
    expect(validateChannelForm('wecom-ops', channelSettings())).toEqual({})
  })
  it('空白名单 = 不限制（后端语义，非 fail-closed）', () => {
    expect(validateChannelForm('c', channelSettings({ allowed_users: [], allowed_groups: [] }))).toEqual({})
  })
  it('白名单条目为任意非空 ≤128 字符串（无身份格式限制）', () => {
    expect(validateChannelForm('c', channelSettings({ allowed_users: ['张三', '*', 'a'.repeat(128)] }))).toEqual({})
    expect(validateChannelForm('c', channelSettings({ allowed_users: ['a'.repeat(129)] })).allowed_users).toBeTruthy()
    expect(validateChannelForm('c', channelSettings({ allowed_users: [''] })).allowed_users).toBeTruthy()
  })
  it('bot_id 必填（UI 级；后端允许留空）', () => {
    expect(validateChannelForm('c', channelSettings({ bot_id: ' ' })).bot_id).toBeTruthy()
    expect(validateChannelForm('c', channelSettings({ bot_id: undefined })).bot_id).toBeTruthy()
  })
  it('ack_message ≤200 字', () => {
    expect(validateChannelForm('c', channelSettings({ ack_message: 'x'.repeat(200) })).ack_message).toBeUndefined()
    expect(validateChannelForm('c', channelSettings({ ack_message: 'x'.repeat(201) })).ack_message).toBeTruthy()
  })
  it('max_segment_chars 100~4096', () => {
    expect(validateChannelForm('c', channelSettings({ max_segment_chars: 100 })).max_segment_chars).toBeUndefined()
    expect(validateChannelForm('c', channelSettings({ max_segment_chars: 4096 })).max_segment_chars).toBeUndefined()
    expect(validateChannelForm('c', channelSettings({ max_segment_chars: 99 })).max_segment_chars).toBeTruthy()
    expect(validateChannelForm('c', channelSettings({ max_segment_chars: 4097 })).max_segment_chars).toBeTruthy()
  })
  it('reconnect_max_seconds 仅 1~30（DEF-008 定稿收紧）', () => {
    expect(validateChannelForm('c', channelSettings({ reconnect_max_seconds: 1 })).reconnect_max_seconds).toBeUndefined()
    expect(validateChannelForm('c', channelSettings({ reconnect_max_seconds: 30 })).reconnect_max_seconds).toBeUndefined()
    expect(validateChannelForm('c', channelSettings({ reconnect_max_seconds: 31 })).reconnect_max_seconds).toBeTruthy()
    expect(validateChannelForm('c', channelSettings({ reconnect_max_seconds: 0 })).reconnect_max_seconds).toBeTruthy()
  })
  it('dedupe_ttl_seconds 30~86400 / heartbeat_seconds 5~120', () => {
    expect(validateChannelForm('c', channelSettings({ dedupe_ttl_seconds: 29 })).dedupe_ttl_seconds).toBeTruthy()
    expect(validateChannelForm('c', channelSettings({ dedupe_ttl_seconds: 86401 })).dedupe_ttl_seconds).toBeTruthy()
    expect(validateChannelForm('c', channelSettings({ heartbeat_seconds: 4 })).heartbeat_seconds).toBeTruthy()
    expect(validateChannelForm('c', channelSettings({ heartbeat_seconds: 121 })).heartbeat_seconds).toBeTruthy()
  })
  it('旧 UI 键全部拒绝（DEF-009 根因：后端 400 INVALID_CHANNEL_SETTING）', () => {
    for (const legacy of ['allow_from', 'max_message_length', 'retry_max', 'mention_required', 'session_isolation', 'corp_id', 'webhook_url']) {
      const errors = validateChannelForm('c', channelSettings({ [legacy]: 'x' } as Partial<ChannelSettings>))
      expect(errors.settings, `legacy key ${legacy}`).toContain('未知设置')
      expect(errors.settings).toContain(legacy)
    }
  })
  it('endpoint 校验与后端一致（scheme/SSRF；允许 query）', () => {
    expect(validateChannelForm('c', channelSettings({ long_connection_url: 'http://mock-wecom:8091/ws' })).long_connection_url).toBeTruthy()
    expect(validateChannelForm('c', channelSettings({ outbound_url: 'ws://mock-wecom:8091' })).outbound_url).toBeTruthy()
    expect(validateChannelForm('c', channelSettings({ outbound_url: 'http://mock-wecom:8091/send?bot_id=b1' })).outbound_url).toBeUndefined()
    expect(validateChannelForm('c', channelSettings({ long_connection_url: 'ws://169.254.169.254/ws' })).long_connection_url).toBeTruthy()
    expect(validateChannelForm('c', channelSettings({ outbound_url: 'http://user:pass@host/send' })).outbound_url).toBeTruthy()
  })
  it('name ≤128（后端 ChannelCreate max_length）', () => {
    expect(validateChannelForm('x'.repeat(128), channelSettings()).name).toBeUndefined()
    expect(validateChannelForm('x'.repeat(129), channelSettings()).name).toBeTruthy()
  })
  it('cli 类型仅 ack_message/max_segment_chars 合法', () => {
    expect(validateChannelForm('c', { ack_message: 'ok', max_segment_chars: 1200 }, 'cli')).toEqual({})
    expect(validateChannelForm('c', { allowed_users: ['u'] }, 'cli').settings).toContain('未知设置')
  })
})

// --- Secret / 登录 -------------------------------------------------------------------

describe('validateSecretValue（SEC-004 只写不读回；CR-001 无最小长度，1~8192）', () => {
  it('合法值通过（含 1 字符短密钥）', () => {
    expect(validateSecretValue('***')).toBeNull()
    expect(validateSecretValue('a')).toBeNull()
    expect(validateSecretValue('short')).toBeNull()
    expect(validateSecretValue('x'.repeat(8192))).toBeNull()
  })
  it('空/超长拒绝（无最小长度限制）', () => {
    expect(validateSecretValue('')).not.toBeNull()
    expect(validateSecretValue('   ')).not.toBeNull()
    expect(validateSecretValue('x'.repeat(8193))).not.toBeNull()
  })
  it('名称非空且 ≤100', () => {
    expect(validateSecretName('provider-key')).toBeNull()
    expect(validateSecretName('')).not.toBeNull()
    expect(validateSecretName('x'.repeat(101))).not.toBeNull()
  })
})

describe('登录表单校验（UI-01）', () => {
  it('用户名 2~64 位字母数字 _-.', () => {
    expect(validateUsername('admin')).toBeNull()
    expect(validateUsername('op_user-01')).toBeNull()
    expect(validateUsername('')).not.toBeNull()
    expect(validateUsername('a')).not.toBeNull()
    expect(validateUsername('非法用户')).not.toBeNull()
    expect(validateUsername('a'.repeat(65))).not.toBeNull()
  })
  it('密码至少 8 位', () => {
    expect(validatePassword('12345678')).toBeNull()
    expect(validatePassword('')).not.toBeNull()
    expect(validatePassword('1234567')).not.toBeNull()
  })
})

describe('LIMITS 与需求 §6.4 对齐', () => {
  it('关键边界常量正确', () => {
    expect(LIMITS.MAX_MODEL_CALLS_MIN).toBe(1)
    expect(LIMITS.MAX_MODEL_CALLS_MAX).toBe(20)
    expect(LIMITS.MAX_TOOL_ROUNDS_MAX).toBe(10)
    expect(LIMITS.MAX_VISIBLE_TOOLS_MAX).toBe(50)
    expect(LIMITS.CONTEXT_WINDOW_MIN).toBe(2048)
    expect(LIMITS.CONTEXT_WINDOW_MAX).toBe(1048576)
    expect(LIMITS.MAX_TOKENS_MAX).toBe(131072)
    expect(LIMITS.SECRET_MAX).toBe(8192)
    expect(LIMITS.RUNTIME_NAME_MAX).toBe(100)
    expect(LIMITS.MODEL_ID_MAX).toBe(200)
  })
})