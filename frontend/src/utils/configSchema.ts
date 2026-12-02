/**
 * DEF-017：Runtime 配置 Schema 前端镜像（单一契约源 = backend shared/protocols/config_schema.py）。
 *
 * - RUNTIME_CONFIG_SCHEMA 逐键镜像（additionalProperties:false，合法顶层键仅
 *   schema_version/runner/provider/profile/tools/channels/providers）。
 * - provider.vision + 顶层 providers 镜像 t_fd917460（vision 能力声明 + 双 provider 组合）；
 *   运行期语义（parse_vision/resolve_vision_route）见 utils/visionContract.ts。
 * - body.profile 镜像 _PROFILE_SCHEMA（t_e8b3677c）：引用形态 profile_id/slug；
 *   内联形态（profile_slug/profile_name/assembled_sha256/prompt_chars/prompt_limit/
 *   manifest/documents）由 Console 发布时生成，只读。
 * - tools.http_request 镜像 v1.2 F2（backend main d13db76，_HTTP_REQUEST_SCHEMA +
 *   http_request_config_errors）：值域常量逐字同源；主机名语义（只允许 *. 前缀通配 /
 *   标签规则 / 归一后重复）在发布前拦截，错误文本与后端逐字一致。
 * - validateConfigBody 镜像 console/services/config_service.py::validate_config_body：
 *   partial=true（模板/版本层）递归去掉 required、保留类型/枚举/范围约束，并追加
 *   http_request_config_errors 语义错误；partial=false（有效配置层）完整 Schema +
 *   语义错误去重保序（镜像 config_errors 合并口径）。错误消息逐字镜像 python jsonschema
 *   Draft202012Validator（golden 数据来自真实后端探针，见 tests/configSchemaValidation.test.ts）：
 *   路径 `a/b/0`（根为 `<root>`），按 absolute_path 稳定排序。
 * - canonicalJsonString 镜像 config_service.canonical_json（sort_keys + 紧凑分隔符 +
 *   ensure_ascii=False），body_sha256/etag 同源。
 * - v1.2.1 TOKEN-UNITS-FE（镜像后端 t_f9c88ee8 / 823f0be）：provider.context_window /
 *   provider.max_tokens 接受「整数或带 K/M 单位的字符串」（不分大小写，K=1024 / M=1048576），
 *   校验前归一成 int（存储恒 int）；上限默认 输出 393216（384K）/ 输入 1048576（1M），
 *   后端可经 env FA_CONFIG_MAX_OUTPUT_TOKENS / FA_CONFIG_MAX_INPUT_TOKENS 调整；前端无 env，
 *   默认值与契约 maximum 同源，测试可经 overrideTokenBounds 模拟 env 覆盖。
 *   parseTokenLimit 逐字镜像 providers.py::parse_token_limit（含 Decimal 28 位有效数字
 *   舍入与 str() 形态、t_9bd98757 MAJOR-1 的 ASCII-only/18 位/int64 量级守卫），
 *   非法单位中文文案与后端同源；这两条路径的 schema pattern/type 英文错误被丢弃
 *   （镜像 iter_schema_errors），由 normalizeTokenUnits 的中文错误取代。
 *
 * 已知边界（与 python 的固有差异，不影响契约消息 parity）：
 * JSON.parse 丢失 int/float 字面量区别（3.0 → 3），python 对 integer 字段拒绝 3.0，
 * 本镜像按解析后的值判定；极端大数的 repr 科学计数法阈值亦可能不同。
 * token 纯整数/单位换算 >2^53：parseTokenLimit 的 number 出口（buildInput options 预览，
 * 上限 ≤1M）仍有 JS number 精度损失；normalizeTokenUnits 归一中间态已 BigInt 全程无损
 * （t_5743161e MINOR-2），经 jsonStringifyExact 序列化为精确整数字面量，与后端
 * canonical_json/body_sha256 同源；精确对拍用 parseTokenLimitBigInt。
 * uniqueItems 按 JS 严格相等（python 1==True 视为重复的边界不镜像；本 schema 列表
 * 元素为 string/integer，不受影响）。IDN 转换用 WHATWG URL（IDNA2008/UTS46），
 * python 用 IDNA2003 codec —— 个别字符（如 ß）punycode 结果可能不同；后端发布期
 * 校验是权威闸门，前端为发布前预检。
 */

export const CONFIG_SCHEMA_VERSION = '1.0'
export const MAX_CHANNELS = 16
/** t_a7e0a397：Profile 技能组成文件（scripts 等）上限，镜像后端 MAX_PROFILE_SKILL_FILES */
export const MAX_PROFILE_SKILL_FILES = 64

// --- v1.2 F2：tools.http_request 值域常量（逐字镜像 backend shared/protocols/config_schema.py） ---
// 后端两侧对拍：shared 常量 ≡ runtime/http_policy.py 硬上限（tests/test_v12_w13_http_config_gate.py）。
// 前端镜像同一组常量：改一处必须同步三处（后端 shared / 后端 runtime / 本文件）。
export const HTTP_TOOL_CAPABILITY = 'http_tool'
export const HTTP_REQUEST_HOSTS_MAX_ITEMS = 64
export const HTTP_REQUEST_HOST_MAX_LENGTH = 253
export const HTTP_REQUEST_PORTS_DEFAULT: readonly number[] = [80, 443]
export const HTTP_REQUEST_PORTS_MAX_ITEMS = 16
export const HTTP_REQUEST_TIMEOUT_MIN = 1
export const HTTP_REQUEST_TIMEOUT_MAX = 30
export const HTTP_REQUEST_RESPONSE_BYTES_MIN = 1024
export const HTTP_REQUEST_RESPONSE_BYTES_MAX = 262144
export const HTTP_REQUEST_REDIRECTS_MIN = 0
export const HTTP_REQUEST_REDIRECTS_MAX = 3
export const HTTP_REQUEST_PER_RUN_MIN = 1
export const HTTP_REQUEST_PER_RUN_MAX = 16

export type SchemaTypeName = 'object' | 'array' | 'string' | 'integer' | 'number' | 'boolean'

export interface ConfigSchemaNode {
  /** v1.2.1：token 字段为 ['integer','string'] 联合（镜像后端 type 数组） */
  type?: SchemaTypeName | SchemaTypeName[]
  const?: unknown
  enum?: unknown[]
  minimum?: number
  maximum?: number
  minLength?: number
  maxLength?: number
  /** jsonschema pattern（re.search 语义；本镜像用于 ^[0-9a-f]{64}$ 等锚定模式） */
  pattern?: string
  maxItems?: number
  minItems?: number
  uniqueItems?: boolean
  required?: string[]
  properties?: Record<string, ConfigSchemaNode>
  additionalProperties?: boolean
  items?: ConfigSchemaNode
  /** v1.3.5（t_8f643fc8）：anyOf 联合分支（镜像后端 _LOCAL_EXEC_SCHEMA；失败单条文案） */
  anyOf?: ConfigSchemaNode[]
  /** schema 注解（镜像后端 default 键；仅供表单/文档，不参与校验与运行时兜底） */
  default?: unknown
}

const STRING_TOOL_ITEM: ConfigSchemaNode = { type: 'string', minLength: 1, maxLength: 128 }

/** manifest/documents 条目公共字段（键序镜像后端 _PROFILE_SCHEMA items.properties） */
const PROFILE_DOC_FIELDS: Record<string, ConfigSchemaNode> = {
  kind: { type: 'string', enum: ['SOUL', 'AGENTS', 'SKILL'] },
  path: { type: 'string', minLength: 1, maxLength: 200 },
  version: { type: 'integer', minimum: 1 },
  sha256: { type: 'string', pattern: '^[0-9a-f]{64}$' },
}

/**
 * 逐键镜像 _PROFILE_SCHEMA（t_e8b3677c）：
 * 形态 1 引用（profile_id/slug，发布期解析）；形态 2 内联结果（只读，Console 生成）。
 */
