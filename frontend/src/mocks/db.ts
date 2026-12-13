/**
 * Mock 内存数据库与种子数据（开发期演示用，绝不访问真实外部服务）。
 * [CONTRACT] 实体形状镜像后端 OpenAPI v2 输出 Schema（src/api/generated/openapi.d.ts，
 * 由 docs/contracts/openapi.json 重生成，DEF-017 后 83 paths / 111 routes）。
 * 列表端点返回平铺 PageEnvelope；错误体 {code,message,details}；登录/me 为扁平 MeOut。
 * 所有时间为 UTC ISO 字符串。展示用关联名（node_name 等）由 handler 即时 join，不入库。
 */
import type {
  ApprovalCardState,
  AuditEvent,
  AuthMe,
  Backup,
  Canary,
  Channel,
  ChannelApproval,
  ConfigBody,
  ConfigTemplate,
  ConfigVersion,
  ConfirmationAction,
  ConfirmationStatus,
  ConfirmationTargetType,
  Grant,
  McpServer,
  NodeInfo,
  Operation,
  Profile,
  ProfileArtifact,
  ProviderPreset,
  RoleCode,
  RuntimeGroup,
  RuntimeInfo,
  SecretBinding,
  SecretMeta,
  TestRun,
  User,
  WecomCardAttention,
} from '@/api/types'
import { expandPermissions } from '@/utils/permissions'
import { canonicalJsonString, defaultRuntimeConfig } from '@/utils/configSchema'

// ---------------------------------------------------------------------------
// 基础工具
// ---------------------------------------------------------------------------

const BOOT_TIME = Date.now()

export function nowIso(): string {
  return new Date().toISOString()
}

export function minutesAgo(min: number): string {
  return new Date(BOOT_TIME - min * 60_000).toISOString()
}

export function hoursAgo(h: number): string {
  return minutesAgo(h * 60)
}

let idCounter = 0
export function nextId(prefix: string): string {
  idCounter += 1
  return `${prefix}-${Date.now().toString(36)}${idCounter.toString(36)}`
}

export function uuid(): string {
  if (typeof crypto !== 'undefined' && 'randomUUID' in crypto) return crypto.randomUUID()
  return `req-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`
}

/** 真实 SHA-256（crypto.subtle）；不可用时退化为确定性伪哈希（仅 Mock） */
export async function sha256Hex(text: string): Promise<string> {
  try {
    const buf = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(text))
    return [...new Uint8Array(buf)].map((b) => b.toString(16).padStart(2, '0')).join('')
  } catch {
    let h = 0x811c9dc5
    for (let i = 0; i < text.length; i++) {
      h ^= text.charCodeAt(i)
      h = Math.imul(h, 0x01000193) >>> 0
    }
    return h.toString(16).padStart(8, '0').repeat(8)
  }
}

/** 确定性伪随机（指标/日志演示数据可复现） */
export function seededRandom(seed: string): () => number {
  let h = 2166136261
  for (let i = 0; i < seed.length; i++) {
    h ^= seed.charCodeAt(i)
    h = Math.imul(h, 16777619) >>> 0
  }
  return () => {
    h += 0x6d2b79f5
    let t = h
    t = Math.imul(t ^ (t >>> 15), t | 1)
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61)
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296
  }
}

// ---------------------------------------------------------------------------
// 用户（6 角色演示账号；密码仅 Mock 环境有效）
// ---------------------------------------------------------------------------

/** Mock 演示口令：仅来自环境变量（.env，见 .env.example），源码不硬编码任何口令 */
export const DEMO_PASSWORD: string = import.meta.env.VITE_DEMO_PASSWORD ?? ''

/** MockUser = UserOut + 演示口令哈希 + 扁平角色码/授权（MeOut 形状） */
export interface MockUser extends User {
  password_sha256: string
  roles: RoleCode[]
  grants: Grant[]
}

function makeUser(
  id: string,
  username: string,
  displayName: string,
  role: RoleCode,
  scopeType: Grant['scope_type'] = 'global',
  scopeId = '',
): MockUser {
  return {
    id,
    username,
    display_name: displayName,
    status: 'active',
    roles: [role],
    grants: [{ scope_type: scopeType, scope_id: scopeId, role }],
    last_login_at: hoursAgo(2),
    created_at: hoursAgo(24 * 30),
    updated_at: hoursAgo(24),
    password_sha256: '',
  }
}

export const users: MockUser[] = [
  makeUser('usr-admin', 'admin', '系统管理员', 'system_admin'),
  makeUser('usr-ops', 'ops', '运行时管理员', 'runtime_admin'),
  makeUser('usr-editor', 'editor', '配置编辑者', 'config_editor'),
  makeUser('usr-tester', 'tester', '测试人员', 'tester'),
  makeUser('usr-auditor', 'auditor', '审计员', 'auditor'),
  makeUser('usr-viewer', 'viewer', '观察者', 'viewer'),
  makeUser('usr-ops-fin', 'ops.finance', '财务组管理员', 'runtime_admin', 'runtime_group', 'grp-finance'),
]

export async function initUserPasswords(): Promise<void> {
  for (const u of users) {
    u.password_sha256 = await sha256Hex(`${DEMO_PASSWORD}:${u.username}`)
  }
}

/** 剥离口令与角色/授权，返回 UserOut（用于用户管理列表，B-07） */
export function publicUser(u: MockUser): User {
  return {
    id: u.id,
    username: u.username,
    display_name: u.display_name,
    status: u.status,
    last_login_at: u.last_login_at,
    created_at: u.created_at,
    updated_at: u.updated_at,
  }
}

/** 扁平 MeOut：核心用户字段 + roles + grants + 服务端展开 permissions（登录/me 共用，B-02） */
export function toMeOut(u: MockUser): AuthMe {
  return {
    id: u.id,
    username: u.username,
    display_name: u.display_name,
    status: u.status,
    roles: u.roles,
    grants: u.grants,
    permissions: expandPermissions(u.roles),
  }
}

export function userPermissions(u: MockUser): string[] {
  return expandPermissions(u.roles)
}

// ---------------------------------------------------------------------------
// 会话
// ---------------------------------------------------------------------------

export interface MockSession {
  token: string
  csrf: string
  user_id: string
  expires_at: string
}

export const sessions = new Map<string, MockSession>()

// ---------------------------------------------------------------------------
// Node / Runtime / 分组（NodeOut / RuntimeOut / RuntimeGroupOut）
// ---------------------------------------------------------------------------

export const nodes: NodeInfo[] = [
  {
    id: 'node-a', name: 'prod-node-a', host_label: '10.20.1.11', status: 'online',
    capabilities: ['docker_api', 'supervisor', 'labels', 'container_provision'],
    last_seen_at: minutesAgo(0.5), version: '1.0.0', protocol_version: '1',
    degraded: false,
    runtime_count: 3, runtime_ids: ['rt-fin-01', 'rt-fin-02', 'rt-dev-02'],
    created_at: hoursAgo(24 * 20), updated_at: minutesAgo(1),
  },
  {
    id: 'node-b', name: 'prod-node-b', host_label: '10.20.1.12', status: 'online',
    capabilities: ['docker_api', 'supervisor', 'labels', 'container_provision'],
    last_seen_at: minutesAgo(0.8), version: '1.0.0', protocol_version: '1',
    degraded: false,
    runtime_count: 4, runtime_ids: ['rt-fin-03', 'rt-sup-01', 'rt-sup-02', 'rt-dev-01'],
    created_at: hoursAgo(24 * 20), updated_at: minutesAgo(2),
  },
  {
    id: 'node-c', name: 'staging-node-c', host_label: '10.20.2.21', status: 'offline',
    capabilities: ['docker_api', 'supervisor', 'labels'],
    last_seen_at: hoursAgo(26), version: '0.9.2', protocol_version: '1',
    degraded: false,
    runtime_count: 1, runtime_ids: ['rt-old-01'],
    created_at: hoursAgo(24 * 10), updated_at: hoursAgo(26),
  },
  {
    // v1.2 F1 证伪种子：在线但未声明 container_provision 的旧 Node
    // （NODE_PROVISION_UNSUPPORTED 分支；node-c 离线走 NODE_NOT_ONLINE 分支）
    id: 'node-d', name: 'legacy-node-d', host_label: '10.20.2.22', status: 'online',
    capabilities: ['docker_api', 'supervisor', 'labels'],
    last_seen_at: minutesAgo(1.2), version: '0.9.5', protocol_version: '1',
    degraded: false,
    runtime_count: 1, runtime_ids: ['rt-legacy-01'],
    created_at: hoursAgo(24 * 12), updated_at: minutesAgo(1),
  },
]

export const runtimeGroups: RuntimeGroup[] = [
  { id: 'grp-finance', name: '财务组', description: '财务报销/发票助手', member_count: 3, member_ids: ['rt-fin-01', 'rt-fin-02', 'rt-fin-03'], created_at: hoursAgo(24 * 15) },
  { id: 'grp-support', name: '客服组', description: '售后客服助手', member_count: 2, member_ids: ['rt-sup-01', 'rt-sup-02'], created_at: hoursAgo(24 * 15) },
  { id: 'grp-dev', name: '研发组', description: '研发效能助手', member_count: 2, member_ids: ['rt-dev-01', 'rt-dev-02'], created_at: hoursAgo(24 * 8) },
]

