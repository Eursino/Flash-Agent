/**
 * 表单校验纯函数（需求 §6.4 全量规则）。
 * 每个函数返回 null（通过）或中文错误文案；组件直接作为 Element Plus validator 使用。
 * 集中在此便于 vitest 覆盖与后端 Schema 对齐。
 */
import type {
  ChannelSettings,
  ConfigCeilingWarning,
  McpServerInput,
  ProviderPresetInput,
  RunnerMode,
  RunnerPolicyFields,
  RunnerPolicyIssue,
  RunnerPolicyLimits,
  RunnerPolicyPreset,
} from '@/api/types'
import {
  CHANNEL_SETTINGS_CONTRACT,
  ChannelSettingError,
  ChannelWriteError,
  normalizeChannelSettings,
  resolveChannelRuntimeScope,
  type ChannelType,
  type RuntimeScopeRef,
} from './channelContract'
import { validateUrlPolicy } from './urlPolicy'
import {
  pyRepr,
  parseTokenLimit,
  TokenUnitError,
  contextWindowTokensRange,
  maxTokensRange,
  humanizeTokenLimit,
} from './configSchema'

export const LIMITS = {
  RUNTIME_NAME_MAX: 100,
  PROVIDER_NAME_MAX: 100,
  MODEL_ID_MAX: 200,
  CONTEXT_WINDOW_MIN: 2048,
  /** CR-002：上限 262144 → 1048576（1M）；v1.2.1 起为 env 默认上限
   * （FA_CONFIG_MAX_INPUT_TOKENS 可调），运行时判定走 contextWindowTokensRange() */
  CONTEXT_WINDOW_MAX: 1048576,
  TIMEOUT_MS_MIN: 1000,
  TIMEOUT_MS_MAX: 600000,
  MAX_TOKENS_MIN: 1,
  /** v1.2.1 契约对齐：options.max_tokens 上限 131072 → 393216（384K，env 默认上限，
   * FA_CONFIG_MAX_OUTPUT_TOKENS 可调），运行时判定走 maxTokensRange() */
  MAX_TOKENS_MAX: 393216,
  TEMPERATURE_MIN: 0,
  TEMPERATURE_MAX: 2,
  MAX_MODEL_CALLS_MIN: 1,
  MAX_MODEL_CALLS_MAX: 20,
  MAX_TOOL_ROUNDS_MIN: 0,
  MAX_TOOL_ROUNDS_MAX: 10,
  MAX_RECOVERY_CALLS_MIN: 0,
  MAX_RECOVERY_CALLS_MAX: 5,
  MAX_VISIBLE_TOOLS_MIN: 0,
  MAX_VISIBLE_TOOLS_MAX: 50,
  TEST_TIMEOUT_MIN: 1,
  // N-M1：契约 TestCreate.timeout_seconds maximum=300（原 600 超限 → 真实后端 400）
  TEST_TIMEOUT_MAX: 300,
  // UI-12：策略 timeout_seconds 范围 1~600（shared/protocols/runner_policy.py POLICY_RANGES）；
  // 测试 Job 仍受 TEST_TIMEOUT_MAX=300 夹取（后端如实回报实际值）
  RUNNER_TIMEOUT_MIN: 1,
  RUNNER_TIMEOUT_MAX: 600,
  MCP_CONNECT_TIMEOUT_MIN: 100,
  MCP_CONNECT_TIMEOUT_MAX: 60000,
  MCP_CALL_TIMEOUT_MIN: 100,
  MCP_CALL_TIMEOUT_MAX: 300000,
  /** CR-001：密钥无最小长度限制（后端 MIN_SECRET_LENGTH=1，空值 400 SECRET_VALUE_REQUIRED） */
  SECRET_MAX: 8192,
} as const

function isInt(v: unknown): v is number {
  return typeof v === 'number' && Number.isInteger(v)
}

function inRange(v: number, min: number, max: number): boolean {
  return v >= min && v <= max
}

/** 契约自由 dict（Record<string, unknown>）字段安全取值：
 * num 非数字返回 NaN（isInt/inRange 自然判错）；str/strArr 非法返回空值 */
export function num(v: unknown): number {
  return typeof v === 'number' ? v : NaN
}
export function str(v: unknown): string {
  return typeof v === 'string' ? v : ''
}
export function strArr(v: unknown): string[] {
  return Array.isArray(v) ? v.filter((x): x is string => typeof x === 'string') : []
}

