/**
 * FlashAgent Console API 契约类型（v2，第 1 轮审查修复）。
 *
 * 权威来源：docs/contracts/openapi.json（2026-11-19 16:14 版，71 paths / 99 routes / 73 schemas）。
 * M-03：所有 wire 类型直接派生自 openapi-typescript 生成的 components['schemas']
 * （src/api/generated/openapi.d.ts），契约漂移会在编译期暴露到每个消费方；
 * 路径/方法护栏见 src/api/contract.ts（keyof paths 编译期断言 + 运行期校验）。
 *
 * 标注约定：
 * - [WIRE]：后端响应/请求 schema 的直接别名或受约束窄化，字段与后端逐一对应。
 * - [FE]：前端专用模型（查询过滤、表单、聚合展示），不对应后端 schema。
 * - [NOT_IMPLEMENTED]：后端缺口能力的展示模型，API 层抛 CapabilityUnavailableError，
 *   禁止用 mock 假装该能力（缺口清单见 docs/fix_report_frontend_r1.md）。
 */

import type { components } from './generated/openapi'

type S = components['schemas']

// ---------------------------------------------------------------------------
// 通用信封（§7.2）—— 与后端 console/api/responses.py ok()/page() 完全一致
// ---------------------------------------------------------------------------

/** 成功信封（data 内层） */
export interface ApiEnvelope<T> {
  data: T
  request_id: string
}

/**
 * 分页信封（B-01）：后端 page() 返回平铺 {items,total,page,page_size,request_id}，
 * 不是 {data:{items,...}}，也不是 data:[]。apiList 负责解包为前端统一的 Page<T>。
 */
export interface PageEnvelope<T> {
  items: T[]
  total: number
  page: number
  page_size: number
  request_id: string
}

/** 前端统一分页视图（由 PageEnvelope 归一化而来） */
export interface Page<T> {
  items: T[]
  total: number
  page: number
  page_size: number
}

/** 错误体（后端 errors.py：{code,message,details}） */
export interface ApiErrorBody {
  code: string
  message: string
  details?: Record<string, unknown>
}

/** 错误信封 */
export interface ApiErrorEnvelope {
  error: ApiErrorBody
  request_id: string
}

/** [FE] 分页查询参数（后端所有列表端点均支持 page/page_size） */
export interface PageQuery {
  page?: number
  page_size?: number
}

// ---------------------------------------------------------------------------
// 用户 / 角色 / 授权（§3.1）[WIRE] MeOut / UserOut / GrantOut
// ---------------------------------------------------------------------------

export type RoleCode =
  | 'system_admin'
  | 'runtime_admin'
  | 'config_editor'
  | 'tester'
  | 'auditor'
  | 'viewer'

export type UserStatus = 'active' | 'disabled' | 'locked'
export type ScopeType = 'global' | 'runtime_group' | 'runtime'

/** [WIRE] 角色授权绑定（GrantOut） */
export type Grant = S['GrantOut']
/** 兼容别名（旧测试/视图引用名），等价于 Grant */
export type UserRoleBinding = Grant

/** [WIRE] 用户列表/详情（UserOut）—— 不含 roles/grants/permissions（B-07） */
export type User = S['UserOut']

/**
 * [WIRE] 当前会话用户（MeOut，B-02）—— 扁平结构：
 * roles 为角色码数组，grants 为 GrantOut[]，permissions 为服务端展开的权限码。
 * 注意：display_name/status/roles/grants/permissions 在契约中带默认值（可选），
 * 消费方必须做空值兜底。
 */
export type AuthMe = S['MeOut']

/** [WIRE] 登录请求（LoginRequest） */
export type LoginRequest = S['LoginRequest']

/** [WIRE] 登录响应（LoginOut，B-02）：user 为 MeOut，csrf_token 随响应下发（B-03） */
export type LoginResult = S['LoginOut']

/** [WIRE] 创建用户（UserCreate，B-07）：roles 为角色码数组 + 作用域 */
export type CreateUserRequest = S['UserCreate']

/** [WIRE] 更新用户（UserPatch）：重置密码/自助改密均走 password 字段 */
export type PatchUserRequest = S['UserPatch']

// ---------------------------------------------------------------------------
// Node / Runtime（§5.1、§7.6）[WIRE] NodeOut / RuntimeOut
// ---------------------------------------------------------------------------

export type DeviceStatus = 'pending' | 'online' | 'degraded' | 'offline' | 'revoked'

/** [WIRE] Node（NodeOut）：capabilities 为能力字符串数组（v1.2 F1 追加
 * `container_provision`）；degraded/docker_tls 为 OBS-N1 上报的 Docker TLS 摘要；
 * runtime_count/runtime_ids 为受管 Runtime 派生统计。无 capacity/containers 字段。 */
export type NodeInfo = S['NodeOut']

/** [WIRE] Node Docker API TLS 摘要（NodeDockerTlsOut，OBS-N1）：
 * state=ok/not_configured/missing/error；degraded=true 时容器动作 fail-closed。 */
export type NodeDockerTls = S['NodeDockerTlsOut']

/** [WIRE] 创建 Node（NodeCreate） */
export type CreateNodeRequest = S['NodeCreate']

/**
 * [WIRE] Runtime（RuntimeOut）：含 group_ids/in_flight_tasks/tags/model（CM-006/CM-003，
 * 列表与详情同口径）；无 components/node_name。视图对缺失字段一律「未上报」兜底，
 * 禁止 mock 虚构（M-04）。标签权威回读走 GET /runtimes/{id}/tags（runtime-tags 模块）。
 */
export type RuntimeInfo = S['RuntimeOut']

/**
 * [WIRE] D1（v1.1.1）：POST /runtimes/{id}:purge 回执（RuntimePurgeOut）——
 * 物理删除仅 pending/revoked 的 Runtime；released 为连带清理的 11 类从属行计数。
 * DELETE /runtimes/{id} 语义不变：软注销（返回 RuntimeOut，status=revoked）。
 */
export type RuntimePurgeResult = S['RuntimePurgeOut']

/**
 * [FE] Runtime 列表过滤模型。status/node_id/keyword 为前端本地过滤（M-04）；
 * tag 为服务端 AND 过滤（CM-006：GET /runtimes?tag=a&tag=b 重复参数，大小写不敏感，
 * 非法字符集 400 INVALID_TAG），由 runtimeTagsApi.listByTags 以重复键发送。
 */
export interface RuntimeQuery extends PageQuery {
  /** 状态筛选（DeviceStatus 值）；fleet.py::_multi_values 支持逗号分隔多值（OR）。含 revoked 即查看意图 */
  status?: DeviceStatus | (string & Record<never, never>)
  /** P2-1（t_9307e9af）：true 时列表包含 revoked（默认隐藏，FIX-BE-D1b）；与 status=revoked 互不依赖 */
  include_revoked?: boolean
  node_id?: string
  keyword?: string
  /** 服务端标签 AND 过滤（多值 = 交集） */
  tag?: string[]
}

/** [WIRE] Runtime 标签集合回读（RuntimeTagsOut，CM-006）：tags 服务端排序去重 */
export type RuntimeTags = S['RuntimeTagsOut']

/** [WIRE] 整体覆盖标签（RuntimeTagsUpdate）：空数组 = 清空；≤20 项 */
export type RuntimeTagsUpdate = S['RuntimeTagsUpdate']

/** [WIRE] 全量标签表行（RuntimeTagSummaryOut）：tag + 引用机器数 */
export type RuntimeTagSummary = S['RuntimeTagSummaryOut']

/** [WIRE] 创建 Runtime（RuntimeCreate） */
export type CreateRuntimeRequest = S['RuntimeCreate']

/** [WIRE] 一次性注册凭证（EnrollmentOut）：仅创建响应中出现一次（CM-001） */
export type EnrollmentCreated = S['EnrollmentOut']