function makeRuntime(
  id: string,
  name: string,
  nodeId: string | null,
  status: RuntimeInfo['status'],
  groupIds: string[],
  opts: Partial<RuntimeInfo> = {},
): RuntimeInfo {
  return {
    id,
    node_id: nodeId,
    name,
    status,
    desired_version_id: 'cv-fin-v2',
    applied_version_id: 'cv-fin-v2',
    config_status: 'applied',
    last_seen_at: status === 'offline' ? hoursAgo(26) : minutesAgo(0.6),
    runtime_version: '1.0.0',
    protocol_version: '1',
    effective_config_sha256: null,
    capabilities: [],
    last_good_version_id: 'cv-fin-v2',
    group_ids: groupIds,
    in_flight_tasks: status === 'online' ? 1 : 0,
    created_at: hoursAgo(24 * 12),
    updated_at: minutesAgo(5),
    ...opts,
  }
}

export const runtimes: RuntimeInfo[] = [
  // FA-03：capabilities 声明 test_execution_profile 的 Runtime 才接受 execution_profile
  // （后端 409 RUNTIME_CAPABILITY_UNSUPPORTED）；未声明的 Runtime 保持旧行为。
  makeRuntime('rt-fin-01', 'finance-assistant-01', 'node-a', 'online', ['grp-finance'], {
    capabilities: ['test_execution_profile'],
  }),
  makeRuntime('rt-fin-02', 'finance-assistant-02', 'node-a', 'online', ['grp-finance'], {
    desired_version_id: 'cv-fin-v3', applied_version_id: 'cv-fin-v2', config_status: 'drift', in_flight_tasks: 2,
    capabilities: ['test_execution_profile'],
  }),
  makeRuntime('rt-fin-03', 'finance-assistant-03', 'node-b', 'degraded', ['grp-finance'], { in_flight_tasks: 0 }),
  makeRuntime('rt-sup-01', 'support-assistant-01', 'node-b', 'online', ['grp-support'], {
    desired_version_id: 'cv-sup-v1', applied_version_id: 'cv-sup-v1', last_good_version_id: 'cv-sup-v1',
    capabilities: ['test_execution_profile'],
  }),
  makeRuntime('rt-sup-02', 'support-assistant-02', 'node-b', 'offline', ['grp-support'], {
    last_seen_at: hoursAgo(3), in_flight_tasks: 0,
  }),
  // MAJOR-2：rt-dev-01 移至 node-b，使 node-a 受管数（排除待供给 rt-dev-02）=2 < 默认上限 3，
  // 容量收敛后保留 D8-1/D8-2 在 node-a 成功供给 rt-dev-02 的余量（node-a 不再恒满）。
  makeRuntime('rt-dev-01', 'dev-assistant-01', 'node-b', 'online', ['grp-dev'], {
    desired_version_id: 'cv-dev-v1', applied_version_id: 'cv-dev-v1', last_good_version_id: 'cv-dev-v1',
  }),
  makeRuntime('rt-dev-02', 'dev-assistant-02', 'node-a', 'pending', ['grp-dev'], {
    desired_version_id: null, applied_version_id: null, config_status: 'pending', last_seen_at: null, in_flight_tasks: 0, last_good_version_id: null,
  }),
  makeRuntime('rt-old-01', 'legacy-assistant-01', 'node-c', 'revoked', ['grp-dev'], {
    last_seen_at: hoursAgo(24 * 6), in_flight_tasks: 0,
  }),
  // v1.2 F1 证伪种子：旧 Node 上的待供给 Runtime（provision/deprovision 均走人工回退）
  makeRuntime('rt-legacy-01', 'legacy-assistant-02', 'node-d', 'pending', ['grp-dev'], {
    desired_version_id: null, applied_version_id: null, config_status: 'pending', last_seen_at: null, in_flight_tasks: 0, last_good_version_id: null,
  }),
]

/** Runtime 组件健康（RuntimeStateOut 演示数据；契约无独立字段，按 state 端点返回） */
export const runtimeComponents = new Map<string, Record<string, string>>([
  ['rt-fin-01', { provider: 'ok', channel: 'ok', mcp: 'ok' }],
  ['rt-fin-02', { provider: 'ok', channel: 'ok', mcp: 'ok' }],
  ['rt-fin-03', { provider: 'ok', channel: 'degraded', mcp: 'ok' }],
  ['rt-sup-01', { provider: 'ok', channel: 'ok', mcp: 'ok' }],
  ['rt-sup-02', { provider: 'unknown', channel: 'unknown', mcp: 'unknown' }],
  ['rt-dev-01', { provider: 'ok', channel: 'ok', mcp: 'ok' }],
  ['rt-dev-02', { provider: 'unknown', channel: 'unknown', mcp: 'unknown' }],
  ['rt-old-01', { provider: 'unknown', channel: 'unknown', mcp: 'unknown' }],
])

/**
 * Runtime 标签（CM-006 / R6-P3-1 演示数据）：镜像后端 fa_runtime_tags 表，
 * 独立于 RuntimeOut 种子存储；GET /runtimes 与详情 handler 合并进 payload.tags。
 * 规范化/排序/上限由 handlers 调 runtime-tags 模块镜像函数完成。
 * 测试隔离：beforeEach 调 resetRuntimeTags() 恢复种子。
 */
const RUNTIME_TAGS_SEED: Array<[string, string[]]> = [
  ['rt-fin-01', ['生产', '金融']],
  ['rt-fin-02', ['生产', '金融']],
  ['rt-fin-03', ['生产']],
  ['rt-sup-01', ['客服']],
  ['rt-dev-01', ['dev', '灰度']],
]
export const runtimeTags = new Map<string, string[]>(
  RUNTIME_TAGS_SEED.map(([id, tags]) => [id, [...tags]]),
)
export function resetRuntimeTags(): void {
  runtimeTags.clear()
  for (const [id, tags] of RUNTIME_TAGS_SEED) runtimeTags.set(id, [...tags])
}

// ---------------------------------------------------------------------------
// Provider 预设（ProviderPresetOut；全部指向 Mock 端点，禁止真实外部服务）
// ---------------------------------------------------------------------------

export const providers: ProviderPreset[] = [
  {
    id: 'prov-mock-qwen', name: 'Mock Qwen-Max（OpenAI 兼容）', provider_kind: 'openai_compatible', vendor: 'openai',
    base_url: 'http://127.0.0.1:9100/v1', model_id: 'mock-qwen-max',
    options: { timeout_ms: 60000, max_tokens: 4096, temperature: 0.3, context_window_tokens: 32768, stream: true, enable_thinking: false, reasoning_effort: 'none', extra_params: {} },
    capabilities: { stream: true, tools: true }, secret_configured: true, secret_ref_id: 'sec-provider',
    created_at: hoursAgo(24 * 10), updated_at: hoursAgo(5),
  },
  {
    id: 'prov-mock-gpt', name: 'Mock GPT-4o（OpenAI 兼容）', provider_kind: 'openai_compatible', vendor: 'openai',
    base_url: 'http://127.0.0.1:9101/v1', model_id: 'mock-gpt-4o',
    options: { timeout_ms: 90000, max_tokens: 8192, temperature: 0.7, context_window_tokens: 131072, stream: true, enable_thinking: false, reasoning_effort: 'none', extra_params: {} },
    capabilities: { stream: true, tools: true }, secret_configured: true, secret_ref_id: 'sec-provider',
    created_at: hoursAgo(24 * 9), updated_at: hoursAgo(24),
  },
  {
    id: 'prov-custom', name: '自建适配器示例（Custom Adapter）', provider_kind: 'custom_adapter', vendor: 'custom',
    base_url: 'http://127.0.0.1:9102/adapter', model_id: 'internal-llm-v2',
    options: { timeout_ms: 120000, max_tokens: 2048, temperature: 0.2, context_window_tokens: 16384, stream: false, enable_thinking: false, reasoning_effort: 'none', extra_params: { top_k: 40 } },
    capabilities: { stream: false, tools: false }, secret_configured: false, secret_ref_id: null,
    created_at: hoursAgo(24 * 7), updated_at: hoursAgo(48),
  },
  {
    // t_70312917：纯文本模型示例（deepseek）——无 vision 能力声明，挂到通道时如实提示「该模型不支持图片输入」
    // t_1f199678：v1.3.3 vendor 枚举 +deepseek（BE f8b7aa3）——vendor 归一 deepseek，streaming/tool_calls 已验证
    id: 'prov-deepseek', name: 'DeepSeek-Chat（纯文本）', provider_kind: 'openai_compatible', vendor: 'deepseek',
    base_url: 'http://127.0.0.1:9103/v1', model_id: 'deepseek-chat',
    options: { timeout_ms: 60000, max_tokens: 4096, temperature: 0.3, context_window_tokens: 65536, stream: true, enable_thinking: false, reasoning_effort: 'none', vendor: 'deepseek', extra_params: {} },
    capabilities: { stream: true, tools: true }, secret_configured: false, secret_ref_id: null,
    created_at: hoursAgo(24 * 3), updated_at: hoursAgo(12),
  },
]