// --- Runtime ------------------------------------------------------------------

/** Runtime 名称：非空、≤100 字符、同节点同分组内唯一（§6.4） */
export function validateRuntimeName(
  name: string,
  existingNames: readonly string[] = [],
): string | null {
  const trimmed = name.trim()
  if (!trimmed) return 'Runtime 名称不能为空'
  if (trimmed.length > LIMITS.RUNTIME_NAME_MAX)
    return `Runtime 名称不能超过 ${LIMITS.RUNTIME_NAME_MAX} 个字符`
  if (existingNames.some((n) => n.trim().toLowerCase() === trimmed.toLowerCase()))
    return '同节点同分组内已存在同名 Runtime'
  return null
}

// --- Provider -----------------------------------------------------------------

/**
 * Base URL 校验（DEF-007：镜像后端 url_policy.validate_provider_base_url）。
 * 仅 http(s)、必须有 host、拒绝内嵌凭据与 query/fragment、拦截链路本地/云元数据
 * 地址；**不再强制公网 HTTPS**——docker 服务名（http://mock-llm:8090/v1）与
 * 公网 HTTP 都是后端接受且部署在用的合法形态，前端不得抢先拒绝。
 */
export function validateBaseUrl(url: string): string | null {
  const trimmed = url.trim()
  if (!trimmed) return 'Base URL 不能为空'
  return validateUrlPolicy(trimmed, { schemes: ['http', 'https'], allowQuery: false, fieldLabel: 'base_url', schemeLabel: 'http(s)' })
}

export function validateProviderName(name: string): string | null {
  const trimmed = name.trim()
  if (!trimmed) return '预设名称不能为空'
  if (trimmed.length > LIMITS.PROVIDER_NAME_MAX)
    return `预设名称不能超过 ${LIMITS.PROVIDER_NAME_MAX} 个字符`
  return null
}

export function validateModelId(modelId: string): string | null {
  const trimmed = modelId.trim()
  if (!trimmed) return 'Model ID 不能为空'
  if (trimmed.length > LIMITS.MODEL_ID_MAX)
    return `Model ID 不能超过 ${LIMITS.MODEL_ID_MAX} 个字符`
  return null
}

/** v1.2.1：接受整数或带 K/M 单位的字符串（不分大小写），客户端归一为 int 后判范围；
 * 非法单位文案与后端 parse_token_limit 同源；范围每次现取（env 默认=契约 maximum） */
export function validateContextWindow(v: unknown): string | null {
  // t_0d08403f MINOR-4：空值走「必填」文案（与其余必填字段一致），不再落到
  // parseTokenLimit 的「'' 不是合法的 token 数」——清空输入框即时提示「不能为空」。
  if (typeof v === 'string' && !v.trim()) return 'Context Window 不能为空'
  let n: number
  try {
    n = parseTokenLimit(v)
  } catch (e) {
    if (e instanceof TokenUnitError) return e.message
    throw e
  }
  const [min, max] = contextWindowTokensRange()
  if (!inRange(n, min, max))
    // v1.3 B4：逐字镜像后端 resource_service._token_limit —— 人类口径 + 精确值双写，无「之间」
    return `Context Window 必须在 ${humanizeTokenLimit(min)}~${humanizeTokenLimit(max)}`
  return null
}

export function validateTimeoutMs(v: number): string | null {
  if (!isInt(v)) return '超时必须是整数（毫秒）'
  if (!inRange(v, LIMITS.TIMEOUT_MS_MIN, LIMITS.TIMEOUT_MS_MAX))
    return `超时必须在 ${LIMITS.TIMEOUT_MS_MIN}~${LIMITS.TIMEOUT_MS_MAX} 毫秒之间`
  return null
}

/** v1.2.1：同 validateContextWindow —— 整数或 K/M 单位字符串，归一为 int 后判范围 */
export function validateMaxTokens(v: unknown): string | null {
  // t_0d08403f MINOR-4：空值走「必填」文案（同 validateContextWindow）
  if (typeof v === 'string' && !v.trim()) return '最大输出 Token 不能为空'
  let n: number
  try {
    n = parseTokenLimit(v)
  } catch (e) {
    if (e instanceof TokenUnitError) return e.message
    throw e
  }
  const [min, max] = maxTokensRange()
  if (!inRange(n, min, max))
    // v1.3 B4：同 validateContextWindow（后端 _token_limit 同源，输出下限 1 原样十进制）
    return `最大输出 Token 必须在 ${humanizeTokenLimit(min)}~${humanizeTokenLimit(max)}`
  return null
}