export const PROFILE_SCHEMA: ConfigSchemaNode = {
  type: 'object',
  additionalProperties: false,
  properties: {
    profile_id: { type: 'string', minLength: 1, maxLength: 64 },
    slug: { type: 'string', minLength: 2, maxLength: 63 },
    profile_slug: { type: 'string', maxLength: 63 },
    profile_name: { type: 'string', maxLength: 128 },
    assembled_sha256: { type: 'string', maxLength: 64 },
    prompt_chars: { type: 'integer', minimum: 0, maximum: 65536 },
    prompt_limit: { type: 'integer', minimum: 1, maximum: 65536 },
    manifest: {
      type: 'array',
      maxItems: 128,
      items: {
        type: 'object',
        additionalProperties: false,
        required: ['kind', 'path', 'version', 'sha256'],
        properties: { ...PROFILE_DOC_FIELDS },
      },
    },
    documents: {
      type: 'array',
      maxItems: 128,
      items: {
        type: 'object',
        additionalProperties: false,
        required: ['kind', 'path', 'version', 'sha256', 'body'],
        properties: { ...PROFILE_DOC_FIELDS, body: { type: 'string', maxLength: 262144 } },
      },
    },
    // t_a7e0a397：技能组成文件（脚本等）——只参与落盘，不进 system_prompt。
    // 发布期从已发布 SKILL 制品（skills/<name>/... 非 SKILL.md）内联。
    skill_files: {
      type: 'array',
      maxItems: MAX_PROFILE_SKILL_FILES,
      items: {
        type: 'object',
        additionalProperties: false,
        required: ['path', 'version', 'sha256', 'body'],
        properties: {
          path: { type: 'string', minLength: 1, maxLength: 200 },
          version: { type: 'integer', minimum: 1 },
          sha256: { type: 'string', pattern: '^[0-9a-f]{64}$' },
          body: { type: 'string', maxLength: 262144 },
        },
      },
    },
  },
}

/** 逐键镜像 _HTTP_HOST_LIST_SCHEMA（v1.2 F2）：结构约束；字符/标签级语义见 httpRequestConfigErrors */
export const HTTP_HOST_LIST_SCHEMA: ConfigSchemaNode = {
  type: 'array',
  maxItems: HTTP_REQUEST_HOSTS_MAX_ITEMS,
  uniqueItems: true,
  items: { type: 'string', minLength: 1, maxLength: HTTP_REQUEST_HOST_MAX_LENGTH },
}

/** 逐键镜像 _HTTP_REQUEST_SCHEMA（v1.2 F2，键序与后端一致）。
 * 关键不变量：可选对象，缺键=关闭；enabled 严格 true 才下发读工具；写工具另需 allow_write
 * 严格 true + 环境 FA_ALLOW_WRITE_TOOLS；denied_hosts 永远优先；端口默认 [80,443]；
 * 超时/响应体只能收紧不能放宽。 */
export const HTTP_REQUEST_SCHEMA: ConfigSchemaNode = {
  type: 'object',
  additionalProperties: false,
  properties: {
    enabled: { type: 'boolean' },
    allow_write: { type: 'boolean' },
    allowed_hosts: HTTP_HOST_LIST_SCHEMA,
    denied_hosts: HTTP_HOST_LIST_SCHEMA,
    allowed_ports: {
      type: 'array',
      minItems: 1,
      maxItems: HTTP_REQUEST_PORTS_MAX_ITEMS,
      uniqueItems: true,
      items: { type: 'integer', minimum: 1, maximum: 65535 },
    },
    timeout_seconds: { type: 'number', minimum: HTTP_REQUEST_TIMEOUT_MIN, maximum: HTTP_REQUEST_TIMEOUT_MAX },
    max_response_bytes: { type: 'integer', minimum: HTTP_REQUEST_RESPONSE_BYTES_MIN, maximum: HTTP_REQUEST_RESPONSE_BYTES_MAX },
    max_redirects: { type: 'integer', minimum: HTTP_REQUEST_REDIRECTS_MIN, maximum: HTTP_REQUEST_REDIRECTS_MAX },
    max_requests_per_run: { type: 'integer', minimum: HTTP_REQUEST_PER_RUN_MIN, maximum: HTTP_REQUEST_PER_RUN_MAX },
  },
}

// --- v1.2.1 token 单位口径（镜像 shared/protocols/providers.py 常量段） ------

/** 镜像 TOKEN_UNIT_PATTERN（与 openapi 契约 pattern 逐字同源） */
export const TOKEN_UNIT_PATTERN_SOURCE = '^[0-9]+(\\.[0-9]+)?[kKmM]$'
export const TOKEN_UNIT_PATTERN = /^[0-9]+(\.[0-9]+)?[kKmM]$/
/** 镜像 TOKEN_UNIT_FACTORS：二进制口径，不分大小写 */
export const TOKEN_UNIT_FACTORS: Record<string, number> = { k: 1024, m: 1048576 }
/** 镜像 DEFAULT_MAX_OUTPUT_TOKENS / DEFAULT_MAX_INPUT_TOKENS（env 缺省值=契约 maximum） */
export const DEFAULT_MAX_OUTPUT_TOKENS = 393216 // 384K
export const DEFAULT_MAX_INPUT_TOKENS = 1048576 // 1M
/** 镜像 RUNTIME_CONTEXT_WINDOW_MIN（配置体 provider.context_window 下限，历史口径 1024） */
export const RUNTIME_CONTEXT_WINDOW_MIN = 1024
/** 镜像 CONTEXT_WINDOW_TOKENS_MIN（Console preset options.context_window_tokens 下限 2048） */
export const CONTEXT_WINDOW_TOKENS_MIN = 2048
/** 镜像 MIN_OUTPUT_TOKENS（输出至少 1 token） */
export const MIN_OUTPUT_TOKENS = 1
/** 镜像 _TOKEN_UNIT_FIELDS（config_schema.py：顺序 context_window → max_tokens） */
export const TOKEN_UNIT_FIELDS = ['context_window', 'max_tokens'] as const
/** 镜像 MAX_TOKEN_VALUE = 2**63 - 1（int64 量级上限；超出 → 「超出可表示范围」，t_9bd98757 MAJOR-1） */
export const MAX_TOKEN_VALUE = BigInt('9223372036854775807')
/** 镜像 _MAX_DECIMAL_DIGITS = 18（纯数字串超过 18 位直接判超量级，不走 int() 防超长串异常） */
export const MAX_DECIMAL_DIGITS = 18
/** 镜像 MAX_TOKENS_DEFAULT / CONTEXT_WINDOW_TOKENS_DEFAULT（preset options 内置默认值） */
export const MAX_TOKENS_DEFAULT = 1024
export const CONTEXT_WINDOW_TOKENS_DEFAULT = 32768

// 后端上限每次读取现取 env；前端无 env，用可覆盖状态模拟（默认=契约 maximum）。
let tokenBoundsState = { output: DEFAULT_MAX_OUTPUT_TOKENS, input: DEFAULT_MAX_INPUT_TOKENS }
/** 镜像 max_output_tokens()：输出上限（env FA_CONFIG_MAX_OUTPUT_TOKENS，默认 384K） */
export function maxOutputTokens(): number { return tokenBoundsState.output }
/** 镜像 max_input_tokens()：输入上限（env FA_CONFIG_MAX_INPUT_TOKENS，默认 1M） */
export function maxInputTokens(): number { return tokenBoundsState.input }
/** 镜像 max_tokens_range()：(1, 输出上限) */
export function maxTokensRange(): [number, number] { return [MIN_OUTPUT_TOKENS, maxOutputTokens()] }
/** 镜像 context_window_tokens_range()：(2048, 输入上限)（Console options 口径） */
export function contextWindowTokensRange(): [number, number] { return [CONTEXT_WINDOW_TOKENS_MIN, maxInputTokens()] }
/** 镜像 runtime_context_window_range()：(1024, 输入上限)（配置体口径） */
export function runtimeContextWindowRange(): [number, number] { return [RUNTIME_CONTEXT_WINDOW_MIN, maxInputTokens()] }

/** v1.3 B4：逐字镜像后端 providers.humanize_token_limit —— token 数的「人类口径 + 精确值」
 * 双写：393216 → 384K（393216）。能被 1M 整除 → <n>M（<int>）；能被 1K 整除 → <n>K（<int>）；
 * 其余（含 <1024）直接十进制整数，不编造单位。**只用于展示**（校验文案），范围判定永远
 * 比较 int，这里绝不参与任何比较，也不改变落库值（存储/回传恒为精确整数）。 */
export function humanizeTokenLimit(value: number): string {
  const count = Math.trunc(value)
  for (const [factor, suffix] of [[TOKEN_UNIT_FACTORS.m, 'M'], [TOKEN_UNIT_FACTORS.k, 'K']] as const) {
    if (count >= factor && count % factor === 0) return `${count / factor}${suffix}（${count}）`
  }
  return String(count)
}

/** v1.3 B4：token 单位两路径（provider.context_window / provider.max_tokens）的
 * minimum/maximum 越界文案改中文双写（镜像后端 iter_schema_errors）：
 * `393728 超过上限 384K（393216）` —— 既有英文只有精确整数，运维得自己拿计算器换算。
 * 精确值（instance / 边界）一个都不省：人类口径只加在前后，替换不了整数。
 * 其余路径保持英文逐字（golden 同源）。 */