// ---------------------------------------------------------------------------
// Profile / 文档制品（ProfileOut / ArtifactOut）
// ---------------------------------------------------------------------------

export const profiles: Profile[] = [
  { id: 'prof-finance', name: '财务助手', slug: 'finance-assistant', description: '发票查询、报销规则问答、预算核对', created_by: 'usr-editor', created_at: hoursAgo(24 * 12), updated_at: hoursAgo(6) },
  { id: 'prof-support', name: '客服助手', slug: 'support-assistant', description: '售后工单查询与退换货政策问答', created_by: 'usr-editor', created_at: hoursAgo(24 * 11), updated_at: hoursAgo(20) },
]

const SOUL_V1 = `# SOUL — 财务助手

## 身份
你是企业财务部门的智能助手，服务于内部员工。

## 行为准则
- 回答必须基于 MCP 工具返回的真实数据，禁止编造发票号与金额。
- 涉及金额时保留两位小数，并注明币种。
- 不确定时明确说明，并引导用户联系财务共享中心。

## 边界
- 不执行任何写操作（付款、审批）。
- 不泄露其他员工的报销信息。
`

const SOUL_V2 = `# SOUL — 财务助手

## 身份
你是企业财务部门的智能助手，服务于内部员工。

## 行为准则
- 回答必须基于 MCP 工具返回的真实数据，禁止编造发票号与金额。
- 涉及金额时保留两位小数，并注明币种。
- 不确定时明确说明，并引导用户联系财务共享中心。
- **新增**：回答末尾附上数据来源工具名，便于审计追溯。

## 边界
- 不执行任何写操作（付款、审批）。
- 不泄露其他员工的报销信息。
- 单笔金额超过 50,000 元时提示需要人工复核。
`

const AGENTS_V1 = `# AGENTS — 工作流约定

## 工具使用
1. 发票查询优先使用 \`query_invoice\`，参数 invoice_no 必填。
2. 余额查询使用 \`query_balance\`，仅允许查询当前用户。
3. 单轮最多调用 1 次工具（fast_tool 模式）。

## 输出格式
- 使用 Markdown 表格展示查询结果。
- 错误时输出错误码与建议操作。
`

const SKILL_V1 = `---
name: invoice-lookup
description: 发票查询技能：按发票号/日期范围检索并汇总
---

# 发票查询技能

## 步骤
1. 解析用户意图，提取 invoice_no 或日期范围。
2. 调用 query_invoice。
3. 汇总金额、税额、状态，输出表格。

## 注意
- 日期范围不得超过 90 天。
- 结果为空时提示核对发票号。
`

export const artifacts: ProfileArtifact[] = [
  { id: 'art-fin-soul-1', profile_id: 'prof-finance', kind: 'SOUL', path: 'SOUL.md', version: 1, sha256: '', body: SOUL_V1, status: 'published', created_by: 'usr-editor', created_at: hoursAgo(24 * 12), published_at: hoursAgo(24 * 12) },
  { id: 'art-fin-soul-2', profile_id: 'prof-finance', kind: 'SOUL', path: 'SOUL.md', version: 2, sha256: '', body: SOUL_V2, status: 'draft', created_by: 'usr-editor', created_at: hoursAgo(6), published_at: null },
  { id: 'art-fin-agents-1', profile_id: 'prof-finance', kind: 'AGENTS', path: 'AGENTS.md', version: 1, sha256: '', body: AGENTS_V1, status: 'published', created_by: 'usr-editor', created_at: hoursAgo(24 * 12), published_at: hoursAgo(24 * 12) },
  { id: 'art-fin-skill-1', profile_id: 'prof-finance', kind: 'SKILL', path: 'skills/invoice-lookup/SKILL.md', version: 1, sha256: '', body: SKILL_V1, status: 'published', created_by: 'usr-editor', created_at: hoursAgo(24 * 10), published_at: hoursAgo(24 * 10) },
  { id: 'art-sup-soul-1', profile_id: 'prof-support', kind: 'SOUL', path: 'SOUL.md', version: 1, sha256: '', body: '# SOUL — 客服助手\n\n你是售后客服助手，礼貌、准确、不承诺超出政策的赔付。\n', status: 'published', created_by: 'usr-editor', created_at: hoursAgo(24 * 11), published_at: hoursAgo(24 * 11) },
]

export async function initArtifactHashes(): Promise<void> {
  for (const a of artifacts) a.sha256 = await sha256Hex(a.body ?? '')
}

// ---------------------------------------------------------------------------
// MCP / Channel / Secret（McpServerOut / ChannelOut / SecretOut / SecretBindingOut）
// ---------------------------------------------------------------------------

export const mcpServers: McpServer[] = [
  {
    id: 'mcp-fin', name: '财务只读 MCP（Mock）', transport: 'http', endpoint: 'http://127.0.0.1:9201/mcp',
    settings: { connect_timeout_ms: 5000, call_timeout_ms: 15000 }, risk_level: 'read_only',
    allowed_tools: ['query_invoice', 'query_balance', 'query_budget'],
    secret_configured: false, secret_ref_id: null, tool_cache_version: 1, tool_cache_discovered_at: hoursAgo(12),
    tools: [
      { name: 'query_invoice', description: '按发票号或日期范围查询发票', risk_level: 'read_only', input_schema: { type: 'object', properties: { invoice_no: { type: 'string' } } } },
      { name: 'query_balance', description: '查询当前用户部门预算余额', risk_level: 'read_only' },
      { name: 'query_budget', description: '查询年度预算执行进度', risk_level: 'read_only' },
    ],
    created_at: hoursAgo(24 * 10), updated_at: hoursAgo(12),
  },
  {
    id: 'mcp-crm', name: 'CRM 工单 MCP（Mock，含写工具）', transport: 'http', endpoint: 'http://127.0.0.1:9200/mcp',
    settings: { connect_timeout_ms: 5000, call_timeout_ms: 30000 }, risk_level: 'business_write',
    allowed_tools: ['query_ticket', 'create_ticket', 'refund_approve'],
    secret_configured: true, secret_ref_id: 'sec-mcp', tool_cache_version: 2, tool_cache_discovered_at: hoursAgo(30),
    tools: [
      { name: 'query_ticket', description: '查询售后工单', risk_level: 'read_only' },
      { name: 'create_ticket', description: '创建售后工单', risk_level: 'business_write' },
      { name: 'refund_approve', description: '审批退款（特权）', risk_level: 'privileged' },
    ],
    created_at: hoursAgo(24 * 9), updated_at: hoursAgo(30),
  },
]

export const channels: Channel[] = [
  {
    id: 'chan-wecom', name: '企微财务机器人（Mock）', channel_type: 'wecom',
    // DEF-009：镜像后端归一化落库形态（channel_schema 全键 + 默认值）
    settings: {
      bot_id: 'mock-bot-finance', app_id: '', agent_id: '',
      long_connection_url: 'ws://mock-wecom:8091/ws', outbound_url: '',
      secret_env: 'FA_WECOM_BOT_SECRET',
      // v1.3.1 fe-align（方案乙）：BotSecret SecretRef 引用名（密钥库 sec-wecom
      // 的名称 wecom-bot-secret）；密钥本体存密钥库，注册/轮换零容器操作
      bot_secret_ref: 'wecom-bot-secret',
      allowed_users: ['zhang.san', 'li.si'], allowed_groups: ['finance-group-01'],
      require_mention: true, ack_message: '收到，正在为您查询…', max_segment_chars: 1200,
      write_approval_required: true, dedupe_ttl_seconds: 300, reconnect_max_seconds: 30, heartbeat_seconds: 15,
      // v1.3.1 F3 P1：原生卡片默认开启（契约 default=true）；四眼原则显式开启
      // （契约 default=false，本通道演示 SELF_APPROVAL_FORBIDDEN 自批拒绝态）
      approval_card_enabled: true, approval_card_business_write: false,
      require_four_eyes: true,
    },
    secret_configured: true, secret_ref_id: 'sec-wecom',
    // MAJOR-02：显式归属 rt-fin-01（wecom 长连接由该 Runtime 建连）
    runtime_id: 'rt-fin-01',
    created_at: hoursAgo(24 * 10), updated_at: hoursAgo(8),
  },
  {
    id: 'chan-cli', name: 'CLI 调试通道（Mock）', channel_type: 'cli',
    settings: { ack_message: '', max_segment_chars: 1200 },
    secret_configured: false, secret_ref_id: null,
    // runtime_id=null 历史形态：生效配置由最早创建 Runtime（created_at,id 排序）兜底承接
    runtime_id: null,
    created_at: hoursAgo(24 * 6), updated_at: hoursAgo(20),
  },
  {
    // DEF-015：Runtime 离线镜像通道——approvals/approve 均应 503 CHANNEL_RUNTIME_OFFLINE
    id: 'chan-wecom-offline', name: '企微客服机器人（Mock·Runtime离线）', channel_type: 'wecom',
    settings: {
      bot_id: 'mock-bot-support', app_id: '', agent_id: '',
      long_connection_url: 'ws://mock-wecom:8092/ws', outbound_url: '',
      secret_env: 'FA_WECOM_SUPPORT_SECRET',
      // v1.3.1 fe-align：bot_secret_ref 留空 → 回落 secret_env（兼容旧配置形态）
      bot_secret_ref: '',
      allowed_users: [], allowed_groups: [],
      require_mention: false, ack_message: '', max_segment_chars: 1200,
      write_approval_required: true, dedupe_ttl_seconds: 300, reconnect_max_seconds: 30, heartbeat_seconds: 15,
    },
    secret_configured: false, secret_ref_id: null,
    runtime_id: 'rt-sup-02', // 种子状态 offline → 控制面离线语义
    created_at: hoursAgo(24 * 4), updated_at: hoursAgo(3),
  },
]