export function validateTemperature(v: number): string | null {
  if (typeof v !== 'number' || Number.isNaN(v)) return 'Temperature 必须是数字'
  if (!inRange(v, LIMITS.TEMPERATURE_MIN, LIMITS.TEMPERATURE_MAX))
    return 'Temperature 必须在 0~2 之间'
  return null
}

/** Provider 预设整体校验，返回 path → 错误 映射 */
export function validateProviderForm(input: ProviderPresetInput): Record<string, string> {
  const errors: Record<string, string> = {}
  const nameErr = validateProviderName(input.name)
  if (nameErr) errors.name = nameErr
  const urlErr = validateBaseUrl(input.base_url)
  if (urlErr) errors.base_url = urlErr
  const modelErr = validateModelId(input.model_id)
  if (modelErr) errors.model_id = modelErr
  // options 为契约一等字段（BUG-001），读取仍安全取值（历史行可能缺键/别名键）
  const opts: Record<string, unknown> = input.options ?? {}
  // v1.2.1：token 字段接受整数或 K/M 单位字符串，校验器内部归一为 int（提交前同口径）
  const cwRaw = opts.context_window_tokens
  const cwErr = validateContextWindow(cwRaw)
  if (cwErr) errors.context_window_tokens = cwErr
  const toErr = validateTimeoutMs(num(opts.timeout_ms))
  if (toErr) errors.timeout_ms = toErr
  const mtRaw = opts.max_tokens
  const mtErr = validateMaxTokens(mtRaw)
  if (mtErr) errors.max_tokens = mtErr
  if (!mtErr && !cwErr && parseTokenLimit(mtRaw) > parseTokenLimit(cwRaw))
    errors.max_tokens = '最大输出 Token 不能大于 Context Window'
  const tempErr = validateTemperature(num(opts.temperature))
  if (tempErr) errors.temperature = tempErr
  return errors
}

// --- Runner 策略（§6.4 + FR-003/005/006/007） ----------------------------------

export function validateMaxModelCalls(v: number, orgLimit: number = LIMITS.MAX_MODEL_CALLS_MAX): string | null {
  if (!isInt(v)) return '最大模型调用次数必须是整数'
  if (!inRange(v, LIMITS.MAX_MODEL_CALLS_MIN, LIMITS.MAX_MODEL_CALLS_MAX))
    return `最大模型调用次数必须在 ${LIMITS.MAX_MODEL_CALLS_MIN}~${LIMITS.MAX_MODEL_CALLS_MAX} 之间`
  if (v > orgLimit) return `不能超过组织级预算上限 ${orgLimit}`
  return null
}

/** direct 模式 max_tool_rounds 必须为 0；fast_tool 上限为 1（FR-003） */
export function validateMaxToolRounds(v: number, mode: RunnerMode): string | null {
  if (!isInt(v)) return '最大工具轮次必须是整数'
  if (!inRange(v, LIMITS.MAX_TOOL_ROUNDS_MIN, LIMITS.MAX_TOOL_ROUNDS_MAX))
    return `最大工具轮次必须在 ${LIMITS.MAX_TOOL_ROUNDS_MIN}~${LIMITS.MAX_TOOL_ROUNDS_MAX} 之间`
  if (mode === 'direct' && v !== 0) return 'direct 模式下最大工具轮次必须为 0'
  if (mode === 'fast_tool' && v > 1) return 'fast_tool 模式下最大工具轮次不能超过 1'
  return null
}

export function validateMaxRecoveryCalls(v: number): string | null {
  if (!isInt(v)) return '恢复调用次数必须是整数'
  if (!inRange(v, LIMITS.MAX_RECOVERY_CALLS_MIN, LIMITS.MAX_RECOVERY_CALLS_MAX))
    return `恢复调用次数必须在 ${LIMITS.MAX_RECOVERY_CALLS_MIN}~${LIMITS.MAX_RECOVERY_CALLS_MAX} 之间`
  return null
}

export function validateMaxVisibleTools(v: number): string | null {
  if (!isInt(v)) return '可见工具数必须是整数'
  if (!inRange(v, LIMITS.MAX_VISIBLE_TOOLS_MIN, LIMITS.MAX_VISIBLE_TOOLS_MAX))
    return `可见工具数必须在 ${LIMITS.MAX_VISIBLE_TOOLS_MIN}~${LIMITS.MAX_VISIBLE_TOOLS_MAX} 之间`
  return null
}