/** [WIRE] 一次签发的部署命令（DeploymentCommandOut，R6-P3-2）：与
 * shared/protocols/enrollment.py::DeploymentCommand 同源；令牌内联在 command 一处，
 * 不进日志/审计。expires_at 与凭证 expires_at 同值；notes 为逐字部署提示。 */
export type DeploymentCommand = S['DeploymentCommandOut']

/** [WIRE] Runtime 分组（RuntimeGroupOut） */
export type RuntimeGroup = S['RuntimeGroupOut']

/** [WIRE] 创建分组（RuntimeGroupCreate） */
export type CreateRuntimeGroupRequest = S['RuntimeGroupCreate']

/** [WIRE] 灰度发布（CanaryOut） */
export type Canary = S['CanaryOut']

/** [WIRE] 金丝雀创建（CanaryCreate） */
export type GroupCanaryRequest = S['CanaryCreate']

/** [WIRE] 分组批量发布（BatchPublishRequest） */
export type GroupPublishRequest = S['BatchPublishRequest']

// ---------------------------------------------------------------------------
// Provider / 模型预设（§4.3）[WIRE] ProviderPresetOut
// ---------------------------------------------------------------------------

export type ProviderKind = 'openai_compatible' | 'custom_adapter'

/** [WIRE] Provider 预设（ProviderPresetOut）：options/capabilities 为自由 dict */
export type ProviderPreset = S['ProviderPresetOut']

/** [WIRE] 创建预设（ProviderPresetCreate） */
export type ProviderPresetInput = S['ProviderPresetCreate']

/** [WIRE] 模型发现请求（ProviderDiscoverModelsRequest，CR-003）：
 * 未保存 base_url + api_key/secret_ref_id，或已存 preset_id；两组互斥（后端 400 裁决） */
export type ProviderDiscoverModelsInput = S['ProviderDiscoverModelsRequest']

/** [WIRE] 模型发现结果（ProviderModelsOut）：auth_mode none/inline/secret_ref/preset_secret_ref */
export type ProviderModelsResult = S['ProviderModelsOut']

/** [WIRE] 上游模型条目（DiscoveredModel）：id 必有，created/owned_by 可空 */
export type DiscoveredModel = S['DiscoveredModel']

/** [FE] options.reasoning_effort 展示枚举（自由 dict 内的约定键） */
export type ReasoningEffort = 'low' | 'medium' | 'high'

/**
 * [NOT_IMPLEMENTED] 连接验证端点后端未实现（M-10）。
 * 保留类型仅供降级 UI 展示，API 层抛 CapabilityUnavailableError。
 */
export interface ConnectionTestResult {
  ok: boolean
  latency_ms: number
  message: string
}

// ---------------------------------------------------------------------------
// Agent Profile / Artifact（§4.5、UI-08）[WIRE] ProfileOut / ArtifactOut
// ---------------------------------------------------------------------------

export type ArtifactKind = 'SOUL' | 'AGENTS' | 'SKILL' | 'USER' | 'MEMORY' | 'OTHER'

/** [WIRE] Profile（ProfileOut） */
export type Profile = S['ProfileOut']

/**
 * [WIRE] Artifact（ArtifactOut）：path+version+sha256；body 列表默认不返回（include_body）。
 * 2026-11-19 契约新增 status(draft/published)/published_at —— 发布能力已就绪（M-11 解除降级）。
 */
export type ProfileArtifact = S['ArtifactOut']

/** [WIRE] 创建 Profile（ProfileCreate） */
export type CreateProfileRequest = S['ProfileCreate']

/** [WIRE] 创建 Artifact（ArtifactCreate） */
export type CreateArtifactRequest = S['ArtifactCreate']

/** [WIRE] Artifact 列表查询（后端实际参数：kind/status/latest_only/effective_only/include_body/page/page_size） */
export interface ArtifactQuery extends PageQuery {
  kind?: ArtifactKind
  status?: 'draft' | 'published'
  latest_only?: boolean
  effective_only?: boolean
  include_body?: boolean
}

// ---------------------------------------------------------------------------
// MCP（§4.4、UI-09）[WIRE] McpServerOut
// ---------------------------------------------------------------------------

/** [FE] stdio 在 V1 不交付（后端 Schema 层显式禁用），前端表单仅提供 http/sse */
export type McpTransport = 'http' | 'sse'
export type RiskLevel = 'read_only' | 'business_write' | 'privileged'

/** [FE] 工具清单条目（后端 tools 为自由 dict[]，按 MCP 约定窄化展示） */
export interface McpTool {
  name: string
  description?: string
  risk_level?: RiskLevel
  input_schema?: Record<string, unknown>
  [key: string]: unknown
}

/** [WIRE] MCP 服务（McpServerOut）：settings 为自由 dict，无 connection_status/etag */
export type McpServer = Omit<S['McpServerOut'], 'tools'> & { tools?: McpTool[] }

/** [WIRE] 创建 MCP（McpServerCreate），transport 前端收窄为 http/sse */
export type McpServerInput = Omit<S['McpServerCreate'], 'transport'> & { transport: McpTransport }

/** [WIRE] 更新 MCP（McpServerPatch） */
export type McpServerPatch = S['McpServerPatch']

/** [FE] MCP settings 表单模型（自由 dict 的约定键） */
export interface McpSettings {
  timeout_seconds?: number
  headers?: Record<string, string>
  [key: string]: unknown
}

/** [NOT_IMPLEMENTED] 工具级测试端点后端未实现（M-10）。 */
export interface McpToolTestResult {
  ok: boolean
  tool_name: string
  message: string
}

// ---------------------------------------------------------------------------
// Channel（§4.6、UI-10）[WIRE] ChannelOut
// ---------------------------------------------------------------------------

export type ChannelType = 'wecom' | 'web' | 'cli' | 'other'

/** [WIRE] Channel（ChannelOut）：settings 为自由 dict，无 connection_status/etag */
export type Channel = S['ChannelOut']

/** [WIRE] 创建 Channel（ChannelCreate） */
export type ChannelInput = S['ChannelCreate']

/** [FE] 连接状态展示映射（后端无 connection_status 字段，B-09：由 secret_configured 推导） */
export type ChannelConnectionStatus = 'configured' | 'unconfigured'

/**
 * [FE] Channel settings 表单模型（DEF-009：逐键对齐后端 channel_schema 契约）。
 * 键名/类型/范围权威见 src/utils/channelContract.ts（镜像 OpenAPI
 * x-channel-settings-contract）；未知键后端返回 400 INVALID_CHANNEL_SETTING。
 */
export interface ChannelSettings {
  bot_id?: string
  /** @deprecated 长连接模式不消费（后端契约标注，可省略） */
  app_id?: string
  /** @deprecated 长连接模式不消费（后端契约标注，可省略） */
  agent_id?: string
  long_connection_url?: string
  outbound_url?: string
  secret_env?: string
  /** BotSecret SecretRef 引用名（v1.3.1 fe-align 方案乙）；留空回落 secret_env */
  bot_secret_ref?: string
  allowed_users?: string[]
  allowed_groups?: string[]
  require_mention?: boolean
  ack_message?: string
  max_segment_chars?: number
  write_approval_required?: boolean
  /** 企微审批人映射（v1.1.1 F3 P0）；留空 = 回落 allowed_users */
  approvers?: string[]
  /** 企微文本审批指令有效期（秒，60~86400；F3 P0 防重放） */
  approval_ttl_seconds?: number
  dedupe_ttl_seconds?: number
  reconnect_max_seconds?: number
  heartbeat_seconds?: number
  [key: string]: unknown
}

// ---------------------------------------------------------------------------
// 写审批（DEF-015 / WC-006）[WIRE] ChannelApprovalOut / ChannelApproveRequest / ChannelApproveOut
// ---------------------------------------------------------------------------