function tokenBoundMessage(path: (string | number)[], instance: unknown, kw: 'minimum' | 'maximum', bound: number): string {
  const isTokenUnitPath = path.length === 2 && path[0] === 'provider'
    && (TOKEN_UNIT_FIELDS as readonly string[]).includes(String(path[1]))
  if (isTokenUnitPath) {
    const relation = kw === 'maximum' ? '超过上限' : '低于下限'
    return `${pyRepr(instance)} ${relation} ${humanizeTokenLimit(bound)}`
  }
  return `${pyRepr(instance)} is ${kw === 'minimum' ? 'less than the minimum' : 'greater than the maximum'} of ${bound}`
}
/** 测试专用：模拟后端 env 覆盖（每次校验现取）。返回恢复函数；生产代码不得调用。 */
export function overrideTokenBounds(bounds: { output?: number; input?: number }): () => void {
  const prev = { ...tokenBoundsState }
  if (bounds.output !== undefined) tokenBoundsState.output = bounds.output
  if (bounds.input !== undefined) tokenBoundsState.input = bounds.input
  return () => { tokenBoundsState = prev }
}

/** 逐键镜像 RUNTIME_CONFIG_SCHEMA（键序与后端一致，决定同路径错误的稳定排序） */
export const RUNTIME_CONFIG_SCHEMA: ConfigSchemaNode = {
  type: 'object',
  additionalProperties: false,
  // RT-001 / MAJOR-1：provider 为必填关键段（缺 provider 的配置启动期被拒绝；
  // partial=true 递归去掉 required，分层覆盖语义不受影响）。镜像后端 config_schema.py。
  required: ['schema_version', 'runner', 'provider'],
  properties: {
    schema_version: { type: 'string', const: CONFIG_SCHEMA_VERSION },
    runner: {
      type: 'object',
      additionalProperties: false,
      required: ['mode', 'max_model_calls', 'max_tool_rounds'],
      properties: {
        engine: { type: 'string', enum: ['flash', 'native'] },
        mode: { type: 'string', enum: ['direct', 'fast_tool', 'complex'] },
        max_model_calls: { type: 'integer', minimum: 1, maximum: 64 },
        max_tool_rounds: { type: 'integer', minimum: 0, maximum: 16 },
        max_recovery_calls: { type: 'integer', minimum: 0, maximum: 8 },
        finalize_on_exhaustion: { type: 'boolean' },
        // UI-12（2026-11-24）：后端 config_schema.py 新增 max_visible_tools 0~50（默认 16）
        max_visible_tools: { type: 'integer', minimum: 0, maximum: 50 },
        timeout_seconds: { type: 'integer', minimum: 1, maximum: 600 },
      },
    },
    provider: {
      type: 'object',
      additionalProperties: false,
      required: ['base_url', 'model'],
      properties: {
        base_url: { type: 'string', minLength: 1 },
        model: { type: 'string', minLength: 1, maxLength: 200 },
        api_key_ref: { type: 'string', maxLength: 128 },
        temperature: { type: 'number', minimum: 0, maximum: 2 },
        // v1.2.1：integer-or-string（K/M 单位）；maximum 每次校验前由 syncTokenBounds 现刷
        max_tokens: { type: ['integer', 'string'], minimum: 1, maximum: DEFAULT_MAX_OUTPUT_TOKENS, pattern: TOKEN_UNIT_PATTERN_SOURCE },
        enable_thinking: { type: 'boolean' },
        reasoning_effort: { type: 'string', enum: ['none', 'low', 'medium', 'high'] },
        vendor: { type: 'string', enum: ['llama_cpp', 'vllm', 'strata', 'deepseek', 'openai_compatible', 'generic'] },
        context_window: { type: ['integer', 'string'], minimum: RUNTIME_CONTEXT_WINDOW_MIN, maximum: DEFAULT_MAX_INPUT_TOKENS, pattern: TOKEN_UNIT_PATTERN_SOURCE },
        stream: { type: 'boolean' },
        extra_params: { type: 'object' },
        // t_fd917460：视觉（多模态）能力声明 —— 企微入站图片走这里决定
        // 「原生多模态 / 双 provider 看图 / 不支持如实回执」（运行期语义见 visionContract.ts）
        vision: {
          type: 'object',
          additionalProperties: false,
          properties: {
            enabled: { type: 'boolean' },
            max_images: { type: 'integer', minimum: 1, maximum: 10 },
            max_bytes: { type: 'integer', minimum: 1024, maximum: 20971520 },
            // 双 provider：绑定 body.providers 里的具名视觉 provider
            provider: { type: 'string', minLength: 1, maxLength: 128 },
            // 或内联视觉端点（与 provider 二选一）
            base_url: { type: 'string', minLength: 1 },
            model: { type: 'string', minLength: 1, maxLength: 200 },
            api_key_ref: { type: 'string', maxLength: 128 },
          },
        },
      },
    },
    // t_fd917460：具名 Provider 列表（「主模型 + 视觉模型」双 provider 组合的绑定目标）。
    // 只出现引用（api_key_ref），明文密钥永不进入配置体。键序镜像后端：位于 provider 与 profile 之间。
    providers: {
      type: 'array',
      maxItems: 8,
      items: {
        type: 'object',
        additionalProperties: false,
        required: ['name', 'base_url', 'model'],
        properties: {
          name: { type: 'string', minLength: 1, maxLength: 128 },
          label: { type: 'string', maxLength: 128 },
          base_url: { type: 'string', minLength: 1 },
          model: { type: 'string', minLength: 1, maxLength: 200 },
          vendor: { type: 'string', enum: ['llama_cpp', 'vllm', 'strata', 'deepseek', 'openai_compatible', 'generic'] },
          api_key_ref: { type: 'string', maxLength: 128 },
        },
      },
    },
    // 键序镜像后端：profile 位于 provider 与 tools 之间（决定同路径错误稳定排序）
    profile: PROFILE_SCHEMA,
    tools: {
      type: 'object',
      additionalProperties: false,
      properties: {
        allowed: { type: 'array', maxItems: 64, items: STRING_TOOL_ITEM },
        denied: { type: 'array', maxItems: 64, items: STRING_TOOL_ITEM },
        max_tools_per_request: { type: 'integer', minimum: 0, maximum: 32 },
        // t_a7e0a397：内置本地执行工具开关（默认启用；管理员可禁）。
        // v1.3.5（t_8f643fc8，镜像后端 c69d126 _LOCAL_EXEC_SCHEMA）：boolean|object 联合。
        // 形态一（旧写法，仍合法）：true/false —— 只表达启用/禁用，auto_approve 恒 false。
        // 形态二（新写法）：{enabled, auto_approve}。auto_approve 只对 local_exec 生效：
        // true 且 enabled 不为 false 时跳过审批挂起直接执行（审计仍落盘 auto_approved=true）；
        // 默认 false = 每次调用人工审批。其它 privileged 工具不受影响。
        // default 只是表单注解，不作为运行时兜底。
        local_exec: {
          anyOf: [
            { type: 'boolean' },
            {
              type: 'object',
              additionalProperties: false,
              properties: {
                enabled: { type: 'boolean' },
                auto_approve: { type: 'boolean', default: false },
              },
            },
          ],
        },
        // v1.2 F2：Agent HTTP 工具（可选对象；旧配置不带该键 = 默认关闭）。
        // Console 只对声明 http_tool 能力的 Runtime 下发本段（能力门控在后端）。
        http_request: HTTP_REQUEST_SCHEMA,
      },
    },
    channels: {
      type: 'array',
      maxItems: MAX_CHANNELS,
      items: {
        type: 'object',
        additionalProperties: false,
        required: ['name', 'channel_type'],
        properties: {
          id: { type: 'string', maxLength: 64 },
          name: { type: 'string', minLength: 1, maxLength: 128 },
          channel_type: { type: 'string', enum: ['wecom', 'web', 'cli', 'other'] },
          enabled: { type: 'boolean' },
          settings: { type: 'object' },
          secret_ref: { type: 'string', maxLength: 64 },
          secret_ref_name: { type: 'string', maxLength: 128 },
        },
      },
    },
  },
}