export function validateTestTimeout(v: number): string | null {
  if (!isInt(v)) return '测试超时必须是整数（秒）'
  if (!inRange(v, LIMITS.TEST_TIMEOUT_MIN, LIMITS.TEST_TIMEOUT_MAX))
    return `测试超时必须在 ${LIMITS.TEST_TIMEOUT_MIN}~${LIMITS.TEST_TIMEOUT_MAX} 秒之间`
  return null
}

/** Runner 策略超时（§6.4）：1~600 秒（区别于测试超时 1~300） */
export function validateRunnerTimeout(v: number): string | null {
  if (!isInt(v)) return '策略超时必须为整数（秒）'
  if (!inRange(v, LIMITS.RUNNER_TIMEOUT_MIN, LIMITS.RUNNER_TIMEOUT_MAX))
    return `策略超时必须在 ${LIMITS.RUNNER_TIMEOUT_MIN}~${LIMITS.RUNNER_TIMEOUT_MAX} 秒之间`
  return null
}

/** Runner 策略整体校验（§6.4 五字段，UI-12 契约裁剪）。
 * 服务端权威校验的结构化镜像见 validateRunnerPolicyIssues（错误码/文案与后端同源）。 */
export function validateRunnerPolicy(
  policy: RunnerPolicyFields,
  orgLimit: number = LIMITS.MAX_MODEL_CALLS_MAX,
): Record<string, string> {
  const errors: Record<string, string> = {}
  const callsErr = validateMaxModelCalls(policy.max_model_calls, orgLimit)
  if (callsErr) errors.max_model_calls = callsErr
  const roundsErr = validateMaxToolRounds(policy.max_tool_rounds, policy.mode)
  if (roundsErr) errors.max_tool_rounds = roundsErr
  const toolsErr = validateMaxVisibleTools(policy.max_visible_tools)
  if (toolsErr) errors.max_visible_tools = toolsErr
  const timeoutErr = validateRunnerTimeout(policy.timeout_seconds)
  if (timeoutErr) errors.timeout_seconds = timeoutErr
  return errors
}

// --- UI-12 Runner 策略镜像（shared/protocols/runner_policy.py，2026-11-24） --------
// 后端单一事实源：策略 = 配置 body 的 runner 段。以下常量/校验逐字镜像后端
// （含错误码与文案），供表单预校验与 mock 权威校验共用；运行期表单上限以
// GET /runner-policy 返回的 limits 为权威，本镜像仅作缺省与离线兜底。

export const RUNNER_MODES: readonly RunnerMode[] = ['direct', 'fast_tool', 'complex']

/** 模式展示名（与 §4.2 预设 label 一致） */
export const RUNNER_MODE_LABELS: Record<RunnerMode, string> = {
  direct: '直接回答（无工具）',
  fast_tool: '快速工具（单批次）',
  complex: '复杂任务（多批次）',
}

export const RUNNER_FIELD_LABELS: Record<keyof RunnerPolicyFields, string> = {
  mode: '执行模式',
  max_model_calls: '最大模型调用次数',
  max_tool_rounds: '最大工具轮次',
  max_visible_tools: '可见工具数',
  timeout_seconds: '超时时间（秒）',
}

/** §6.4 范围 + 组织上限 + 各模式硬上限（镜像 limits_document()） */
export const RUNNER_LIMITS: RunnerPolicyLimits = {
  modes: ['direct', 'fast_tool', 'complex'],
  org_max_model_calls: LIMITS.MAX_MODEL_CALLS_MAX,
  mode_limits: {
    direct: { max_model_calls: 1, max_tool_rounds: 0, max_recovery_calls: 0 },
    fast_tool: { max_model_calls: 2, max_tool_rounds: 1, max_recovery_calls: 1 },
    complex: { max_model_calls: 16, max_tool_rounds: 8, max_recovery_calls: 4 },
  },
  max_model_calls: { min: LIMITS.MAX_MODEL_CALLS_MIN, max: LIMITS.MAX_MODEL_CALLS_MAX },
  max_tool_rounds: { min: LIMITS.MAX_TOOL_ROUNDS_MIN, max: LIMITS.MAX_TOOL_ROUNDS_MAX },
  max_visible_tools: { min: LIMITS.MAX_VISIBLE_TOOLS_MIN, max: LIMITS.MAX_VISIBLE_TOOLS_MAX },
  timeout_seconds: { min: LIMITS.RUNNER_TIMEOUT_MIN, max: LIMITS.RUNNER_TIMEOUT_MAX },
}