/**
 * [WIRE] 审批项（ChannelApprovalOut）。status 为 Runtime 派生状态：
 * executed 优先于 failed，failed 优先于存储状态（approved）——直接按 status 判定终态。
 *
 * v1.3.1 F3 P1（t_25c04358）：card_* 为 Runtime 运行期字段，契约经
 * additionalProperties: true 承载（schema 未声明），此处显式类型化供控制面消费。
 * decided_via/decided_actor/decided_by_verified/expires_at 已在 schema 声明（P0/MINOR）。
 */
export type ChannelApproval = S['ChannelApprovalOut'] & {
  /** 卡片展示状态（镜像后端 CARD_TITLES 键集；未发卡片的项为 null/pending） */
  card_state?: ApprovalCardState | null
  /** 首次发卡时间（未发卡 = null） */
  card_sent_at?: string | null
  /** 最近一次卡片刷新时间 */
  card_updated_at?: string | null
  /** 卡片收件人企微 userid（已排序去重，镜像 approval_payload） */
  card_recipients?: string[]
  /** AUD-001/003：审批原因/风险级/待执行调用（「批准 = 真实工具调用」可核验） */
  approval_reason?: string
  risk_level?: string
  pending_tool_calls?: Record<string, unknown>[]
  /** MAJOR-1：已真实执行过的调用（含 call_id），事后可核验授权范围 */
  executed_tool_calls?: Record<string, unknown>[]
  /** pending_tool_calls 的工具名投影（镜像 approval_payload.tool_calls） */
  tool_calls?: string[]
}

/**
 * 决策来源（v1.3.1 fe-align：P3-2 起后端对 Console 决策也真实落库
 * decided_via='console'；历史 null 仍按「已决策=Console」兼容展示）。
 */
export type ApprovalDecisionVia = 'wecom_command' | 'wecom_card' | 'console'

/** 卡片展示状态全集（逐字镜像 runtime/channels/wecom.py CARD_TITLES 键） */
export type ApprovalCardState =
  | 'pending' | 'processing' | 'approved' | 'rejected'
  | 'expired' | 'decided' | 'denied' | 'self_forbidden' | 'failed'

/** 审批派生状态全集（与 GET approvals 的 status Query pattern 同源） */
export type ApprovalStatus = ChannelApproval['status']

// ---------------------------------------------------------------------------
// 通道运行态（F3 P1）[WIRE] GET /channels/{id}/status → DataEnvelope_ChannelCommandOut_
// 权威源：runtime/channels/manager.py _describe/_card_attention/_card_state
// ---------------------------------------------------------------------------

/** 卡片可达性告警（镜像 _card_attention 返回值；offline/kicked 时 Console 必须醒目提示） */
export type WecomCardAttention = 'ok' | 'offline' | 'kicked' | 'disabled' | 'outbound_only'

/** 原生审批卡片可观测计数（镜像 _card_state） */
export interface WecomApprovalCardStats {
  enabled: boolean
  business_write: boolean
  attention: WecomCardAttention
  pending_events: number
  events: number
  sent: number
  send_failures: number
  decisions: number
  denied: number
  refreshes: number
}

/** data.channel（manager._describe 的 FE 消费面；其余计数键经索引签名透传） */
export interface WecomConnectionState {
  name?: string
  channel_type?: string
  /** 连接状态机（R1 MINOR-2：逐字镜像 BE manager.py:64-72 的 8 个 STATUS_*）：
   *  disabled / idle / connecting / connected / reconnecting / credential_missing / error / kicked */
  status?: string
  connected: boolean
  subscribed: boolean
  /** 是否配置了长连接网关（false = 仅出站模式） */
  long_connection: boolean
  reconnects?: number
  heartbeats?: number
  card_attention: WecomCardAttention
  approval_card?: WecomApprovalCardStats
  last_error?: string | null
  connected_since?: string | null
  [key: string]: unknown
}

/** GET /channels/{id}/status 解包后的 data（action='state' 时 channel 为长连接运行态；
 *  channels 为 manager.snapshot() 全量快照，镜像 runtime/service.py _channel_command）。 */
export type ChannelStatusResult = S['ChannelCommandOut'] & {
  channel?: WecomConnectionState | null
  channels?: WecomConnectionState[]
}

/**
 * [WIRE] 批准/拒绝请求（ChannelApproveRequest）。
 * approval_id：1~64 字符，空白串后端 400；decided_by 仅兼容占位（服务端以登录用户为准）；
 * timeout_seconds：1~600，契约默认 60（生成类型因 default 标必填，前端请求侧放宽为可选）。
 */
export type ChannelApproveRequest = Omit<S['ChannelApproveRequest'], 'timeout_seconds'> & {
  timeout_seconds?: number
}

/**
 * [WIRE] 决策结果（ChannelApproveOut）。status ∈ executed|rejected|already_executed（200）；
 * already_decided/in_progress 由后端映射为 409（ErrorEnvelope，details 携带同构 body）。
 */
export type ChannelApproveResult = S['ChannelApproveOut']

// ---------------------------------------------------------------------------
// Secret（SEC-004）[WIRE] SecretOut / SecretBindingOut
// ---------------------------------------------------------------------------

/**
 * [WIRE] 密钥元数据（SecretOut，B-06）：configured 表示是否已配置；
 * 无 masked_value/bindings 字段；仅 :reveal 响应携带 value。
 */
export type SecretMeta = S['SecretOut']

/** [WIRE] 密钥绑定（SecretBindingOut） */
export type SecretBinding = S['SecretBindingOut']

/** [WIRE] 创建密钥（SecretCreate）：字段为 value（B-06） */
export type CreateSecretRequest = S['SecretCreate']

/** [WIRE] 轮换密钥（SecretRotate）：字段为 value（B-06） */
export type RotateSecretRequest = S['SecretRotate']

/** [WIRE] 创建绑定（SecretBindingCreate） */
export type CreateSecretBindingRequest = S['SecretBindingCreate']

/** [WIRE] DEF-016 配置引用方（SecretReferrerOut）：经 secret_ref_id 直接引用密钥的资源 */
export type SecretReferrer = S['SecretReferrerOut']

/** [WIRE] DEF-016 引用清单（SecretReferrersOut）：与删除守卫 409 同源（secret_referrers()） */
export type SecretReferrers = S['SecretReferrersOut']

// ---------------------------------------------------------------------------
// 配置中心（§5.2、§7.6）[WIRE] ConfigTemplateOut / ConfigVersionOut
// ---------------------------------------------------------------------------

export type ConfigScopeType = 'global' | 'runtime_group' | 'runtime'
/** [WIRE] 配置版本生命周期状态（BUG-R4-001）：ConfigVersionOut.status 由后端
 * version_lifecycle() 派生——DB status 为 published 且 apply_status 非空时返回
 * apply_status（applying/applied/failed/rolled_back），否则返回 DB status。
 * 迁移表 VERSION_LIFECYCLE_TRANSITIONS：draft→validated→published→applying→
 * applied/failed；applied/failed→rolled_back；failed/rolled_back→applying。
 * retired 为 ConfigVersion.status CHECK 约束内的保留态。 */
export type ConfigVersionStatus =
  | 'draft'
  | 'validated'
  | 'published'
  | 'applying'
  | 'applied'
  | 'failed'
  | 'rolled_back'
  | 'retired'
/** 后端 ConfigVersion.apply_status CHECK：''|applying|applied|failed|rolled_back（无 not_applied） */
export type ApplyStatus = '' | 'applying' | 'applied' | 'failed' | 'rolled_back'
export type RunnerMode = 'direct' | 'fast_tool' | 'complex'
export type ChangeType = 'hot_reload' | 'component_restart' | 'container_recreate'
export type ReconcileStatus = 'in_sync' | 'pending' | 'applying' | 'drift' | 'failed' | 'unknown'
export type DeploymentStrategy = 'rolling' | 'immediate'

/**
 * [WIRE] t_fd917460：provider.vision 视觉能力声明（镜像 config_schema.py）。
 * enabled=false/缺省 = 不支持图片输入（附件落盘、回复如实说明未解析）；
 * provider（绑定 body.providers 具名条目）与 base_url+model（内联端点）二选一，运行期 fail-closed。
 */
