/**
 * FlashAgent Console API 契约类型。
 *
 * 权威来源：docs/contracts/openapi.json（后端实际实现，69 paths）+
 * backend console/api/schemas.py 的响应/请求模型。本文件逐字段镜像后端，
 * 不再保留前端自造的 [EXT] 扩展字段；后端未实现的能力以「显式降级」处理
 * （见各模块 UNAVAILABLE 守卫与 docs/fix_report_frontend_r1.md 缺口清单）。
 *
 * 机器可读契约护栏：src/api/contract.ts 以 openapi.d.ts 校验路径/方法漂移。
 */

// ---------------------------------------------------------------------------
// 通用信封（§7.2）—— 与后端 responses.ok()/page() 完全一致
// ---------------------------------------------------------------------------

/** 成功信封（data 内层） */
export interface ApiEnvelope<T> {
  data: T
  request_id: string
}

/**
 * 分页信封：total/page/page_size 与 data 平铺在同一层（后端 page()），
 * 不是 {data:{items,...}}。apiList 负责解包为前端统一的 Page<T>。
 */
export interface PageEnvelope<T> {
  data: T[]
  request_id: string
  total: number
  page: number
  page_size: number
}

/** 前端统一分页视图（由 PageEnvelope 归一化而来） */
export interface Page<T> {
  items: T[]
  total: number
  page: number
  page_size: number
}

/** 错误体 */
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

/** 分页查询参数 */
export interface PageQuery {
  page?: number
  page_size?: number
}

// ---------------------------------------------------------------------------
// 用户 / 角色 / 授权（§3.1）—— 镜像 MeOut / UserOut / GrantOut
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

/** 角色授权绑定（GrantOut） */
export interface Grant {
  role: RoleCode
  scope_type: ScopeType
  /** global 时为空字符串 */
  scope_id: string
}

/** 用户列表/详情（UserOut）—— 不含 roles/grants/permissions */
export interface User {
  id: string
  username: string
  display_name: string
  status: UserStatus
  last_login_at: string | null
  created_at: string
  updated_at: string
}

/** 当前会话用户（MeOut）—— 扁平结构，roles 为角色码数组，permissions 为服务端展开 */
export interface AuthMe {
  id: string
  username: string
  display_name: string
  status: UserStatus
  roles: RoleCode[]
  grants: Grant[]
  /** 服务端展开的权限码列表（前端用于菜单/按钮展示，服务端仍是权威） */
  permissions: string[]
}

export interface LoginRequest {
  username: string
  password: string
}

/** 登录响应（LoginOut）：user 为 MeOut，CSRF token 随响应下发并经 Cookie 双提交 */
export interface LoginResult {
  user: AuthMe
  csrf_token: string
  /** 会话过期时间（RFC3339 UTC） */
  expires_at: string
}

/** 创建用户（UserCreate）：roles 为角色码数组 + 作用域 */
export interface CreateUserRequest {
  username: string
  password: string
  display_name?: string
  roles: RoleCode[]
  scope_type?: ScopeType
  scope_id?: string
}

/** 更新用户（UserPatch）：重置密码用 password 字段；不含 roles */
export interface PatchUserRequest {
  display_name?: string
  status?: UserStatus
  /** 重置密码（单向提交，不回显） */
  password?: string
}

// ---------------------------------------------------------------------------
// Node / Runtime（§5.1、§7.6）—— 镜像 NodeOut / RuntimeOut
// ---------------------------------------------------------------------------

export type DeviceStatus = 'pending' | 'online' | 'degraded' | 'offline' | 'revoked'

/** Node（NodeOut）—— 后端不上报 capacity/containers/capabilities，前端不展示 */
export interface NodeInfo {
  id: string
  name: string
  host_label: string
  status: DeviceStatus
  version: string
  protocol_version: string
  last_seen_at: string | null
  created_at: string
  updated_at: string
}

export interface CreateNodeRequest {
  name: string
  host_label: string
}

/** Runtime（RuntimeOut）—— 无 group_ids/tags/components/in_flight_tasks/node_name */
export interface RuntimeInfo {
  id: string
  node_id: string | null
  name: string
  status: DeviceStatus
  runtime_version: string
  protocol_version: string
  desired_version_id: string | null
  applied_version_id: string | null
  last_good_version_id: string | null
  last_seen_at: string | null
  created_at: string
  updated_at: string
}