/** R6-P3-3 越界 issue（config_service.py::mode_ceiling_issues 同形，无 fix 字段） */
export type ModeCeilingIssue = Omit<ConfigCeilingWarning, 'fix'>

/** 镜像 config_service.py::_CEILING_BUDGET_FIELDS（R6-BE-fix MINOR-2：含 max_recovery_calls） */
const CEILING_BUDGET_FIELDS = ['max_model_calls', 'max_tool_rounds', 'max_recovery_calls'] as const

/**
 * R6-P3-3 镜像 config_service.py::mode_ceiling_issues：配置体 runner 预算不得超
 * 该 mode 的运行期硬上限（MODE_LIMITS，与策略接口同源）。越界即拒绝（validate/publish
 * 同码 MODE_CEILING_EXCEEDED），不做静默夹取 —— 否则 UI 显示 4/3、运行期夹到 2/1，
 * 下发配置与实际执行不一致（「假装生效」）。
 * 口径逐字镜像：只看本层 runner（mode 继承自模板时本层无 mode → 不判）；
 * bool/非整数跳过（归 Schema 管）；文案与后端逐字一致。
 */
export function modeCeilingIssues(body: unknown): ModeCeilingIssue[] {
  if (typeof body !== 'object' || body === null || Array.isArray(body)) return []
  const runner = (body as Record<string, unknown>).runner
  if (typeof runner !== 'object' || runner === null || Array.isArray(runner)) return []
  const r = runner as Record<string, unknown>
  const mode = r.mode
  if (typeof mode !== 'string') return []
  const limits: Record<string, number> | undefined = Object.prototype.hasOwnProperty.call(
    RUNNER_LIMITS.mode_limits,
    mode,
  )
    ? RUNNER_LIMITS.mode_limits[mode as RunnerMode]
    : undefined
  if (!limits) return []
  const out: ModeCeilingIssue[] = []
  for (const field of CEILING_BUDGET_FIELDS) {
    const value = r[field]
    if (typeof value !== 'number' || !Number.isInteger(value)) continue
    const limit = limits[field]
    if (typeof limit !== 'number' || value <= limit) continue
    out.push({
      code: 'MODE_CEILING_EXCEEDED',
      field,
      mode,
      value,
      limit,
      message:
        `runner.${field}: ${mode} 模式的运行期硬上限是 ${limit}，当前 ${value}；` +
        `超出部分运行期会被夹到上限，下发会与实际执行不一致（请改为不超过 ${limit} 后重新校验/发布）`,
    })
  }
  return out
}

/** 镜像 config_service.py::mode_ceiling_warnings：存量已发布版本越界 → apply/rollback
 * 响应 warnings[]（不回溯改 body），附纠正命令 scripts/clamp_version_budgets.py --apply。 */
export function modeCeilingWarnings(body: unknown): ConfigCeilingWarning[] {
  return modeCeilingIssues(body).map((i) => ({
    ...i,
    fix: 'scripts/clamp_version_budgets.py --apply（生成夹取后的 draft 版本）',
  }))
}

/** §4.2 建议起始预设（镜像 POLICY_PRESETS；应用时按字段覆盖，未列出字段保持当前值） */
export const RUNNER_PRESETS: RunnerPolicyPreset[] = [
  {
    name: 'direct',
    label: '直接回答（无工具）',
    description: '单次模型调用、无工具；适合确定性问答与分类。',
    policy: { mode: 'direct', max_model_calls: 1, max_tool_rounds: 0 },
  },
  {
    name: 'fast_tool',
    label: '快速工具（单批次）',
    description: '最多一个工具批次 + 一次最终作答；默认生产模式。',
    policy: { mode: 'fast_tool', max_model_calls: 2, max_tool_rounds: 1, max_recovery_calls: 0 },
  },
  {
    name: 'complex',
    label: '复杂任务（多批次）',
    description: '有上限的多批次工具调用；需授权后按任务选择。',
    policy: { mode: 'complex', max_model_calls: 6, max_tool_rounds: 4 },
  },
]

/** 切换 mode 时补齐「未提交」预算字段的建议值（镜像 MODE_BUDGET_DEFAULTS） */
export const RUNNER_MODE_BUDGET_DEFAULTS: Record<
  RunnerMode,
  { max_model_calls: number; max_tool_rounds: number }
