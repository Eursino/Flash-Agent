/**
 * Channel settings 契约镜像（DEF-009）—— 逐键对齐后端权威契约：
 *   backend shared/protocols/channel_schema.py
 *   ≡ docs/contracts/openapi.json 的 x-channel-settings-contract
 *   ≡ GET /api/v1/channels/settings-schema 响应
 *
 * 后端对未知键返回 400 INVALID_CHANNEL_SETTING，本模块做同款校验/归一化，
 * Mock handler 亦复用本模块镜像真实行为。契约漂移护栏：
 * tests/channelContract.test.ts 直接对照 OpenAPI 内联契约。
 *
 * 与后端逐条一致的语义（勿按旧 UI 直觉修改）：
 * - normalize **只处理显式提交的键**（写入端「只存用户显式给的值」），
 *   默认值由 Runtime 消费端 apply_channel_defaults 补全；
 * - allowed_users/allowed_groups 空列表 = **不限制**（非 fail-closed）；
 *   白名单条目为任意非空 ≤128 字符字符串（不 trim、无身份格式限制）；
 * - 宽松 coerce 镜像 Python：string=str(value)、boolean=bool(value)、
 *   integer=int(value)（截断小数/接受整数字符串、拒 bool）、number=float(value)；
 * - endpoint 走 validate_channel_endpoint_url：允许 query/fragment、拒内嵌
 *   凭据与链路本地/元数据 host，错误码 URL_TOO_LONG / INVALID_URL；
 * - reconnect_max_seconds 仅 1~30（DEF-008 定稿收紧）；
 * - app_id/agent_id 已 deprecated（长连接模式不消费），表单不再采集。
 */
import { MAX_URL_LENGTH, validateUrlPolicy } from './urlPolicy'

export type ChannelType = 'wecom' | 'web' | 'cli' | 'other'
export const CHANNEL_TYPES: readonly ChannelType[] = ['wecom', 'web', 'cli', 'other']

export type ChannelSettingKind = 'string' | 'string_list' | 'boolean' | 'integer' | 'number' | 'endpoint'

/** 镜像后端 SettingSpec（含自定义错误文案与 labels） */
export interface ChannelSettingSpec {
  type: ChannelSettingKind
  default: unknown
  description: string
  max_length?: number
  max_items?: number
  item_max_length?: number
  minimum?: number
  maximum?: number
  schemes?: string[]
  type_error?: string
  range_error?: string
  length_error?: string
  secret?: boolean
  deprecated?: boolean
  labels?: Record<string, unknown>
}