/** 镜像 default_runtime_config()（公司默认配置 / 新建模板的初始 body） */
export function defaultRuntimeConfig(): Record<string, unknown> {
  return {
    schema_version: CONFIG_SCHEMA_VERSION,
    runner: {
      engine: 'flash',
      mode: 'fast_tool',
      max_model_calls: 2,
      max_tool_rounds: 1,
      max_recovery_calls: 0,
      finalize_on_exhaustion: false,
      max_visible_tools: 16,
      timeout_seconds: 60,
    },
    provider: {
      base_url: 'http://mock-llm:8090/v1',
      model: 'mock-small',
      temperature: 0.2,
      // t_9bd98757（MINOR-3）：env 收紧上限低于默认值时，默认值同步收紧
      max_tokens: Math.min(MAX_TOKENS_DEFAULT, maxOutputTokens()),
    },
    // t_59ee0cf4（v1.3.5 FIX-TOOLS-ALLOWED-FE，镜像后端 cbb5c22 / 卡 t_9208f9bd）：
    // 默认**省略 allowed 键** = 工具级不限制（M-02 三态：缺键/null=不限制；[]=白名单空集=全部禁用；
    // [names]=仅白名单）。旧默认 allowed:[] 会让「启用 http_request/local_exec 但不动 allowed」的
    // 配置一出生即全禁（工具 0 下发 → 模型写 DSML → unresolved_tool_intent）。
    // 不得写 null：Console JSON Schema tools.allowed type=array，null 会被 config_errors 拒绝
    // （后端证据 docs/evidence/v135_tools_allowed/null_allowed_probe.txt）。denied 保持 [] = 无禁止项。
    tools: { denied: [], max_tools_per_request: 16 },
  }
}

// --- python repr 镜像（错误消息内嵌值格式） ---------------------------------

/** t_0d08403f MINOR-3：Python str.isprintable() 的否集——Unicode「Other」（Cc/Cf/Cs/Co/Cn）
 * 与「Separator」（Zl/Zp/Zs），ASCII 空格（U+0020）除外（它属 Zs 但可打印）。
 * 用于 repr 转义判定，与后端逐字一致（U+3000 全角空格 / U+200B 零宽 / U+00A0 不间断空格等）。 */
const NON_PRINTABLE_RE = /[\p{Cc}\p{Cf}\p{Cs}\p{Co}\p{Cn}\p{Zl}\p{Zp}\p{Zs}]/u

function pyReprString(s: string): string {
  // python repr：含 ' 且不含 " → 双引号包裹；否则单引号包裹并转义
  const quote = s.includes("'") && !s.includes('"') ? '"' : "'"
  let out = ''
  for (const ch of s) {
    if (ch === '\\') out += '\\\\'
    else if (ch === quote) out += `\\${quote}`
    else if (ch === '\n') out += '\\n'
    else if (ch === '\r') out += '\\r'
    else if (ch === '\t') out += '\\t'
    else {
      // R1 MINOR-2 + t_0d08403f MINOR-3：不可打印字符与 Python repr 一致转义——
      // C0（\t\n\r 除外）/DEL/C1 及其余 <0x100 不可打印位（如 U+00A0）走 \xNN；
      // 其余 BMP 不可打印（U+3000/U+200B/U+2028…）走 \uNNNN；非 BMP（U+E0001…）走 \UNNNNNNNN。
      // 避免错误文案携带不可见字符，且与后端 _safe_repr 逐字一致（BE repr 探针实证）。
      const code = ch.codePointAt(0)!
      if (code !== 0x20 && NON_PRINTABLE_RE.test(ch)) {
        if (code < 0x100) out += `\\x${code.toString(16).padStart(2, '0')}`
        else if (code < 0x10000) out += `\\u${code.toString(16).padStart(4, '0')}`
        else out += `\\U${code.toString(16).padStart(8, '0')}`
      } else {
        out += ch
      }
    }
  }
  return quote + out + quote
}

/** python repr() 镜像：None/True/False、单引号字符串、dict/list 字面量 */
export function pyRepr(v: unknown): string {
  if (v === null || v === undefined) return 'None'
  if (typeof v === 'boolean') return v ? 'True' : 'False'
  // MINOR-2（t_5743161e）：BigInt → 精确十进制（镜像 Python int repr，>2^53 无损）
  if (typeof v === 'bigint') return v.toString()
  if (typeof v === 'number') return String(v)
  if (typeof v === 'string') return pyReprString(v)
  if (Array.isArray(v)) return `[${v.map(pyRepr).join(', ')}]`
  if (typeof v === 'object') {
    const entries = Object.entries(v as Record<string, unknown>)
    return `{${entries.map(([k, val]) => `${pyReprString(k)}: ${pyRepr(val)}`).join(', ')}}`
  }
  return String(v)
}

// --- v1.2.1 token 单位解析（逐字镜像 providers.py::parse_token_limit） -------

/** 镜像 TokenUnitError（非法 token 数 → 校验错误 / 400，中文文案单一来源） */
export class TokenUnitError extends Error {
  constructor(message: string) {
    super(message)
    this.name = 'TokenUnitError'
  }
}

/** 镜像 _truncate(text, limit=64)：超长截断为 limit-3 字符 + '...'（错误文案防爆） */
function truncateMessage(text: string, limit = 64): string {
  return text.length <= limit ? text : `${text.slice(0, limit - 3)}...`
}

/** 镜像 _safe_repr：错误文案里的取值展示截断 64 字符（超长数字串/大数不会撑爆文案） */
function safePyRepr(value: unknown): string {
  return truncateMessage(pyRepr(value))
}

function rejectTokenValue(value: unknown): TokenUnitError {
  return new TokenUnitError(
    `${safePyRepr(value)} 不是合法的 token 数：请写整数或带 K/M 单位的字符串（如 262144、262k、384K、1M；K=1024，M=1048576）`,
  )
}

/** 镜像 _reject_too_large：量级超出 int64（MAX_TOKEN_VALUE），t_9bd98757 MAJOR-1 */
function rejectTooLarge(value: unknown): TokenUnitError {
  return new TokenUnitError(
    `${safePyRepr(value)} 超出 token 数可表示范围（最大 ${MAX_TOKEN_VALUE}）：请写整数或带 K/M 单位的字符串（如 262144、262k、384K、1M）`,
  )
}

/** 镜像 token_value_error_message：「非法 token 数」中文文案（兜底分支复用同一句话） */
export function tokenValueErrorMessage(value: unknown): string {
  return rejectTokenValue(value).message
}

/** 镜像 _bounded：只兜「量级超出 int64」；0/负数原样放行（调用方 minimum 给可读文案） */
function boundedTokenValue(parsed: bigint, original: unknown): bigint {
  const abs = parsed < 0n ? -parsed : parsed
  if (abs > MAX_TOKEN_VALUE) throw rejectTooLarge(original)
  return parsed
}

/** BigInt 精确换算 + 28 位有效数字舍入（镜像 Python Decimal 默认上下文 prec=28
 * ROUND_HALF_EVEN），返回 coef×10^exp。避免 JS 浮点误差误判「换算后不是整数」。 */
function scaleTokenDecimal(digits: string, factor: number): { coef: bigint; exp: number } {
  const dot = digits.indexOf('.')
  const fracLen = dot === -1 ? 0 : digits.length - dot - 1
  let coef = BigInt(digits.replace('.', '')) * BigInt(factor)
  let exp = -fracLen
  const s = coef.toString()
  if (s.length > 28) {
    const drop = s.length - 28
    const kept = s.slice(0, 28)
    const rest = s.slice(28)
    const half = '5' + '0'.repeat(rest.length - 1)
    let c = BigInt(kept)
    if (rest > half || (rest === half && c % 2n === 1n)) c += 1n
    coef = c
    exp += drop
  }
  return { coef, exp }
}

/** 镜像 str(Decimal)：exp<=0 且 adjusted>=-6 用定点，否则科学计数（大写 E）。 */
function decimalStr(coef: bigint, exp: number): string {
  const digits = coef.toString()
  const adjusted = digits.length - 1 + exp
  if (exp <= 0 && adjusted >= -6) {
    if (exp === 0) return digits
    const point = digits.length + exp
    if (point <= 0) return `0.${'0'.repeat(-point)}${digits}`
    return `${digits.slice(0, point)}.${digits.slice(point)}`
  }
  const mantissa = digits.length === 1 ? digits : `${digits[0]}.${digits.slice(1)}`
  return `${mantissa}E${adjusted >= 0 ? '+' : ''}${adjusted}`
}

/**
 * MINOR-2（t_5743161e）：Number.MAX_SAFE_INTEGER 的 BigInt 形式及其相反数。
 * normalizeTokenUnits 输出边界：|v| 在此范围内 → number（无损往返）；超出 → 保留
 * BigInt（精确中间态，镜像 Python int）。用 BigInt('...') 构造而非字面量（vitest
 * esbuild 转换对 BigInt 字面量有兼容问题，见 frontend-code-development 技能）。
 */
const MAX_SAFE_INTEGER_BIGINT = BigInt('9007199254740991')
const MAX_SAFE_INTEGER_BIGINT_NEG = BigInt('-9007199254740991')