export interface ConfigVisionBlock {
  enabled?: boolean
  /** 单条消息最大图片数 1~10（默认 4） */
  max_images?: number
  /** 单张图片大小上限（字节）1024~20971520（默认 10485760=10MiB） */
  max_bytes?: number
  /** 绑定 body.providers 里的具名视觉 provider（1~128） */
  provider?: string
  /** 内联视觉端点（与 provider 二选一） */
  base_url?: string
  model?: string
  /** SecretRef 名称（≤128），非明文 */
  api_key_ref?: string
  [key: string]: unknown
}

/** [WIRE] t_fd917460：body.providers 条目（name/base_url/model 必填；明文密钥永不进配置体） */
export interface ConfigProviderEntry {
  name: string
  label?: string
  base_url: string
  model: string
  vendor?: 'llama_cpp' | 'vllm' | 'strata' | 'deepseek' | 'openai_compatible' | 'generic'
  api_key_ref?: string
  [key: string]: unknown
}

/** t_8f643fc8（v1.3.5 LOCAL-EXEC-TOGGLE-FE）：tools.local_exec 对象形态（镜像后端
 * c69d126 _LOCAL_EXEC_SCHEMA 对象分支；additionalProperties:false，无必填键）。
 * - enabled 缺省 true（历史默认启用）；显式非布尔=脏数据，runtime fail-closed 回落默认；
 * - auto_approve 只对 local_exec 生效：严格布尔 true 且 enabled 不为 false 时跳过审批
 *   挂起直接执行（审计仍落盘 auto_approved=true）；缺省 false=每次调用人工审批。
 * 旧 boolean 写法仍合法（兼容），读取归一/回写对象见 utils/configSchema.ts::resolveLocalExecSettings。 */
export interface LocalExecConfig {
  enabled?: boolean
  auto_approve?: boolean
}

/**
 * [WIRE] v1.2 F2：tools.http_request 配置段（逐键镜像 shared/protocols/config_schema.py
 * _HTTP_REQUEST_SCHEMA，additionalProperties:false）。可选对象，缺键=关闭（旧配置兼容）：
 * - enabled 严格 true 才下发只读工具 http_request（GET/HEAD，read_only）；
 * - allow_write 严格 true + 环境 FA_ALLOW_WRITE_TOOLS=true 才有写工具 http_request_write
 *   （POST/PUT/PATCH/DELETE/OPTIONS，privileged），且每次调用必须人工审批；
 * - denied_hosts 永远优先于 allowed_hosts；allowed_hosts 留空=公网任意（仍强制 SSRF 检查）；
 * - allowed_ports 默认 [80,443]；超时/响应体上限只能收紧不能放宽。
 * 值域常量见 utils/configSchema.ts（HTTP_REQUEST_*，与后端同源）。
 */
export interface HttpRequestConfig {
  enabled?: boolean
  allow_write?: boolean
  /** 主机白名单（≤64 项、项长 1~253、归一后不得重复；只允许精确主机或 *.example.com） */
  allowed_hosts?: string[]
  /** 主机黑名单（永远优先于白名单；约束同 allowed_hosts） */
  denied_hosts?: string[]
  /** 端口白名单（1~16 项、1~65535、不得重复；默认 [80,443]） */
  allowed_ports?: number[]
  /** 超时秒数 1~30（默认 10） */
  timeout_seconds?: number
  /** 响应体字节上限 1024~262144（默认 262144，超出截断标 truncated） */
  max_response_bytes?: number
  /** 重定向跳数 0~3（默认 3，每跳重过 SSRF 检查） */
  max_redirects?: number
  /** 单 run 出网调用预算 1~16（默认 8） */
  max_requests_per_run?: number
}

/**
 * [FE] 配置快照 body（逐键镜像 shared/protocols/config_schema.py RUNTIME_CONFIG_SCHEMA，
 * additionalProperties:false —— 后端 jsonschema 拒绝未知顶层键）。
 * schema_version 为字符串常量 "1.0"；合法顶层键仅 schema_version/runner/provider/providers/tools/channels/profile。
 * channels 由后端按 Runtime 归属自动下发（effective_config_detail 用资源表覆盖/剔除模板 channels），无需手填。
 * session/memory 为历史遗留键（MemorySessionView 在用）：不在后端 schema 内，validate 会被拒绝，
 * 保留类型仅为兼容既有视图编译；配置中心 UI 不引导写入。
 */
export interface ConfigBody {
  schema_version: string
  /** Runner 执行策略：engine(flash|native) / mode / 预算上限 / finalize_on_exhaustion / timeout_seconds */
  runner?: {
    engine?: 'flash' | 'native'
    mode?: 'direct' | 'fast_tool' | 'complex'
    max_model_calls?: number
    max_tool_rounds?: number
    max_recovery_calls?: number
    /** UI-12（2026-11-24）：最大可见工具数 0~50，0=不暴露工具（后端 config_schema.py 新增） */
    max_visible_tools?: number
    finalize_on_exhaustion?: boolean
    timeout_seconds?: number
    [key: string]: unknown
  }
  /** Provider 连接：base_url/model 必填（有效配置层）；api_key_ref 密钥引用 ID（string，不接受 null）；
   * temperature 0~2；max_tokens 1~393216（env 默认上限）；enable_thinking bool；reasoning_effort none|low|medium|high；
   * vendor 枚举；context_window 1024~1048576（env 默认上限）；stream bool；extra_params 对象。
   * v1.2.1：max_tokens/context_window 接受整数或带 K/M 单位的字符串（不分大小写，
   * K=1024/M=1048576，如 262k/384K/1M），保存时归一为 int（镜像后端 normalize_token_units）。
   * preset_ref 不是合法键（DEF-017 核实，additionalProperties:false 会拒绝）。 */
  provider?: {
    base_url?: string
    model?: string
    api_key_ref?: string
    temperature?: number
    max_tokens?: number | string
    enable_thinking?: boolean
    reasoning_effort?: 'none' | 'low' | 'medium' | 'high'
    vendor?: 'llama_cpp' | 'vllm' | 'strata' | 'deepseek' | 'openai_compatible' | 'generic'
    context_window?: number | string
    stream?: boolean
    extra_params?: Record<string, unknown>
    /** t_fd917460：视觉能力声明（enabled/max_images/max_bytes/provider|base_url+model/api_key_ref） */
    vision?: ConfigVisionBlock
    [key: string]: unknown
  }
  /** t_fd917460：具名 Provider 列表（≤8 项），双 provider 组合的绑定目标；只出现 api_key_ref 引用 */
  providers?: ConfigProviderEntry[]
  /** 工具白/黑名单（各 ≤64 项）与单请求工具上限 0~32；local_exec 本地执行工具
   * （v1.3.5 t_8f643fc8 升级 boolean|object 联合，镜像后端 c69d126 _LOCAL_EXEC_SCHEMA：
   * 旧写法 true/false 仍合法=只表达启用/禁用，每次调用必须人工审批；新写法
   * {enabled, auto_approve}，auto_approve=true 且 enabled 不为 false 时免审批自动执行，
   * 默认 false=每次审批）；http_request v1.2 F2 Agent HTTP
   * 工具（可选对象，缺键=关闭；enabled/allow_write 默认 false，写工具三重闸门） */
  tools?: {
    allowed?: string[]
    denied?: string[]
    max_tools_per_request?: number
    local_exec?: boolean | LocalExecConfig
    http_request?: HttpRequestConfig
    [key: string]: unknown
  }
  /** 通道段：数组（≤16 项）。后端按 Runtime 归属自动下发，模板手填会被资源表覆盖/剔除 */
  channels?: Array<Record<string, unknown>>
  /**
   * [WIRE] Profile 绑定（t_e8b3677c 契约放开）：引用形态 {profile_id} 或 {slug}；
   * 发布时 Console 内联已发布 SOUL/AGENTS/Skills 生成内联形态（只读，含 manifest），
   * 随配置下发生效于对话 system_prompt；回滚配置版本即回滚 profile。
   */
  profile?: ConfigProfileBlock
  /** @deprecated 遗留键：不在后端 RUNTIME_CONFIG_SCHEMA 内（validate 会拒绝） */
  session?: Record<string, unknown>
  /** @deprecated 遗留键：不在后端 RUNTIME_CONFIG_SCHEMA 内（validate 会拒绝） */
  memory?: Record<string, unknown>
  [key: string]: unknown
}