const WECOM_KEYS: Record<string, ChannelSettingSpec> = {
  bot_id: {
    type: 'string', default: '', description: '企微智能机器人 BotID（长连接身份，非密钥）',
    max_length: 128, length_error: 'bot_id 过长', labels: { title: '机器人 ID' },
  },
  app_id: {
    type: 'string', default: '', description: '企微应用 ID（历史字段，长连接模式不消费；保留仅为兼容旧配置）',
    max_length: 128, length_error: 'app_id 过长', deprecated: true,
  },
  agent_id: {
    type: 'string', default: '', description: '企微应用 AgentId（历史字段，长连接模式不消费；保留仅为兼容旧配置）',
    max_length: 128, length_error: 'agent_id 过长', deprecated: true,
  },
  long_connection_url: {
    type: 'endpoint', default: '', description: '长连接网关地址（ws/wss）；留空表示运行时不做长连接（仅出站）',
    max_length: 500, schemes: ['ws', 'wss'], type_error: 'long_connection_url 必须是 ws(s) URL',
  },
  outbound_url: {
    type: 'endpoint', default: '', description: '出站发送地址（http/https POST）；留空表示走长连接回帧',
    max_length: 500, schemes: ['http', 'https'], type_error: 'outbound_url 必须是 http(s) URL',
  },
  secret_env: {
    type: 'string', default: 'FA_WECOM_BOT_SECRET',
    description: 'BotSecret 所在环境变量名（SecretRef 注入点）；留空表示不注入凭据（仅限 Mock）',
    max_length: 64, length_error: 'secret_env 过长', secret: true,
  },
  allowed_users: {
    type: 'string_list', default: [], description: '允许触发的企微 userid 白名单；空表示不限制用户',
    max_items: 500, item_max_length: 128,
  },
  allowed_groups: {
    type: 'string_list', default: [], description: '允许触发的群 chat_id 白名单；空表示不限制群',
    max_items: 500, item_max_length: 128,
  },
  require_mention: { type: 'boolean', default: true, description: '群聊必须 @机器人 才响应' },
  ack_message: {
    type: 'string', default: '', description: '即时确认语（WC-004）；确认不代表任务已成功执行',
    max_length: 200, length_error: 'ack_message 最长 200 字符',
  },
  max_segment_chars: {
    type: 'integer', default: 1200, description: '单条回复最大字符数，超出按此分段（WC-005）',
    minimum: 100, maximum: 4096,
    type_error: 'max_segment_chars 必须是整数', range_error: 'max_segment_chars 必须在 100~4096',
  },
  write_approval_required: { type: 'boolean', default: true, description: '写类任务需人工审批后才执行（WC-006）' },
  dedupe_ttl_seconds: {
    type: 'integer', default: 300, description: 'msg_id 去重窗口（秒），断线补发不重复响应（WC-002）',
    minimum: 30, maximum: 86400,
    type_error: 'dedupe_ttl_seconds 必须是整数', range_error: 'dedupe_ttl_seconds 超过范围',
  },
  reconnect_max_seconds: {
    type: 'number', default: 30.0, description: '断线重连指数退避上限（秒，硬上限 30）',
    minimum: 1, maximum: 30,
    type_error: 'reconnect_max_seconds 必须是数字',
    range_error: 'reconnect_max_seconds 必须在 1~30（需求硬上限 30 秒）',
  },
  heartbeat_seconds: {
    type: 'number', default: 15.0, description: '长连接心跳间隔（秒）',
    minimum: 5, maximum: 120,
    type_error: 'heartbeat_seconds 必须是数字', range_error: 'heartbeat_seconds 超过范围',
  },
}

const WEB_KEYS: Record<string, ChannelSettingSpec> = {
  allowed_users: WECOM_KEYS.allowed_users,
  require_mention: WECOM_KEYS.require_mention,
  ack_message: WECOM_KEYS.ack_message,
  max_segment_chars: WECOM_KEYS.max_segment_chars,
}

const CLI_KEYS: Record<string, ChannelSettingSpec> = {
  ack_message: WECOM_KEYS.ack_message,
  max_segment_chars: WECOM_KEYS.max_segment_chars,
}

/** 逐键镜像后端 CHANNEL_SETTINGS（other 与 web 同键集） */
export const CHANNEL_SETTINGS_CONTRACT: Record<ChannelType, Record<string, ChannelSettingSpec>> = {
  wecom: WECOM_KEYS,
  web: WEB_KEYS,
  cli: CLI_KEYS,
  other: WEB_KEYS,
}

/** 镜像后端 channel_settings_defaults：该类型全部合法键的默认值（Runtime 消费端补全用） */
export function channelDefaults(channelType: ChannelType): Record<string, unknown> {
  const specs = CHANNEL_SETTINGS_CONTRACT[channelType]
  const out: Record<string, unknown> = {}
  for (const [key, spec] of Object.entries(specs)) {
    out[key] = Array.isArray(spec.default) ? [...(spec.default as unknown[])] : spec.default
  }
  return out
}

/** 镜像后端 ChannelSettingError（code 直接映射 API 错误码） */
export class ChannelSettingError extends Error {
  code: string
  constructor(code: string, message: string) {
    super(message)
    this.code = code
  }
}

function invalidSetting(message: string): never {
  throw new ChannelSettingError('INVALID_CHANNEL_SETTING', message)
}

/** Python repr(list) 风格（单引号），与后端错误文案逐字一致 */
function pyList(items: string[]): string {
  return `[${items.map((s) => `'${s}'`).join(', ')}]`
}

/** 镜像 _check_range */
function checkRange(key: string, spec: ChannelSettingSpec, n: number): number {
  if (spec.minimum !== undefined && n < spec.minimum) invalidSetting(spec.range_error ?? `${key} 超过范围`)
  if (spec.maximum !== undefined && n > spec.maximum) invalidSetting(spec.range_error ?? `${key} 超过范围`)
  return n
}