/**
 * 逐字镜像 parse_token_limit（含 t_9bd98757 MAJOR-1/MINOR-1 口径）：把「整数或带 K/M
 * 单位的字符串」解析成精确整数（K=1024 / M=1048576，不分大小写）。
 * - 只接受 **ASCII 数字**（全角１００ / ² / 阿拉伯-印度数字一律拒绝，与契约 pattern 一致）；
 * - 纯数字串 >18 位、或换算后量级超出 int64（MAX_TOKEN_VALUE）→「超出可表示范围」；
 * - 其余（1G / abc / -1k / 空串 / 非数字）→ TokenUnitError（单条中文文案）。
 * **绝不抛 TokenUnitError 之外的异常**（fail-closed）；**不做范围校验**（下限/上限由
 * 调用方的 schema/range 判定，错误文案保持同源）。
 * MINOR-3（t_a27c4c9f）：已归一 BigInt（Python int 镜像）再解析恒等返回 —— 归一幂等，
 * 对已归一 body 二次归一零额外错误（镜像后端 `isinstance(value, int) → _bounded(value, value)`）。
 */
function parseTokenLimitCore(value: unknown): bigint {
  if (typeof value === 'boolean') throw rejectTokenValue(value)
  if (typeof value === 'bigint') return boundedTokenValue(value, value)
  if (typeof value === 'number') {
    // 整数值的 float 也接受（JSON 里 1048576.0 → JS 1048576）；NaN/Infinity 拒绝
    if (Number.isInteger(value)) return boundedTokenValue(BigInt(value), value)
    throw rejectTokenValue(value)
  }
  if (typeof value !== 'string') throw rejectTokenValue(value)
  const text = value.trim()
  if (!text) throw rejectTokenValue(value)
  // 只认纯 ASCII 十进制（镜像 text.isascii() and text.isdigit()）：
  // ² / 全角 / 千分位 / 正负号一律落到下方拒绝分支
  if (/^[0-9]+$/.test(text)) {
    if (text.length > MAX_DECIMAL_DIGITS) throw rejectTooLarge(value)
    return BigInt(text)
  }
  if (!TOKEN_UNIT_PATTERN.test(text)) throw rejectTokenValue(value)
  const factor = TOKEN_UNIT_FACTORS[text[text.length - 1].toLowerCase()]
  const { coef, exp } = scaleTokenDecimal(text.slice(0, -1), factor)
  const denom = exp < 0 ? 10n ** BigInt(-exp) : 1n
  if (coef % denom !== 0n) {
    throw new TokenUnitError(
      `${safePyRepr(value)} 换算后不是整数 tokens（${truncateMessage(decimalStr(coef, exp))}）：请改用整数或更小的单位`,
    )
  }
  const scaled = exp >= 0 ? coef * 10n ** BigInt(exp) : coef / denom
  return boundedTokenValue(scaled, value)
}

/** BigInt 精确解析（FE≡BE 逐值对拍探针用；判定/文案与 parseTokenLimit 完全同源） */
export function parseTokenLimitBigInt(value: unknown): bigint {
  return parseTokenLimitCore(value)
}

/**
 * 镜像 parse_token_limit 的 int 返回。已知边界：>2^53 的返回值有 JS number 精度损失
 * （与 JSON.parse 接收后端 JSON 的舍入一致）；判定与错误文案不受影响（BigInt 内核）。
 */
export function parseTokenLimit(value: unknown): number {
  return Number(parseTokenLimitCore(value))
}

/** 镜像 coerce_token_limit：读取路径容错解析，解析不出来用 default（宁可回落也绝不抛） */
export function coerceTokenLimit(value: unknown, fallback: number): number {
  if (value === null || value === undefined) return fallback
  try {
    return parseTokenLimit(value)
  } catch {
    // parse 已收敛为 TokenUnitError；此处兜底捕获一切异常（镜像后端显式列全
    // TokenUnitError/ValueError/OverflowError 的 fail-closed 语义）
    return fallback
  }
}

/** 镜像 sync_token_bounds：校验前把最新上限刷进契约 Schema（原地改，所有引用方同源） */
function syncTokenBounds(): void {
  const provider = (RUNTIME_CONFIG_SCHEMA.properties as Record<string, ConfigSchemaNode>).provider
  const props = provider.properties as Record<string, ConfigSchemaNode>
  props.max_tokens.maximum = maxOutputTokens()
  props.context_window.maximum = maxInputTokens()
}

/**
 * 镜像 normalize_token_units：把 provider.context_window / max_tokens 的 K/M 单位
 * 字符串解析成 int。返回 { normalized, errors }，**不原地改入参**：可解析的一律换 int
 * （存储恒 int），不可解析的保留原值并给 `provider/<field>: ...` 错误（能不能用由
 * 调用方按校验结果判定）。无 token 字段时原样返回（不复制）。
 *
 * MINOR-2（t_5743161e）：中间计算 BigInt 全程（parseTokenLimitBigInt），>2^53 的
 * 18 位精确值在归一中间态无损 —— 镜像 Python int 任意精度。输出边界仅当
 * |v| ≤ Number.MAX_SAFE_INTEGER 时转回 number（保证无损往返）；超出则保留 BigInt，
 * 由 jsonStringifyExact / canonicalJsonString 序列化为精确整数字面量（json.dumps 同源），
 * schema 校验（typeOk/walk）与 pyRepr 同样按整数对待。即使随后被范围守卫拒绝，
 * 错误文案携带的也是精确值（111111111111111111 而非 111111111111111100）。
 */
export function normalizeTokenUnits(body: unknown): { normalized: unknown; errors: string[] } {
  if (!isPlainObject(body)) return { normalized: body, errors: [] }
  const provider = body.provider
  if (!isPlainObject(provider)) return { normalized: body, errors: [] }
  const items = TOKEN_UNIT_FIELDS.filter((f) => f in provider)
  if (items.length === 0) return { normalized: body, errors: [] }
  const newProvider: Record<string, unknown> = { ...provider }
  const errors: string[] = []
  for (const field of items) {
    try {
      const parsed = parseTokenLimitBigInt(provider[field])
      newProvider[field] =
        parsed >= MAX_SAFE_INTEGER_BIGINT_NEG && parsed <= MAX_SAFE_INTEGER_BIGINT
          ? Number(parsed)
          : parsed
    } catch (e) {
      if (e instanceof TokenUnitError) errors.push(`provider/${field}: ${e.message}`)
      // 镜像 t_9bd98757 兜底：解析器若出意外异常，仍收敛为同一条中文错误（fail-closed）
      else errors.push(`provider/${field}: ${tokenValueErrorMessage(provider[field])}`)
    }
  }
  return { normalized: { ...body, provider: newProvider }, errors }
}

// --- v1.2 F2：主机名语义校验（逐字镜像 http_request_config_errors） -----------
// JSON Schema 只能表达「字符串、长度 ≤253」，表达不了「允许 *.suffix 但不允许裸 * /
// a*b / example.*」「标签不得以 - 起止」。留给运行期会退化成 HTTP_INVALID_URL，
// 运维看不到是配置写错 —— 所以在发布前拦（与后端同一入口同一文本）。

/** 镜像 _HOST_LABEL：字母/数字/-/_（现实里存在带下划线的主机名，运行期匹配也不拒绝） */
const HOST_LABEL = /^[0-9a-z_]([0-9a-z_-]{0,61}[0-9a-z_])?$/
/** 镜像 _HOST_FORBIDDEN_CHARS：出现即说明写的是 URL 而不是主机 */
const HOST_FORBIDDEN_CHARS = new Set(['/', ':', '@', '?', '#', '[', ']', '\\', ' ', '\t', '\r', '\n'])
export const HTTP_HOST_FORMAT_INVALID = 'HTTP_HOST_FORMAT_INVALID'
export const HTTP_HOST_DUPLICATE = 'HTTP_HOST_DUPLICATE'

function isAscii(s: string): boolean {
  // eslint-disable-next-line no-control-regex -- ASCII 判定含 \x00 控制字符（镜像后端 str.isascii() 口径）
  return /^[\x00-\x7F]*$/.test(s)
}

/** 非 ASCII 标签 → punycode（WHATWG URL 做 IDNA 转换；失败 = 不是合法 IDN）。
 * 后端用 python IDNA2003 codec，个别字符结果可能不同（见文件头已知边界）；
 * 转换结果必须仍是纯 ASCII 主机字符，否则按 IDN 失败处理（fail-closed）。 */
function idnaLabel(label: string): string | null {
  try {
    const hostname = new URL(`http://${label}`).hostname
    if (!/^[a-z0-9.-]+$/.test(hostname)) return null
    return hostname
  } catch {
    return null
  }
}

