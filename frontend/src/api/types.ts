/**
 * FlashAgent Console API 契约类型（手写基线）。
 *
 * 基线来源：FA-PRD-SRS-001 v1.0 §7.2/§7.3/§7.4/§7.6 + SQLite DDL v1（25 张 fa_ 表）。
 * 后端导出 OpenAPI（docs/contracts/openapi.json）后，运行 `npm run generate:api-types`
 * 生成机器类型并与本文件对齐；在此之前本文件是唯一契约来源。
 *
 * 标注 [EXT] 的端点/字段为前端演示所需的契约扩展，需在后端 OpenAPI 评审时对齐。
 */

// ---------------------------------------------------------------------------
// 通用约定（§7.2）
// ---------------------------------------------------------------------------

/** 成功信封 */
export interface ApiEnvelope<T> {
  data: T
  request_id: string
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

/** 分页结果（data 内层） */
export interface Page<T> {
  items: T[]
  total: number
  page: number
  page_size: number
}

/** 分页/排序查询参数 */
export interface PageQuery {
  page?: number
  page_size?: number
  sort_by?: string
  sort_order?: 'asc' | 'desc'
}

// ---------------------------------------------------------------------------
// 用户 / 角色 / 授权（§3.1）
// ---------------------------------------------------------------------------

export type RoleCode =
  | 'system_admin'
  | 'runtime_admin'
  | 'config_editor'
  | 'tester'
  | 'auditor'
  | 'viewer'

export type UserStatus = 'active' | 'disabled' | 'locked'

export interface UserRoleBinding {
  role: RoleCode
  scope_type: 'global' | 'runtime_group' | 'runtime'
  /** global 时为空字符串 */
  scope_id: string
}

export interface User {
  id: string
  username: string
  display_name: string
  status: UserStatus
  roles: UserRoleBinding[]
  last_login_at: string | null
  created_at: string
  updated_at: string
}

export interface AuthMe {
  user: User
  /** 服务端展开的权限码列表（前端用于菜单/按钮展示，服务端仍是权威） */
  permissions: string[]
  /** [EXT] 会话恢复时重新下发 CSRF token */
  csrf_token?: string
}

export interface LoginRequest {
  username: string
  password: string
}

export interface LoginResult {
  user: User
  permissions: string[]
  /** 会话过期时间（RFC3339 UTC） */
  expires_at: string
  /** [EXT] CSRF token（真实后端经 Cookie/Header 下发，Mock 随响应返回） */
  csrf_token: string
}

export interface ChangePasswordRequest {
  old_password: string
  new_password: string
}

export interface CreateUserRequest {
  username: string
  display_name: string
  password: string
  roles: UserRoleBinding[]
}

export interface PatchUserRequest {
  status?: UserStatus
  display_name?: string
  roles?: UserRoleBinding[]
  /** 重置密码（单向提交，不回显） */
  reset_password?: string
}

// ---------------------------------------------------------------------------
// Node / Runtime（§5.1、§7.6）
// ---------------------------------------------------------------------------

export type DeviceStatus = 'pending' | 'online' | 'degraded' | 'offline' | 'revoked'

export interface NodeCapacity {
  cpu_cores: number
  memory_mb: number
  disk_free_gb: number
  runtime_slots: number
  runtime_used: number
}

export interface NodeContainerOverview {
  total: number
  running: number
  flashagent: number
}

export interface NodeInfo {
  id: string
  name: string
  host_label: string
  status: DeviceStatus
  version: string
  protocol_version: string
  capabilities: string[]
  docker_version: string
  containers: NodeContainerOverview
  capacity: NodeCapacity
  last_seen_at: string | null
  created_at: string
  updated_at: string
}

export interface CreateNodeRequest {
  name: string
  host_label: string
}

export type ComponentHealth = 'ok' | 'degraded' | 'down' | 'unknown'

export interface RuntimeComponents {
  provider: ComponentHealth
  channel: ComponentHealth
  mcp: ComponentHealth
}

export interface RuntimeInfo {
  id: string
  node_id: string | null
  /** [EXT] 联表展示字段 */
  node_name: string | null
  name: string
  status: DeviceStatus
  runtime_version: string
  protocol_version: string
  capabilities: string[]
  group_ids: string[]
  tags: string[]
  desired_version_id: string | null
  applied_version_id: string | null
  last_good_version_id: string | null
  /** [EXT] 版本号展示 */
  desired_version_no: number | null
  applied_version_no: number | null
  effective_config_sha256: string | null
  /** 在途任务数（重启确认对话框需要） */
  in_flight_tasks: number
  components: RuntimeComponents
  last_seen_at: string | null
  created_at: string
  updated_at: string
}

export interface RuntimeQuery extends PageQuery {
  status?: DeviceStatus
  group_id?: string
  node_id?: string
  keyword?: string
  tag?: string
}

export interface CreateRuntimeRequest {
  name: string
  node_id: string
  group_ids?: string[]
  tags?: string[]
}

/** 一次性注册凭证：仅创建响应中出现一次，之后任何接口不回显（CM-001） */
export interface EnrollmentCreated {
  enrollment_token: string
  expires_at: string
  /** 部署命令示例（不含真实密钥） */
  deployment_command: string
  target_id: string
  device_type: 'runtime' | 'node'
}

export interface RuntimeGroup {
  id: string
  name: string
  description: string
  member_count: number
  created_at: string
}

export interface CreateRuntimeGroupRequest {
  name: string
  description?: string
  member_ids?: string[]
}

// ---------------------------------------------------------------------------
// Provider / 模型预设（§4.3、§6.4）
// ---------------------------------------------------------------------------

export type ProviderKind = 'openai_compatible' | 'custom_adapter'
export type ProviderHealth = 'verified' | 'unverified' | 'unsupported'
export type ReasoningEffort = 'none' | 'low' | 'medium' | 'high'

export interface ProviderOptions {
  timeout_ms: number
  max_tokens: number
  temperature: number
  context_window_tokens: number
  stream: boolean
  enable_thinking: boolean
  reasoning_effort: ReasoningEffort
  /** 仅白名单映射的额外请求参数（PV-004） */
  extra_params: Record<string, string | number | boolean>
}

export interface ProviderPreset {
  id: string
  name: string
  base_url: string
  model_id: string
  provider_kind: ProviderKind
  options: ProviderOptions
  secret_ref_id: string | null
  /** [EXT] 掩码展示名，绝不返回值 */
  secret_name: string | null
  health: ProviderHealth
  created_at: string
  updated_at: string
  /** 并发编辑乐观锁（If-Match） */
  etag: string
}

export interface ProviderPresetInput {
  name: string
  base_url: string
  model_id: string
  provider_kind: ProviderKind
  options: ProviderOptions
  secret_ref_id: string | null
}

export interface ConnectionTestResult {
  ok: boolean
  latency_ms: number
  model_list?: string[]
  tool_call_support: 'verified' | 'unverified' | 'unsupported'
  streaming_support: 'verified' | 'unverified' | 'unsupported'
  thinking_disable_support: 'verified' | 'unverified' | 'unsupported'
  message: string
}

// ---------------------------------------------------------------------------
// Agent Profile / SOUL / AGENTS / Skill（§4.5、UI-08）
// ---------------------------------------------------------------------------

export type ArtifactKind = 'SOUL' | 'AGENTS' | 'SKILL' | 'USER' | 'MEMORY' | 'OTHER'
export type ArtifactStatus = 'draft' | 'published'

export interface Profile {
  id: string
  name: string
  slug: string
  description: string
  created_by: string | null
  created_at: string
  updated_at: string
}

export interface ProfileArtifact {
  id: string
  profile_id: string
  kind: ArtifactKind
  path: string
  version: number
  sha256: string
  body: string
  /** [EXT] 草稿不影响线上（CFG-003） */
  status: ArtifactStatus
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
  path: string
  body: string
  /** 基于哪个版本创建草稿 */
  base_version?: number
}

// ---------------------------------------------------------------------------
// MCP（§4.4、UI-09）
// ---------------------------------------------------------------------------

export type McpTransport = 'stdio' | 'http' | 'sse'
export type RiskLevel = 'read_only' | 'business_write' | 'privileged'

export interface McpSettings {
  command?: string
  args?: string[]
  connect_timeout_ms: number
  call_timeout_ms: number
}

export interface McpTool {
  name: string
  description: string
  risk_level: RiskLevel
  input_schema?: Record<string, unknown>
}

export interface McpServer {
  id: string
  name: string
  transport: McpTransport
  endpoint: string | null
  settings: McpSettings
  risk_level: RiskLevel
  secret_ref_id: string | null
  secret_name: string | null
  allowed_tools: string[]
  tools: McpTool[]
  connection_status: 'connected' | 'disconnected' | 'unknown'
  created_at: string
  updated_at: string
  etag: string
}

export interface McpServerInput {
  name: string
  transport: McpTransport
  endpoint: string | null
  settings: McpSettings
  risk_level: RiskLevel
  secret_ref_id: string | null
  allowed_tools: string[]
}

export interface McpToolTestResult {
  ok: boolean
  tool_name: string
  duration_ms: number
  result_category: 'ok' | 'error' | 'timeout' | 'mocked' | 'blocked'
  /** 截断后的摘要，不含敏感业务参数 */
  output_preview: string
  message: string
}

// ---------------------------------------------------------------------------
// Channel（§4.6、UI-10）
// ---------------------------------------------------------------------------

export type ChannelType = 'wecom' | 'web' | 'cli' | 'other'
export type ChannelConnectionStatus = 'connected' | 'disconnected' | 'connecting' | 'unknown'

export interface ChannelSettings {
  bot_id: string
  corp_id: string
  /** 白名单身份，禁止默认任意用户（§6.4） */
  allow_from: string[]
  mention_required: boolean
  ack_message: string
  session_isolation: 'per_user' | 'per_conversation'
  max_message_length: number
  retry_max: number
}

export interface Channel {
  id: string
  name: string
  channel_type: ChannelType
  settings: ChannelSettings
  secret_ref_id: string | null
  secret_name: string | null
  connection_status: ChannelConnectionStatus
  created_at: string
  updated_at: string
  etag: string
}

export interface ChannelInput {
  name: string
  channel_type: ChannelType
  settings: ChannelSettings
  secret_ref_id: string | null
}

// ---------------------------------------------------------------------------
// Secret（SEC-004：只存密文与元数据；值只写不读回）
// ---------------------------------------------------------------------------

export interface SecretBinding {
  id: string
  resource_type: 'provider' | 'mcp' | 'channel' | 'runtime' | 'node' | 'memory'
  resource_id: string
  resource_name: string
  purpose: string
}

export interface SecretMeta {
  id: string
  name: string
  key_version: number
  algorithm: string
  rotated_at: string | null
  created_at: string
  updated_at: string
  bindings: SecretBinding[]
  /** 永远为掩码占位，后端不返回值 */
  masked_value: '********'
}

export interface CreateSecretRequest {
  name: string
  /** 单向提交，绝不回显 */
  secret_value: string
}

export interface RotateSecretRequest {
  secret_value: string
}

// ---------------------------------------------------------------------------
// 配置中心（§5.2、§7.6）
// ---------------------------------------------------------------------------

export type ConfigScopeType = 'global' | 'runtime_group' | 'runtime'
export type ConfigVersionStatus = 'draft' | 'validated' | 'published' | 'retired'
export type RunnerMode = 'direct' | 'fast_tool' | 'complex'
export type ChangeType = 'hot_reload' | 'component_restart' | 'container_recreate'
export type ConfigSource = 'company_default' | 'group_template' | 'runtime_override'

export interface RunnerPolicy {
  mode: RunnerMode
  max_model_calls: number
  max_tool_rounds: number
  max_recovery_calls: number
  max_visible_tools: number
  enable_thinking: boolean
  reasoning_effort: ReasoningEffort
  timeout_seconds: number
  max_output_tokens: number
  temperature: number
}

export interface SessionPolicy {
  history_max_turns: number
  compression_threshold_tokens: number
  isolation: 'per_user_conversation' | 'per_conversation' | 'per_user'
  new_command_enabled: boolean
}

export interface MemoryPolicy {
  workspace_enabled: boolean
  shared_enabled: boolean
  shared_top_k: number
  shared_ttl_days: number
}

export interface ContextBudget {
  context_window_tokens: number
  history_window_tokens: number
  system_prompt_budget_tokens: number
  tool_schema_budget_tokens: number
  tool_result_max_tokens: number
  output_reserve_tokens: number
}

export interface McpBinding {
  ref: string
  allowed_tools: string[]
}

export interface ChannelBinding {
  ref: string
}

export interface ContainerPolicy {
  image: string
  cpu_limit: number
  memory_limit_mb: number
}

export interface LoggingPolicy {
  level: 'debug' | 'info' | 'warn' | 'error'
  telemetry_enabled: boolean
}

/** 配置快照 body（fa_config_versions.body_json / fa_config_templates.body_json） */
export interface ConfigBody {
  schema_version: string
  runner: RunnerPolicy
  provider: { preset_ref: string }
  profile_ref: string
  mcp: { servers: McpBinding[] }
  channels: ChannelBinding[]
  session: SessionPolicy
  memory: MemoryPolicy
  context_budget: ContextBudget
  logging: LoggingPolicy
  container: ContainerPolicy
}

export interface ConfigTemplate {
  id: string
  name: string
  scope_type: ConfigScopeType
  scope_id: string
  scope_name: string
  schema_version: string
  body: ConfigBody
  created_at: string
  updated_at: string
}

export interface ConfigVersion {
  id: string
  template_id: string
  template_name: string
  scope_type: ConfigScopeType
  scope_id: string
  scope_name: string
  version_no: number
  status: ConfigVersionStatus
  schema_version: string
  body: ConfigBody
  body_sha256: string
  change_summary: string
  created_by: string | null
  created_by_name: string | null
  created_at: string
  published_at: string | null
  etag: string
}

export interface CreateConfigVersionRequest {
  template_id: string
  body: ConfigBody
  change_summary: string
  base_version_id?: string
}

export interface PatchConfigVersionRequest {
  body?: ConfigBody
  change_summary?: string
}

export interface ValidateResult {
  ok: boolean
  errors: Array<{ path: string; message: string }>
  warnings: Array<{ path: string; message: string }>
  /** 变更分类（CFG-006） */
  change_type: ChangeType
  changed_paths: string[]
}

export type DeploymentStrategy = 'canary' | 'rolling' | 'all_at_once'

export interface PublishRequest {
  /** 二选一：指定 Runtime 列表或整个分组 */
  target_runtime_ids?: string[]
  group_id?: string
  strategy: DeploymentStrategy
  dry_run?: boolean
}

export interface PublishResult {
  operation_id: string
  target_count: number
  change_type: ChangeType
}

/** [EXT] POST /config-versions/{id}:preview —— 发布前差异 + 影响范围 + 变更类型（UI-13） */
export interface ConfigPreview {
  version_id: string
  change_type: ChangeType
  changed_paths: string[]
  affected_runtimes: Array<{ id: string; name: string; status: string }>
  field_diffs: ConfigFieldDiff[]
  warnings: string[]
}

export interface ConfigApplyRequest {
  config_version_id: string
  if_applied_version?: number
  deployment_strategy: DeploymentStrategy
  dry_run: boolean
}

export interface ConfigRollbackRequest {
  target_version_id: string
  reason: string
}

export type ReconcileStatus = 'in_sync' | 'pending' | 'applying' | 'drift' | 'failed' | 'unknown'

export interface VersionRef {
  version_id: string
  version_no: number
  sha256: string
}

export interface ConfigFieldDiff {
  path: string
  desired: unknown
  applied: unknown
}

/** GET /runtimes/{id}/config:diff */
export interface RuntimeConfigDiff {
  runtime_id: string
  desired: VersionRef | null
  applied: VersionRef | null
  last_good: VersionRef | null
  reconcile_status: ReconcileStatus
  field_diffs: ConfigFieldDiff[]
  last_error_code: string | null
}

export interface EffectiveConfigEntry {
  path: string
  value: unknown
  source: ConfigSource
  source_name: string
  source_version_no: number | null
}

/** [EXT] GET /runtimes/{id}/config:effective —— 三级继承来源展示（CFG-002） */
export interface EffectiveConfig {
  runtime_id: string
  entries: EffectiveConfigEntry[]
}

// ---------------------------------------------------------------------------
// 远程操作 Job（§5.3、§7.6）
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

export interface PerRuntimeResult {
  runtime_id: string
  runtime_name: string
  status: 'pending' | 'applying' | 'applied' | 'failed' | 'skipped'
  version_no: number | null
  error_code: string | null
  message: string
}

export interface OperationResult {
  summary: string
  healthy_after: boolean | null
  per_runtime: PerRuntimeResult[]
  [key: string]: unknown
}

export interface Operation {
  id: string
  runtime_id: string | null
  runtime_name: string | null
  node_id: string | null
  node_name: string | null
  operation_type: OperationType
  idempotency_key: string
  status: OperationStatus
  phase: string
  requested_by: string | null
  requested_by_name: string | null
  request: Record<string, unknown>
  result: OperationResult | null
  error_code: string | null
  error_message: string | null
  created_at: string
  started_at: string | null
  finished_at: string | null
  /** 详情接口返回阶段事件 */
  events?: OperationEvent[]
}

export interface OperationQuery extends PageQuery {
  runtime_id?: string
  status?: OperationStatus
  operation_type?: OperationType
}

export interface CreateOperationRequest {
  type: OperationType
  grace_period_seconds?: number
  reason: string
  require_healthy_after?: boolean
  /** upgrade 时的目标镜像版本 */
  image_version?: string
}

// ---------------------------------------------------------------------------
// 测试中心（§5.4、§7.4 D）
// ---------------------------------------------------------------------------

export type TestLevel = 'health' | 'provider' | 'mcp' | 'agent_e2e' | 'release_smoke'
export type TestStatus = 'queued' | 'running' | 'succeeded' | 'failed' | 'timed_out' | 'cancelled'
export type ToolPolicy = 'read_only' | 'mock_write_tools' | 'deny_write'
export type FinishReason =
  | 'complete'
  | 'budget_exhausted'
  | 'incomplete'
  | 'cancelled'
  | 'timeout'
  | 'error'

export interface CreateTestRequest {
  level: TestLevel
  profile_id?: string
  mode: RunnerMode
  prompt: string
  tool_policy: ToolPolicy
  timeout_seconds: number
  save_transcript: boolean
  mcp_server_id?: string
  tool_name?: string
  /** L4 对照执行：native / flash */
  compare_native?: boolean
}

export interface TestMetrics {
  model_calls: number | null
  tool_rounds: number | null
  ttft_ms: number | null
  ttfv_ms: number | null
  total_ms: number | null
  prompt_tokens: number | null
  completion_tokens: number | null
  tokens_estimated: boolean
  tool_exec_ms: number | null
  gateway_ack_ms: number | null
  runner_overhead_ms: number | null
}

export interface HealthCheck {
  name: string
  passed: boolean
  latency_ms: number | null
  message: string
}

export interface ToolCallRecord {
  tool_name: string
  duration_ms: number
  result_category: 'ok' | 'error' | 'timeout' | 'mocked' | 'truncated'
  truncated_bytes: number | null
}

export interface TraceSpan {
  span_id: string
  parent_id: string | null
  name: string
  kind: 'model' | 'tool' | 'runner' | 'channel'
  start_ms: number
  duration_ms: number
  status: 'ok' | 'error'
  detail: string
}

export interface TestError {
  code: string
  message: string
  phase: string
}

export interface TestResult {
  passed: boolean | null
  finish_reason: FinishReason | null
  final_answer: string
  errors: TestError[]
  checks: HealthCheck[]
  tools: ToolCallRecord[]
  trace: TraceSpan[]
  /** native 对照差异（compare_native=true 时） */
  baseline_diff: Record<string, number> | null
}

export interface TestRun {
  id: string
  runtime_id: string
  runtime_name: string
  level: TestLevel
  mode: RunnerMode
  status: TestStatus
  request: CreateTestRequest
  metrics: TestMetrics
  result: TestResult
  created_by: string | null
  created_by_name: string | null
  created_at: string
  finished_at: string | null
}

export interface TestQuery extends PageQuery {
  runtime_id?: string
  level?: TestLevel
  status?: TestStatus
}

// ---------------------------------------------------------------------------
// 指标 / 日志（§10.1、UI-16）
// ---------------------------------------------------------------------------

export interface MetricSample {
  bucket_start: string
  sample_count: number
  ttft_p95_ms: number | null
  ttfv_p95_ms: number | null
  total_p95_ms: number | null
  model_calls_avg: number | null
  success_count: number
  error_count: number
}

export interface MetricsResponse {
  runtime_id: string
  bucket_minutes: number
  /** 采样与统计口径说明（UI-16 验收要点） */
  sampling_note: string
  samples: MetricSample[]
}

export type LogLevel = 'debug' | 'info' | 'warn' | 'error'

export interface LogEntry {
  ts: string
  level: LogLevel
  component: string
  /** 纯文本（已脱敏）；前端绝不按 HTML 渲染 */
  message: string
  trace_id: string | null
  request_id: string | null
}

export interface LogsResponse {
  runtime_id: string
  redacted: boolean
  items: LogEntry[]
  total: number
  page: number
  page_size: number
}

export interface LogQuery extends PageQuery {
  level?: LogLevel
  component?: string
  keyword?: string
  since?: string
  until?: string
}

// ---------------------------------------------------------------------------
// 审计 / 备份（SEC-005/009、UI-18）
// ---------------------------------------------------------------------------

export type AuditOutcome = 'allowed' | 'denied' | 'success' | 'failure'

export interface AuditEvent {
  id: string
  actor_id: string | null
  actor_name: string | null
  actor_type: 'user' | 'runtime' | 'node' | 'system'
  action: string
  target_type: string
  target_id: string
  target_name: string | null
  request_id: string | null
  ip_address: string | null
  before_sha256: string | null
  after_sha256: string | null
  detail: Record<string, unknown>
  outcome: AuditOutcome
  created_at: string
}

export interface AuditQuery extends PageQuery {
  actor_id?: string
  action?: string
  target_type?: string
  outcome?: AuditOutcome
  since?: string
  until?: string
  /** [EXT] 关键字检索（action / 目标名 / 目标 ID） */
  keyword?: string
}

export type BackupStatus = 'running' | 'succeeded' | 'failed' | 'restored'

export interface Backup {
  id: string
  file_path: string
  status: BackupStatus
  size_bytes: number | null
  checksum: string | null
  started_at: string
  completed_at: string | null
  error_message: string | null
}

// ---------------------------------------------------------------------------
// WebSocket 事件信封（§7.5 派生的管理端事件流）
// ---------------------------------------------------------------------------

export interface WsEvent {
  type: 'operation_progress' | 'test_progress' | 'runtime_status' | 'hello'
  entity_id: string
  payload: Record<string, unknown>
  sent_at: string
}