/** 镜像 _coerce_string：str(value)，不 trim，仅查长度 */
function coerceString(key: string, spec: ChannelSettingSpec, value: unknown): string {
  const text = String(value)
  if (spec.max_length !== undefined && text.length > spec.max_length) {
    invalidSetting(spec.length_error ?? `${key} 过长`)
  }
  return text
}

/** 镜像 _coerce_string_list：不 trim；条目必须是非空 ≤item_max_length 字符串 */
function coerceStringList(key: string, spec: ChannelSettingSpec, value: unknown): string[] {
  const limit = spec.max_items ?? 500
  if (!Array.isArray(value)) invalidSetting(`${key} 必须是最多 ${limit} 项的数组`)
  const items = value as unknown[]
  if (spec.max_items !== undefined && items.length > spec.max_items) {
    invalidSetting(`${key} 必须是最多 ${spec.max_items} 项的数组`)
  }
  const itemLimit = spec.item_max_length ?? 128
  for (const item of items) {
    if (typeof item !== 'string' || !item || item.length > itemLimit) {
      invalidSetting(`${key} 含非法条目`)
    }
  }
  return [...(items as string[])]
}

/** 镜像 _coerce_integer：int(value)——拒 bool、截断小数、接受整数字符串 */
function coerceInteger(key: string, spec: ChannelSettingSpec, value: unknown): number {
  const typeErr = spec.type_error ?? `${key} 必须是整数`
  if (typeof value === 'boolean') invalidSetting(typeErr)
  let n: number
  if (typeof value === 'number') {
    if (!Number.isFinite(value)) invalidSetting(typeErr)
    n = Math.trunc(value) // Python int(float) 向零截断
  } else if (typeof value === 'string' && /^\s*[+-]?\d+\s*$/.test(value)) {
    n = parseInt(value.trim(), 10)
  } else {
    invalidSetting(typeErr)
  }
  return checkRange(key, spec, n)
}

/** 镜像 _coerce_number：float(value)——拒 bool、接受数字字符串 */
function coerceNumber(key: string, spec: ChannelSettingSpec, value: unknown): number {
  const typeErr = spec.type_error ?? `${key} 必须是数字`
  if (typeof value === 'boolean') invalidSetting(typeErr)
  let n: number
  if (typeof value === 'number') {
    n = value
  } else if (typeof value === 'string' && value.trim() !== '') {
    n = Number(value)
  } else {
    invalidSetting(typeErr)
  }
  if (!Number.isFinite(n)) invalidSetting(typeErr)
  return checkRange(key, spec, n)
}

/**
 * 镜像 _coerce_endpoint + Console validate_channel_endpoint_url：
 * strip → 长度（URL_TOO_LONG）→ 空返回 '' → scheme/host/凭据/SSRF（INVALID_URL）。
 * 允许 query/fragment（?bot_id=），错误文案 field=channel endpoint。
 */
function coerceEndpoint(key: string, spec: ChannelSettingSpec, value: unknown): string {
  const text = String(value).trim()
  if (spec.max_length !== undefined && text.length > spec.max_length) {
    invalidSetting(spec.length_error ?? `${key} 过长`)
  }
  if (!text) return ''
  if (text.length > MAX_URL_LENGTH) {
    throw new ChannelSettingError('URL_TOO_LONG', 'channel endpoint 过长')
  }
  const err = validateUrlPolicy(text, {
    schemes: spec.schemes ?? ['http', 'https'],
    allowQuery: true,
    fieldLabel: 'channel endpoint',
    userinfoHint: 'secret_env',
  })
  if (err) throw new ChannelSettingError('INVALID_URL', err)
  return text
}

/**
 * 镜像后端 normalize_channel_settings：未知键 → INVALID_CHANNEL_SETTING
 * （文案 `未知设置: ['x']`）；**只归一化显式提交的键**（不填默认值，
 * 与后端写入端「只存用户显式给的值」一致）。
 */
