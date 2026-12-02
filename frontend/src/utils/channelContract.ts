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
 * - allowed_users 空列表 = **允许所有人**（v1.1.1 D9 人类裁决 2026-11-27，覆盖
 *   AUD-004/需求 §6.4 fail-closed 默认）：运行期放行全部入站；非空 = 仅白名单内用户；
 *   allowed_groups 空 = 不限制群；写入端 normalize 接受显式空列表提交（只校验条目形状，
 *   不注入默认值）；白名单条目为任意非空 ≤128 字符字符串（不 trim、无身份格式限制）；
 * - approvers（v1.1.1 F3 P0）空 = 回落 allowed_users；两者皆空 = 企微内无审批人
 *   （开放入站 ≠ 开放审批权，审批需在 Console 完成）；条目格式/交叉校验镜像
 *   _validate_approvers（R1 MINOR-3/4）；approval_ttl_seconds 60~86400 防重放；
 * - 两层默认值（勿混用，镜像后端 channel_schema.py 模块文档）：default/defaults =
 *   运行期合并语义（"" 有含义：long_connection_url 留空=不做长连接、outbound_url
 *   留空=走长连接回帧出站）；creation_default/creation_defaults = 创建期默认层，
 *   仅 Console 新建表单预填（如企微官方网关），不参与运行期合并、服务端不自动注入；
 * - 宽松 coerce 镜像 Python：string=str(value)、boolean=bool(value)、
 *   integer=int(value)（截断小数/接受整数字符串、拒 bool）、number=float(value)；
 * - endpoint 走 validate_channel_endpoint_url：允许 query/fragment、拒内嵌
 *   凭据与链路本地/元数据 host，错误码 URL_TOO_LONG / INVALID_URL；
 * - reconnect_max_seconds 仅 1~30（DEF-008 定稿收紧）；
 * - app_id/agent_id 已 deprecated（长连接模式不消费），表单不再采集。
 *
 * 写入侧契约（后端企微 MAJOR-02/03 修复后，repair_log_backend_20261121_wecom_major §5）：
 * - Channel 增 runtime_id 归属（nullable ≤64）：创建时省略/null 且恰好 1 个 Runtime
 *   → 自动归属；0 个 → 留空；>1 个 → 400 CHANNEL_RUNTIME_REQUIRED；显式 id 不存在
 *   → 404 RUNTIME_NOT_FOUND（console/services/resource_service.py）；
 * - 通道总数上限 MAX_CHANNELS=16（≡ 生效配置 channels.maxItems 单源），超限
 *   400 CHANNEL_LIMIT_EXCEEDED；
 * - 同一 wecom bot_id 跨通道唯一（strip 后比较），冲突 409 CHANNEL_BOT_CONFLICT；
 * - GET /config:effective 的 channels 段按 Runtime 归属过滤，历史 NULL 归属仅由
 *   兜底承接者（最早创建的 Runtime）接收（config_service.channels_section）。
 */
import { MAX_URL_LENGTH, validateUrlPolicy } from './urlPolicy'

export type ChannelType = 'wecom' | 'web' | 'cli' | 'other'
export const CHANNEL_TYPES: readonly ChannelType[] = ['wecom', 'web', 'cli', 'other']

export type ChannelSettingKind = 'string' | 'string_list' | 'boolean' | 'integer' | 'number' | 'endpoint'