// ---------------------------------------------------------------------------
// 写审批（DEF-015 / WC-006）——镜像 Runtime ApprovalStore 状态机
// ---------------------------------------------------------------------------

/** 存储形态镜像 runtime/channels/wecom.py ApprovalStore：status 为存储状态
 * （pending/approved/rejected），executed/failed/claimed 为执行标记；
 * 对外 status 由 approvalDerivedStatus 派生（executed > failed > 存储状态）。 */
export interface MockChannelApproval {
  id: string
  channel_id: string
  status: 'pending' | 'approved' | 'rejected'
  executed: boolean
  claimed: boolean
  failed: boolean
  failed_error: string | null
  user_id: string
  chat_id: string
  chat_type: 'single' | 'group'
  text: string
  msg_id: string
  session_key: string
  created_at: string
  decided_at: string | null
  decided_by: string | null
  result: Record<string, unknown> | null
  /** v1.3.1 F3 P1（t_25c04358）：决策来源 + 卡片展示字段，镜像 approval_payload。
   *  expires_at=null → approvalOut 按 created_at+通道 TTL 现算（MINOR-1 镜像）。 */
  expires_at: string | null
  /** v1.3.1 fe-align（P3-2）：Console 决策也真实落库 'console'（不再恒 null） */
  decided_via: 'wecom_command' | 'wecom_card' | 'console' | null
  decided_actor: string | null
  decided_by_verified: boolean
  /** v1.3.1 fe-align（契约 394b7223… +executed_at）：执行成功落库时间；
   *  未执行/拒绝/失败恒 null（镜像 ChannelApprovalOut.executed_at string|null） */
  executed_at: string | null
  card_state: ApprovalCardState | null
  card_sent_at: string | null
  card_updated_at: string | null
  card_recipients: string[]
  /** AUD-001/003 + MAJOR-1：审批原因/风险级/待执行与已执行调用（approval_payload 同源） */
  approval_reason: string
  risk_level: '' | 'read_only' | 'business_write' | 'privileged'
  pending_tool_calls: Record<string, unknown>[]
  executed_tool_calls: Record<string, unknown>[]
}

const mkApproval = (
  id: string, channelId: string, text: string, ageMin: number,
  extra: Partial<MockChannelApproval> = {},
): MockChannelApproval => ({
  id, channel_id: channelId, status: 'pending', executed: false, claimed: false,
  failed: false, failed_error: null,
  user_id: 'zhang.san', chat_id: 'finance-group-01', chat_type: 'group',
  text, msg_id: `msg-${id}`, session_key: `wecom:${channelId}:finance-group-01`,
  created_at: minutesAgo(ageMin), decided_at: null, decided_by: null, result: null,
  expires_at: null, decided_via: null, decided_actor: null, decided_by_verified: false,
  executed_at: null,
  card_state: null, card_sent_at: null, card_updated_at: null, card_recipients: [],
  approval_reason: '', risk_level: '', pending_tool_calls: [], executed_tool_calls: [],
  ...extra,
})

export const channelApprovals: MockChannelApproval[] = [
  // chan-wecom（rt-fin-01 online）：五态种子，最新在前由 handler reverse 保证。
  // v1.3.1 F3 P1（t_25c04358）：001 为「活卡片」（3 分钟前创建，TTL 900s → 剩余约 12 分钟），
  // 002 为过期卡片镜像（expires_at 已过 → card_state=expired，重连刷新语义）。
  mkApproval('apr-wecom-001', 'chan-wecom', '帮我把本月报销汇总提交给财务共享中心', 3, {
    card_state: 'pending', card_sent_at: minutesAgo(3),
    card_recipients: ['li.si', 'zhang.san'],
    // v1.3.4 P3-1：权威风险级种子（镜像后端 _approval_risk_level；额度调整=privileged 高危）
    risk_level: 'privileged',
    pending_tool_calls: [{ tool: 'credit.limit.update', risk_level: 'privileged', args: { limit: 500000 } }],
  }),
  mkApproval('apr-wecom-002', 'chan-wecom', '删除测试发票记录 INV-2026-0001', 95, {
    expires_at: minutesAgo(80), card_state: 'expired',
    card_sent_at: minutesAgo(95), card_updated_at: minutesAgo(80),
    card_recipients: ['li.si', 'zhang.san'],
  }),
  mkApproval('apr-wecom-003', 'chan-wecom', '把季度报表发送到管理群', 24 * 60, {
    status: 'approved', executed: true, decided_at: minutesAgo(24 * 60 - 5),
    // wecom_command 路径：decided_by 为配置字符串（approvers/allowed_users 回落），
    // 非显式登记 → decided_by_verified=false（MINOR-3 镜像）
    decided_by: 'zhang.san', decided_via: 'wecom_command', decided_actor: 'zhang.san',
    decided_by_verified: false,
    // v1.3.1 fe-align：执行成功落库 executed_at（决策后 1 分钟执行完成）
    executed_at: minutesAgo(24 * 60 - 4),
    card_state: 'approved', card_sent_at: minutesAgo(24 * 60), card_updated_at: minutesAgo(24 * 60 - 5),
    card_recipients: ['li.si', 'zhang.san'],
    result: { status: 'executed', reply: '已将季度报表发送到管理群。', segments: ['已将季度报表发送到管理群。'] },
  }),
  mkApproval('apr-wecom-004', 'chan-wecom', '修改供应商付款账户信息', 24 * 30, {
    status: 'rejected', decided_at: minutesAgo(24 * 30 - 8), decided_by: 'admin',
    // Console 决策：decided_by 取登录用户名，显式登记 → verified=true；无企微来源。
    // v1.3.1 fe-align（P3-2）：Console 决策真实落库 decided_via='console'；
    // 拒绝路径不执行 → executed_at 恒 null。
    decided_via: 'console',
    decided_by_verified: true,
    card_state: 'rejected', card_sent_at: minutesAgo(24 * 30), card_updated_at: minutesAgo(24 * 30 - 8),
    card_recipients: ['li.si', 'zhang.san'],
  }),
  // MAJOR-01 修复语义镜像：执行失败项 claimed 已释放、failed=true，可再次批准重试
  mkApproval('apr-wecom-005', 'chan-wecom', '批量导出本月发票明细到共享盘', 180, {
    status: 'approved', failed: true, failed_error: 'runner_TimeoutError',
    decided_at: minutesAgo(175),
    // wecom_card 路径：卡片按钮点击决策（actor 为企微 userid，大小写敏感，取证 U3）
    decided_by: 'li.si', decided_via: 'wecom_card', decided_actor: 'li.si',
    decided_by_verified: false,
    card_state: 'failed', card_sent_at: minutesAgo(180), card_updated_at: minutesAgo(175),
    card_recipients: ['li.si', 'zhang.san'],
  }),
  // v1.3.1 F3 P1（t_25c04358）：wecom_card 成功路径 —— 卡片按钮「同意」→ 执行成功。
  // 与 003（wecom_command）并列，全状态历史可查决策来源。
  mkApproval('apr-wecom-006', 'chan-wecom', '把上月对账单归档到财务共享盘', 300, {
    status: 'approved', executed: true, decided_at: minutesAgo(295),
    decided_by: 'li.si', decided_via: 'wecom_card', decided_actor: 'li.si',
    decided_by_verified: false,
    // v1.3.1 fe-align：卡片批准执行成功 → executed_at 落库（决策后 1 分钟）
    executed_at: minutesAgo(294),
    card_state: 'approved', card_sent_at: minutesAgo(300), card_updated_at: minutesAgo(295),
    card_recipients: ['li.si', 'zhang.san'],
    approval_reason: '财务共享盘写入（business_write）', risk_level: 'business_write',
    pending_tool_calls: [{ name: 'fs.archive', arguments: { target: 'finance-share' } }],
    executed_tool_calls: [{ name: 'fs.archive', call_id: 'call-006', arguments: { target: 'finance-share' } }],
    result: { status: 'executed', reply: '已归档上月对账单。', segments: ['已归档上月对账单。'] },
  }),
  // v1.3.1 F3 P1（t_25c04358）：四眼自批拒绝态（require_four_eyes=true）。
  // 发起人 zhang.san 点击自己任务的「同意」→ SELF_APPROVAL_FORBIDDEN：
  // 决策不落库（仍 pending 可被他人批准），卡片刷新为 self_forbidden 态。
  mkApproval('apr-wecom-007', 'chan-wecom', '调整供应商授信额度上限', 10, {
    user_id: 'zhang.san',
    decided_at: null, decided_by: null,
    // R1 INFO-2 对齐 BE：四眼拒绝在 record_decision_source 之前 return，
    // pending 单的 decided_via/decided_actor 保持 null（不预写来源）。
    decided_via: null, decided_actor: null, decided_by_verified: false,
    card_state: 'self_forbidden', card_sent_at: minutesAgo(10), card_updated_at: minutesAgo(8),
    card_recipients: ['li.si', 'zhang.san'],
    approval_reason: '授信额度变更（privileged）', risk_level: 'privileged',
    pending_tool_calls: [{ name: 'credit.limit.update', arguments: { vendor: 'V-001' } }],
  }),
  // chan-wecom-offline（rt-sup-02 offline）：列表/批准均应 503；
  // allowed_users 空（fail-closed）→ 无卡片收件人，卡片从未发出（card_state=null）
  mkApproval('apr-offline-001', 'chan-wecom-offline', '更新客户工单状态为已解决', 60, {
    user_id: 'wang.wu', chat_id: 'support-group-01', chat_type: 'group',
    session_key: 'wecom:chan-wecom-offline:support-group-01',
  }),
]