export interface RuntimeQuery extends PageQuery {
  status?: DeviceStatus
  node_id?: string
  keyword?: string
}

export interface CreateRuntimeRequest {
  name: string
  node_id?: string
}

/** 一次性注册凭证（EnrollmentOut）：仅创建响应中出现一次（CM-001） */
export interface EnrollmentCreated {
  token_id: string
  enrollment_token: string
  expires_at: string
  device_type: 'runtime' | 'node'
  target_id: string
}

/** Runtime 分组（RuntimeGroupOut） */
export interface RuntimeGroup {
  id: string
  name: string
  description: string
  created_at: string
  updated_at: string
}

export interface CreateRuntimeGroupRequest {
  name: string
  description?: string
}

// ---------------------------------------------------------------------------
// Provider / 模型预设（§4.3）—— 镜像 ProviderPresetOut
// ---------------------------------------------------------------------------

export type ProviderKind = 'openai_compatible' | 'custom_adapter'

/** Provider 预设（ProviderPresetOut）：options/capabilities 为自由 dict */
export interface ProviderPreset {
  id: string
  name: string
  base_url: string
  model_id: string
  provider_kind: ProviderKind
  vendor: string
  options: Record<string, unknown>
  capabilities: Record<string, unknown>
  secret_ref_id: string | null
  secret_configured: boolean
  created_at: string
  updated_at: string
}

export interface ProviderPresetInput {
  name: string
  base_url: string
  model_id: string
  provider_kind?: ProviderKind
  options?: Record<string, unknown>
  secret_ref_id?: string | null
}

/**
 * [NOT_IMPLEMENTED] 连接验证端点后端未实现（M-05）。保留类型仅供降级 UI 展示，
 * API 层调用会抛出 UNAVAILABLE，禁止用 mock 假装该能力。
 */
export interface ConnectionTestResult {
  ok: boolean
  latency_ms: number
  message: string
}

// ---------------------------------------------------------------------------
// Agent Profile / Artifact（§4.5、UI-08）—— 镜像 ProfileOut / ArtifactOut
// ---------------------------------------------------------------------------

export type ArtifactKind = 'SOUL' | 'AGENTS' | 'SKILL' | 'USER' | 'MEMORY' | 'OTHER'

export interface Profile {
  id: string
  name: string
  slug: string
  description: string
  created_by: string | null
  created_at: string
  updated_at: string
}

/** Artifact（ArtifactOut）：无 status/base_version 概念，发布走 :publish 端点（未实现） */
export interface ProfileArtifact {
  id: string
  profile_id: string
  kind: ArtifactKind
  path: string
  version: number
  sha256: string
  body: string
  created_by: string | null
  created_at: string
}

export interface CreateProfileRequest {
  name: string
  slug: string
  description?: string
}

export interface CreateArtifactRequest {
  kind: ArtifactKind
  path?: string
  body: string
}

// ---------------------------------------------------------------------------
// MCP（§4.4、UI-09）—— 镜像 McpServerOut
// ---------------------------------------------------------------------------

/** stdio 在 V1 不交付（后端 Schema 层显式禁用），前端仅提供 http/sse */
export type McpTransport = 'http' | 'sse'
export type RiskLevel = 'read_only' | 'business_write' | 'privileged'

export interface McpTool {
  name: string
  description?: string
  risk_level?: RiskLevel
  input_schema?: Record<string, unknown>
  [key: string]: unknown
}

/** MCP 服务（McpServerOut）：settings 为自由 dict，无 connection_status/etag */
export interface McpServer {
  id: string
  name: string
  transport: McpTransport
  endpoint: string | null
  risk_level: RiskLevel
  settings: Record<string, unknown>
  allowed_tools: string[]
  tools: McpTool[]
  tool_cache_version: number
  tool_cache_discovered_at: string | null
  secret_ref_id: string | null
  secret_configured: boolean
  created_at: string
  updated_at: string
}