> = {
  direct: { max_model_calls: 1, max_tool_rounds: 0 },
  fast_tool: { max_model_calls: 2, max_tool_rounds: 1 },
  complex: { max_model_calls: 6, max_tool_rounds: 4 },
}

/** 镜像 apply_mode_defaults：提交了 mode 且与当前不同 → 未提交的预算取该模式建议值。
 * 显式提交的值一律尊重（越界照样拒绝），补齐结果会回显，不做静默改写。 */
export function applyRunnerModeDefaults(
  values: Partial<RunnerPolicyFields>,
  current: Partial<RunnerPolicyFields>,
): Partial<RunnerPolicyFields> {
  const mode = values.mode
  if (mode == null || mode === current.mode) return { ...values }
  const merged: Partial<RunnerPolicyFields> = { ...values }
  const defaults = RUNNER_MODE_BUDGET_DEFAULTS[mode]
  if (merged.max_model_calls == null) merged.max_model_calls = defaults.max_model_calls
  if (merged.max_tool_rounds == null) merged.max_tool_rounds = defaults.max_tool_rounds
  return merged
}

/** 镜像 validate_policy_values：校验一份完整策略，返回结构化问题列表。
 * 空数组 = 通过；校验顺序与后端固定一致（mode → 四数值字段 → direct 语义），
 * 错误码/文案逐字同源，前端可直接按 field 映射表单。limits 缺省用本地镜像，
 * 运行期应传入 GET /runner-policy 的 limits（后端权威）。 */
export function validateRunnerPolicyIssues(
  values: Partial<RunnerPolicyFields> & Record<string, unknown>,
  limits: RunnerPolicyLimits = RUNNER_LIMITS,
): RunnerPolicyIssue[] {
  const issues: RunnerPolicyIssue[] = []
  let mode: RunnerMode | null = null
  const rawMode = values.mode
  if (typeof rawMode === 'string' && (limits.modes as string[]).includes(rawMode)) {
    mode = rawMode as RunnerMode
  } else {
    issues.push({
      field: 'mode',
      code: 'INVALID_MODE',
      message: `mode 必须是 ${pyRepr(limits.modes)} 之一，当前 ${pyRepr(rawMode)}`,
    })
  }

  for (const field of ['max_model_calls', 'max_tool_rounds', 'max_visible_tools', 'timeout_seconds'] as const) {
    if (!(field in values)) continue
    const raw = values[field]
    // 后端 _as_int：严格整型（拒绝 bool/浮点/字符串）
    if (typeof raw !== 'number' || !Number.isInteger(raw)) {
      issues.push({ field, code: 'INVALID_TYPE', message: `${field} 必须是整数` })
      continue
    }
    const minimum = limits[field].min
    const maximum =
      field === 'max_model_calls'
        ? Math.min(limits[field].max, limits.org_max_model_calls)
        : limits[field].max
    if (raw < minimum || raw > maximum) {
      const code =
        field === 'max_model_calls' && raw > maximum ? 'ORG_LIMIT_EXCEEDED' : 'OUT_OF_RANGE'
      issues.push({ field, code, message: `${field} 必须在 ${minimum}~${maximum} 之间，当前 ${raw}` })
      continue
    }
    if (mode !== null) {
      const ceiling = limits.mode_limits[mode]
      if ((field === 'max_model_calls' || field === 'max_tool_rounds') && raw > ceiling[field]) {
        issues.push({
          field,
          code: 'MODE_CEILING_EXCEEDED',
          message:
            `${mode} 模式下 ${field} 的硬上限是 ${ceiling[field]}，当前 ${raw}；` +
            '超出部分运行期会被夹到上限，下发会与实际执行不一致',
        })
      }
    }
  }

  if (mode === 'direct') {
    const rounds = values.max_tool_rounds
    if (typeof rounds === 'number' && Number.isInteger(rounds) && rounds !== 0) {
      issues.push({
        field: 'max_tool_rounds',
        code: 'DIRECT_REQUIRES_ZERO_TOOL_ROUNDS',
        message: 'direct 模式不允许工具批次，max_tool_rounds 必须为 0（需求 §6.4）',
      })
    }
  }
  return issues
}

/** 表单输入上限：min(§6.4 范围上限, 组织上限)；模式硬上限不夹输入，
 * 越界由 validateRunnerPolicyIssues 如实报错（与后端拒绝口径一致）。 */