/** 派生对外状态（逐字镜像 runtime approval_state）：executed > failed > 存储状态。 */
export function approvalDerivedStatus(item: MockChannelApproval): ChannelApproval['status'] {
  if (item.executed) return 'executed'
  if (item.failed) return 'failed'
  return item.status
}

/** 镜像 MINOR-1：无 expires_at 的历史项按 created_at + 通道 TTL 现算
 * （settings 缺键取契约默认 900s，与运行期合并语义一致）。 */
export function approvalExpiresAt(item: MockChannelApproval): string {
  const ch = channels.find((c) => c.id === item.channel_id)
  const ttl = Number(ch?.settings.approval_ttl_seconds ?? 900)
  return new Date(Date.parse(item.created_at) + ttl * 1000).toISOString()
}

/** 对外审批项（镜像 approval_payload：不暴露 claimed/failed_error 内部标记）。 */
export function approvalOut(item: MockChannelApproval): ChannelApproval {
  // 逐字镜像 approval_payload 字段集：failed_error/claimed/channel_id 不对外暴露
  return {
    id: item.id,
    status: approvalDerivedStatus(item),
    executed: item.executed,
    user_id: item.user_id,
    chat_id: item.chat_id,
    chat_type: item.chat_type,
    text: item.text,
    msg_id: item.msg_id,
    session_key: item.session_key,
    created_at: item.created_at,
    expires_at: item.expires_at ?? approvalExpiresAt(item),
    decided_at: item.decided_at,
    decided_by: item.decided_by,
    decided_via: item.decided_via,
    decided_actor: item.decided_actor,
    decided_by_verified: item.decided_by_verified,
    // v1.3.1 fe-align（契约 394b7223…）：执行时间真实落库值对外输出
    executed_at: item.executed_at,
    card_state: item.card_state,
    card_sent_at: item.card_sent_at,
    card_updated_at: item.card_updated_at,
    // 镜像 approval_payload：收件人排序输出
    card_recipients: [...item.card_recipients].sort(),
    result: item.result,
    // AUD-001/003 + MAJOR-1：批准后可核验「到底执行了什么」
    approval_reason: item.approval_reason,
    risk_level: item.risk_level,
    pending_tool_calls: item.pending_tool_calls.map((t) => ({ ...t })),
    executed_tool_calls: item.executed_tool_calls.map((t) => ({ ...t })),
    tool_calls: item.pending_tool_calls.map((t) => String(t.name ?? '')),
  }
}

// ---------------------------------------------------------------------------
// v1.3.1 F3 P1（t_25c04358）：企微长连接运行态镜像
// 源：runtime/channels/manager.py _describe / _card_state / _card_attention /
//     _effective_status（MINOR-07）。Console GET /channels/{id}/status 经
//     Runtime action='state' 取 manager.state(name) → _describe(record)。
// ---------------------------------------------------------------------------

/** 长连接运行态内部存储形态；对外快照由 wecomChannelSnapshot 组装。 */
export interface MockWecomConnection {
  status: string
  connected: boolean
  subscribed: boolean
  reconnects: number
  heartbeats: number
  last_error: string | null
  connected_since: string | null
  /** 卡片台账计数（镜像 manager._card_state 的 channel.card_* 计数） */
  card_pending_events: number
  card_events: number
  card_sent: number
  card_send_failures: number
  card_decisions: number
  card_denied: number
  card_refreshes: number
}

export const wecomConnections: Record<string, MockWecomConnection> = {
  'chan-wecom': {
    status: 'connected', connected: true, subscribed: true,
    reconnects: 0, heartbeats: 2880, last_error: null, connected_since: hoursAgo(24 * 10),
    card_pending_events: 0, card_events: 5, card_sent: 5, card_send_failures: 0,
    card_decisions: 3, card_denied: 0, card_refreshes: 1,
  },
  // R1 MINOR-2：BE 状态机只有 8 个 STATUS_*（manager.py:64-72），无 disconnected；
  // 断线等待重连的真实 token 是 reconnecting（配 last_error 说明断因）。
  'chan-wecom-offline': {
    status: 'reconnecting', connected: false, subscribed: false,
    reconnects: 6, heartbeats: 0, last_error: '长连接已断开，等待重连', connected_since: null,
    card_pending_events: 0, card_events: 0, card_sent: 0, card_send_failures: 0,
    card_decisions: 0, card_denied: 0, card_refreshes: 0,
  },
}

/** 镜像 manager._card_attention 判定顺序：disabled > kicked > outbound_only > offline > ok。 */
export function deriveCardAttention(channel: Channel, conn: MockWecomConnection): WecomCardAttention {
  if (channel.settings.approval_card_enabled === false) return 'disabled'
  if (conn.status === 'kicked') return 'kicked'
  if (!channel.settings.long_connection_url) return 'outbound_only'
  if (!conn.connected) return 'offline'
  return 'ok'
}

/** 镜像 manager._describe（wecom 消费面子集）+ _effective_status（MINOR-07：
 *  连接活着时 connecting/reconnecting 归正 connected 并清 last_error）。 */
export function wecomChannelSnapshot(channel: Channel): Record<string, unknown> {
  const conn: MockWecomConnection = wecomConnections[channel.id] ?? {
    // R1 MINOR-2：兜底镜像 BE record 初始态 STATUS_IDLE（manager.py:93），
    // 不再使用 BE 不产出的 disconnected token。
    status: 'idle', connected: false, subscribed: false,
    reconnects: 0, heartbeats: 0, last_error: null, connected_since: null,
    card_pending_events: 0, card_events: 0, card_sent: 0, card_send_failures: 0,
    card_decisions: 0, card_denied: 0, card_refreshes: 0,
  }
  const s = channel.settings
  const attention = deriveCardAttention(channel, conn)
  let status = conn.status
  let lastError = conn.last_error
  if (conn.connected && (status === 'connecting' || status === 'reconnecting')) {
    status = 'connected'
    lastError = null
  }
  return {
    name: channel.name,
    channel_type: 'wecom',
    bot_id: s.bot_id ?? '',
    status,
    connected: conn.connected,
    protocol: 'wecom_aibot_ws',
    subscribed: conn.subscribed,
    long_connection: Boolean(s.long_connection_url),
    outbound: s.outbound_url ? 'http' : (s.long_connection_url ? 'ws' : 'none'),
    heartbeat_seconds: s.heartbeat_seconds ?? 15,
    reconnect_max_seconds: s.reconnect_max_seconds ?? 30,
    reconnects: conn.reconnects,
    heartbeats: conn.heartbeats,
    approval_card: {
      enabled: s.approval_card_enabled !== false,
      business_write: s.approval_card_business_write === true,
      attention,
      pending_events: conn.card_pending_events,
      events: conn.card_events,
      sent: conn.card_sent,
      send_failures: conn.card_send_failures,
      decisions: conn.card_decisions,
      denied: conn.card_denied,
      refreshes: conn.card_refreshes,
    },
    card_attention: attention,
    last_error: lastError,
    connected_since: conn.connected_since,
  }
}

export const secrets: SecretMeta[] = [
  { id: 'sec-provider', name: 'provider-api-key', configured: true, fingerprint: 'sha256:9f2c…mock', algorithm: 'AES-256-GCM', key_version: 3, rotated_at: hoursAgo(24 * 3), value: null, created_at: hoursAgo(24 * 20), updated_at: hoursAgo(24 * 3) },
  { id: 'sec-wecom', name: 'wecom-bot-secret', configured: true, fingerprint: 'sha256:a11b…mock', algorithm: 'AES-256-GCM', key_version: 1, rotated_at: null, value: null, created_at: hoursAgo(24 * 10), updated_at: hoursAgo(24 * 10) },
  { id: 'sec-mcp', name: 'mcp-crm-token', configured: true, fingerprint: 'sha256:b22c…mock', algorithm: 'AES-256-GCM', key_version: 1, rotated_at: null, value: null, created_at: hoursAgo(24 * 9), updated_at: hoursAgo(24 * 9) },
  // DEF-016：无任何引用的密钥（显式绑定与配置引用皆空 → 「无引用，可安全删除」分支）
  { id: 'sec-unused', name: 'unused-demo-secret', configured: true, fingerprint: 'sha256:c33d…mock', algorithm: 'AES-256-GCM', key_version: 1, rotated_at: null, value: null, created_at: hoursAgo(24 * 2), updated_at: hoursAgo(24 * 2) },
]