export interface McpServerInput {
  name: string
  transport: McpTransport
  endpoint?: string | null
  settings?: Record<string, unknown>
  risk_level?: RiskLevel
  secret_ref_id?: string | null
}

export interface McpServerPatch extends Partial<McpServerInput> {
  clear_tool_cache?: boolean
}

/** [NOT_IMPLEMENTED] 工具级测试端点后端未实现（M-05）。 */
export interface McpToolTestResult {
  ok: boolean
  tool_name: string
  message: string
}

// ---------------------------------------------------------------------------
// Channel（§4.6、UI-10）—— 镜像 ChannelOut
// ---------------------------------------------------------------------------

export type ChannelType = 'wecom' | 'web' | 'cli' | 'other'

/** Channel（ChannelOut）：settings 为自由 dict，无 connection_status/etag */
export interface Channel {
  id: string
  name: string
  channel_type: ChannelType
  settings: Record<string, unknown>
  secret_ref_id: string | null
  secret_configured: boolean
  created_at: string
  updated_at: string
}

export interface ChannelInput {
  name: string
  channel_type: ChannelType
  settings?: Record<string, unknown>
  secret_ref_id?: string | null
}

// ---------------------------------------------------------------------------
// Secret（SEC-004）—— 镜像 SecretOut / SecretBindingOut
// ---------------------------------------------------------------------------

/** 密钥元数据（SecretOut）：configured 表示是否已配置；reveal 时 value 才出现 */
export interface SecretMeta {
  id: string
  name: string
  algorithm: string
  key_version: number
  fingerprint: string
  configured: boolean
  created_at: string
  updated_at: string
  rotated_at: string | null
  /** 仅 :reveal 响应携带明文（审计记录），列表/详情绝不返回 */
  value?: string
}

/** 密钥绑定（SecretBindingOut） */
export interface SecretBinding {
  id: string
  secret_id: string
  resource_type: string
  resource_id: string
  purpose: string
  created_at: string
}

/** 创建密钥（SecretCreate）：字段为 value */
export interface CreateSecretRequest {
  name: string
  value: string
}

/** 轮换密钥（SecretRotate）：字段为 value */
export interface RotateSecretRequest {
  value: string
}

export interface CreateSecretBindingRequest {
  secret_id: string
  resource_type: string
  resource_id: string
  purpose: string
}

// ---------------------------------------------------------------------------
// 配置中心（§5.2、§7.6）—— 镜像 ConfigTemplateOut / ConfigVersionOut
// ---------------------------------------------------------------------------

export type ConfigScopeType = 'global' | 'runtime_group' | 'runtime'
export type ConfigVersionStatus = 'draft' | 'published'
export type ApplyStatus = 'not_applied' | 'applying' | 'applied' | 'failed'
export type RunnerMode = 'direct' | 'fast_tool' | 'complex'
export type ChangeType = 'hot_reload' | 'component_restart' | 'container_recreate'
export type ReconcileStatus = 'in_sync' | 'pending' | 'applying' | 'drift' | 'failed' | 'unknown'

/**
 * 配置快照 body。后端以 dict[str,Any] 存储并由 config_service 校验，
 * 前端按 §7 约定建模各策略段；未知段以索引签名透传。
 */
export interface ConfigBody {
  schema_version: number
  runner?: Record<string, unknown>
  provider?: Record<string, unknown>
  profile?: Record<string, unknown>
  mcp?: Record<string, unknown>
  channels?: Record<string, unknown>
  session?: Record<string, unknown>
  memory?: Record<string, unknown>
  context_budget?: Record<string, unknown>
  logging?: Record<string, unknown>
  container?: Record<string, unknown>
  [key: string]: unknown
}

/** 配置模板（ConfigTemplateOut） */
export interface ConfigTemplate {
  id: string
  name: string
  scope_type: ConfigScopeType
  scope_id: string
  schema_version: number
  body: ConfigBody
  created_by: string | null
  created_at: string
  updated_at: string
}

/** 配置版本（ConfigVersionOut）：无 etag、scope 字段、template_name */
export interface ConfigVersion {
  id: string
  template_id: string
  version_no: number
  status: ConfigVersionStatus
  schema_version: number
  body_sha256: string
  change_summary: string
  created_by: string | null
  created_at: string
  published_at: string | null
  apply_status: ApplyStatus
  applied_at: string | null
  rolled_back_at: string | null
  body: ConfigBody
}