/** [WIRE] body.profile.manifest 条目（Console 发布期生成：kind/path/version/sha256 逐字核验） */
export interface ProfileManifestEntry {
  kind: 'SOUL' | 'AGENTS' | 'SKILL'
  path: string
  version: number
  sha256: string
}

/** [WIRE] body.profile.documents 条目 = manifest + 制品正文（发布期内联，只读） */
export interface ProfileDocument extends ProfileManifestEntry {
  body: string
}

/**
 * [WIRE] body.profile 两形态（镜像 shared/protocols/config_schema.py::_PROFILE_SCHEMA）：
 * 引用形态 profile_id/slug（创建/编辑时写入）；内联形态由 Console 发布时生成。
 */
export interface ConfigProfileBlock {
  profile_id?: string
  slug?: string
  profile_slug?: string
  profile_name?: string
  assembled_sha256?: string
  prompt_chars?: number
  prompt_limit?: number
  manifest?: ProfileManifestEntry[]
  documents?: ProfileDocument[]
  /** [WIRE] 技能组成文件（脚本等）——只参与落盘，不进 system_prompt（v1.1 W2-6 / D3） */
  skill_files?: Array<{ path: string; version: number; sha256: string; body: string }>
}

/** [WIRE] 配置模板（ConfigTemplateOut）：schema_version 为字符串（后端 str） */
export type ConfigTemplate = Omit<S['ConfigTemplateOut'], 'body'> & { body: ConfigBody }

/** [WIRE] 创建模板（ConfigTemplateCreate，DEF-017）：scope_id 默认 ""（global 必须为空） */
export type CreateConfigTemplateRequest = Omit<S['ConfigTemplateCreate'], 'body'> & { body: ConfigBody }

/** [WIRE] 模板部分更新（ConfigTemplatePatch，DEF-017）：null ≡ 未提交；
 * 四字段全空 → 400 EMPTY_PATCH；已发布版本存在时改 scope → 409 TEMPLATE_SCOPE_LOCKED */
export type PatchConfigTemplateRequest = Omit<S['ConfigTemplatePatch'], 'body'> & {
  body?: ConfigBody | null
}

/**
 * [WIRE] 配置版本（ConfigVersionOut）。
 * 2026-11-19 契约新增 etag —— PATCH 乐观并发（If-Match）已就绪（M-05 部分解除降级）。
 */
export type ConfigVersion = Omit<S['ConfigVersionOut'], 'body'> & { body: ConfigBody }

/** [WIRE] 创建版本（ConfigVersionCreate） */
export type CreateConfigVersionRequest = Omit<S['ConfigVersionCreate'], 'body'> & { body: ConfigBody }

/** [WIRE] 更新草稿版本（ConfigVersionPatch，2026-11-19 新增端点） */
export type PatchConfigVersionRequest = S['ConfigVersionPatch']

/**
 * [FE] D10 版本删除保护（409 VERSION_DELETE_PROTECTED）details 窄化。
 * 与后端 config_service.version_delete_blockers 同源：blockers[] 逐条保护原因
 * （code + message + guidance + 引用 ID 清单），guidance 为逐条 guidance 汇总。
 * 已知 code：VERSION_STATUS_PROTECTED / CANARY_ACTIVE / CANARY_HISTORY / RUNTIME_REFERENCED。
 * 契约 ErrorEnvelope.details 为自由 dict，此处按后端实现约定窄化（未知 code 原样透传展示）。
 */
export interface ConfigVersionDeleteBlocker {
  code: string
  message: string
  guidance: string
  /** VERSION_STATUS_PROTECTED：当前生命周期态 */
  status?: string
  /** CANARY_ACTIVE / CANARY_HISTORY：灰度 ID 清单（后端截断 ≤20）与状态集 */
  canary_ids?: string[]
  canary_statuses?: string[]
  canary_count?: number
  /** RUNTIME_REFERENCED：引用该版本的 Runtime ID 清单（后端截断 ≤20）与总数 */
  runtime_ids?: string[]
  runtime_count?: number
}

/** [FE] D10 删除保护 409 details（version_delete_blockers 响应形状） */
export interface ConfigVersionDeleteProtectedDetails {
  version_id?: string
  template_id?: string
  version_no?: number
  status?: string
  blockers?: ConfigVersionDeleteBlocker[]
  guidance?: string[]
}

/** [WIRE] 校验结果（M-06）：ValidationOut {valid, errors:string[]} */
export type ValidateResult = S['ValidationOut']

/** [WIRE] 发布结果（M-06）：PublishOut {version, affected_runtime_ids} */
export type PublishResult = Omit<S['PublishOut'], 'version'> & { version: ConfigVersion }

/** [WIRE] 配置下发请求（ConfigApplyRequest）：if_applied_version 乐观并发 */
export type ConfigApplyRequest = S['ConfigApplyRequest']

/** [WIRE] 配置下发结果（ConfigApplyOut，202 受理 / dry_run 200 预览） */
export type ConfigApplyResult = Omit<S['ConfigApplyOut'], 'warnings'> & {
  warnings?: ConfigCeilingWarning[]
}

/** [WIRE] 配置回滚请求（ConfigRollbackRequest，target 缺省回 last_good） */
export type ConfigRollbackRequest = S['ConfigRollbackRequest']

/** [WIRE] 配置回滚结果（ConfigRollbackOut） */
export type ConfigRollbackResult = Omit<S['ConfigRollbackOut'], 'warnings'> & {
  warnings?: ConfigCeilingWarning[]
}

/**
 * [WIRE] R6-P3-3 存量越界告警（config_service.py::mode_ceiling_warnings）：
 * apply/rollback 响应 warnings[] —— 已发布版本不回溯改 body，超运行期硬上限的预算
 * 在响应里显式告警并给出纠正命令（scripts/clamp_version_budgets.py --apply）。
 */
export interface ConfigCeilingWarning {
  code: 'MODE_CEILING_EXCEEDED'
  field: string
  mode: string
  value: number
  limit: number
  message: string
  fix: string
}

/** [WIRE] 差异输出（DiffOut）：GET /config-versions/diff 与 /runtimes/{id}/config:diff 共用 */
export type RuntimeConfigDiff = S['DiffOut']

/** [FE] 发布对话框模型（前端组合 validate + apply dry_run 结果） */
export interface PublishRequest {
  config_version_id: string
  deployment_strategy?: DeploymentStrategy
  if_applied_version?: number | null
  dry_run?: boolean
}

/** [FE] 发布前差异预览：走 :apply dry_run=true（无独立 :preview 端点，M-05 缺口） */
export interface ConfigPreview {
  change_type?: ChangeType
  changed_paths?: string[]
  field_diffs?: Array<{ path: string; desired: unknown; applied: unknown }>
  affected_runtimes?: Array<{ id: string; name: string; status: string }>
  warnings?: string[]
  [key: string]: unknown
}

/** [FE] 三级继承层展示模型（EffectiveConfigOut.layers 为自由 dict[]，按约定窄化） */
export interface ConfigLayer {
  scope_type: ConfigScopeType
  scope_id: string
  version_id: string | null
  version_no: number | null
  name: string
}
/** 兼容别名（旧视图引用名） */
export type EffectiveConfigEntry = ConfigLayer