/** Secret 绑定关系（SecretBindingOut；独立于 SecretOut，经 /secret-bindings 返回）。
 * DEF-016：sec-wecom 刻意**无**显式绑定——chan-wecom 仅经 secret_ref_id 配置引用它，
 * 镜像人类实测场景（真实库中企微 bot 密钥无 SecretBinding 行，旧 UI 误报「无绑定，可安全删除」）。 */
export const secretBindings: SecretBinding[] = [
  { id: 'bind-1', secret_id: 'sec-provider', resource_type: 'provider', resource_id: 'prov-mock-qwen', purpose: 'api_key', created_at: hoursAgo(24 * 10) },
  { id: 'bind-2', secret_id: 'sec-provider', resource_type: 'provider', resource_id: 'prov-mock-gpt', purpose: 'api_key', created_at: hoursAgo(24 * 9) },
  { id: 'bind-4', secret_id: 'sec-mcp', resource_type: 'mcp', resource_id: 'mcp-crm', purpose: 'bearer_token', created_at: hoursAgo(24 * 9) },
]

// ---------------------------------------------------------------------------
// SEC-007 确认凭据（镜像 fa_confirmations；token 仅存 sha256，永不回显）
// ---------------------------------------------------------------------------

export interface MockConfirmation {
  id: string
  action: ConfirmationAction
  target_type: ConfirmationTargetType
  target_id: string
  intent_sha256: string
  reason: string
  status: ConfirmationStatus
  requested_by: string
  requested_at: string
  expires_at: string
  confirmed_by: string | null
  confirmed_at: string | null
  confirm_method: 'token' | 'approver' | null
  consumed_by: string | null
  consumed_at: string | null
  /** 内部字段：绝不序列化到任何响应 */
  token_sha256: string
}

export const confirmations: MockConfirmation[] = []

/** 镜像 settings.confirmation_ttl_seconds / confirmation_require_second_approver（默认值） */
export const confirmationSettings = { ttl_seconds: 300, require_second_approver: false }

// ---------------------------------------------------------------------------
// 配置模板 / 版本（ConfigTemplateOut / ConfigVersionOut）
// ---------------------------------------------------------------------------

/** DEF-017：公司默认 body 逐键镜像后端 default_runtime_config()（真实 Schema 合法）。
 * 旧种子的 preset_ref/profile_ref/mcp/session/memory/context_budget/logging/container
 * 均不在 RUNTIME_CONFIG_SCHEMA 内（additionalProperties:false 会拒绝），已全部移除。 */
export function defaultConfigBody(): ConfigBody {
  return defaultRuntimeConfig() as ConfigBody
}

function cloneBody(overrides: (b: ConfigBody) => void): ConfigBody {
  const b = defaultConfigBody()
  overrides(b)
  return b
}

/** UI-12（2026-11-24）：Runner 策略不再有独立种子——策略 = 配置 body 的 runner 段，
 * 全局默认取公司默认模板（defaultConfigBody().runner），Runtime 覆盖由
 * PUT /runner-policy 懒创建 name='runner-policy' 的 runtime 作用域模板产生
 * （镜像 runner_policy_service：GET 只读不懒创建，草稿由 PUT 产生）。 */

export const configTemplates: ConfigTemplate[] = [
  { id: 'tpl-global', name: '公司默认配置', scope_type: 'global', scope_id: '', schema_version: '1.0', created_by: 'usr-admin', body: defaultConfigBody(), created_at: hoursAgo(24 * 15), updated_at: hoursAgo(24) },
  {
    id: 'tpl-fin', name: '财务组模板', scope_type: 'runtime_group', scope_id: 'grp-finance', schema_version: '1.0', created_by: 'usr-editor',
    body: cloneBody((b) => { (b.runner as Record<string, unknown>).max_model_calls = 8; (b.provider as Record<string, unknown>).max_tokens = 2048 }),
    created_at: hoursAgo(24 * 14), updated_at: hoursAgo(6),
  },
  {
    id: 'tpl-sup', name: '客服组模板', scope_type: 'runtime_group', scope_id: 'grp-support', schema_version: '1.0', created_by: 'usr-editor',
    body: cloneBody((b) => { (b.runner as Record<string, unknown>).mode = 'complex'; (b.runner as Record<string, unknown>).max_model_calls = 12; (b.runner as Record<string, unknown>).max_tool_rounds = 4; b.tools = { allowed: ['query_ticket'], denied: [], max_tools_per_request: 16 } }),
    created_at: hoursAgo(24 * 11), updated_at: hoursAgo(20),
  },
  {
    id: 'tpl-dev', name: '研发组模板', scope_type: 'runtime_group', scope_id: 'grp-dev', schema_version: '1.0', created_by: 'usr-editor',
    body: cloneBody((b) => { (b.runner as Record<string, unknown>).mode = 'complex'; (b.runner as Record<string, unknown>).max_model_calls = 16; (b.runner as Record<string, unknown>).max_tool_rounds = 8; b.tools = { allowed: ['query_ticket', 'create_ticket'], denied: [], max_tools_per_request: 24 } }),
    created_at: hoursAgo(24 * 8), updated_at: hoursAgo(30),
  },
  {
    id: 'tpl-rt-fin01', name: 'finance-assistant-01 覆盖', scope_type: 'runtime', scope_id: 'rt-fin-01', schema_version: '1.0', created_by: 'usr-editor',
    body: cloneBody((b) => { (b.provider as Record<string, unknown>).temperature = 0.1; (b.runner as Record<string, unknown>).timeout_seconds = 180 }),
    created_at: hoursAgo(24 * 5), updated_at: hoursAgo(10),
  },
]

interface SeedVersion {
  id: string
  template_id: string
  version_no: number
  status: ConfigVersion['status']
  body: ConfigBody
  summary: string
  created_by: string
  age_hours: number
}

const seedVersions: SeedVersion[] = [
  { id: 'cv-global-v1', template_id: 'tpl-global', version_no: 1, status: 'published', body: defaultConfigBody(), summary: '初始公司默认配置', created_by: 'usr-admin', age_hours: 24 * 15 },
  { id: 'cv-global-v2', template_id: 'tpl-global', version_no: 2, status: 'published', body: cloneBody((b) => { (b.runner as Record<string, unknown>).timeout_seconds = 180 }), summary: '超时 60s→180s（热加载）', created_by: 'usr-editor', age_hours: 24 },
  { id: 'cv-fin-v1', template_id: 'tpl-fin', version_no: 1, status: 'published', body: cloneBody((b) => { (b.runner as Record<string, unknown>).max_model_calls = 8; (b.provider as Record<string, unknown>).max_tokens = 2048 }), summary: '财务组初始模板', created_by: 'usr-editor', age_hours: 24 * 14 },
  { id: 'cv-fin-v2', template_id: 'tpl-fin', version_no: 2, status: 'published', body: cloneBody((b) => { (b.runner as Record<string, unknown>).max_model_calls = 8; (b.provider as Record<string, unknown>).max_tokens = 2048; (b.runner as Record<string, unknown>).timeout_seconds = 90 }), summary: '超时 120s→90s（热加载）', created_by: 'usr-editor', age_hours: 24 * 2 },
  { id: 'cv-fin-v3', template_id: 'tpl-fin', version_no: 3, status: 'validated', body: cloneBody((b) => { (b.runner as Record<string, unknown>).max_model_calls = 10; (b.runner as Record<string, unknown>).timeout_seconds = 90; b.provider = { base_url: 'http://mock-llm:8090/v1', model: 'mock-gpt-4o', temperature: 0.2, max_tokens: 2048 } }), summary: '切换 Provider 至 Mock GPT-4o + 预算 8→10（组件重启）', created_by: 'usr-editor', age_hours: 6 },
  { id: 'cv-fin-v4', template_id: 'tpl-fin', version_no: 4, status: 'draft', body: cloneBody((b) => { (b.runner as Record<string, unknown>).max_model_calls = 10; (b.runner as Record<string, unknown>).timeout_seconds = 90; b.provider = { base_url: 'http://mock-llm:8090/v1', model: 'mock-gpt-4o', temperature: 0.2, max_tokens: 4096 } }), summary: '输出上限 2048→4096（草稿）', created_by: 'usr-editor', age_hours: 2 },
  { id: 'cv-sup-v1', template_id: 'tpl-sup', version_no: 1, status: 'published', body: cloneBody((b) => { (b.runner as Record<string, unknown>).mode = 'complex'; (b.runner as Record<string, unknown>).max_model_calls = 12; (b.runner as Record<string, unknown>).max_tool_rounds = 4; b.tools = { allowed: ['query_ticket'], denied: [], max_tools_per_request: 16 } }), summary: '客服组初始模板', created_by: 'usr-editor', age_hours: 24 * 11 },
  { id: 'cv-dev-v1', template_id: 'tpl-dev', version_no: 1, status: 'published', body: cloneBody((b) => { (b.runner as Record<string, unknown>).mode = 'complex'; (b.runner as Record<string, unknown>).max_model_calls = 16; (b.runner as Record<string, unknown>).max_tool_rounds = 8; b.tools = { allowed: ['query_ticket', 'create_ticket'], denied: [], max_tools_per_request: 24 }; (b.provider as Record<string, unknown>).vision = { enabled: true, max_images: 6, max_bytes: 10485760, provider: 'vl' }; b.providers = [{ name: 'vl', label: '视觉模型', base_url: 'http://vl:8001/v1', model: 'qwen-vl-max', api_key_ref: 'provider-api-key' }] }), summary: '研发组初始模板', created_by: 'usr-editor', age_hours: 24 * 8 },
  { id: 'cv-rt01-v1', template_id: 'tpl-rt-fin01', version_no: 1, status: 'published', body: cloneBody((b) => { (b.provider as Record<string, unknown>).temperature = 0.1; (b.runner as Record<string, unknown>).timeout_seconds = 180 }), summary: 'rt-fin-01 低温度覆盖', created_by: 'usr-editor', age_hours: 24 * 5 },
]