export interface CreateConfigVersionRequest {
  template_id: string
  body: ConfigBody
  change_summary: string
}

/** 校验结果（config_service.validate） */
export interface ValidateResult {
  ok: boolean
  errors: Array<{ path: string; message: string }>
  warnings: Array<{ path: string; message: string }>
  change_type?: ChangeType
  changed_paths?: string[]
  [key: string]: unknown
}

/** 下发（ConfigApplyIn） */
export interface ConfigApplyRequest {
  config_version_id: string
  require_ready?: boolean
}

/** 回滚（ConfigRollbackIn） */
export interface ConfigRollbackRequest {
  target_version_id: string
  reason: string
}

/** 分组发布（GroupPublishIn） */
export interface GroupPublishRequest {
  config_version_id: string
  require_ready?: boolean
}

/** 金丝雀发布（GroupCanaryIn） */
export interface GroupCanaryRequest {
  config_version_id: string
  pilot_runtime_id?: string
}

export interface ConfigFieldDiff {
  path: string
  desired: unknown
  applied: unknown
}

/** GET /runtimes/{id}/config:diff（config_service.diff） */
export interface RuntimeConfigDiff {
  runtime_id: string
  desired: Record<string, unknown> | null
  applied: Record<string, unknown> | null
  last_good: Record<string, unknown> | null
  reconcile_status: ReconcileStatus
  field_diffs: ConfigFieldDiff[]
  last_error_code: string | null
  [key: string]: unknown
}

/** 发布前差异预览：走 :apply dry_run=true（无独立 :preview 端点） */
export interface ConfigPreview {
  change_type: ChangeType
  changed_paths: string[]
  field_diffs: ConfigFieldDiff[]
  affected_runtimes?: Array<{ id: string; name: string; status: string }>
  warnings?: string[]
  [key: string]: unknown
}

/** [NOT_IMPLEMENTED] 三级继承来源展示端点后端未实现（M-06）。 */
export interface EffectiveConfig {
  runtime_id: string
  entries: Array<{ path: string; value: unknown; source: string }>
}

// ---------------------------------------------------------------------------
// 远程操作 Job（§5.3、§7.6）—— 镜像 OperationOut / OperationDetailOut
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

export interface OperationEvent {
  id: string
  sequence: number
  phase: string
  status: string
  message: string
  created_at: string
}

/** 操作参数白名单（ALLOWED_OPERATION_PARAMS） */
export interface OperationParams {
  grace_period_seconds?: number
  target_image?: string
  backup_id?: string
  reason?: string
  require_healthy_after?: boolean
  skip_backup?: boolean
}

/** 操作（OperationOut 基础字段 + 详情扩展 params/result/events） */
export interface Operation {
  id: string
  runtime_id: string | null
  node_id: string | null
  operation_type: OperationType
  status: OperationStatus
  phase: string
  requested_by: string | null
  error_code: string | null
  error_message: string | null
  created_at: string
  started_at: string | null
  finished_at: string | null
  /** 详情接口（OperationDetailOut）返回 */
  params?: OperationParams
  result?: Record<string, unknown> | null
  events?: OperationEvent[]
}

export interface OperationQuery extends PageQuery {
  runtime_id?: string
  status?: OperationStatus
  operation_type?: OperationType
}

/** 创建操作（OperationCreate）：operation_type + params */
export interface CreateOperationRequest {
  operation_type: OperationType
  params?: OperationParams
}

// ---------------------------------------------------------------------------
// 测试中心（§5.4）—— 镜像 TestOut / TestCreate
// ---------------------------------------------------------------------------

export type TestLevel = 'health' | 'provider' | 'mcp' | 'agent_e2e' | 'release_smoke'
export type TestStatus = 'queued' | 'running' | 'succeeded' | 'failed' | 'timed_out' | 'cancelled'
/** 后端仅支持 read_only / mock_write_tools（deny_write 未实现） */
export type ToolPolicy = 'read_only' | 'mock_write_tools'