/** 镜像 _host_entry_error：一条主机白/黑名单项的结构校验；null = 合法。 */
export function hostEntryError(value: unknown): string | null {
  if (typeof value !== 'string') return '必须是字符串'
  if (value !== value.trim()) return '不允许首尾空白'
  const text = value.trim()
  if (!text) return '不能为空'
  if (text.length > HTTP_REQUEST_HOST_MAX_LENGTH) return `超过 ${HTTP_REQUEST_HOST_MAX_LENGTH} 字符上限`
  if (text === '*') return '不允许裸 * 通配（只允许精确主机或 *.example.com）'
  let suffix: string
  if (text.startsWith('*.')) {
    suffix = text.slice(2)
  } else {
    suffix = text
    if (text.includes('*')) return '只允许 *. 前缀通配（不接受 a*b / example.*）'
  }
  if (!suffix) return '*. 前缀后必须有主机名'
  if (suffix.startsWith('.') || suffix.endsWith('.') || suffix.includes('..')) {
    return '主机名不能以 . 开头/结尾，也不能出现连续点'
  }
  for (const char of suffix) {
    if (HOST_FORBIDDEN_CHARS.has(char)) {
      return '只写主机名，不要带 scheme/路径/端口/方括号（如 https://a.com/x、a.com:443）'
    }
  }
  for (const label of suffix.split('.')) {
    if (!label) return '主机名出现空标签'
    if (label.startsWith('-') || label.endsWith('-')) return `标签 ${pyRepr(label)} 不能以 - 开头或结尾`
    if (isAscii(label)) {
      if (!HOST_LABEL.test(label.toLowerCase())) return `标签 ${pyRepr(label)} 含非法字符（只允许字母/数字/-/_）`
    } else {
      const asciiLabel = idnaLabel(label)
      if (asciiLabel === null) return `标签 ${pyRepr(label)} 不是合法的 IDN（无法转 punycode）`
      if (asciiLabel.length > 63) return `标签 ${pyRepr(label)} 转 punycode 后超过 63 字符`
    }
  }
  return null
}

/** 镜像 _normalized_host_key：strip().lower().rstrip('.')；非 ASCII 再转 punycode。
 * ASCII 分支不走 URL（避免 WHATWG 对 IPv4 变体的归一化与后端不一致）。 */
export function normalizedHostKey(value: string): string {
  const text = value.trim().toLowerCase().replace(/\.+$/, '')
  if (isAscii(text)) return text
  try {
    return new URL(`http://${text}`).hostname
  } catch {
    return text
  }
}

/** 镜像 http_request_config_errors：tools.http_request 的语义校验（JSON Schema 之外）。
 * 只报 JSON Schema 表达不了的错误（主机名语义/归一后重复），与 schema 错误互补不重叠。 */
export function httpRequestConfigErrors(body: unknown): string[] {
  const errors: string[] = []
  if (!isPlainObject(body)) return errors
  const tools = body.tools
  if (!isPlainObject(tools)) return errors
  const section = tools.http_request
  if (!isPlainObject(section)) return errors
  for (const key of ['allowed_hosts', 'denied_hosts'] as const) {
    const value = section[key]
    if (value === null || value === undefined) continue
    if (!Array.isArray(value)) continue // 类型错误由 JSON Schema 报（单一来源）
    const seen = new Map<string, number>()
    value.forEach((entry: unknown, index: number) => {
      const reason = hostEntryError(entry)
      if (reason) {
        errors.push(`tools/http_request/${key}/${index}: ${reason}（${HTTP_HOST_FORMAT_INVALID}）`)
        return
      }
      const normalized = normalizedHostKey(entry as string)
      const first = seen.get(normalized)
      if (first !== undefined) {
        errors.push(
          `tools/http_request/${key}/${index}: ${pyRepr(entry)} 与第 ${first} 项归一后重复（${HTTP_HOST_DUPLICATE}）`,
        )
      } else {
        seen.set(normalized, index)
      }
    })
  }
  return errors
}

// --- 校验（镜像 validate_config_body + Draft202012Validator.iter_errors） ----

interface PathError {
  path: (string | number)[]
  msg: string
}

function isPlainObject(v: unknown): v is Record<string, unknown> {
  return typeof v === 'object' && v !== null && !Array.isArray(v)
}

function typeOkOne(v: unknown, type: SchemaTypeName): boolean {
  switch (type) {
    case 'object': return isPlainObject(v)
    case 'array': return Array.isArray(v)
    case 'string': return typeof v === 'string'
    case 'boolean': return typeof v === 'boolean'
    // python jsonschema：integer 排除 bool；JS boolean 独立类型，天然排除。
    // MINOR-2（t_5743161e）：BigInt 是归一内核的精确整数形态（>2^53），按 integer/number
    // 对待（镜像 Python int 通过 jsonschema integer/number 判定），范围比较原生支持。
    case 'integer': return (typeof v === 'number' && Number.isInteger(v)) || typeof v === 'bigint'
    case 'number': return typeof v === 'number' || typeof v === 'bigint'
  }
}

function typeOk(v: unknown, type: SchemaTypeName | SchemaTypeName[]): boolean {
  // v1.2.1：type 数组（如 ['integer','string']）任一命中即通过（镜像 jsonschema）
  if (Array.isArray(type)) return type.some((t) => typeOkOne(v, t))
  return typeOkOne(v, type)
}

function comparePaths(a: (string | number)[], b: (string | number)[]): number {
  const n = Math.min(a.length, b.length)
  for (let i = 0; i < n; i++) {
    const x = a[i]
    const y = b[i]
    if (x === y) continue
    if (typeof x === 'number' && typeof y === 'number') return x - y
    return String(x) < String(y) ? -1 : 1
  }
  return a.length - b.length
}

function walk(schema: ConfigSchemaNode, instance: unknown, path: (string | number)[], partial: boolean, out: PathError[]): void {
  // v1.3.5（t_8f643fc8）：anyOf 联合（镜像 jsonschema anyOf：任一分支零错误即通过；
  // 全失败只产一条「is not valid under any of the given schemas」，不展开分支子错误）。
  // 本镜像的 anyOf 节点（_LOCAL_EXEC_SCHEMA）只含 anyOf 关键字，评估后即返回。
  if (schema.anyOf) {
    const anyValid = schema.anyOf.some((branch) => {
      const sub: PathError[] = []
      walk(branch, instance, path, partial, sub)
      return sub.length === 0
    })
    if (!anyValid) {
      out.push({ path, msg: `${pyRepr(instance)} is not valid under any of the given schemas` })
    }
    return
  }
  // 关键字求值顺序镜像后端 schema dict 键序：type → additionalProperties → required → properties/items
  if (schema.type !== undefined && !typeOk(instance, schema.type)) {
    // v1.2.1 镜像 iter_schema_errors（t_9bd98757 MINOR-2）：token 两路径的 type 英文
    // 错误同样丢弃（true/null/数组否则「英文类型错 + 中文单位错」双重文案），
    // 由 normalizeTokenUnits 统一给一条中文错误
    const isTokenUnitPath = path.length === 2 && path[0] === 'provider'
      && (TOKEN_UNIT_FIELDS as readonly string[]).includes(String(path[1]))
    if (!isTokenUnitPath) {
      // type 数组的文案镜像 jsonschema：'x' is not of type 'integer', 'string'
      const typeText = Array.isArray(schema.type) ? schema.type.join("', '") : schema.type
      out.push({ path, msg: `${pyRepr(instance)} is not of type '${typeText}'` })
    }
  }
  if (schema.additionalProperties === false && isPlainObject(instance)) {
    const props = schema.properties ?? {}
    const extras = Object.keys(instance).filter((k) => !(k in props)).sort()
    if (extras.length === 1) {
      out.push({ path, msg: `Additional properties are not allowed (${pyReprString(extras[0])} was unexpected)` })
    } else if (extras.length > 1) {
      out.push({ path, msg: `Additional properties are not allowed (${extras.map(pyReprString).join(', ')} were unexpected)` })
    }
  }
  if (!partial && schema.required && isPlainObject(instance)) {
    for (const key of schema.required) {
      if (!(key in instance)) out.push({ path, msg: `'${key}' is a required property` })
    }
  }
  if (schema.const !== undefined && instance !== schema.const) {
    out.push({ path, msg: `${pyRepr(schema.const)} was expected` })
  }
  if (schema.enum && !schema.enum.includes(instance)) {
    out.push({ path, msg: `${pyRepr(instance)} is not one of ${pyRepr(schema.enum)}` })
  }
  // MINOR-2（t_5743161e）：BigInt（归一内核 >2^53 精确整数）与 number 同走数值分支；
  // BigInt 与 number 字面量的 < / > 比较为 JS 原生精确比较（无精度损失）。
  if (typeof instance === 'number' || typeof instance === 'bigint') {
    if (schema.minimum !== undefined && instance < schema.minimum) {
      out.push({ path, msg: tokenBoundMessage(path, instance, 'minimum', schema.minimum) })
    }
    if (schema.maximum !== undefined && instance > schema.maximum) {
      out.push({ path, msg: tokenBoundMessage(path, instance, 'maximum', schema.maximum) })
    }
  }
  if (typeof instance === 'string') {
    if (schema.minLength !== undefined && instance.length < schema.minLength) {
      out.push({ path, msg: schema.minLength === 1 ? `${pyRepr(instance)} should be non-empty` : `${pyRepr(instance)} is too short` })
    }
    if (schema.maxLength !== undefined && instance.length > schema.maxLength) {
      out.push({ path, msg: `${pyRepr(instance)} is too long` })
    }
    if (schema.pattern !== undefined && !new RegExp(schema.pattern).test(instance)) {
      // v1.2.1 镜像 iter_schema_errors：provider.{context_window,max_tokens} 两条路径的
      // pattern 英文正则错误被丢弃，由 normalizeTokenUnits 的中文文案取代（单一文案来源）
      const isTokenUnitPath = path.length === 2 && path[0] === 'provider'
        && (TOKEN_UNIT_FIELDS as readonly string[]).includes(String(path[1]))
      if (!isTokenUnitPath) {
        out.push({ path, msg: `${pyRepr(instance)} does not match ${pyRepr(schema.pattern)}` })
      }
    }
  }
  if (Array.isArray(instance)) {
    // 数组关键字顺序镜像后端 dict 键序：minItems → maxItems → uniqueItems → items
    if (schema.minItems !== undefined && instance.length < schema.minItems) {
      out.push({ path, msg: `${pyRepr(instance)} ${schema.minItems === 1 ? 'should be non-empty' : 'is too short'}` })
    }
    if (schema.maxItems !== undefined && instance.length > schema.maxItems) {
      out.push({ path, msg: `${pyRepr(instance)} is too long` })
    }
    if (schema.uniqueItems === true) {
      // python jsonschema uniqueItems：深度相等去重（python 1==True 的边界按 JS 严格相等，
      // 见文件头已知边界；本 schema 的列表元素为 string/integer，不受影响）
      const seen = new Set<string>()
      let duplicate = false
      for (const item of instance) {
        const key = canonicalJsonString(item)
        if (seen.has(key)) { duplicate = true; break }
        seen.add(key)
      }
      if (duplicate) out.push({ path, msg: `${pyRepr(instance)} has non-unique elements` })
    }
    if (schema.items) {
      instance.forEach((item, i) => walk(schema.items as ConfigSchemaNode, item, [...path, i], partial, out))
    }
  }
  if (schema.properties && isPlainObject(instance)) {
    for (const [key, sub] of Object.entries(schema.properties)) {
      if (key in instance) walk(sub, instance[key], [...path, key], partial, out)
    }
  }
}