/** [WIRE] 三级继承有效配置（EffectiveConfigOut） */
export type EffectiveConfig = Omit<S['EffectiveConfigOut'], 'layers'> & { layers: ConfigLayer[] }

/** [WIRE] 配置对账（ConfigReconcileOut） */
export type ConfigReconcile = S['ConfigReconcileOut']

/** [WIRE] 漂移纠正请求（DriftCorrectionRequest） */
export type DriftCorrectionRequest = S['DriftCorrectionRequest']

/** [WIRE] 配置导入请求（ConfigImportRequest） */
export type ConfigImportRequest = S['ConfigImportRequest']

/** [WIRE] 指标清理请求（MetricsPurgeRequest） */
export type MetricsPurgeRequest = S['MetricsPurgeRequest']

/** [WIRE] Runtime 状态快照（RuntimeStateOut） */
export type RuntimeState = Omit<S['RuntimeStateOut'], 'reconcile'> & {
  reconcile?: ConfigReconcile | null
}

/** [FE] 配置来源展示（三级继承 UI 用） */
export type ConfigSource = 'global' | 'runtime_group' | 'runtime' | 'effective'

// ---------------------------------------------------------------------------
// 远程操作 Job（§5.3、§7.6）[WIRE] OperationOut / OperationDetailOut
// ---------------------------------------------------------------------------

export type OperationType =
  | 'config_apply'
  | 'config_rollback'
  | 'restart'
  | 'start'
  | 'stop'
  | 'recreate'
  | 'upgrade'
  | 'rollback'
  | 'provision'
  | 'deprovision'

export type OperationStatus =
  | 'queued'
  | 'accepted'
  | 'running'
  | 'succeeded'
  | 'failed'
  | 'timed_out'
  | 'cancelled'
  | 'unknown'
  | 'reconcile_required'

/** [WIRE] 操作事件（OperationEventOut） */
export type OperationEvent = S['OperationEventOut']

/** [FE] 操作参数（params 为自由 dict，后端按 operation_type 白名单校验） */
export interface OperationParams {
  grace_period_seconds?: number
  target_image?: string
  backup_id?: string
  reason?: string
  require_healthy_after?: boolean
  skip_backup?: boolean
  [key: string]: unknown
}

/**
 * [WIRE] 操作（OperationDetailOut = OperationOut + params/result/events）。
 * 列表端点 GET /operations（2026-11-19 新增）返回 OperationOut（无扩展字段）。
 */
export type Operation = Omit<S['OperationDetailOut'], 'params' | 'result' | 'events'> & {
  params?: OperationParams
  result?: Record<string, unknown> | null
  events?: OperationEvent[]
}

/** [WIRE] 操作查询（GET /operations 实际支持 runtime_id/status/operation_type/page/page_size） */
export interface OperationQuery extends PageQuery {
  runtime_id?: string
  status?: OperationStatus
  operation_type?: OperationType
}

/** [WIRE] 创建操作（OperationCreate，B-04）：operation_type + params */
export type CreateOperationRequest = Omit<S['OperationCreate'], 'params'> & {
  params?: OperationParams
}

// ---------------------------------------------------------------------------
// v1.2 F1 provisioning（D5 两步：POST /runtimes 登记 + :provision 建容器）
// [WIRE] ProvisionCreate / DeprovisionCreate（extra=allow：未知键由服务层
// 映射 400 PROVISION_PARAMS_INVALID / DEPROVISION_PARAMS_INVALID，非 422）
// ---------------------------------------------------------------------------

/** [WIRE] 自动 provisioning 请求（ProvisionCreate）：image 缺省用部署默认镜像
 * （D14 预构建模型，image_pull_policy 默认 Never）；timeout_seconds 1..600。 */
export type ProvisionCreate = S['ProvisionCreate']

/** [WIRE] 容器清理请求（DeprovisionCreate）：D8 卷默认保留（remove_volumes
 * 缺省 false）；显式 true + volume_names 才删卷，且必须二次确认凭据。
 * 后端 schema 为 Any+extra=allow（openapi 导出 unknown）；FE 按服务层语义
 * （parse_intent：bool / list[str]）收窄类型，未知键仍由服务层映射 400。 */
export interface DeprovisionCreate {
  idempotency_key?: string | null
  remove_volumes?: boolean
  volume_names?: string[]
  [key: string]: unknown
}

/** [FE] 失败人工出口（Operation.result.manual_fallback，设计 §4.7/§7）：
 * 旧 Node/无 Node 时 NODE_PROVISION_UNSUPPORTED 的结构化回退指引。
 * command 仅 deprovision 有（teardown 命令）；provision 走 endpoint 签发部署命令。 */
export interface ManualFallback {
  code: string
  operation_type: 'provision' | 'deprovision' | string
  endpoint: string
  message: string
  command: string
}

// ---------------------------------------------------------------------------
// 测试中心（§5.4）[WIRE] TestOut / TestCreate
// ---------------------------------------------------------------------------

export type TestLevel = 'health' | 'provider' | 'mcp' | 'agent_e2e' | 'release_smoke'
export type TestStatus = 'queued' | 'running' | 'succeeded' | 'failed' | 'timed_out' | 'cancelled'
/** 后端仅支持 read_only / mock_write_tools（deny_write 未实现） */
export type ToolPolicy = 'read_only' | 'mock_write_tools'
/** [WIRE] FA-03 普通 L4 执行口径；省略时保持旧客户端行为。 */
export type ExecutionProfile = 'runtime_equivalent' | 'explicit'

/** [WIRE] 创建测试（TestCreate，B-10：客户端必须携带 Idempotency-Key） */
export type CreateTestRequest = S['TestCreate']

/** [FE] 测试指标（镜像后端 test_service.apply_result 实际写入键：
 *  stage/model_calls/tool_rounds/ttft_ms/ttfv_ms/total_ms/recovery_calls/
 *  prompt_tokens/completion_tokens/level/test_session_id） */
export interface TestMetrics {
  stage?: string
  model_calls?: number | null
  tool_rounds?: number | null
  ttft_ms?: number | null
  ttfv_ms?: number | null
  total_ms?: number | null
  recovery_calls?: number | null
  prompt_tokens?: number | null
  completion_tokens?: number | null
  level?: string
  test_session_id?: string | null
  [key: string]: unknown
}

/** [WIRE] FA-05 业务进度取值（镜像后端 runtime/task_result.py TASK_STATUSES）。
 *  后端对未知枚举原样透传、不重分类（fa05 MINOR-3），故联合保留 string。 */
export type TaskStatus = 'success' | 'partial' | 'failed' | 'pending_approval' | 'unknown'
/** [WIRE] FA-05 判定依据（镜像 EVALUATION_BASES；无可靠判据时为 unverified） */
export type EvaluationBasis = 'assertion' | 'tool_evidence' | 'unverified'

/** [FE] FA-05 业务结果字段（契约里落在 result JSONB 泛型内，此处补显式类型）。
 *  - 旧记录/等价 L4 缺这些键时，后端 serialize() 以 business_result_view 投影
 *    unknown / not_evaluated / unverified / [] 兜底（console/services/test_service.py）；
 *  - technical_passed 是 L4 原有技术判据，与业务 passed 分离（规格 §4.2）。 */
export interface TestBusinessResult {
  task_status?: TaskStatus | string | null
  /** 受控原因码（missing_required_result / answer_mismatch / no_business_assertion …） */
  task_reason?: string | null
  evaluation_basis?: EvaluationBasis | string | null
  /** 未完成的必要步骤（工具名），空数组表示无缺失 */
  missing_steps?: string[] | null
  /** 技术判据（L4 原有判据），业务断言绑定后 passed = technical_passed ∧ 业务成功 */
  technical_passed?: boolean | null
  /** 每次模型请求的原始结束原因（stop / tool_calls / length / 空=未收到结束帧） */
  model_finish_reason?: string | null
}

