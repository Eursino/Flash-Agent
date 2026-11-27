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
 *
 * 已知边界（与 python 的固有差异，不影响契约消息 parity）：
 * JSON.parse 丢失 int/float 字面量区别（3.0 → 3），python 对 integer 字段拒绝 3.0，
 * 本镜像按解析后的值判定；极端大数的 repr 科学计数法阈值亦可能不同。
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

export interface ConfigSchemaNode {
  type?: 'object' | 'array' | 'string' | 'integer' | 'number' | 'boolean'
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
        max_tokens: { type: 'integer', minimum: 1, maximum: 32768 },
        enable_thinking: { type: 'boolean' },
        reasoning_effort: { type: 'string', enum: ['none', 'low', 'medium', 'high'] },
        vendor: { type: 'string', enum: ['llama_cpp', 'vllm', 'strata', 'openai_compatible', 'generic'] },
        context_window: { type: 'integer', minimum: 1024, maximum: 1048576 },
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
          vendor: { type: 'string', enum: ['llama_cpp', 'vllm', 'strata', 'openai_compatible', 'generic'] },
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
        // 启用时 local_exec 进入工具目录，且每次调用都必须人工审批（risk_level=privileged）。
        local_exec: { type: 'boolean' },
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
      max_tokens: 1024,
    },
    tools: { allowed: [], denied: [], max_tools_per_request: 16 },
  }
}

// --- python repr 镜像（错误消息内嵌值格式） ---------------------------------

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
      // R1 MINOR-2：C0 控制字符（\t\n\r 除外）/DEL/C1 与 Python repr 一致走 \xNN 转义，
      // 避免错误文案携带不可见控制字符（backend d13db76 repr 实测口径）。
      const code = ch.codePointAt(0)!
      if (code < 0x20 || code === 0x7f || (code >= 0x80 && code <= 0x9f)) {
        out += `\\x${code.toString(16).padStart(2, '0')}`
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
  if (typeof v === 'number') return String(v)
  if (typeof v === 'string') return pyReprString(v)
  if (Array.isArray(v)) return `[${v.map(pyRepr).join(', ')}]`
  if (typeof v === 'object') {
    const entries = Object.entries(v as Record<string, unknown>)
    return `{${entries.map(([k, val]) => `${pyReprString(k)}: ${pyRepr(val)}`).join(', ')}}`
  }
  return String(v)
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

function typeOk(v: unknown, type: NonNullable<ConfigSchemaNode['type']>): boolean {
  switch (type) {
    case 'object': return isPlainObject(v)
    case 'array': return Array.isArray(v)
    case 'string': return typeof v === 'string'
    case 'boolean': return typeof v === 'boolean'
    // python jsonschema：integer 排除 bool；JS boolean 独立类型，天然排除
    case 'integer': return typeof v === 'number' && Number.isInteger(v)
    case 'number': return typeof v === 'number'
  }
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
  // 关键字求值顺序镜像后端 schema dict 键序：type → additionalProperties → required → properties/items
  if (schema.type !== undefined && !typeOk(instance, schema.type)) {
    out.push({ path, msg: `${pyRepr(instance)} is not of type '${schema.type}'` })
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
  if (typeof instance === 'number') {
    if (schema.minimum !== undefined && instance < schema.minimum) {
      out.push({ path, msg: `${pyRepr(instance)} is less than the minimum of ${schema.minimum}` })
    }
    if (schema.maximum !== undefined && instance > schema.maximum) {
      out.push({ path, msg: `${pyRepr(instance)} is greater than the maximum of ${schema.maximum}` })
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
      out.push({ path, msg: `${pyRepr(instance)} does not match ${pyRepr(schema.pattern)}` })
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
  const out: PathError[] = []
  walk(RUNTIME_CONFIG_SCHEMA, body, [], partial, out)
  // 稳定排序（Array.prototype.sort 自 ES2019 起稳定）：同路径保持关键字求值顺序
  out.sort((a, b) => comparePaths(a.path, b.path))
  const schemaErrors = out.map((e) => `${e.path.map(String).join('/') || '<root>'}: ${e.msg}`)
  // v1.2 F2（W1-3 同口径）：主机名语义 JSON Schema 表达不了，单层模板校验也要拦
  const semanticErrors = httpRequestConfigErrors(body)
  let errors: string[]
  if (partial) {
    errors = [...schemaErrors, ...semanticErrors]
  } else {
    const merged: string[] = []
    for (const item of [...schemaErrors, ...semanticErrors]) {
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

export function canonicalJsonString(body: unknown): string {
  return JSON.stringify(sortDeep(body))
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
    desc: 'base_url/model 必填（有效配置层）；api_key_ref 为密钥引用 ID（明文密钥永不进配置）；temperature 0~2；max_tokens 1~32768；enable_thinking bool；reasoning_effort none|low|medium|high；vendor llama_cpp|vllm|strata|openai_compatible|generic；context_window 1024~1048576；stream bool；extra_params 白名单对象；vision 视觉能力声明（见下方 vision 字段说明，未声明=不支持图片输入）。',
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
    desc: 'allowed/denied 工具名数组（各 ≤64 项，项长 1~128）；max_tools_per_request 0~32；local_exec 布尔开关（t_a7e0a397 后端放开：启用后 local_exec 进入工具目录，且每次调用都必须人工审批）；http_request 可选对象（v1.2 F2 Agent HTTP 工具，见下方 tools.http_request 字段说明，缺键=默认关闭）。',
    example: '"tools": { "allowed": ["query_ticket"], "denied": [], "max_tools_per_request": 16, "local_exec": true, "http_request": { "enabled": true, "allowed_hosts": ["api.example.com"], "allowed_ports": [80, 443] } }',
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
    desc: '可选数组（≤8 项），「主模型 + 视觉模型」双 provider 组合的绑定目标。每项必填 name（1~128）/base_url/model（1~200）；可选 label（≤128）/vendor（llama_cpp|vllm|strata|openai_compatible|generic）/api_key_ref（≤128，密钥引用，明文密钥永不进配置体）。provider.vision.provider 按 name 绑定这里的视觉 provider：看图走视觉模型，对话走主模型；绑定缺失时运行期 fail-closed 按不支持图片处理并给出原因。',
    example: '"providers": [{ "name": "vl", "label": "视觉模型", "base_url": "http://vl:8001/v1", "model": "qwen-vl-max", "api_key_ref": "sec-xxx" }]',
  },
]

/** 顶层未知键提示（additionalProperties:false）：preset_ref/profile_ref/session/memory 均非法；
 * 注意 profile 自 t_e8b3677c 起是合法键（引用/内联两形态），profile_ref 仍是旧键 */
export const CONFIG_BODY_FORBIDDEN_KEYS = ['preset_ref', 'profile_ref', 'session', 'memory', 'container']