export function runnerFieldRangeMax(
  field: 'max_model_calls' | 'max_tool_rounds' | 'max_visible_tools' | 'timeout_seconds',
  limits: RunnerPolicyLimits = RUNNER_LIMITS,
): number {
  if (field === 'max_model_calls') return Math.min(limits[field].max, limits.org_max_model_calls)
  return limits[field].max
}

// --- MCP（§6.4） ---------------------------------------------------------------

export function validateMcpForm(input: McpServerInput): Record<string, string> {
  const errors: Record<string, string> = {}
  if (!input.name.trim()) errors.name = 'MCP 名称不能为空'
  else if (input.name.trim().length > LIMITS.RUNTIME_NAME_MAX)
    errors.name = `MCP 名称不能超过 ${LIMITS.RUNTIME_NAME_MAX} 个字符`

  // V1 不交付 stdio（前端表单仅 http/sse）；防御性拒绝契约 enum 中残留的 stdio
  if ((input.transport as string) === 'stdio') {
    errors.command = 'V1 不交付 stdio 传输，请使用 HTTP/SSE'
  } else {
    if (!input.endpoint?.trim()) {
      errors.endpoint = `${input.transport} 传输必须填写服务端点`
    } else {
      try {
        const u = new URL(input.endpoint)
        if (u.protocol !== 'http:' && u.protocol !== 'https:')
          errors.endpoint = '服务端点仅支持 http/https'
      } catch {
        errors.endpoint = '服务端点不是合法 URL'
      }
    }
  }
  const settings = input.settings ?? {}
  const ct = num(settings.connect_timeout_ms)
  if (!isInt(ct) || !inRange(ct, LIMITS.MCP_CONNECT_TIMEOUT_MIN, LIMITS.MCP_CONNECT_TIMEOUT_MAX))
    errors.connect_timeout_ms = `连接超时必须在 ${LIMITS.MCP_CONNECT_TIMEOUT_MIN}~${LIMITS.MCP_CONNECT_TIMEOUT_MAX} 毫秒之间`
  const rt = num(settings.call_timeout_ms)
  if (!isInt(rt) || !inRange(rt, LIMITS.MCP_CALL_TIMEOUT_MIN, LIMITS.MCP_CALL_TIMEOUT_MAX))
    errors.call_timeout_ms = `调用超时必须在 ${LIMITS.MCP_CALL_TIMEOUT_MIN}~${LIMITS.MCP_CALL_TIMEOUT_MAX} 毫秒之间`
  return errors
}

/** allowed_tools 必须是已发现工具的子集（提交时校验） */
export function validateAllowedTools(
  allowed: readonly string[],
  discovered: readonly string[],
): string | null {
  const unknown = allowed.filter((t) => !discovered.includes(t))
  if (unknown.length > 0) return `包含未发现的工具：${unknown.join(', ')}`
  return null
}

// --- Channel / 企微（DEF-009：逐键对齐后端 settings 契约） ----------------------

/** Channel 名称上限：契约 ChannelCreate.name max_length=128 */
const CHANNEL_NAME_MAX = 128

/**
 * Channel 表单校验：名称 + settings 逐键走后端同款归一化
 * （channelContract.normalizeChannelSettings），错误按键回填表单。
 * 语义以后端为准（v1.1.1 D9 人类裁决，覆盖 AUD-004/§6.4）：allowed_users 留空=允许所有人、
 * 非空=仅白名单内用户；allowed_groups 空=不限制群；写端接受显式空列表、无必填校验（M-1）。
 * 未知键/超范围在提交前即拦截。
 * bot_id 必填为 wecom 的 UI 级要求（长连接身份），后端允许空。
 *
 * MAJOR-02：传入 runtimeScope 时同步校验归属（resolveChannelRuntimeScope），
 * 多 Runtime 未显式选择 → CHANNEL_RUNTIME_REQUIRED、显式 id 不存在 → RUNTIME_NOT_FOUND，
 * 错误回填到 runtime_id 字段，避免提交后才报 400/404。
 *
 * R1 MINOR-1（t_84b0d9fa）：传入 secretLibrary（已加载的密钥库元数据）时，
 * 对 bot_secret_ref 做提交前存在性校验 —— 镜像后端 validate_channel_secret_refs
 * （resource_service.py:880 @602775a）：strip 后为空跳过；否则按 find_secret_by_ref
 * 同口径（名称或 id 命中）放行，未命中 400 SECRET_REF_NOT_FOUND 文案逐字回填字段。
 * 未传密钥库（列表加载失败等）不做判定，写入侧（后端/mock）仍兜底。
 */