/** v1.3.5（t_8f643fc8）：tools.local_exec 解析结果（镜像后端 LocalExecSettings）。 */
export interface LocalExecSettings {
  enabled: boolean
  auto_approve: boolean
}

/** 旧布尔写法里被视为「关闭」的字符串（镜像后端 _FALSE_LIKE_STRINGS，历史容错）。 */
const LOCAL_EXEC_FALSE_LIKE_STRINGS = new Set(['0', 'false', 'no', 'off'])

/**
 * 解析 tools.local_exec：缺省 / 旧 boolean / 新对象三形态统一成一份设置。
 * 逐字镜像后端 shared/protocols/config_schema.py::resolve_local_exec_settings（c69d126）。
 *
 * fail-closed 口径：
 * - 缺键 / tools 非对象 → 启用、不免审批（历史默认）；
 * - 布尔 → 原样表达 enabled，auto_approve 恒 false；
 * - 字符串（历史脏数据）→ 只认 "false"/"0"/"no"/"off"（strip+lower）为关闭；
 * - 对象 → enabled 缺省 true；显式 enabled 非布尔 = 脏数据 → 回落默认（绝不组合成免审批）；
 *   auto_approve 只有严格布尔 true 才算打开（"true"/1 一律按未声明），且仅 enabled=true 时生效。
 */
export function resolveLocalExecSettings(config: unknown): LocalExecSettings {
  const fallback: LocalExecSettings = { enabled: true, auto_approve: false }
  const tools = isPlainObject(config) ? config.tools : undefined
  if (!isPlainObject(tools) || !('local_exec' in tools)) return fallback
  const value = tools.local_exec
  if (typeof value === 'boolean') return { enabled: value, auto_approve: false }
  if (typeof value === 'string') {
    return { enabled: !LOCAL_EXEC_FALSE_LIKE_STRINGS.has(value.trim().toLowerCase()), auto_approve: false }
  }
  if (isPlainObject(value)) {
    const enabled = 'enabled' in value ? value.enabled : true
    if ('enabled' in value && typeof enabled !== 'boolean') {
      // 非布尔 enabled 是脏数据：按「未声明」= 启用，但绝不让它和 auto_approve 组合成免审批
      return { enabled: true, auto_approve: false }
    }
    const autoApprove = value.auto_approve === true
    return { enabled: enabled as boolean, auto_approve: autoApprove && (enabled as boolean) }
  }
  return fallback
}

export interface ConfigValidationOutcome {
  valid: boolean
  errors: string[]
}

/**
 * 镜像 validate_config_body(body, partial=True)：
 * partial=true 递归去掉 required（单层模板/版本允许只写覆盖字段），schema 错误按
 * absolute_path 稳定排序后**追加** http_request 主机名语义错误（后端 partial 同口径）；
 * partial=false 完整 Schema + 语义错误合并去重保序（镜像 config_errors）。
 * 错误格式 `path: message`（根路径 `<root>`）。
 */
export function validateConfigBody(body: unknown, partial = true): ConfigValidationOutcome {
  // v1.2.1（镜像 validate_config_body）：K/M 单位字符串先归一成 int（范围判定/存储都按
  // int 口径），上限每次校验前现取（前端无 env，默认=契约 maximum，可 overrideTokenBounds）
  syncTokenBounds()
  const { normalized, errors: unitErrors } = normalizeTokenUnits(body)
  const out: PathError[] = []
  walk(RUNTIME_CONFIG_SCHEMA, normalized, [], partial, out)
  // 稳定排序（Array.prototype.sort 自 ES2019 起稳定）：同路径保持关键字求值顺序
  out.sort((a, b) => comparePaths(a.path, b.path))
  const schemaErrors = out.map((e) => `${e.path.map(String).join('/') || '<root>'}: ${e.msg}`)
  // v1.2 F2（W1-3 同口径）：主机名语义 JSON Schema 表达不了，单层模板校验也要拦
  const semanticErrors = httpRequestConfigErrors(body)
  let errors: string[]
  if (partial) {
    // 镜像 partial 分支：schema 错误 → 非法单位中文错误 → 主机名语义错误
    errors = [...schemaErrors, ...unitErrors, ...semanticErrors]
  } else {
    // 镜像 config_errors：合并去重保序（token 中文错误与 schema_errors 内的同源去重）
    const merged: string[] = []
    for (const item of [...schemaErrors, ...unitErrors, ...semanticErrors]) {
      if (!merged.includes(item)) merged.push(item)
    }
    errors = merged
  }
  return { valid: errors.length === 0, errors }
}

// --- canonical JSON（镜像 canonical_json：sort_keys + 紧凑 + ensure_ascii=False） ---

function sortDeep(v: unknown): unknown {
  if (Array.isArray(v)) return v.map(sortDeep)
  if (isPlainObject(v)) {
    const sorted: Record<string, unknown> = {}
    for (const key of Object.keys(v).sort()) sorted[key] = sortDeep(v[key])
    return sorted
  }
  return v
}

/**
 * MINOR-2（t_5743161e）：BigInt 安全的 JSON 序列化（镜像 Python json.dumps —— int
 * 序列化为精确整数字面量，无精度损失）。JSON.stringify 遇 BigInt 抛 TypeError；
 * 这里先用「每次调用唯一的标记字符串」经 replacer 代入，序列化后再把标记（连同引号）
 * 还原为精确整数字面量。无 BigInt 的 body 输出与 JSON.stringify 逐字节一致。
 * 标记带递增序号 + 随机后缀：业务字符串无法与标记碰撞，且最终输出不含标记 →
 * 序列化结果确定（canonical 性质不变）。
 */
let bigintMarkerSeq = 0
export function jsonStringifyExact(value: unknown, space?: number): string {
  const tag = `__bigint_${bigintMarkerSeq++}_${Math.random().toString(36).slice(2)}__`
  const json = JSON.stringify(
    value,
    (_key, v) => (typeof v === 'bigint' ? `${tag}${v.toString()}` : v),
    space,
  )
  if (json === undefined) return undefined as unknown as string
  return json.replace(new RegExp(`"${tag}(-?\\d+)"`, 'g'), '$1')
}