export const configVersions: ConfigVersion[] = []

export async function initConfigVersions(): Promise<void> {
  // [WIRE] 镜像后端事实：apply_status 只在该版本真正被某 Runtime 应用后才为 applied
  // （mark_applied/_refresh_version_status）；仅发布未应用的版本 wire status 仍为 published
  const appliedIds = new Set(runtimes.map((r) => r.applied_version_id).filter((x): x is string => !!x))
  for (const s of seedVersions) {
    // DEF-017：body_sha256 = sha256(canonical_json(body))，etag = body_sha256（后端同源）
    const hash = await sha256Hex(canonicalJsonString(s.body))
    const isApplied = s.status === 'published' && appliedIds.has(s.id)
    configVersions.push({
      id: s.id,
      template_id: s.template_id,
      version_no: s.version_no,
      status: s.status,
      // 后端 apply_status CHECK：''|applying|applied|failed|rolled_back（无 not_applied）
      apply_status: isApplied ? 'applied' : '',
      schema_version: '1.0',
      body: s.body,
      body_sha256: hash,
      change_summary: s.summary,
      created_by: s.created_by,
      created_at: hoursAgo(s.age_hours),
      published_at: s.status === 'published' ? hoursAgo(s.age_hours - 1) : null,
      applied_at: isApplied ? hoursAgo(s.age_hours - 1.5) : null,
      rolled_back_at: null,
      etag: hash,
    })
  }
}

// ---------------------------------------------------------------------------
// Operation / Test / Audit / Backup 历史
// ---------------------------------------------------------------------------

export const operations: Operation[] = []
export const tests: TestRun[] = []
/** 灰度发布（镜像后端 canary_service：pilot → 25% → 50% → 100% → succeeded） */
export const canaries: Canary[] = []
export const auditEvents: AuditEvent[] = []
export const backups: Backup[] = [
  { id: 'bk-001', status: 'succeeded', size_bytes: 4_812_331, file_path: '/var/backups/flash-agent/fa-20260718.db.gz', checksum: '9f2c…mock', error_message: null, started_at: hoursAgo(20), completed_at: hoursAgo(19.9) },
  { id: 'bk-002', status: 'succeeded', size_bytes: 4_903_112, file_path: '/var/backups/flash-agent/fa-20260719.db.gz', checksum: 'a11b…mock', error_message: null, started_at: hoursAgo(4), completed_at: hoursAgo(3.9) },
]

export function appendAudit(partial: Omit<AuditEvent, 'id' | 'created_at'>): AuditEvent {
  const ev: AuditEvent = { id: nextId('audit'), created_at: nowIso(), ...partial }
  auditEvents.unshift(ev)
  return ev
}

function seedOperations(): void {
  const mk = (
    id: string, runtimeId: string, type: Operation['operation_type'], status: Operation['status'],
    ageMin: number, by: string, summary: string,
  ): Operation => {
    const rt = runtimes.find((r) => r.id === runtimeId)
    return {
      id,
      runtime_id: runtimeId,
      node_id: rt?.node_id ?? null,
      operation_type: type,
      status,
      phase: status === 'succeeded' ? 'done' : status === 'failed' ? 'failed' : 'health_check',
      requested_by: by,
      error_code: status === 'failed' ? 'HEALTH_CHECK_FAILED' : null,
      error_message: status === 'failed' ? '健康检查未在 60s 内通过' : null,
      created_at: minutesAgo(ageMin),
      started_at: minutesAgo(ageMin - 0.1),
      finished_at: minutesAgo(ageMin - 1),
      params: { reason: '演示历史操作' },
      result: { summary, healthy_after: status === 'succeeded', per_runtime: [{ runtime_id: runtimeId, status: status === 'succeeded' ? 'applied' : 'failed', error_code: status === 'failed' ? 'HEALTH_CHECK_FAILED' : null, message: summary }] },
      events: [
        { id: `${id}-e1`, sequence: 1, phase: 'accepted', status: 'accepted', message: '操作已接受', created_at: minutesAgo(ageMin) },
        { id: `${id}-e2`, sequence: 2, phase: 'done', status, message: summary, created_at: minutesAgo(ageMin - 1) },
      ],
    }
  }
  operations.push(
    mk('op-seed-01', 'rt-fin-01', 'config_apply', 'succeeded', 60 * 20, 'usr-ops', '配置 v2 应用成功'),
    mk('op-seed-02', 'rt-fin-02', 'restart', 'succeeded', 60 * 8, 'usr-ops', '重启完成，健康检查通过'),
    mk('op-seed-03', 'rt-sup-02', 'restart', 'failed', 60 * 3, 'usr-ops', '节点离线，操作失败'),
    mk('op-seed-04', 'rt-dev-01', 'upgrade', 'succeeded', 60 * 30, 'usr-admin', '镜像升级 1.0.0 完成'),
    mk('op-seed-05', 'rt-fin-03', 'config_apply', 'unknown', 40, 'usr-ops', '网关断连，结果未知，待对账'),
  )
}

function seedTests(): void {
  const mk = (
    id: string, runtimeId: string, level: TestRun['level'], status: TestRun['status'],
    ageMin: number, ttft: number, ttfv: number, total: number,
  ): TestRun => {
    return {
      id,
      runtime_id: runtimeId,
      level,
      level_label: level,
      mode: 'fast_tool',
      status,
      created_by: 'usr-tester',
      created_at: minutesAgo(ageMin),
      finished_at: minutesAgo(ageMin - 0.2),
      test_session_id: `sess-${id}`,
      request: { level, mode: 'fast_tool', prompt: '查询发票 INV-2026-0001 的状态', tool_policy: 'read_only', timeout_seconds: 120, save_transcript: true },
      metrics: { model_calls: 2, tool_rounds: 1, ttft_ms: ttft, ttfv_ms: ttfv, total_ms: total, recovery_calls: 0, prompt_tokens: 1850, completion_tokens: 240, level, test_session_id: `sess-${id}` },
      result: {
        passed: status === 'succeeded',
        finish_reason: status === 'succeeded' ? 'stop' : 'error',
        state: status === 'succeeded' ? 'completed' : 'failed',
        stop_reason: status === 'succeeded' ? 'stop' : 'error',
        errors: status === 'failed' ? ['PROVIDER_TIMEOUT: Mock Provider 超时'] : [],
        engine: 'mock-runner',
        summary: status === 'succeeded' ? '发票 INV-2026-0001 已入账，金额 ¥12,800.00（含税）。' : '',
        test_session_id: `sess-${id}`,
      },
    }
  }
  tests.push(
    mk('test-seed-01', 'rt-fin-01', 'health', 'succeeded', 60 * 5, 210, 260, 1800),
    mk('test-seed-02', 'rt-fin-01', 'provider', 'succeeded', 60 * 4, 350, 410, 2600),
    mk('test-seed-03', 'rt-fin-01', 'mcp', 'succeeded', 60 * 3, 300, 380, 2100),
    mk('test-seed-04', 'rt-fin-01', 'agent_e2e', 'succeeded', 60 * 2, 420, 510, 3900),
    mk('test-seed-05', 'rt-fin-02', 'agent_e2e', 'failed', 90, 0, 0, 120000),
    mk('test-seed-06', 'rt-sup-01', 'release_smoke', 'succeeded', 60 * 26, 380, 450, 4200),
  )
  // v1.3.4 P3-4 演示种子：unresolved_tool_intent（fail-closed 正确拦截；status 仍 failed，
  // 镜像后端 _unresolved_tool_intent_result：state=incomplete + UNRESOLVED_TOOL_INTENT 错误）
  const unresolved = mk('test-seed-07', 'rt-fin-01', 'agent_e2e', 'failed', 45, 0, 0, 8000)
  // simulate=fail：computeTest 对终态种子仍按时间线重算 status，缺省会把 failed 翻成 succeeded
  unresolved.request = { ...unresolved.request, simulate: 'fail' }
  unresolved.result = {
    ...unresolved.result!,
    finish_reason: 'unresolved_tool_intent',
    stop_reason: 'unresolved_tool_intent',
    errors: ['UNRESOLVED_TOOL_INTENT: 无法解析为受支持的工具调用，已 fail-closed 拦截'],
    summary: '',
  }
  tests.push(unresolved)
  // R1-MINOR-4：预置用例（case_id）演示种子 —— 让列表「模拟模型」分栏在演示里可见
  // （此前无任何 model_source='fixture' 记录，分栏恒为空）。
  // 镜像后端 case_runner.py:141-160 预置用例路径：model_source=fixture + 业务字段；
  // single_mcp_read 见 shared/protocols/test_cases.py:177-197（无 business_assertion →
  // evaluate_task 返回 unknown/no_business_assertion/unverified，technical_passed 独立）。
  const fixture = mk('test-seed-08', 'rt-fin-01', 'agent_e2e', 'succeeded', 30, 360, 430, 3200)
  fixture.request = {
    ...fixture.request,
    case_id: 'single_mcp_read',
    mode: 'fast_tool',
    prompt: '检索合同模板相关政策，并给出一句话结论。',
    tool_policy: 'read_only',
    timeout_seconds: 20,
  }
  fixture.result = {
    ...fixture.result!,
    model_source: 'fixture',
    model_finish_reason: 'stop',
    technical_passed: true,
    task_status: 'unknown',
    task_reason: 'no_business_assertion',
    evaluation_basis: 'unverified',
    missing_steps: [],
  }
  tests.push(fixture)
}