/** [FE] FA-03 有效预算（runtime/test_executor.py::_resolved_budget） */
export interface EffectiveBudget {
  max_model_calls?: number | null
  max_tool_rounds?: number | null
  max_recovery_calls?: number | null
  [key: string]: unknown
}

/** [FE] FA-03 差异条目（requested vs effective/visible + differs 标记） */
export interface DifferenceEntry {
  requested?: unknown
  effective?: unknown
  visible?: unknown
  differs?: boolean
  fallback_reason?: string | null
  [key: string]: unknown
}

/** [FE] FA-03 实际执行与请求差异（runtime/test_executor.py::_execution_differences） */
export interface ExecutionDifferences {
  mode?: DifferenceEntry
  tools?: DifferenceEntry
  budget?: DifferenceEntry
  profile?: DifferenceEntry
  engine?: DifferenceEntry
  /** mode_from_config / tools_filtered / budget_clamped / zero_tools_model_only … */
  flags?: string[]
  [key: string]: unknown
}

/** [FE] FA-03 实际 Profile 摘要（runtime/equivalent_l4.py::_profile_summary，脱敏：
 *  只含 id/版本/摘要与提示词长度，不含 Profile 正文） */
export interface ProfileSummary {
  profile_id?: string | null
  version?: string | number | null
  digest?: string | null
  prompt_hash?: string | null
  prompt_chars?: number | null
  prompt_tokens?: number | null
  sha256?: string | null
  chars?: number | null
  tokens?: number | null
  [key: string]: unknown
}

/** [FE] 测试结果（镜像后端 apply_result 实际写入键；errors 为 string[]。
 *  后端不返回 trace/checks/tools/final_answer/baseline_diff —— UI 显式降级，M-08） */
export interface TestResult extends TestBusinessResult {
  passed?: boolean | null
  finish_reason?: string | null
  state?: string | null
  stop_reason?: string | null
  errors?: string[]
  engine?: string | null
  summary?: string
  test_session_id?: string | null
  /** FA-03：实际执行口径；旧记录可能缺失。 */
  execution_profile?: ExecutionProfile | null
  /** preset=fixed fixture，runtime=真实 Provider 调用。 */
  model_source?: 'fixture' | 'runtime' | null
  /** 实际 Profile/配置/工具/预算与请求差异，均为脱敏摘要。 */
  profile?: ProfileSummary | null
  config_snapshot?: Record<string, unknown> | null
  tool_catalog?: Record<string, unknown> | null
  visible_tools?: string[] | null
  effective_budget?: EffectiveBudget | null
  differences?: ExecutionDifferences | null
  zero_tool_reason?: string | null
  display_note?: string | null
  conversation?: Record<string, unknown> | null
  /** save_transcript opt-in 时的脱敏摘要 */
  transcript?: unknown
  [key: string]: unknown
}

/** [WIRE] 测试运行（TestOut）：request/metrics/result 契约中可选，消费方须兜底 */
export type TestRun = Omit<S['TestOut'], 'request' | 'metrics' | 'result'> & {
  request?: Record<string, unknown>
  metrics?: TestMetrics
  result?: TestResult | null
}

/**
 * [FE] 测试列表过滤模型。后端 GET /runtimes/{id}/tests 仅支持 page/page_size，
 * level/status 为前端本地过滤。全局 GET /tests 不存在（M-08 缺口）。
 */
export interface TestQuery extends PageQuery {
  level?: TestLevel
  status?: TestStatus
}

// ---------------------------------------------------------------------------
// 指标 / 日志（§10.1、UI-16）[WIRE] MetricOut / RuntimeLogOut
// ---------------------------------------------------------------------------

/** [WIRE] 指标桶（MetricOut）：无 id/created_at */
export type MetricSample = S['MetricOut']

export type LogLevel = 'debug' | 'info' | 'warn' | 'error'

/**
 * [WIRE] 日志条目（RuntimeLogOut，2026-11-19 新增端点 GET /runtimes/{id}/logs）。
 * 字段：ts/level/message/runtime_id + source(默认 audit)/operation_id。
 */
export type LogEntry = S['RuntimeLogOut']

/** [WIRE] 日志查询（后端实际参数：limit/before/level，无分页/keyword） */
export interface LogQuery {
  limit?: number
  before?: string | null
  level?: LogLevel
}

/** [FE] 日志页响应（apiList 归一化后的 Page<LogEntry>） */
export type LogsResponse = Page<LogEntry>

/** [FE] 指标页响应（apiList 归一化后的 Page<MetricSample>） */
export type MetricsResponse = Page<MetricSample>

// ---------------------------------------------------------------------------
// 审计 / 备份（SEC-005/009、UI-18）[WIRE] AuditEventOut / BackupOut
// ---------------------------------------------------------------------------

export type AuditOutcome = 'allowed' | 'denied' | 'success' | 'failure'

/**
 * [WIRE] 审计事件（AuditEventOut）：actor_id/actor_type/action/target_type/target_id/
 * outcome/ip_address/request_id 必有；actor_name/detail/before_sha256/after_sha256/
 * prev_chain_hash/chain_hash 为可选。无 target_name（用 target_id）。
 * before/after 哈希对比视图按可选字段兜底（M-12）。
 */
export type AuditEvent = S['AuditEventOut']

/** [WIRE] 审计查询（后端 ops.py list_audit_events 实际参数；v1.2 W1-4 起支持
 * actor_id/runtime_id/target_type/target_id/start/end —— HTTP 工具审计按
 * action=tool.http_request + runtime_id + target_id(工具名) + 时间范围过滤）。
 * start/end 为 RFC3339 文本（后端归一化到微秒边界：start 补 .000000、end 补 .999999）。 */
export interface AuditQuery extends PageQuery {
  action?: string
  outcome?: AuditOutcome
  actor_id?: string
  runtime_id?: string
  target_type?: string
  target_id?: string
  start?: string
  end?: string
}

export type BackupStatus = 'running' | 'succeeded' | 'failed'

/** [WIRE] 备份（BackupOut）：started_at（非 created_at） */
export type Backup = S['BackupOut']

// ---------------------------------------------------------------------------
// UI-12 Runner 策略（M-09 缺口已补齐）[WIRE] /api/v1/runner-policy 族
// 策略 = 配置 body 的 runner 段（单一事实源），复用三级继承与 validate+publish 管线。
// openapi 嵌套对象为自由 dict，按约定窄化；形状逐字镜像
// console/services/runner_policy_service.py（2026-11-24，86 paths 契约）。
// ---------------------------------------------------------------------------

/** [WIRE] §6.4 五个可编辑策略字段（effective / global_default / 草稿 runner 段） */
export interface RunnerPolicyFields {
  mode: RunnerMode
  max_model_calls: number
  max_tool_rounds: number
  max_visible_tools: number
  timeout_seconds: number
}

/** [WIRE] 逐字段来源层（sources 值 / overrides 元素）；builtin=无已发布配置时的内置默认。
 * overrides 元素额外带 field 键（标明是哪个策略字段的覆盖）。 */
export interface RunnerPolicySource {
  field?: string
  scope_type: ConfigScopeType | 'builtin'
  scope_id: string
  name: string
  version_id: string | null
  version_no: number | null
}

/** [WIRE] §6.4 范围 + 组织上限 + 各模式硬上限（limits） */
export interface RunnerPolicyLimits {
  modes: RunnerMode[]
  org_max_model_calls: number
  mode_limits: Record<RunnerMode, { max_model_calls: number; max_tool_rounds: number; max_recovery_calls: number }>
  max_model_calls: { min: number; max: number }
  max_tool_rounds: { min: number; max: number }
  max_visible_tools: { min: number; max: number }
  timeout_seconds: { min: number; max: number }
}

/** [WIRE] §4.2 建议起始预设（presets 元素；policy 按字段覆盖，可含 §6.4 之外字段） */
export interface RunnerPolicyPreset {
  name: string
  label: string
  description: string
  policy: Partial<RunnerPolicyFields> & Record<string, unknown>
}