export function canonicalJsonString(body: unknown): string {
  return jsonStringifyExact(sortDeep(body))
}

// --- UI 引导：body 键说明（配置发布中心 schema 面板单一来源） ------------------

export interface ConfigBodyKeyDoc {
  key: string
  label: string
  desc: string
  example: string
}

export const CONFIG_BODY_GUIDE: ConfigBodyKeyDoc[] = [
  {
    key: 'schema_version',
    label: 'Schema 版本',
    desc: '固定 "1.0"（字符串）。模板/版本层可省略（partial 校验不强制必填），有效配置必须携带。',
    example: '"schema_version": "1.0"',
  },
  {
    key: 'runner',
    label: 'Runner 执行策略',
    desc: 'engine: flash|native；mode: direct|fast_tool|complex；max_model_calls 1~64；max_tool_rounds 0~16；max_recovery_calls 0~8；finalize_on_exhaustion bool；timeout_seconds 1~600。预算不得超该 mode 的运行期硬上限（MODE_LIMITS：direct 1/0、fast_tool 2/1、complex 16/8，含 max_recovery_calls 0/1/4）——越界在 validate/publish 即拒绝（MODE_CEILING_EXCEEDED），不做静默夹取。',
    example: '"runner": { "mode": "fast_tool", "max_model_calls": 2, "max_tool_rounds": 1, "timeout_seconds": 120 }',
  },
  {
    key: 'provider',
    label: 'Provider 连接',
    desc: 'base_url/model 必填（有效配置层）；api_key_ref 为密钥引用 ID（明文密钥永不进配置）；temperature 0~2；max_tokens 1~393216（默认上限，后端可经 env FA_CONFIG_MAX_OUTPUT_TOKENS 调整）；enable_thinking bool；reasoning_effort none|low|medium|high；vendor llama_cpp|vllm|strata|deepseek|openai_compatible|generic；context_window 1024~1048576（默认上限，后端可经 env FA_CONFIG_MAX_INPUT_TOKENS 调整）；max_tokens/context_window 接受整数或带 K/M 单位的字符串（不分大小写，K=1024、M=1048576，如 262k、384K、1M），保存时归一为整数；stream bool；extra_params 白名单对象；vision 视觉能力声明（见下方 vision 字段说明，未声明=不支持图片输入）。',
    example: '"provider": { "base_url": "http://mock-llm:8090/v1", "model": "mock-small", "api_key_ref": "sec-xxx", "temperature": 0.2 }',
  },
  {
    key: 'provider.vision',
    label: '视觉能力声明（图片输入）',
    desc: '可选对象，决定入站图片如何处理：enabled bool（默认 false=不支持图片输入，附件仅落盘、回复如实说明未解析）；max_images 1~10（默认 4）；max_bytes 1024~20971520（默认 10485760=10MiB，单张大小上限）；provider 绑定下方 providers 里的具名视觉 provider（1~128 字符），或 base_url+model 内联视觉端点（二者只能二选一，运行期 fail-closed）；api_key_ref 密钥引用（≤128，非明文）。三模式：disabled=不支持图片输入；native=主模型原生多模态（image_url + data:base64）；delegated=双 provider，看图走视觉模型、对话走主模型。',
    example: '"vision": { "enabled": true, "max_images": 4, "max_bytes": 10485760, "provider": "vl" }',
  },
  {
    key: 'profile',
    label: 'Profile 绑定（发布期内联生效）',
    desc: '可选。引用形态 { "profile_id": "prof-xxx" } 或 { "slug": "finance" }：发布时 Console 把该 Profile 已发布的 SOUL/AGENTS/Skills 制品内联进 body.profile（manifest 记 kind/path/version/sha256），随配置下发生效于对话 system_prompt，可随配置版本回滚。内联形态（manifest/documents 等）由发布自动生成，不接受手写；未发布制品/拼装超 65536 字符会被拒绝。',
    example: '"profile": { "profile_id": "prof-xxx" }',
  },
  {
    key: 'tools',
    label: '工具策略',
    desc: 'allowed 工具白名单三态（M-02，t_59ee0cf4）：省略 allowed 键（不写该字段）=不限制，允许所有已启用工具；显式填工具名=白名单，仅名单内工具可下发；只有明确要「全部禁止」才写 []（空白名单=全部禁止，启用任何工具都不会下发，勿误填）。denied 工具名数组（永远优先于 allowed）；allowed/denied 各 ≤64 项，项长 1~128；max_tools_per_request 0~32；local_exec 本地执行工具（v1.3.5 t_8f643fc8 升级 boolean|object 联合，镜像后端 c69d126）：旧写法 true/false 仍合法（只表达启用/禁用，每次调用必须人工审批）；新写法 { "enabled": true, "auto_approve": false }，auto_approve=true 且 enabled 不为 false 时免审批自动执行（审计仍落盘 auto_approved=true），默认 false=每次审批，仅建议受控环境开启；http_request 可选对象（v1.2 F2 Agent HTTP 工具，见下方 tools.http_request 字段说明，缺键=默认关闭）。',
    example: '"tools": { "allowed": ["query_ticket"], "denied": [], "max_tools_per_request": 16, "local_exec": { "enabled": true, "auto_approve": false }, "http_request": { "enabled": true, "allowed_hosts": ["api.example.com"], "allowed_ports": [80, 443] } }',
  },
  {
    key: 'tools.http_request',
    label: 'Agent HTTP 工具（v1.2 F2）',
    desc: '可选对象，缺键=关闭（旧配置兼容）。enabled bool 默认 false：严格 true 才下发只读工具 http_request（GET/HEAD，read_only）；allow_write bool 默认 false：写工具 http_request_write（POST/PUT/PATCH/DELETE/OPTIONS，privileged）另需环境 FA_ALLOW_WRITE_TOOLS=true，且每次调用必须人工审批——三重闸门缺一不可。allowed_hosts/denied_hosts 主机列表（各 ≤64 项、项长 1~253、不得重复）：留空=公网任意（仍强制 SSRF 网段检查，私网/环回/链路本地/元数据地址一律拒绝）；非空=白名单模式；denied_hosts 永远优先于 allowed_hosts。主机名只写主机（不带 scheme/端口/路径），只允许精确主机或 *.example.com 前缀通配（裸 * / a*b / example.* 拒绝），标签不得以 - 起止，IDN 必须能转 punycode；同列表归一后重复（大小写/末尾点）拒绝。allowed_ports 端口数组（1~16 项、1~65535、不得重复，默认 [80,443]，其他端口必须显式配置）；timeout_seconds 1~30（默认 10）；max_response_bytes 1024~262144（默认 262144=256KiB，超出截断并标 truncated）；max_redirects 0~3（默认 3，每跳重过 SSRF 检查）；max_requests_per_run 1~16（默认 8，单 run 出网预算）。超时/响应体上限只能收紧不能放宽。仅对声明 http_tool 能力的 Runtime 下发。',
    example: '"http_request": { "enabled": true, "allow_write": false, "allowed_hosts": ["api.example.com", "*.trusted.example.org"], "denied_hosts": ["internal.example.com"], "allowed_ports": [80, 443], "timeout_seconds": 10, "max_response_bytes": 262144, "max_redirects": 3, "max_requests_per_run": 8 }',
  },
  {
    key: 'channels',
    label: '通道（无需手填）',
    desc: '数组（≤16 项）。生效配置中的 channels 由后端按 Runtime 归属自动下发（资源表覆盖/剔除模板内容）——在「通道管理」登记并绑定 Runtime 即可，模板里手填不会生效。',
    example: '（自动下发，无需手填）',
  },
  {
    key: 'providers',
    label: '具名 Provider 列表（双模型组合）',
    desc: '可选数组（≤8 项），「主模型 + 视觉模型」双 provider 组合的绑定目标。每项必填 name（1~128）/base_url/model（1~200）；可选 label（≤128）/vendor（llama_cpp|vllm|strata|deepseek|openai_compatible|generic）/api_key_ref（≤128，密钥引用，明文密钥永不进配置体）。provider.vision.provider 按 name 绑定这里的视觉 provider：看图走视觉模型，对话走主模型；绑定缺失时运行期 fail-closed 按不支持图片处理并给出原因。',
    example: '"providers": [{ "name": "vl", "label": "视觉模型", "base_url": "http://vl:8001/v1", "model": "qwen-vl-max", "api_key_ref": "sec-xxx" }]',
  },
]

/** 顶层未知键提示（additionalProperties:false）：preset_ref/profile_ref/session/memory 均非法；
 * 注意 profile 自 t_e8b3677c 起是合法键（引用/内联两形态），profile_ref 仍是旧键 */
export const CONFIG_BODY_FORBIDDEN_KEYS = ['preset_ref', 'profile_ref', 'session', 'memory', 'container']