function seedAudit(): void {
  const actions: Array<[string, string, string, string, AuditEvent['outcome']]> = [
    ['user.login', 'user', 'usr-admin', '登录成功', 'success'],
    ['config.publish', 'config_version', 'cv-fin-v2', '发布财务组配置 v2', 'success'],
    ['config.apply', 'runtime', 'rt-fin-01', '应用配置 v2', 'success'],
    ['runtime.restart', 'runtime', 'rt-fin-02', '重启 Runtime', 'success'],
    ['secret.rotate', 'secret', 'sec-provider', '轮换 Provider 密钥', 'success'],
    ['config.publish', 'config_version', 'cv-fin-v3', '尝试发布（权限不足）', 'denied'],
    ['user.login', 'user', 'usr-viewer', '登录成功', 'success'],
    ['mcp.test_tool', 'mcp_server', 'mcp-crm', '测试工具 query_ticket', 'success'],
    ['runtime.restart', 'runtime', 'rt-sup-02', '重启失败：节点离线', 'failure'],
    ['backup.create', 'backup', 'bk-002', '创建备份', 'success'],
    ['test.create', 'runtime', 'rt-fin-01', '发起 L4 E2E 测试', 'success'],
    ['user.role_change', 'user', 'usr-ops-fin', '授予财务组 runtime_admin', 'success'],
  ]
  actions.forEach(([action, targetType, targetId, msg, outcome], i) => {
    auditEvents.push({
      id: `audit-seed-${String(i + 1).padStart(2, '0')}`,
      created_at: minutesAgo(30 * (i + 1)),
      actor_id: outcome === 'denied' ? 'usr-editor' : i % 3 === 0 ? 'usr-admin' : 'usr-ops',
      actor_type: 'user',
      actor_name: outcome === 'denied' ? '配置编辑者' : i % 3 === 0 ? '系统管理员' : '运行时管理员',
      action,
      target_type: targetType,
      target_id: targetId,
      outcome,
      ip_address: `10.20.3.${40 + i}`,
      request_id: uuid(),
      detail: { message: msg },
      before_sha256: null,
      after_sha256: null,
      prev_chain_hash: null,
      chain_hash: null,
    })
  })

  // t_59fa6533（v1.2 F2）：HTTP 工具审计种子（镜像 shared/protocols/tool_audit.py：
  // action=tool.http_request、target_type=tool、target_id=工具名、actor_type=runtime、
  // request_id=call_id、detail=21 字段 EVENT_FIELDS 键序；敏感头只留 sha256:16hex 指纹，
  // 明文 token/Authorization 零出现——设计包 §12 grep 0 命中口径）。
  const toolSeeds: Array<{
    id: string; minutes: number; runtimeId: string; tool: string; risk: string
    approvalId: string | null; method: string; url: string; host: string; port: number
    status: number | null; bytes: number; duration: number; redirects: number
    truncated: boolean; sensitive: Record<string, string>
    budget: { sequence: number; used: number; limit: number }
    outcome: 'success' | 'failure'; errorCode: string | null; blockedReason: string | null
  }> = [
    {
      id: 'audit-tool-01', minutes: 12, runtimeId: 'rt-fin-01', tool: 'http_request',
      risk: 'read_only', approvalId: null, method: 'GET',
      url: 'https://api.example.com/v1/tickets?status=open', host: 'api.example.com', port: 443,
      status: 200, bytes: 48213, duration: 342, redirects: 0, truncated: false,
      sensitive: { authorization: 'sha256:9f2c41aa77b0d3e5' },
      budget: { sequence: 1, used: 1, limit: 8 },
      outcome: 'success', errorCode: null, blockedReason: null,
    },
    {
      id: 'audit-tool-02', minutes: 25, runtimeId: 'rt-fin-01', tool: 'http_request',
      risk: 'read_only', approvalId: null, method: 'GET',
      url: 'https://internal.corp.example/admin', host: 'internal.corp.example', port: 443,
      status: null, bytes: 0, duration: 3, redirects: 0, truncated: false,
      sensitive: {},
      budget: { sequence: 2, used: 2, limit: 8 },
      outcome: 'failure', errorCode: 'HTTP_HOST_DENIED',
      blockedReason: '主机命中 denied_hosts（denied 永远优先于 allowed）',
    },
    {
      id: 'audit-tool-03', minutes: 48, runtimeId: 'rt-fin-02', tool: 'http_request_write',
      risk: 'privileged', approvalId: 'apr-http-0001', method: 'POST',
      url: 'https://api.example.com/v1/orders', host: 'api.example.com', port: 443,
      status: 201, bytes: 1204, duration: 518, redirects: 0, truncated: false,
      sensitive: { authorization: 'sha256:9f2c41aa77b0d3e5', 'x-api-key': 'sha256:4b7e2d1c90a8f635' },
      budget: { sequence: 1, used: 1, limit: 8 },
      outcome: 'success', errorCode: null, blockedReason: null,
    },
    {
      id: 'audit-tool-04', minutes: 75, runtimeId: 'rt-fin-02', tool: 'http_request',
      risk: 'read_only', approvalId: null, method: 'GET',
      url: 'https://api.example.com/v1/reports/daily', host: 'api.example.com', port: 443,
      status: null, bytes: 0, duration: 1, redirects: 0, truncated: false,
      sensitive: {},
      budget: { sequence: 9, used: 8, limit: 8 },
      outcome: 'failure', errorCode: 'HTTP_BUDGET_EXCEEDED',
      blockedReason: '单 run 出网预算已用尽（8/8）',
    },
  ]
  toolSeeds.forEach((s) => {
    const createdAt = minutesAgo(s.minutes)
    const callId = `call-${s.id}`
    const event = {
      ts: createdAt,
      runtime_id: s.runtimeId,
      session_key: `sess-${s.runtimeId}-http`,
      call_id: callId,
      tool: s.tool,
      risk_level: s.risk,
      approval_id: s.approvalId,
      method: s.method,
      url: s.url,
      host: s.host,
      port: s.port,
      status: s.status,
      bytes_read: s.bytes,
      duration_ms: s.duration,
      redirects: s.redirects,
      truncated: s.truncated,
      sensitive_headers: s.sensitive,
      budget: s.budget,
      outcome: s.outcome,
      error_code: s.errorCode,
      blocked_reason: s.blockedReason,
    }
    auditEvents.push({
      id: s.id,
      created_at: createdAt,
      // 工具审计 actor 为 runtime（actor_id 是用户外键，设备归属走 runtime_id 列）
      actor_id: null,
      actor_type: 'runtime',
      actor_name: null,
      runtime_id: s.runtimeId,
      action: 'tool.http_request',
      target_type: 'tool',
      target_id: s.tool,
      outcome: s.outcome,
      ip_address: null,
      request_id: callId,
      detail: event,
      // SEC-005 全库不变式：before/after 哈希均非空（NO_PRIOR_VALUE / 脱敏快照）
      before_sha256: 'e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855',
      after_sha256: 'a1b2c3d4e5f60718293a4b5c6d7e8f90123456789abcdef0123456789abcdef0',
      prev_chain_hash: null,
      chain_hash: null,
    })
  })
}

// ---------------------------------------------------------------------------
// 初始化
// ---------------------------------------------------------------------------

let initialized = false

export async function initDb(): Promise<void> {
  if (initialized) return
  await initUserPasswords()
  await initArtifactHashes()
  await initConfigVersions()
  seedOperations()
  seedTests()
  seedAudit()
  initialized = true
}