/** [WIRE] 草稿/已发布版本摘要（draft_version / published_version） */
export interface RunnerPolicyVersionBrief {
  version_id: string
  template_id: string
  version_no: number
  status: ConfigVersionStatus
  etag: string
  change_summary: string
  created_by: string | null
  created_at: string
  published_at: string | null
}

/** [WIRE] GET /runner-policy 响应（RunnerPolicyOut 窄化）：只读，不懒创建模板 */
export interface RunnerPolicy {
  runtime_id: string
  effective: RunnerPolicyFields
  global_default: RunnerPolicyFields
  sources: Record<string, RunnerPolicySource>
  overrides: RunnerPolicySource[]
  layers: ConfigLayer[]
  limits: RunnerPolicyLimits
  presets: RunnerPolicyPreset[]
  policy_template_id: string | null
  draft_version: RunnerPolicyVersionBrief | null
  published_version: RunnerPolicyVersionBrief | null
}

/** [WIRE] PUT /runner-policy 请求（RunnerPolicyUpdate）：部分更新，extra=forbid */
export type RunnerPolicyUpdate = S['RunnerPolicyUpdate']

/** [WIRE] PUT 响应（RunnerPolicyDraftOut 窄化）：草稿未生效，effective_runner 仍为当前生效值 */
export interface RunnerPolicyDraft {
  runtime_id: string
  template_id: string
  version_id: string
  version_no: number
  status: ConfigVersionStatus
  etag: string
  body: ConfigBody
  runner: RunnerPolicyFields
  effective_runner: RunnerPolicyFields
  changed_paths: string[]
  template_created: boolean
  reused_draft: boolean
  unchanged: boolean
  created_by: string | null
  created_at: string
}

/** [WIRE] POST /runner-policy/publish 响应（RunnerPolicyPublishOut 窄化） */
export interface RunnerPolicyPublishResult {
  version: ConfigVersion
  affected_runtime_ids: string[]
  runtime_id: string | null
  effective_runner: RunnerPolicyFields | null
}

/** [WIRE] POST /runner-policy/test 请求（RunnerPolicyTestRequest）；需 Idempotency-Key 头 */
export type RunnerPolicyTestRequest = S['RunnerPolicyTestRequest']

/** [WIRE] POST /runner-policy/test 响应（202；幂等重放 200）：隔离会话 Job + 实际候选策略 */
export interface RunnerPolicyTestResult {
  test: TestRun
  policy: RunnerPolicyFields
  policy_source: string
  timeout_seconds: number
}

/** [WIRE] RUNNER_POLICY_INVALID 的 details.issues 元素（field/code/message） */
export interface RunnerPolicyIssue {
  field: string
  code: string
  message: string
}

// ---------------------------------------------------------------------------
// [FE] 总览聚合（B-08：后端无 /overview，前端 Promise.allSettled 组合真实端点）
// ---------------------------------------------------------------------------

export interface ComponentHealth {
  name: string
  status: 'ok' | 'degraded' | 'unavailable'
  detail?: string
}

export interface OverviewData {
  runtimes: { total: number; by_status: Partial<Record<DeviceStatus, number>> }
  nodes: { total: number; online: number }
  operations: { running: number; queued: number; failed_recent: number }
  groups: RuntimeGroup[]
  /** 聚合失败的子请求（显式降级展示，禁止假数据） */
  degraded: string[]
}

// ---------------------------------------------------------------------------
// SEC-007 高风险操作二次确认凭据（契约 Confirmation* schema，后端 b6d7cf3）
// 三段式：POST /confirmations 发起 → POST /confirmations/{id}/confirm 确认
//        → 原请求附 X-Confirmation-Id / X-Confirm-Token 执行。
// ---------------------------------------------------------------------------

/** 受闸门保护的 7 类动作（ConfirmationCreate.action 枚举） */
export type ConfirmationAction = S['ConfirmationCreate']['action']
export type ConfirmationTargetType = S['ConfirmationCreate']['target_type']
/** 凭据生命周期（后端 confirmation_service 状态机） */
export type ConfirmationStatus = 'pending' | 'confirmed' | 'consumed' | 'expired' | 'cancelled'
/** 确认方式：token=发起人本人持 token 确认；approver=另一位管理员无 token 审批 */
export type ConfirmMethod = 'token' | 'approver' | ''

export type ConfirmationCreate = S['ConfirmationCreate']
/** 创建响应：**唯一**回显 confirm_token 的地方（一次性敏感值，禁止落日志/持久化） */
export type ConfirmationCreated = S['ConfirmationCreatedOut']
/** 可回读视图（不含 token） */
export type Confirmation = S['ConfirmationOut']

/** 执行原请求时附加的确认凭据（client 转成两个 header） */
export interface ConfirmationCredential {
  confirmationId: string
  confirmToken: string
}

/** 审计 detail.confirmation 确认链摘要（后端 audit_detail() 逐字镜像） */
export interface AuditConfirmationDetail {
  confirmation_id: string
  confirmed_by: string | null
  confirm_method: string
  intent_sha256: string
}

// ---------------------------------------------------------------------------
// [FE] WebSocket 事件信封（管理端事件流；真实通道未就绪时前端以轮询兜底，M-15）
// ---------------------------------------------------------------------------

export interface WsEvent {
  type: 'operation_progress' | 'test_progress' | 'runtime_status' | 'hello'
  entity_id: string
  payload: Record<string, unknown>
  sent_at: string
}

// ===========================================================================
// Skill 资源（v1.1 W2-5，设计 02_skill_model.md；契约 108 paths/144 ops @247b6eff）
// 权限口径：读 profiles:read / 写 profiles:write（v1.1 不新增权限码）。
// ===========================================================================

export type SkillStatus = 'active' | 'deprecated' | 'archived'
export type SkillVersionStatus = 'draft' | 'published' | 'revoked'
export type SkillRiskLevel = 'read_only' | 'business_write' | 'privileged'
export type SkillVersionMode = 'latest' | 'pinned'
export type SkillVersionPolicy = 'pinned' | 'follow_published'
export type SkillContentKind = 'doc' | 'script' | 'asset'

export type Skill = S['SkillOut']
export type SkillCreate = S['SkillCreate']
export type SkillPatch = S['SkillPatch']
export type SkillReference = S['SkillReferenceOut']
export type SkillVersion = S['SkillVersionOut']
export type SkillVersionCreate = S['SkillVersionCreate']
export type SkillFile = S['SkillFileOut']
export type SkillFileWrite = S['SkillFileWrite']
/**
 * [FE] include_body=true 时后端 file_payload 追加 body（SKILL.md/脚本正文）。
 * 契约 SkillFileOut 不含 body（条件字段），此处以前端扩展类型承载，供编辑/Diff 读取。
 */
export type SkillFileWithBody = SkillFile & { body?: string | null }
export type SkillVersionWithBody = Omit<SkillVersion, 'files'> & {
  files?: SkillFileWithBody[]
}
export type SkillUsage = S['SkillUsageOut']
export type SkillUsageProfile = S['SkillUsageProfileOut']
export type SkillUsageConfigVersion = S['SkillUsageConfigVersionOut']
export type SkillUsageRuntime = S['SkillUsageRuntimeOut']
export type SkillDependencies = S['SkillDependenciesOut']
export type SkillDependency = S['SkillDependencyOut']
export type SkillDependencyIn = S['SkillDependencyIn']
export type SkillDependenciesPut = S['SkillDependenciesPut']
export type SkillResolutionError = S['SkillResolutionErrorOut']
export type ProfileSkillMountIn = S['ProfileSkillMountIn']
export type ProfileSkillMount = S['ProfileSkillMountOut']
export type ProfileSkills = S['ProfileSkillsOut']
export type ProfileSkillsPut = S['ProfileSkillsPut']
export type ProfileSkillsWriteResult = S['ProfileSkillsWriteOut']