export function validateChannelForm(
  name: string,
  settings: ChannelSettings,
  channelType: ChannelType = 'wecom',
  runtimeScope?: { runtimeId: string | null; runtimes: readonly RuntimeScopeRef[] },
  secretLibrary?: readonly { id: string; name: string }[],
): Record<string, string> {
  const errors: Record<string, string> = {}
  const trimmedName = name.trim()
  if (!trimmedName) errors.name = 'Channel 名称不能为空'
  else if (trimmedName.length > CHANNEL_NAME_MAX)
    errors.name = `Channel 名称不能超过 ${CHANNEL_NAME_MAX} 个字符`

  if (runtimeScope) {
    try {
      resolveChannelRuntimeScope(runtimeScope.runtimeId, runtimeScope.runtimes)
    } catch (e) {
      if (e instanceof ChannelWriteError) errors.runtime_id = e.message
    }
  }

  const specs = CHANNEL_SETTINGS_CONTRACT[channelType]
  // 未知键：后端 400 INVALID_CHANNEL_SETTING，前端提前拦截并明示
  const unknown = Object.keys(settings).filter((k) => !(k in specs)).sort()
  if (unknown.length > 0) {
    try {
      normalizeChannelSettings(channelType, settings)
    } catch (e) {
      errors.settings = e instanceof ChannelSettingError ? e.message : String(e)
    }
  }
  // 逐键校验（复用后端同款 coerce，保证文案/范围一致）
  for (const key of Object.keys(specs)) {
    if (!(key in settings)) continue // 后端只存显式提交的键（默认值由 Runtime 消费端补全）
    try {
      normalizeChannelSettings(channelType, { [key]: settings[key] })
    } catch (e) {
      if (e instanceof ChannelSettingError) errors[key] = e.message
    }
  }
  if (channelType === 'wecom' && !str(settings.bot_id).trim()) {
    errors.bot_id = '企业微信 Bot ID 不能为空'
  }
  // R1 MINOR-1：bot_secret_ref 存在性（镜像后端 validate_channel_secret_refs）。
  // 时序同后端：归一化（长度/类型）先于存在性 —— 已有字段错误时不覆盖。
  if (secretLibrary && 'bot_secret_ref' in settings && !errors.bot_secret_ref) {
    const ref = str(settings.bot_secret_ref).trim()
    if (ref && !secretLibrary.some((s) => s.name === ref || s.id === ref)) {
      errors.bot_secret_ref =
        `bot_secret_ref: 密钥引用 ${ref} 不存在（请在 Console → 密钥管理先创建该密钥；引用可填密钥名称或密钥 id）`
    }
  }
  return errors
}

// --- Secret（§6.4：必填、非空、只写不读回） -------------------------------------

export function validateSecretValue(value: string): string | null {
  if (!value || !value.trim()) return 'Secret 值不能为空'
  // CR-001：无最小长度限制（1 字符合法）；无密钥本地模型不创建 Secret，Provider 不绑定即可
  if (value.length > LIMITS.SECRET_MAX) return `Secret 不能超过 ${LIMITS.SECRET_MAX} 个字符`
  return null
}

export function validateSecretName(name: string): string | null {
  if (!name.trim()) return 'Secret 名称不能为空'
  if (name.trim().length > LIMITS.RUNTIME_NAME_MAX)
    return `Secret 名称不能超过 ${LIMITS.RUNTIME_NAME_MAX} 个字符`
  return null
}

// --- 登录 -----------------------------------------------------------------------

export function validateUsername(username: string): string | null {
  if (!username.trim()) return '用户名不能为空'
  if (!/^[A-Za-z0-9_\-.]{2,64}$/.test(username.trim()))
    return '用户名仅允许字母、数字、_-.，长度 2~64'
  return null
}

export function validatePassword(password: string): string | null {
  if (!password) return '密码不能为空'
  if (password.length < 8) return '密码至少 8 个字符'
  return null
}

/** SSE 传输兼容性提示（§6.4：标记需验证兼容性） */
export function transportWarning(transport: string): string | null {
  if (transport === 'sse') return 'SSE 为旧版传输，需验证与目标 MCP Server 的兼容性，建议优先使用 Streamable HTTP'
  return null
}