/** 创建测试（TestCreate） */
export interface CreateTestRequest {
  level: TestLevel
  mode?: RunnerMode
  prompt?: string
  tool_policy?: ToolPolicy
  timeout_seconds?: number
  save_transcript?: boolean
  profile_id?: string
  tools?: Array<Record<string, unknown>>
}

/** 测试指标（自由 dict，后端 metrics_json） */
export interface TestMetrics {
  model_calls?: number | null
  tool_rounds?: number | null
  ttft_ms?: number | null
  ttfv_ms?: number | null
  total_ms?: number | null
  prompt_tokens?: number | null
  completion_tokens?: number | null
  tokens_estimated?: boolean
  [key: string]: unknown
}

/** 测试结果（自由 dict，后端 result_json） */
export interface TestResult {
  passed?: boolean | null
  finish_reason?: string | null
  final_answer?: string
  errors?: Array<{ code: string; message: string; phase?: string }>
  checks?: Array<{ name: string; passed: boolean; latency_ms?: number | null; message?: string }>
  tools?: Array<Record<string, unknown>>
  trace?: Array<Record<string, unknown>>
  [key: string]: unknown
}

/** 测试运行（TestOut） */
export interface TestRun {
  id: string
  runtime_id: string
  level: TestLevel
  level_label?: string
  mode: RunnerMode
  status: TestStatus
  request: Record<string, unknown>
  metrics: TestMetrics
  result: TestResult
  test_session_id?: string | null
  created_by: string | null
  created_at: string
  finished_at: string | null
}

export interface TestQuery extends PageQuery {
  runtime_id?: string
  level?: TestLevel
  status?: TestStatus
}

// ---------------------------------------------------------------------------
// 指标 / 日志（§10.1、UI-16）—— 镜像 MetricOut；日志端点未实现
// ---------------------------------------------------------------------------

/** 指标桶（MetricOut） */
export interface MetricSample {
  id: string
  runtime_id: string
  bucket_start: string
  sample_count: number
  ttft_p95_ms: number | null
  ttfv_p95_ms: number | null
  total_p95_ms: number | null
  model_calls_avg: number | null
  success_count: number
  error_count: number
  created_at: string
}

export type LogLevel = 'debug' | 'info' | 'warn' | 'error'

/** [NOT_IMPLEMENTED] 日志检索端点后端未实现（M-07）。 */
export interface LogEntry {
  ts: string
  level: LogLevel
  component: string
  message: string
  trace_id: string | null
  request_id: string | null
}

export interface LogQuery extends PageQuery {
  level?: LogLevel
  component?: string
  keyword?: string
  since?: string
  until?: string
}

// ---------------------------------------------------------------------------
// 审计 / 备份（SEC-005/009、UI-18）—— 镜像 AuditEventOut / BackupOut
// ---------------------------------------------------------------------------

export type AuditOutcome = 'allowed' | 'denied' | 'success' | 'failure'

/** 审计事件（AuditEventOut）：无 actor_name/target_name */
export interface AuditEvent {
  id: string
  actor_id: string | null
  actor_type: string
  action: string
  target_type: string
  target_id: string
  request_id: string | null
  ip_address: string | null
  outcome: AuditOutcome
  detail: Record<string, unknown>
  before_sha256: string | null
  after_sha256: string | null
  created_at: string
}

export interface AuditQuery extends PageQuery {
  actor_id?: string
  action?: string
  target_type?: string
  outcome?: AuditOutcome
  since?: string
  until?: string
}

export type BackupStatus = 'running' | 'succeeded' | 'failed'

/** 备份（BackupOut） */
export interface Backup {
  id: string
  file_path: string
  size_bytes: number | null
  checksum: string | null
  status: BackupStatus
  created_at: string
  completed_at: string | null
  error_message: string | null
}

// ---------------------------------------------------------------------------
// WebSocket 事件信封（管理端事件流；真实通道未就绪时前端以轮询兜底）
// ---------------------------------------------------------------------------

export interface WsEvent {
  type: 'operation_progress' | 'test_progress' | 'runtime_status' | 'hello'
  entity_id: string
  payload: Record<string, unknown>
  sent_at: string
}