export function normalizeChannelSettings(
  channelType: string,
  settings: Record<string, unknown> | null | undefined,
): Record<string, unknown> {
  const specs = CHANNEL_SETTINGS_CONTRACT[channelType as ChannelType]
  if (!specs) {
    throw new ChannelSettingError(
      'INVALID_CHANNEL_TYPE',
      `channel_type 必须是 ${pyList([...CHANNEL_TYPES].sort())}`,
    )
  }
  const raw = settings ?? {}
  const unknown = Object.keys(raw).filter((k) => !(k in specs)).sort()
  if (unknown.length > 0) invalidSetting(`未知设置: ${pyList(unknown)}`)
  const cleaned: Record<string, unknown> = {}
  for (const [key, value] of Object.entries(raw)) {
    const spec = specs[key]
    switch (spec.type) {
      case 'string_list': cleaned[key] = coerceStringList(key, spec, value); break
      case 'boolean': cleaned[key] = Boolean(value); break
      case 'integer': cleaned[key] = coerceInteger(key, spec, value); break
      case 'number': cleaned[key] = coerceNumber(key, spec, value); break
      case 'endpoint': cleaned[key] = coerceEndpoint(key, spec, value); break
      default: cleaned[key] = coerceString(key, spec, value)
    }
  }
  return cleaned
}

/** 镜像 SettingSpec.json_schema（OpenAPI / 契约端点用 JSON Schema 片段） */
function specJsonSchema(spec: ChannelSettingSpec): Record<string, unknown> {
  let schema: Record<string, unknown>
  if (spec.type === 'string_list') {
    schema = {
      type: 'array',
      items: { type: 'string', minLength: 1, maxLength: spec.item_max_length ?? 128 },
    }
    if (spec.max_items) schema.maxItems = spec.max_items
  } else if (spec.type === 'boolean') {
    schema = { type: 'boolean' }
  } else if (spec.type === 'integer') {
    schema = { type: 'integer' }
  } else if (spec.type === 'number') {
    schema = { type: 'number' }
  } else if (spec.type === 'endpoint') {
    schema = { type: 'string', format: 'uri' }
  } else {
    schema = { type: 'string' }
    if (spec.max_length) schema.maxLength = spec.max_length
  }
  if (spec.minimum !== undefined) schema.minimum = spec.minimum
  if (spec.maximum !== undefined) schema.maximum = spec.maximum
  if (spec.schemes && spec.type === 'endpoint') schema['x-allowed-schemes'] = [...spec.schemes]
  schema.description = spec.description
  schema.default = spec.default
  if (spec.deprecated) schema.deprecated = true
  if (spec.labels) schema['x-labels'] = { ...spec.labels }
  return schema
}

/** 镜像 SettingSpec.as_dict */
function specAsDict(spec: ChannelSettingSpec): Record<string, unknown> {
  const payload: Record<string, unknown> = {
    type: spec.type,
    default: spec.default,
    description: spec.description,
    schema: specJsonSchema(spec),
  }
  if (spec.minimum !== undefined) payload.minimum = spec.minimum
  if (spec.maximum !== undefined) payload.maximum = spec.maximum
  if (spec.max_length !== undefined) payload.max_length = spec.max_length
  if (spec.max_items !== undefined) payload.max_items = spec.max_items
  if (spec.type === 'endpoint') payload.schemes = [...(spec.schemes ?? ['http', 'https'])]
  if (spec.secret) payload.secret_reference = true
  if (spec.deprecated) payload.deprecated = true
  return payload
}

/** 镜像后端 channel_settings_contract()（GET /channels/settings-schema 响应 data） */
export function channelSettingsSchemaPayload(): Record<string, unknown> {
  const channelTypes: Record<string, unknown> = {}
  for (const t of CHANNEL_TYPES) {
    const keys: Record<string, unknown> = {}
    for (const [key, spec] of Object.entries(CHANNEL_SETTINGS_CONTRACT[t])) {
      keys[key] = specAsDict(spec)
    }
    channelTypes[t] = { keys, defaults: channelDefaults(t) }
  }
  return {
    channel_types: channelTypes,
    unknown_key_behavior: {
      status: 400,
      code: 'INVALID_CHANNEL_SETTING',
      message: "未知设置: ['<key>']",
    },
  }
}