/** 镜像后端 SettingSpec（含自定义错误文案与 labels） */
export interface ChannelSettingSpec {
  type: ChannelSettingKind
  default: unknown
  /** 创建期默认层覆盖；undefined = 未声明（镜像后端 CREATION_DEFAULT_UNSET 哨兵），回落运行期 default */
  creation_default?: unknown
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

/**
 * 企微官方长连接网关（镜像后端单源 channel_schema.WECOM_OFFICIAL_LONG_CONNECTION_URL，
 * 部署指南 07 章 §企微专用 ws 网关）。仅创建期默认层引用；运行期 default 仍是 ""。
 * 漂移护栏：tests/channelContract.test.ts 对照 OpenAPI creation_defaults 强制同步。
 */
export const WECOM_OFFICIAL_LONG_CONNECTION_URL = 'wss://openws.work.weixin.qq.com'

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
    max_length: 500, schemes: ['ws', 'wss'], type_error: 'long_connection_url 必须是 ws/wss URL',
    // 创建期默认层：新建表单预填企微官方网关；运行期 default 仍是 ""（留空=不做长连接）。
    creation_default: WECOM_OFFICIAL_LONG_CONNECTION_URL,
  },
  outbound_url: {
    type: 'endpoint', default: '', description: '出站发送地址（http/https POST）；留空表示走长连接回帧',
    max_length: 500, schemes: ['http', 'https'], type_error: 'outbound_url 必须是 http/https URL',
    // 创建期默认层显式写空（与运行期 default 一致）：企微标准出站即长连接回帧，无需 URL。
    creation_default: '',
  },
  secret_env: {
    type: 'string', default: 'FA_WECOM_BOT_SECRET',
    description: 'BotSecret 所在环境变量名（SecretRef 注入点）；留空表示不注入凭据（仅限 Mock）',
    max_length: 64, length_error: 'secret_env 过长', secret: true,
  },
  // v1.3.1 fe-align（t_02cb8669，方案乙配套）：BotSecret SecretRef 引用名，逐字镜像
  // 契约 394b7223… wecom.keys.bot_secret_ref（string/''/max_length 128/secret_reference）。
  // 密钥本体存 Console 密钥库，注册/轮换零容器操作；留空回落 secret_env（兼容旧配置）。
  // 无 length_error → coerce 缺省文案「bot_secret_ref 过长」（与后端一致）。
  bot_secret_ref: {
    type: 'string', default: '',
    description: 'BotSecret 的 SecretRef 名（密钥管理里的名称或 id，Console 下发时动态注入）；留空则回落 secret_env（兼容旧配置）',
    max_length: 128, secret: true, labels: { title: '机器人密钥引用' },
  },
  allowed_users: {
    type: 'string_list', default: [],
    description: '允许触发的用户白名单；**留空 = 不限制用户（允许所有人入站）**，一旦登记用户则**仅白名单内用户**可触发（v1.1.1 FIX-D9 人类裁决 2026-11-27，覆盖 AUD-004 的 fail-closed 默认：不再回执「通道未配置允许用户」）',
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
  approvers: {
    type: 'string_list', default: [],
    description: '企微审批人映射，条目形如「企微 userid=Console 用户名」（v1.1.1 F3 P0：企微内「批准/拒绝 <approval_id>」文本指令的授权名单）。**留空 = 回落 allowed_users**：通道既有的入站用户白名单即审批人，保证升级后开箱可用；若 allowed_users 也留空则为**会话者模式**（v1.3.5 FIX-CONVERSATION-APPROVAL）：任何入站会话用户可审批，审批卡片发给本次会话发起者（不再因无人可批而静默不弹），四眼 require_four_eyes 若开启仍要求审批人≠发起者。配置后只有名单内的企微用户能审批，其余用户回执「不在审批人名单内」且不落库。保存时校验条目格式，并要求 userid 同时出现在 allowed_users 内（R1 MINOR-3/4；allowed_users 留空时不做该交叉校验）',
    max_items: 100, item_max_length: 160,
  },
  approval_ttl_seconds: {
    type: 'integer', default: 900,
    description: '企微文本审批指令有效期（秒）：超过该时限的「批准/拒绝」指令一律拒绝，需重新发起任务（F3 P0 防重放）',
    minimum: 60, maximum: 86400,
    type_error: 'approval_ttl_seconds 必须是整数', range_error: 'approval_ttl_seconds 必须在 60~86400',
  },
  // v1.3.1 F3 P1（t_25c04358）：企微原生按钮审批卡片开关。逐字镜像后端契约
  // x-channel-settings-contract.channel_types.wecom（快照 md5 69798ce3…）；
  // 创建期默认层与运行期 default 相同（true/false），无需 creation_default 覆盖。
  approval_card_enabled: {
    type: 'boolean', default: true,
    description: '审批挂起时是否向审批人发送企微原生按钮卡片（v1.3.1 F3 P1，U1–U4 真机取证后启用）。关闭后回退 v1.1.1 文本指令审批（P0 保留作兜底），审批链路不受影响',
    labels: { title: '原生审批卡片' },
  },
  approval_card_business_write: {
    type: 'boolean', default: false,
    description: '是否也把 business_write 风险级的审批挂起推成原生卡片（默认只推 privileged；文本指令审批两者都覆盖）',
    labels: { title: '业务写也推卡片' },
  },
  // v1.3.1 F3 P1 修复轮（t_a034411f MINOR-01）：四眼原则开关，逐字镜像契约新增键。
  require_four_eyes: {
    type: 'boolean', default: false,
    description: '四眼原则（设计 D9，默认关闭）：开启后**发起人不能审批自己发起的任务**。卡片点击与文本指令共用同一判定，自批一律拒绝（SELF_APPROVAL_FORBIDDEN，审批单保持待审批）。默认关闭是因为单人小团队开启后无人可批；v1.3.1 F3 P1 FIX 起真正生效（此前 fix_log 声称复用但代码未实现）',
    labels: { title: '四眼（禁止自批）' },
  },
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

/**
 * 镜像后端 channel_settings_creation_defaults：**创建期默认层** = 运行期默认值
 * 叠加创建期覆盖（未声明 creation_default 的键回落 default）。只服务新建 Channel
 * 表单预填，不参与运行期合并，服务端创建接口也不自动注入本层。
 */
export function channelCreationDefaults(channelType: ChannelType): Record<string, unknown> {
  const specs = CHANNEL_SETTINGS_CONTRACT[channelType]
  const out: Record<string, unknown> = {}
  for (const [key, spec] of Object.entries(specs)) {
    const value = spec.creation_default !== undefined ? spec.creation_default : spec.default
    out[key] = Array.isArray(value) ? [...(value as unknown[])] : value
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

/** Python repr(str) 风格：默认单引号；含单引号且不含双引号时用双引号（后端 {value!r} 文案） */
function pyRepr(text: string): string {
  const quote = text.includes("'") && !text.includes('"') ? '"' : "'"
  const escaped = text
    .replace(/\\/g, '\\\\')
    .replace(/\n/g, '\\n')
    .replace(/\r/g, '\\r')
    .replace(/\t/g, '\\t')
    .split(quote).join(`\\${quote}`)
  return quote + escaped + quote
}

/**
 * 镜像后端 _validate_approvers（R1 MINOR-3/4，保存侧校验）：
 * - 格式：条目必须是「企微 userid」或「企微 userid=Console 用户名」；userid 含空白、
 *   '=' 右侧为空 → 400；去首尾空白后写回，空白条目直接丢弃（不产生「万能审批人」）；
 * - 交叉：approvers 的 userid 必须同时在 allowed_users 内（仅显式提交层参与）；
 *   allowed_users 留空/未提交 = 不做交叉校验（D9 开放入站 ≠ 开放审批权）。
 */
function validateApprovers(key: string, entries: string[], allowedUsers: unknown): string[] {
  const validated: string[] = []
  for (const entry of entries) {
    const value = String(entry).trim()
    if (!value) continue
    const eq = value.indexOf('=')
    const sep = eq >= 0
    const userid = (sep ? value.slice(0, eq) : value).trim()
    const username = sep ? value.slice(eq + 1).trim() : ''
    if (!userid || /\s/.test(userid) || (sep && !username)) {
      invalidSetting(`${key} 条目必须是「企微 userid」或「企微 userid=Console 用户名」（userid 不含空白），收到: ${pyRepr(value)}`)
    }
    if (sep && username.includes('=')) {
      invalidSetting(`${key} 条目只允许一个 '='，收到: ${pyRepr(value)}`)
    }
    validated.push(sep ? `${userid}=${username}` : userid)
  }
  const allowed = (Array.isArray(allowedUsers) ? allowedUsers : [])
    .filter((u): u is string => typeof u === 'string' && u.trim() !== '')
    .map((u) => u.trim())
  if (validated.length > 0 && allowed.length > 0) {
    const allowedSet = new Set(allowed)
    const missing = validated
      .map((e) => e.split('=')[0])
      .filter((uid) => !allowedSet.has(uid))
    if (missing.length > 0) {
      invalidSetting(`${key} 的企微 userid 必须同时出现在 allowed_users 内，否则审批指令会被入站白名单静默丢弃（缺失: ${pyList([...new Set(missing)].sort())}）`)
    }
  }
  return validated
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
 * 允许 query/fragment（?bot_id=）。MINOR-02：后端把键名传入校验器
 * （field = key），400 消息首段指名出错字段（如 long_connection_url）。
 */
function coerceEndpoint(key: string, spec: ChannelSettingSpec, value: unknown): string {
  const text = String(value).trim()
  if (spec.max_length !== undefined && text.length > spec.max_length) {
    invalidSetting(spec.length_error ?? `${key} 过长`)
  }
  if (!text) return ''
  if (text.length > MAX_URL_LENGTH) {
    throw new ChannelSettingError('URL_TOO_LONG', `${key} 过长`)
  }
  const err = validateUrlPolicy(text, {
    schemes: spec.schemes ?? ['http', 'https'],
    allowQuery: true,
    fieldLabel: key,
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
  // MINOR-3/4：approvers 条目格式与「∩ allowed_users」交叉校验在保存侧完成（镜像后端）
  if ('approvers' in cleaned) {
    cleaned.approvers = validateApprovers('approvers', cleaned.approvers as string[], cleaned.allowed_users)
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
    channelTypes[t] = { keys, defaults: channelDefaults(t), creation_defaults: channelCreationDefaults(t) }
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

// ---------------------------------------------------------------------------
// 写入侧契约镜像（MAJOR-02 runtime 归属 / MAJOR-03 上限 16 / bot_id 唯一）
// 权威源：backend console/services/resource_service.py + config_service.py
// ---------------------------------------------------------------------------

/**
 * 通道总数上限（MAJOR-03）。单源：backend shared/protocols/config_schema.py
 * MAX_CHANNELS ≡ 生效配置 JSON Schema channels.maxItems；OpenAPI POST /channels
 * 400 CHANNEL_LIMIT_EXCEEDED 与其同源。修改必须与后端同步。
 * 漂移护栏（MINOR-04）：tests/channelContract.test.ts 从后端单源文件派生
 * 断言相等，后端调整上限时该用例失败，不再只靠字面量 16。
 */
export const MAX_CHANNELS = 16

/** 镜像后端 ApiError 的写入侧错误（code + HTTP status，文案逐字一致） */
export class ChannelWriteError extends Error {
  code: string
  status: number
  constructor(status: number, code: string, message: string) {
    super(message)
    this.status = status
    this.code = code
  }
}

/** 归属解析所需的最小 Runtime 形状（mock db / API 列表均满足） */
export interface RuntimeScopeRef {
  id: string
  created_at: string
}

/** 镜像 _resolve_channel_runtime_scope 的排序：order_by(created_at, id) 取最早 */
function sortedRuntimes(runtimes: readonly RuntimeScopeRef[]): RuntimeScopeRef[] {
  return [...runtimes].sort((a, b) =>
    a.created_at < b.created_at ? -1 : a.created_at > b.created_at ? 1 : a.id < b.id ? -1 : a.id > b.id ? 1 : 0)
}

/**
 * 镜像 _resolve_channel_runtime_scope（MAJOR-02）：
 * - 显式 runtime_id：必须存在，否则 404 RUNTIME_NOT_FOUND；
 * - 省略/null：0 个 Runtime → null（合法）；恰好 1 个 → 自动归属；
 *   >1 个 → 400 CHANNEL_RUNTIME_REQUIRED。
 * 注意 PATCH 显式给 null 会**重新触发**自动归属解析（后端 `if "runtime_id" in changes`）。
 */
export function resolveChannelRuntimeScope(
  runtimeId: string | null | undefined,
  runtimes: readonly RuntimeScopeRef[],
): string | null {
  if (runtimeId) {
    if (!runtimes.some((r) => r.id === runtimeId)) {
      throw new ChannelWriteError(404, 'RUNTIME_NOT_FOUND', `Runtime ${runtimeId} 不存在`)
    }
    return runtimeId
  }
  if (runtimes.length === 0) return null
  if (runtimes.length === 1) return runtimes[0].id
  throw new ChannelWriteError(
    400,
    'CHANNEL_RUNTIME_REQUIRED',
    '存在多个 Runtime，创建通道必须显式指定 runtime_id（同一 bot_id 只允许一个 Runtime 建连）',
  )
}

/** bot_id 唯一性校验所需的最小通道形状 */
export interface BotConflictChannelRef {
  id: string
  name: string
  channel_type: string
  runtime_id?: string | null
  settings?: Record<string, unknown> | null
}

/**
 * 镜像 _assert_bot_id_available（MAJOR-01/02）：仅 wecom；bot_id strip 后非空才检查；
 * 与其它通道（排除自身）冲突 → 409 CHANNEL_BOT_CONFLICT，文案含占用者名称与归属。
 */
export function assertBotIdAvailable(opts: {
  channelType: string
  settings: Record<string, unknown> | null | undefined
  runtimeId: string | null
  excludeId?: string | null
  channels: readonly BotConflictChannelRef[]
}): void {
  if (opts.channelType !== 'wecom') return
  const botId = String(opts.settings?.bot_id ?? '').trim()
  if (!botId) return
  for (const row of opts.channels) {
    if (opts.excludeId && row.id === opts.excludeId) continue
    if (row.channel_type !== 'wecom') continue
    if (String(row.settings?.bot_id ?? '').trim() !== botId) continue
    const owner = row.runtime_id ?? '未归属（历史）'
    throw new ChannelWriteError(
      409,
      'CHANNEL_BOT_CONFLICT',
      `bot_id ${botId} 已被通道 ${row.name}（runtime=${owner}）占用；同一 bot_id 只允许一个 Runtime 建连`,
    )
  }
}

/** 镜像 MAJOR-03 上限校验：总数 ≥ MAX_CHANNELS → 400 CHANNEL_LIMIT_EXCEEDED */
export function assertChannelLimit(total: number): void {
  if (total >= MAX_CHANNELS) {
    throw new ChannelWriteError(
      400,
      'CHANNEL_LIMIT_EXCEEDED',
      `通道数量已达上限 ${MAX_CHANNELS}（与生效配置 channels.maxItems 同源）`,
    )
  }
}

/** 镜像 legacy_channel_owner：历史 NULL 归属通道的兜底承接者 = 最早创建的 Runtime */
export function legacyChannelOwner(runtimes: readonly RuntimeScopeRef[]): string | null {
  const sorted = sortedRuntimes(runtimes)
  return sorted.length > 0 ? sorted[0].id : null
}

/** channels_section 条目形状（生效配置 channels 段；secret_ref 未绑定时整键省略） */
export interface EffectiveChannelEntry {
  id: string
  name: string
  channel_type: string
  enabled: true
  settings: Record<string, unknown>
  secret_ref?: string
  secret_ref_name?: string
}

/**
 * 镜像 config_service.channels_section（DEF-008 / MAJOR-02）：
 * 只下发 runtime_id 命中项 + 历史未归属项（仅当该 Runtime 是兜底承接者）；
 * 排序 order_by(created_at, id)；BotSecret 明文永不进入配置体（仅 SecretRef 引用）。
 */
export function channelsSectionForRuntime(
  runtimeId: string,
  channels: readonly (BotConflictChannelRef & { created_at: string; secret_ref_id?: string | null })[],
  runtimes: readonly RuntimeScopeRef[],
  secretNames: Record<string, string> = {},
): EffectiveChannelEntry[] {
  const owner = legacyChannelOwner(runtimes)
  const rows = channels
    .filter((c) => c.runtime_id === runtimeId || (c.runtime_id == null && owner === runtimeId))
    .sort((a, b) =>
      a.created_at < b.created_at ? -1 : a.created_at > b.created_at ? 1 : a.id < b.id ? -1 : a.id > b.id ? 1 : 0)
  return rows.map((row) => {
    const entry: EffectiveChannelEntry = {
      id: row.id,
      name: row.name,
      channel_type: row.channel_type,
      enabled: true,
      settings: row.settings ?? {},
    }
    if (row.secret_ref_id) {
      entry.secret_ref = row.secret_ref_id
      const name = secretNames[row.secret_ref_id]
      if (name) entry.secret_ref_name = name
    }
    return entry
  })
}