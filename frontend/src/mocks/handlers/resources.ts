/**
 * 资源 handlers：nodes / runtimes / groups / providers / profiles / mcp / channels / secrets。
 * [CONTRACT] 镜像后端真实契约（73 paths）的 lean 输出 Schema：
 *  - NodeOut 无 docker_version/containers/capacity/node_name/components；
 *    RuntimeOut 含 tags/model（CM-006/CM-003），标签存储镜像 fa_runtime_tags（runtimeTags）。
 *  - ProviderPresetOut/McpServerOut/ChannelOut 无 etag/health/connection_status/secret_name（B-09 由 secret_configured 推导）。
 *  - SecretOut（B-06）：configured/fingerprint，无 masked_value/bindings；请求字段为 value；绑定独立 /secret-bindings。
 *  - 路由：mcp discover 为 /discover（斜杠）、secret rotate 为 /rotate（斜杠）、reveal/rekey 为冒号、node enrollment 为 /enrollment。
 * 后端缺口（不假装实现，模块已降级 M-10）：mcp 工具级 test。
 * provider 连接验证已由 CR-003 discover-models（PV-005）承接，不再依赖 :test-connection。
 */
import { http } from 'msw'
import type {
  GroupCanaryRequest,
  Channel,
  ChannelInput,
  ConfigBody,
  CreateArtifactRequest,
  CreateNodeRequest,
  CreateProfileRequest,
  CreateRuntimeGroupRequest,
  CreateRuntimeRequest,
  CreateSecretBindingRequest,
  CreateSecretRequest,
  DiscoveredModel,
  McpServerInput,
  McpServerPatch,
  McpTool,
  ProviderDiscoverModelsInput,
  ProviderPresetInput,
  RotateSecretRequest,
  SecretReferrer,
} from '@/api/types'
import {
  LIMITS,
  validateAllowedTools,
  validateMcpForm,
  validateProviderForm,
  validateRuntimeName,
  validateSecretName,
  validateSecretValue,
} from '@/utils/validation'
import {
  coerceTokenLimit,
  CONTEXT_WINDOW_TOKENS_MIN,
  CONTEXT_WINDOW_TOKENS_DEFAULT,
  jsonStringifyExact,
  MAX_TOKENS_DEFAULT,
  MIN_OUTPUT_TOKENS,
  maxInputTokens,
  maxOutputTokens,
} from '@/utils/configSchema'
import {
  assertBotIdAvailable,
  assertChannelLimit,
  CHANNEL_TYPES,
  ChannelSettingError,
  ChannelWriteError,
  channelSettingsSchemaPayload,
  normalizeChannelSettings,
  resolveChannelRuntimeScope,
} from '@/utils/channelContract'
import { hasGlobalPermission, hasPermission, hasRuntimeScope } from '@/utils/permissions'
import { normalizeTags, sortTags, sqliteLower } from '@/api/modules/runtime-tags'
import { registerEnrollmentToken, enrollmentTokens } from './device'
import { nodeDeploymentCommand, runtimeDeploymentCommand } from '../enrollmentCommand'
import { containerStateFor, forcePurgeGate } from '../provisioningState'
import { runtimeTeardownCommand } from '@/utils/provisioning'
import { API, auditFailure, auditSuccess, fail, guarded, ok, okPage, paginate } from '../helpers'
import {
  confirmationAuditDetail,
  consumeConfirmation,
  enforceConfirmation,
  mcpChangeIsHighRisk,
  readConfirmationHeaders,
} from '../confirmationService'
import {
  approvalDerivedStatus,
  approvalOut,
  artifacts,
  canaries,
  channelApprovals,
  channels,
  configVersions,
  mcpServers,
  nextId,
  nodes,
  nowIso,
  operations,
  profiles,
  providers,
  runtimeGroups,
  runtimes,
  runtimeTags,
  secretBindings,
  secrets,
  sha256Hex,
  tests,
  uuid,
  wecomChannelSnapshot,
} from '../db'

/** CR-003 模拟上游模型目录：形状镜像 Mock LLM GET /v1/models 的 data 条目
 * （id/created/owned_by）；id 与种子 Provider 的 model_id 对应。 */
/** enrollment ttl_seconds Query(3600, ge=60, le=86400) 镜像；非法返回 null（调用方回 400 VALIDATION_ERROR） */
function parseEnrollmentTtl(request: Request): number | null {
  const raw = new URL(request.url).searchParams.get('ttl_seconds')
  if (raw === null) return 3600
  const n = Number(raw)
  if (!Number.isInteger(n) || n < 60 || n > 86400) return null
  return n
}

const MOCK_DISCOVERED_MODELS: DiscoveredModel[] = [
  { id: 'mock-qwen-max', created: 1700000000, owned_by: 'mock' },
  { id: 'mock-qwen-plus', created: 1700000000, owned_by: 'mock' },
  { id: 'mock-gpt-4o', created: 1700000000, owned_by: 'mock' },
]

/** 配置 body 为自由 dict（仅 runner/provider/tools 为约定段），引用检查以序列化包含判断（mock 启发式）。 */
function bodyReferences(body: ConfigBody, id: string): boolean {
  // MINOR-2（t_5743161e）：jsonStringifyExact —— body 可能含 >2^53 精确 BigInt 整数
  return jsonStringifyExact(body).includes(id)
}

// --- DEF-016：密钥配置引用（镜像后端 secret_service.secret_referrers / list_referrers） ---
/** 镜像后端 _REFERRER_TYPE_ORDER：provider → mcp → channel */
const REFERRER_TYPE_ORDER: Record<string, number> = { provider: 0, mcp: 1, channel: 2 }

/**
 * 镜像后端 secret_referrers()：扫描 Provider/MCP/Channel 的 secret_ref_id 直接引用。
 * GET /secrets/{id}/referrers 与 DELETE 守卫**共用此函数**（后端同源设计），
 * 保证「页面展示的引用」与「409 拒绝删除的依据」逐条一致。
 * 排序镜像 list_referrers()：(类型序, name, resource_id) 升序。
 */
function computeSecretReferrers(secretId: string): SecretReferrer[] {
  const refs: SecretReferrer[] = [
    ...providers.filter((r) => r.secret_ref_id === secretId)
      .map((r) => ({ resource_type: 'provider' as const, resource_id: r.id, name: r.name })),
    ...mcpServers.filter((r) => r.secret_ref_id === secretId)
      .map((r) => ({ resource_type: 'mcp' as const, resource_id: r.id, name: r.name })),
    ...channels.filter((r) => r.secret_ref_id === secretId)
      .map((r) => ({ resource_type: 'channel' as const, resource_id: r.id, name: r.name })),
  ]
  return refs.sort((a, b) => {
    const ta = REFERRER_TYPE_ORDER[a.resource_type] ?? 99
    const tb = REFERRER_TYPE_ORDER[b.resource_type] ?? 99
    if (ta !== tb) return ta - tb
    if (a.name !== b.name) return a.name < b.name ? -1 : 1
    if (a.resource_id !== b.resource_id) return a.resource_id < b.resource_id ? -1 : 1
    return 0
  })
}

// --- B-11/N-M2：artifact 校验镜像后端 resource_service（ME-003 防目录穿越） ------
const ARTIFACT_KINDS = ['SOUL', 'AGENTS', 'SKILL', 'USER', 'MEMORY', 'OTHER']
const MARKDOWN_KINDS = new Set(['SOUL', 'AGENTS', 'SKILL', 'USER', 'MEMORY'])
const DEFAULT_ARTIFACT_PATHS: Record<string, string> = { SOUL: 'SOUL.md', AGENTS: 'AGENTS.md' }
const MAX_ARTIFACT_BYTES = 256 * 1024

/** 镜像 normalize_artifact_path：合法返回规范化路径，非法返回与后端同码的 400 响应 */
function normalizeArtifactPath(kind: string, path: string | null | undefined): { path: string } | { error: Response } {
  if (!ARTIFACT_KINDS.includes(kind))
    return { error: fail(400, 'INVALID_ARTIFACT_KIND', "kind 必须是 ['AGENTS', 'MEMORY', 'OTHER', 'SKILL', 'SOUL', 'USER']") }
  const candidate = (path || DEFAULT_ARTIFACT_PATHS[kind] || '').trim()
  if (!candidate) return { error: fail(400, 'ARTIFACT_PATH_REQUIRED', 'artifact path 不能为空') }
  if (candidate.length > 200) return { error: fail(400, 'ARTIFACT_PATH_TOO_LONG', 'artifact path 过长') }
  if (candidate.includes('\\') || candidate.includes('\x00') || candidate.includes(':'))
    return { error: fail(400, 'ARTIFACT_PATH_INVALID', 'path 不允许反斜杠/盘符/控制字符') }
  if (candidate.startsWith('/') || candidate.startsWith('~'))
    return { error: fail(400, 'ARTIFACT_PATH_ABSOLUTE', 'path 必须是相对路径') }
  if (candidate.split('/').some((part) => part === '' || part === '.' || part === '..'))
    return { error: fail(400, 'ARTIFACT_PATH_TRAVERSAL', 'path 不允许空片段、. 或 ..') }
  if (!/^[A-Za-z0-9._/-]+$/.test(candidate))
    return { error: fail(400, 'ARTIFACT_PATH_INVALID', 'path 含不允许的字符') }
  if (MARKDOWN_KINDS.has(kind) && !candidate.endsWith('.md'))
    return { error: fail(400, 'ARTIFACT_EXTENSION', `${kind} 只允许 .md 文件`) }
  return { path: candidate }
}

/** 镜像 ArtifactCreate（pydantic）字段校验：kind Literal / path max 200 / body 1..262144 字符 */
function validateArtifactCreate(body: CreateArtifactRequest): Response | null {
  const fields: { loc: string[]; type: string; msg: string }[] = []
  if (!ARTIFACT_KINDS.includes(body.kind))
    fields.push({ loc: ['body', 'kind'], type: 'literal_error', msg: `Input should be ${ARTIFACT_KINDS.map((k) => `'${k}'`).join(', ')}` })
  if (body.path != null && body.path.length > 200)
    fields.push({ loc: ['body', 'path'], type: 'string_too_long', msg: 'String should have at most 200 characters' })
  if (typeof body.body !== 'string')
    fields.push({ loc: ['body', 'body'], type: 'string_type', msg: 'Input should be a valid string' })
  else if (body.body.length < 1)
    fields.push({ loc: ['body', 'body'], type: 'string_too_short', msg: 'String should have at least 1 character' })
  else if (body.body.length > 262144)
    fields.push({ loc: ['body', 'body'], type: 'string_too_long', msg: 'String should have at most 262144 characters' })
  if (fields.length) return fail(400, 'VALIDATION_ERROR', '请求参数校验失败', { fields })
  return null
}

/** 镜像 RuntimeGroupMembers（pydantic）：runtime_ids string[] minItems=1 maxItems=200。
 *  后端 RequestValidationError 统一映射 400 VALIDATION_ERROR（console/api/errors.py:119，
 *  实机验证空数组 → 400），故用 400（而非 FastAPI 默认的校验状态码），与真实后端状态码一致。 */
function validateMemberIds(v: unknown): Response | null {
  const fields: { loc: (string | number)[]; type: string; msg: string }[] = []
  if (!Array.isArray(v)) {
    fields.push({ loc: ['body', 'runtime_ids'], type: 'list_type', msg: 'Input should be a valid list' })
  } else if (v.some((x) => typeof x !== 'string')) {
    fields.push({ loc: ['body', 'runtime_ids'], type: 'string_type', msg: 'Input should be a valid string' })
  } else if (v.length < 1) {
    fields.push({ loc: ['body', 'runtime_ids'], type: 'too_short', msg: 'List should have at least 1 item after validation, not 0' })
  } else if (v.length > 200) {
    fields.push({ loc: ['body', 'runtime_ids'], type: 'too_long', msg: 'List should have at most 200 items after validation, not ' + v.length })
  }
  if (fields.length) return fail(400, 'VALIDATION_ERROR', '请求参数校验失败', { fields })
  return null
}

/** 镜像 ChannelCreate/ChannelPatch pydantic 字段校验 → 400 VALIDATION_ERROR。
 *  后端 RequestValidationError 统一映射 400（console/api/errors.py:119；OpenAPI 静态声明的
 *  FastAPI 默认校验状态码与实机不符 —— t_ac432fa3 真实后端探针 B8 实测），details.fields=[{loc,type,msg}]。 */
function validateChannelPydantic(body: Partial<ChannelInput>, patch: boolean): Response | null {
  const fields: { loc: string[]; type: string; msg: string }[] = []
  const strField = (key: 'name' | 'runtime_id' | 'secret_ref_id', maxLen: number, required: boolean, nullable: boolean) => {
    const v = body[key]
    if (v === undefined) {
      if (required) fields.push({ loc: ['body', key], type: 'missing', msg: 'Field required' })
      return
    }
    if (v === null) {
      if (!nullable) fields.push({ loc: ['body', key], type: 'string_type', msg: 'Input should be a valid string' })
      return
    }
    if (typeof v !== 'string') {
      fields.push({ loc: ['body', key], type: 'string_type', msg: 'Input should be a valid string' })
      return
    }
    if (required && v.length < 1)
      fields.push({ loc: ['body', key], type: 'string_too_short', msg: 'String should have at least 1 character' })
    if (v.length > maxLen)
      fields.push({ loc: ['body', key], type: 'string_too_long', msg: `String should have at most ${maxLen} characters` })
  }
  // name：Create 必填非空；Patch 可省略/null（null=保持），提供时 1~128
  strField('name', 128, !patch || body.name !== undefined, patch)
  strField('runtime_id', 64, false, true)
  strField('secret_ref_id', 64, false, true)
  const ct = body.channel_type
  if (ct === undefined) {
    if (!patch) fields.push({ loc: ['body', 'channel_type'], type: 'missing', msg: 'Field required' })
  } else if (ct !== null && !CHANNEL_TYPES.includes(ct as (typeof CHANNEL_TYPES)[number])) {
    fields.push({ loc: ['body', 'channel_type'], type: 'enum', msg: "Input should be 'wecom', 'web', 'cli' or 'other'" })
  }
  if (body.settings !== undefined && body.settings !== null
    && (typeof body.settings !== 'object' || Array.isArray(body.settings)))
    fields.push({ loc: ['body', 'settings'], type: 'dict_type', msg: 'Input should be a valid dictionary' })
  if (fields.length) return fail(400, 'VALIDATION_ERROR', '请求参数校验失败', { fields: fields.slice(0, 20) })
  return null
}

// --- DEF-015 写审批镜像（console/api/routes/resources.py + runtime/channels/wecom.py） ---

/** GET approvals 的 status Query pattern（与契约同源） */
const APPROVAL_STATUS_PATTERN = /^(pending|approved|rejected|executed|failed)$/

/** 决策结果文案逐字镜像后端 _APPROVE_MESSAGES */
const APPROVE_MESSAGES: Record<string, string> = {
  executed: '审批通过，任务已执行（只执行一次）',
  rejected: '已拒绝该写任务，未执行业务写',
  already_executed: '该审批此前已执行，本次未重复执行',
  already_decided: '该审批已被决策，本次未改变状态',
  in_progress: '该审批正在执行中，本次未重复执行',
}

/** 镜像 _resolve_channel_runtime：显式 runtime_id > 通道归属 > 第一个在线 Runtime。
 *  返回目标 Runtime 或错误 Response（404/409 文案逐字镜像）。 */
function resolveApprovalRuntime(channel: Channel, requested: string | null) {
  if (requested) {
    const rt = runtimes.find((r) => r.id === requested)
    if (!rt) return fail(404, 'RUNTIME_NOT_FOUND', 'Runtime 不存在')
    if (channel.runtime_id && channel.runtime_id !== requested)
      return fail(409, 'CHANNEL_RUNTIME_MISMATCH',
        `通道归属 Runtime ${channel.runtime_id}，与指定的 ${requested} 不一致`)
    return rt
  }
  if (channel.runtime_id) {
    const rt = runtimes.find((r) => r.id === channel.runtime_id)
    if (!rt)
      return fail(409, 'CHANNEL_RUNTIME_NOT_FOUND',
        `通道归属的 Runtime ${channel.runtime_id} 不存在，请先修正通道归属`)
    return rt
  }
  const sorted = [...runtimes].sort((a, b) => a.created_at.localeCompare(b.created_at))
  const rt = sorted.find((r) => r.status === 'online' || r.status === 'degraded') ?? sorted[0]
  if (!rt) return fail(409, 'CHANNEL_RUNTIME_NOT_FOUND', '没有可下发通道命令的 Runtime')
  return rt
}

/** 镜像 hub.is_online 检查：非 online/degraded → 503 CHANNEL_RUNTIME_OFFLINE（文案逐字）。 */
function approvalOfflineGuard(rt: { id: string; status: string }): Response | null {
  if (rt.status !== 'online' && rt.status !== 'degraded')
    return fail(503, 'CHANNEL_RUNTIME_OFFLINE', `Runtime ${rt.id} 控制连接不可用，无法下发通道命令`)
  return null
}

/** 镜像 GET approvals 的 FastAPI Query 校验（先于 handler：status pattern / page ge=1 /
 *  page_size 1~100 默认 50）→ 400 VALIDATION_ERROR，fields 形状与实机一致。 */
function validateApprovalsQuery(url: URL): { pageNo: number; pageSize: number; status: string | null } | Response {
  const fields: { loc: (string | number)[]; type: string; msg: string }[] = []
  const status = url.searchParams.get('status')
  if (status !== null && !APPROVAL_STATUS_PATTERN.test(status))
    fields.push({
      loc: ['query', 'status'], type: 'string_pattern_mismatch',
      msg: `String should match pattern '${APPROVAL_STATUS_PATTERN.source}'`,
    })
  const intQuery = (key: string, fallback: number, ge: number, le?: number): number => {
    const raw = url.searchParams.get(key)
    const value = raw === null ? fallback : Number(raw)
    if (!Number.isInteger(value)) {
      fields.push({ loc: ['query', key], type: 'int_parsing', msg: 'Input should be a valid integer, unable to parse string as an integer' })
      return fallback
    }
    if (value < ge)
      fields.push({ loc: ['query', key], type: 'greater_than_equal', msg: `Input should be greater than or equal to ${ge}` })
    if (le !== undefined && value > le)
      fields.push({ loc: ['query', key], type: 'less_than_equal', msg: `Input should be less than or equal to ${le}` })
    return value
  }
  const pageNo = intQuery('page', 1, 1)
  const pageSize = intQuery('page_size', 50, 1, 100)
  if (fields.length) return fail(400, 'VALIDATION_ERROR', '请求参数校验失败', { fields })
  return { pageNo, pageSize, status }
}

/** 镜像 ChannelApproveRequest pydantic 校验（先于 require_global/channel 查找）：
 *  approval_id 1~64 + 空白串 value_error（MINOR-04，strip 后下发）；approved 必填 bool；
 *  decided_by 可空 ≤128（服务端不采信）；timeout_seconds 1~600 默认 60。 */
function validateApproveBody(raw: unknown): { approvalId: string; approved: boolean; timeoutSeconds: number } | Response {
  const fields: { loc: (string | number)[]; type: string; msg: string }[] = []
  const body = (raw !== null && typeof raw === 'object' && !Array.isArray(raw) ? raw : {}) as Record<string, unknown>
  if (raw === null || typeof raw !== 'object' || Array.isArray(raw))
    fields.push({ loc: ['body'], type: 'dict_type', msg: 'Input should be a valid dictionary' })
  // approval_id：Field 约束先于 field_validator（pydantic v2 顺序）
  const aid = body.approval_id
  let approvalId = ''
  if (aid === undefined) fields.push({ loc: ['body', 'approval_id'], type: 'missing', msg: 'Field required' })
  else if (typeof aid !== 'string') fields.push({ loc: ['body', 'approval_id'], type: 'string_type', msg: 'Input should be a valid string' })
  else if (aid.length < 1) fields.push({ loc: ['body', 'approval_id'], type: 'string_too_short', msg: 'String should have at least 1 character' })
  else if (aid.length > 64) fields.push({ loc: ['body', 'approval_id'], type: 'string_too_long', msg: 'String should have at most 64 characters' })
  else if (!aid.trim()) fields.push({ loc: ['body', 'approval_id'], type: 'value_error', msg: 'Value error, approval_id 不能为空白字符串' })
  else approvalId = aid.trim()
  // approved：必填 bool（JSON 模式不做字符串强转）
  const approved = body.approved
  if (approved === undefined) fields.push({ loc: ['body', 'approved'], type: 'missing', msg: 'Field required' })
  else if (typeof approved !== 'boolean') fields.push({ loc: ['body', 'approved'], type: 'bool_type', msg: 'Input should be a valid boolean' })
  // decided_by：可选 str|null ≤128
  const db = body.decided_by
  if (db !== undefined && db !== null) {
    if (typeof db !== 'string') fields.push({ loc: ['body', 'decided_by'], type: 'string_type', msg: 'Input should be a valid string' })
    else if (db.length > 128) fields.push({ loc: ['body', 'decided_by'], type: 'string_too_long', msg: 'String should have at most 128 characters' })
  }
  // timeout_seconds：float ge=1 le=600 默认 60
  const ts = body.timeout_seconds
  let timeoutSeconds = 60
  if (ts !== undefined) {
    if (typeof ts !== 'number' || Number.isNaN(ts)) fields.push({ loc: ['body', 'timeout_seconds'], type: 'float_type', msg: 'Input should be a valid number' })
    else if (ts < 1) fields.push({ loc: ['body', 'timeout_seconds'], type: 'greater_than_equal', msg: 'Input should be greater than or equal to 1' })
    else if (ts > 600) fields.push({ loc: ['body', 'timeout_seconds'], type: 'less_than_equal', msg: 'Input should be less than or equal to 600' })
    else timeoutSeconds = ts
  }
  if (fields.length) return fail(400, 'VALIDATION_ERROR', '请求参数校验失败', { fields: fields.slice(0, 20) })
  return { approvalId, approved: approved as boolean, timeoutSeconds }
}

// v1.2.1 镜像后端 resource_service._token_limit：token 单位字符串在落库前归一为 int
// （存储恒为 int，读路径不再需要解析）；范围/非法文案已由 validateProviderForm 同源把关。
function normalizePresetTokenOptions(options: Record<string, unknown>): Record<string, unknown> {
  const out = { ...options }
  // t_9bd98757（MINOR-3）：env 收紧上限低于内置默认值时，默认值同步收紧
  // （镜像 _token_default = max(bounds[0], min(default, bounds[1]))）
  if ('context_window_tokens' in out)
    out.context_window_tokens = coerceTokenLimit(
      out.context_window_tokens,
      Math.max(CONTEXT_WINDOW_TOKENS_MIN, Math.min(CONTEXT_WINDOW_TOKENS_DEFAULT, maxInputTokens())),
    )
  if ('max_tokens' in out)
    out.max_tokens = coerceTokenLimit(
      out.max_tokens,
      Math.max(MIN_OUTPUT_TOKENS, Math.min(MAX_TOKENS_DEFAULT, maxOutputTokens())),
    )
  return out
}

/**
 * D2-MINOR-1（t_da705439）：provider-presets 表单校验错误按后端**实机分派**取错误码。
 * 后端分派形状（backend ffdd00f，只读取证，未改后端）：
 *  - Pydantic（schemas.py:924-933 ProviderPresetCreate / :936-944 ProviderPresetPatch）**先于**
 *    服务层执行：name / base_url / model_id / provider_kind / secret_ref_id 的长度与枚举、
 *    options 非对象 → 全局 RequestValidationError 处理器（errors.py:151-161）→ 400 VALIDATION_ERROR；
 *  - options 内的 token 单位/越界族（max_tokens / context_window_tokens）由服务层
 *    resource_service.py::validate_provider_options → _token_limit 判定 —— 解析失败 :448、
 *    越界 :452-455 → 400 INVALID_PROVIDER_OPTION。
 * 因此：非 token 族错误存在时仍回 VALIDATION_ERROR（Pydantic 先行，服务层不可达），
 * 仅 token 族错误才回 INVALID_PROVIDER_OPTION —— 按实机分派，不做一刀切。
 * message 与 details 形状保持既有（仅错误码分派）。
 */
const TOKEN_OPTION_ERROR_KEYS = ['max_tokens', 'context_window_tokens']
function providerFormError(errors: Record<string, string>): Response {
  const keys = Object.keys(errors)
  const hasNonToken = keys.some((k) => !TOKEN_OPTION_ERROR_KEYS.includes(k))
  if (hasNonToken || keys.length === 0)
    return fail(400, 'VALIDATION_ERROR', '表单校验失败', errors)
  return fail(400, 'INVALID_PROVIDER_OPTION', '表单校验失败', errors)
}

/**
 * R1 MINOR-1（t_84b0d9fa）：镜像后端 validate_channel_secret_refs
 * （resource_service.py:880 @602775a）—— settings 里的 bot_secret_ref（strip 后非空）
 * 按 find_secret_by_ref 同口径（名称或 id）解析密钥库；未命中 → 400 SECRET_REF_NOT_FOUND，
 * message 逐字同源。留空/剥键不校验（回落 secret_env）。create/update 均在 settings
 * 归一化之后调用（与后端时序一致）。
 */
function validateChannelSecretRefs(settings: Record<string, unknown>): Response | null {
  const ref = String(settings.bot_secret_ref ?? '').trim()
  if (!ref) return null
  if (!secrets.some((s) => s.name === ref || s.id === ref)) {
    return fail(400, 'SECRET_REF_NOT_FOUND',
      `bot_secret_ref: 密钥引用 ${ref} 不存在（请在 Console → 密钥管理先创建该密钥；引用可填密钥名称或密钥 id）`)
  }
  return null
}

export const resourceHandlers = [
  // --- Nodes -----------------------------------------------------------------
  http.get(`${API}/nodes`, guarded('nodes:read', async ({ requestId }, { request }) => {
    const url = new URL(request.url)
    const status = url.searchParams.get('status')
    const keyword = url.searchParams.get('keyword')?.toLowerCase()
    const page = paginate(nodes, url, {
      filter: (n) =>
        (!status || n.status === status) &&
        (!keyword || n.name.toLowerCase().includes(keyword) || n.host_label.includes(keyword)),
      sortFields: { name: (n) => n.name, created_at: (n) => n.created_at, status: (n) => n.status },
      defaultSort: 'name',
    })
    return okPage(page, requestId)
  })),

  http.get(`${API}/nodes/:id`, guarded('nodes:read', async ({ requestId }, { params }) => {
    const node = nodes.find((n) => n.id === params.id)
    if (!node) return fail(404, 'NOT_FOUND', 'Node 不存在')
    return ok(node, requestId)
  })),

  http.post(`${API}/nodes`, guarded('nodes:write', async (ctx, { request }) => {
    const body = (await request.json()) as CreateNodeRequest
    if (!body.name?.trim()) return fail(400, 'VALIDATION_ERROR', 'Node 名称不能为空')
    if (nodes.some((n) => n.name === body.name.trim()))
      return fail(409, 'DUPLICATE', '同名 Node 已存在')
    const node = {
      id: nextId('node'),
      name: body.name.trim(),
      host_label: body.host_label ?? '',
      status: 'pending',
      version: '',
      protocol_version: '1.0',
      capabilities: [] as string[],
      runtime_count: 0,
      runtime_ids: [] as string[],
      last_seen_at: null,
      degraded: false,
      created_at: nowIso(),
      updated_at: nowIso(),
    }
    nodes.push(node)
    auditSuccess(ctx, 'node.create', 'node', node.id, {}, node.name)
    return ok(node, ctx.requestId)
  })),

  http.post(`${API}/nodes/:id/enrollment`, guarded('nodes:write', async (ctx, { params, request }) => {
    const node = nodes.find((n) => n.id === params.id)
    if (!node) return fail(404, 'NODE_NOT_FOUND', 'Node 不存在')
    const ttl = parseEnrollmentTtl(request)
    if (ttl === null) {
      return fail(400, 'VALIDATION_ERROR', '请求参数校验失败', {
        fields: [{ loc: ['query', 'ttl_seconds'], type: 'int_parsing', msg: 'ttl_seconds 须为 60~86400 的整数' }],
      })
    }
    const tokenId = uuid()
    const token = `fa-enroll-${uuid()}`
    const expiresAt = new Date(Date.now() + ttl * 1000).toISOString()
    registerEnrollmentToken(token, 'node', node.id, ttl)
    // _node_runtime_id 镜像：该 Node 上最早创建的 Runtime（created_at, id 序）→ 容器名同源派生
    const nodeRuntime = runtimes
      .filter((r) => r.node_id === node.id)
      .sort((a, b) => (a.created_at < b.created_at ? -1 : a.created_at > b.created_at ? 1 : a.id < b.id ? -1 : a.id > b.id ? 1 : 0))[0]
    // R6-P3-2：deployment 段镜像 shared/protocols/enrollment.py（令牌只内联在 command 一处）
    const deployment = nodeDeploymentCommand({
      nodeId: node.id,
      nodeName: node.name,
      enrollmentToken: token,
      expiresAt,
      runtimeId: nodeRuntime?.id ?? null,
    })
    // SEC-005：审计只记 token_id/expires_at/ttl —— 命令含令牌，不进 detail/日志
    auditSuccess(ctx, 'node.enrollment.issue', 'node', node.id, { token_id: tokenId, expires_at: expiresAt, ttl_seconds: ttl }, node.name)
    return ok({
      token_id: tokenId,
      enrollment_token: token,
      expires_at: expiresAt,
      device_type: 'node',
      target_id: node.id,
      deployment,
    }, ctx.requestId, { status: 201 })
  })),

  // --- Runtimes ---------------------------------------------------------------
  http.get(`${API}/runtimes`, guarded('runtimes:read', async ({ requestId }, { request }) => {
    const url = new URL(request.url)
    // P2-1（t_9307e9af）镜像 fleet.py：status 可重复/逗号分隔（OR，_multi_values），
    // 小写化 + 白名单校验（非法 400 INVALID_FILTER_VALUE，details.field=status）。
    const statusValues: string[] = []
    const statusSeen = new Set<string>()
    for (const item of url.searchParams.getAll('status')) {
      for (const part of item.split(',')) {
        const p = part.trim().toLowerCase()
        if (!p || statusSeen.has(p)) continue
        statusSeen.add(p)
        statusValues.push(p)
      }
    }
    const RUNTIME_STATUSES = ['pending', 'online', 'degraded', 'offline', 'revoked']
    for (const value of statusValues) {
      if (!RUNTIME_STATUSES.includes(value)) {
        return fail(400, 'INVALID_FILTER_VALUE', `未知的 Runtime 状态：${value}`, {
          field: 'status', allowed: RUNTIME_STATUSES,
        })
      }
    }
    // include_revoked=true 与 status 含 revoked 是两条独立查看通道（互不依赖，total 同口径）；
    // 默认（两者皆无）排除 revoked —— v1.1.1 D1 / FIX-BE-D1b「软删除终态不进列表」。
    const includeRevoked = ['true', '1', 'yes', 'on'].includes(
      (url.searchParams.get('include_revoked') ?? '').toLowerCase(),
    )
    const showRevoked = includeRevoked || statusValues.includes('revoked')
    const groupId = url.searchParams.get('group_id')
    const nodeId = url.searchParams.get('node_id')
    const keyword = url.searchParams.get('keyword')?.toLowerCase()
    // CM-006 / R6-P3-1：tag 服务端 AND 过滤（镜像 fleet.py::_multi_values +
    // _normalize_tags：重复参数/逗号分隔、去空白、大小写不敏感去重保序；
    // 非法字符集 400 INVALID_TAG，R6 D5 实测口径）。
    const tagValues: string[] = []
    const tagSeen = new Set<string>()
    for (const item of url.searchParams.getAll('tag')) {
      for (const part of item.split(',')) {
        const p = part.trim()
        if (!p) continue
        const key = p.toLowerCase()
        if (tagSeen.has(key)) continue
        tagSeen.add(key)
        tagValues.push(p)
      }
    }
    const tagNorm = normalizeTags(tagValues)
    if (!tagNorm.ok) return fail(400, tagNorm.error.code, tagNorm.error.message, tagNorm.error.details)
    const tagKeys = tagNorm.tags.map((t) => t.toLowerCase())
    const page = paginate(runtimes, url, {
      filter: (r) =>
        (showRevoked || r.status !== 'revoked') &&
        (statusValues.length === 0 || statusValues.includes(r.status)) &&
        (!groupId || (r.group_ids ?? []).includes(groupId)) &&
        (!nodeId || r.node_id === nodeId) &&
        (!keyword || r.name.toLowerCase().includes(keyword) || r.id.toLowerCase().includes(keyword)) &&
        // AND 交集：每个筛选标签都必须命中（大小写不敏感，镜像 HAVING count(distinct lower(tag))）
        tagKeys.every((k) => (runtimeTags.get(r.id) ?? []).some((t) => t.toLowerCase() === k)),
      sortFields: {
        name: (r) => r.name,
        status: (r) => r.status,
        created_at: (r) => r.created_at,
        last_seen_at: (r) => r.last_seen_at ?? '',
      },
      defaultSort: 'name',
    })
    // RuntimeOut.tags 与后端同口径（列表/详情均携带，服务端排序）
    return okPage({ ...page, items: page.items.map((r) => ({ ...r, tags: sortTags(runtimeTags.get(r.id) ?? []) })) }, requestId)
  })),

  http.get(`${API}/runtimes/:id`, guarded('runtimes:read', async ({ requestId }, { params }) => {
    const rt = runtimes.find((r) => r.id === params.id)
    if (!rt) return fail(404, 'NOT_FOUND', 'Runtime 不存在')
    return ok({ ...rt, tags: sortTags(runtimeTags.get(rt.id) ?? []) }, requestId)
  })),

  http.post(`${API}/runtimes`, guarded('runtimes:write', async (ctx, { request }) => {
    const body = (await request.json()) as CreateRuntimeRequest
    const node = nodes.find((n) => n.id === body.node_id)
    if (!node) return fail(400, 'VALIDATION_ERROR', '必须选择有效 Node')
    const groupIds: string[] = []
    const siblings = runtimes
      .filter((r) => r.node_id === body.node_id && (r.group_ids ?? []).some((g) => groupIds.includes(g)))
      .map((r) => r.name)
    const nameErr = validateRuntimeName(body.name ?? '', siblings)
    if (nameErr) return fail(400, 'VALIDATION_ERROR', nameErr)
    const rt = {
      id: nextId('rt'),
      node_id: node.id,
      name: body.name.trim(),
      status: 'pending',
      runtime_version: '',
      protocol_version: '1.0',
      capabilities: [] as string[],
      group_ids: groupIds,
      config_status: 'pending',
      desired_version_id: null,
      applied_version_id: null,
      last_good_version_id: null,
      effective_config_sha256: null,
      in_flight_tasks: 0,
      tags: [],
      last_seen_at: null,
      created_at: nowIso(),
      updated_at: nowIso(),
    }
    runtimes.push(rt)
    node.runtime_count = (node.runtime_count ?? 0) + 1
    node.runtime_ids = [...(node.runtime_ids ?? []), rt.id]
    auditSuccess(ctx, 'runtime.create', 'runtime', rt.id, {}, rt.name)
    return ok(rt, ctx.requestId)
  })),

  /** D1（v1.1.1）纠偏：DELETE = 软注销（镜像后端 revoke_runtime），不是物理删除——
   *  status→revoked + 作废未消费注册令牌，行保留并返回注销后的 RuntimeOut。
   *  旧 mock 三重漂移：① 物理 splice（后端行保留）② 返回 {ok:true}（后端 RuntimeOut）
   *  ③ 自造 RUNNING 409 门槛（后端无状态限制，在线也可注销）——掩盖了
   *  「预登记→删除(实为注销)→已注销行永远滞留」的真实缺陷。物理删除走下方 :purge。 */
  http.delete(`${API}/runtimes/:id`, guarded('runtimes:write', async (ctx, { params }) => {
    const rt = runtimes.find((r) => r.id === params.id)
    if (!rt) return fail(404, 'RUNTIME_NOT_FOUND', 'Runtime 不存在')
    if (!hasRuntimeScope(ctx.user, rt)) return fail(403, 'FORBIDDEN', '超出角色资源范围')
    rt.status = 'revoked'
    rt.updated_at = nowIso()
    // 后端撤销 active/rotating 凭证 + 未撤销注册令牌；mock 无凭证库，
    // 注册令牌 Map 删除即「不可再用于注册」（等价 revoked_at 语义）
    let revokedTokens = 0
    for (const [token, entry] of enrollmentTokens) {
      if (entry.kind === 'runtime' && entry.target_id === rt.id) {
        enrollmentTokens.delete(token)
        revokedTokens += 1
      }
    }
    auditSuccess(ctx, 'runtime.revoke', 'runtime', rt.id, {
      revoked_credentials: 0,
      revoked_enrollment_tokens: revokedTokens,
    }, rt.name)
    return ok({ ...rt, tags: sortTags(runtimeTags.get(rt.id) ?? []) }, ctx.requestId)
  })),

  /** D1（v1.1.1）：物理删除（镜像后端 purge_runtime）——仅 pending/revoked；
   *  在途 Operation/TestRun → 409 RUNTIME_BUSY；连带清理从属行并返回 released 计数；
   *  审计行保留（fa_audit_events 无 FK，按 target_id 记账）。
   *  v1.2 F1 D8-2：容器存在性闸——容器可能存在必须先 deprovision（409
   *  RUNTIME_CONTAINER_PRESENT + manual_command）；force=true 仅 system_admin，
   *  且走 runtime.purge_force 二次确认（intent 绑定 force/presence/container_name）。 */
  http.post(`${API}/runtimes/:id\\:purge`, guarded('runtimes:write', async (ctx, { params, request }) => {
    const idx = runtimes.findIndex((r) => r.id === params.id)
    if (idx < 0) return fail(404, 'RUNTIME_NOT_FOUND', 'Runtime 不存在')
    const rt = runtimes[idx]
    if (!hasRuntimeScope(ctx.user, rt)) return fail(403, 'FORBIDDEN', '超出角色资源范围')
    const statusBefore = rt.status
    if (statusBefore !== 'pending' && statusBefore !== 'revoked') {
      return fail(409, 'RUNTIME_NOT_PURGEABLE', `仅待注册/已注销的 Runtime 可删除（当前 ${statusBefore}，请先注销）`, {
        status: statusBefore,
        allowed: ['pending', 'revoked'],
      })
    }
    const rtOperations = operations.filter((o) => o.runtime_id === rt.id)
    const rtTests = tests.filter((t) => t.runtime_id === rt.id)
    const openOperations = rtOperations.filter((o) =>
      ['queued', 'accepted', 'running', 'unknown', 'reconcile_required'].includes(o.status),
    ).length
    const openTests = rtTests.filter((t) => ['queued', 'running'].includes(t.status)).length
    if (openOperations > 0 || openTests > 0) {
      return fail(409, 'RUNTIME_BUSY', `Runtime 仍有 ${openOperations} 个在途操作 / ${openTests} 个在途测试，待终态后再删除`, {
        open_operations: openOperations,
        open_tests: openTests,
      })
    }
    // v1.2 F1 D8-2（镜像 fleet.py purge + deprovision_service.container_state /
    // ensure_force_purge_allowed）：容器存在性按操作账本判定，不依赖 Node 在线。
    const forceRaw = (new URL(request.url).searchParams.get('force') ?? '').toLowerCase()
    const force = ['1', 'true', 'yes', 'on'].includes(forceRaw)
    const state = containerStateFor(rt.id)
    if (state.may_exist && !force) {
      return fail(409, 'RUNTIME_CONTAINER_PRESENT',
        '该 Runtime 的容器可能仍在目标 Node 上：请先 POST /runtimes/{id}:deprovision 清理容器，或由系统管理员 force=true 强制删除（容器需人工清理）',
        {
          container_presence: state.presence,
          container_name: state.container_name,
          provision_operation_id: state.provision_operation_id,
          manual_command: runtimeTeardownCommand(rt.id),
        })
    }
    let purgeConfirmation: Awaited<ReturnType<typeof enforceConfirmation>> | null = null
    if (force) {
      // MINOR：force 仅超管 —— 复用 provisioningState.forcePurgeGate（单一事实源，403 PURGE_FORCE_FORBIDDEN）
      const forceGate = forcePurgeGate(ctx.user.roles)
      if (forceGate) {
        return fail(forceGate.status, forceGate.code, forceGate.message, forceGate.details)
      }
      purgeConfirmation = await enforceConfirmation({
        user: ctx.user,
        requestId: ctx.requestId,
        action: 'runtime.purge_force',
        targetType: 'runtime',
        targetId: rt.id,
        intent: { force: true, container_presence: state.presence, container_name: state.container_name },
        ...readConfirmationHeaders(request),
      })
    }
    // 连带清理（键序镜像后端 released）；mock 无独立存储的类别计 0：
    // metric_samples（观测 handler 即时生成）/config_assignments（版本 apply 状态随
    // runtime 行派生）/credentials（无凭证库）/control_messages（无消息库）
    const released: Record<string, number> = {
      operations: rtOperations.length,
      operation_events: rtOperations.reduce((n, o) => n + (o.events?.length ?? 0), 0),
      test_runs: rtTests.length,
      metric_samples: 0,
      config_assignments: 0,
      group_memberships: 0,
      tags: 0,
      credentials: 0,
      enrollment_tokens: 0,
      secret_bindings: 0,
      control_messages: 0,
    }
    for (let i = operations.length - 1; i >= 0; i -= 1) {
      if (operations[i].runtime_id === rt.id) operations.splice(i, 1)
    }
    for (let i = tests.length - 1; i >= 0; i -= 1) {
      if (tests[i].runtime_id === rt.id) tests.splice(i, 1)
    }
    for (const g of runtimeGroups) {
      if (g.member_ids.includes(rt.id)) {
        g.member_ids = g.member_ids.filter((m) => m !== rt.id)
        g.member_count = g.member_ids.length
        released.group_memberships += 1
      }
    }
    released.tags = (runtimeTags.get(rt.id) ?? []).length
    runtimeTags.delete(rt.id)
    for (const [token, entry] of enrollmentTokens) {
      if (entry.kind === 'runtime' && entry.target_id === rt.id) {
        enrollmentTokens.delete(token)
        released.enrollment_tokens += 1
      }
    }
    for (let i = secretBindings.length - 1; i >= 0; i -= 1) {
      if (secretBindings[i].resource_type === 'runtime' && secretBindings[i].resource_id === rt.id) {
        secretBindings.splice(i, 1)
        released.secret_bindings += 1
      }
    }
    // 后端 NodeOut.runtime_ids/runtime_count 为查询派生值；mock 为存储字段，
    // 同步剔除以保持「purge 后节点不再列出该 Runtime」的可观测契约一致
    for (const n of nodes) {
      if ((n.runtime_ids ?? []).includes(rt.id)) {
        n.runtime_ids = (n.runtime_ids ?? []).filter((r) => r !== rt.id)
        n.runtime_count = n.runtime_ids.length
      }
    }
    runtimes.splice(idx, 1)
    // 二次确认凭据一次性使用：删除确实落库后再消费（镜像 fleet.py，失败路径不占凭据）
    if (purgeConfirmation) consumeConfirmation(ctx.user, ctx.requestId, purgeConfirmation)
    auditSuccess(ctx, 'runtime.purge', 'runtime', rt.id, {
      deleted: true,
      released,
      container_presence: state.presence,
      container_name: state.container_name,
      forced: force,
      confirmation: confirmationAuditDetail(purgeConfirmation),
    }, rt.name)
    if (force) {
      // 设计 §6.3：force 路径单独留一条审计（「孤儿容器」事后追责可检索）
      auditSuccess(ctx, 'runtime.purge_force', 'runtime', rt.id, {
        runtime_deleted: true,
        container_presence: state.presence,
        container_name: state.container_name,
        provision_operation_id: state.provision_operation_id,
        confirmation: confirmationAuditDetail(purgeConfirmation),
      }, rt.name)
    }
    return ok({ id: rt.id, name: rt.name, status_before: statusBefore, deleted: true, released }, ctx.requestId)
  })),

  http.post(`${API}/runtimes/:id/enrollment`, guarded('runtimes:write', async (ctx, { params, request }) => {
    const rt = runtimes.find((r) => r.id === params.id)
    if (!rt) return fail(404, 'RUNTIME_NOT_FOUND', 'Runtime 不存在')
    if (!hasRuntimeScope(ctx.user, rt)) return fail(403, 'FORBIDDEN', '超出角色资源范围')
    if (rt.status === 'revoked') return fail(409, 'RUNTIME_REVOKED', 'Runtime 已注销；重新接入需重新授权注册')
    const ttl = parseEnrollmentTtl(request)
    if (ttl === null) {
      return fail(400, 'VALIDATION_ERROR', '请求参数校验失败', {
        fields: [{ loc: ['query', 'ttl_seconds'], type: 'int_parsing', msg: 'ttl_seconds 须为 60~86400 的整数' }],
      })
    }
    const tokenId = uuid()
    const token = `fa-enroll-${uuid()}`
    const expiresAt = new Date(Date.now() + ttl * 1000).toISOString()
    registerEnrollmentToken(token, 'runtime', rt.id, ttl)
    // R6-P3-2：deployment 段镜像 shared/protocols/enrollment.py（令牌只内联在 command 一处）
    const deployment = runtimeDeploymentCommand({
      runtimeId: rt.id,
      runtimeName: rt.name,
      enrollmentToken: token,
      expiresAt,
      nodeId: rt.node_id ?? null,
    })
    // SEC-005：审计只记 token_id/expires_at/ttl —— 命令含令牌，不进 detail/日志
    auditSuccess(ctx, 'runtime.enrollment.issue', 'runtime', rt.id, { token_id: tokenId, expires_at: expiresAt, ttl_seconds: ttl }, rt.name)
    return ok({
      token_id: tokenId,
      enrollment_token: token,
      expires_at: expiresAt,
      device_type: 'runtime',
      target_id: rt.id,
      deployment,
    }, ctx.requestId, { status: 201 })
  })),

  // --- Runtime Tags（CM-006 / R6-P3-1；镜像 fleet.py 标签路由组） ----------------
  // 全量标签表：group_by(lower(tag)) 聚合引用机器数，order_by(lower(tag))（分页平铺信封）
  // R6-FE-2 MINOR-5c：只统计可见 Runtime（镜像 visible_runtime_ids）；
  // MINOR-5d：SQL 侧 lower 仅 ASCII；display=min(tag)（BINARY  collation 取最小码位写法）
  http.get(`${API}/runtime-tags`, guarded('runtimes:read', async (ctx, { request }) => {
    const url = new URL(request.url)
    const counts = new Map<string, { tag: string; runtime_count: number }>()
    for (const rt of runtimes) {
      if (!hasRuntimeScope(ctx.user, rt)) continue
      const seen = new Set<string>()
      for (const t of runtimeTags.get(rt.id) ?? []) {
        const key = sqliteLower(t)
        if (seen.has(key)) continue
        seen.add(key)
        const row = counts.get(key)
        if (row) {
          row.runtime_count += 1
          if (t < row.tag) row.tag = t // func.min(tag)：码位最小写法
        } else counts.set(key, { tag: t, runtime_count: 1 })
      }
    }
    const rows = [...counts.values()].sort((a, b) => {
      const la = sqliteLower(a.tag)
      const lb = sqliteLower(b.tag)
      return la < lb ? -1 : la > lb ? 1 : 0
    })
    return okPage(paginate(rows, url, {}), ctx.requestId)
  })),

  http.get(`${API}/runtimes/:id/tags`, guarded('runtimes:read', async ({ requestId }, { params }) => {
    const rt = runtimes.find((r) => r.id === params.id)
    if (!rt) return fail(404, 'RUNTIME_NOT_FOUND', 'Runtime 不存在')
    return ok({ runtime_id: rt.id, tags: sortTags(runtimeTags.get(rt.id) ?? []) }, requestId)
  })),

  // 整体覆盖（幂等）：空数组 = 清空。审计 runtime.tags.update 携带 added/removed（SEC-005）
  http.put(`${API}/runtimes/:id/tags`, guarded('runtimes:write', async (ctx, { params, request }) => {
    const rt = runtimes.find((r) => r.id === params.id)
    if (!rt) return fail(404, 'RUNTIME_NOT_FOUND', 'Runtime 不存在')
    if (!hasRuntimeScope(ctx.user, rt)) return fail(403, 'FORBIDDEN', '超出角色资源范围')
    const raw = (await request.json()) as { tags?: unknown }
    // R6-FE-2 MINOR-5a：RuntimeTagsUpdate.tags 有 default_factory=list ——
    // 缺省键 = 清空（200）；仅显式 null/非数组才 400 list_type
    const tagsInput: unknown = raw.tags === undefined ? [] : raw.tags
    // pydantic RuntimeTagsUpdate：tags list[str] max_length=20 → 超限 400 VALIDATION_ERROR
    //（实机 errors.py:151-161 统一映射；先于业务规范化）
    if (!Array.isArray(tagsInput)) {
      return fail(400, 'VALIDATION_ERROR', '请求参数校验失败', {
        fields: [{ loc: ['body', 'tags'], type: 'list_type', msg: 'Input should be a valid list' }],
      })
    }
    if (tagsInput.length > 20) {
      return fail(400, 'VALIDATION_ERROR', '请求参数校验失败', {
        fields: [{ loc: ['body', 'tags'], type: 'too_long', msg: 'List should have at most 20 items after validation' }],
      })
    }
    if (tagsInput.some((t) => typeof t !== 'string')) {
      return fail(400, 'VALIDATION_ERROR', '请求参数校验失败', {
        fields: [{ loc: ['body', 'tags'], type: 'string_type', msg: 'Input should be a valid string' }],
      })
    }
    const before = sortTags(runtimeTags.get(rt.id) ?? [])
    const norm = normalizeTags(tagsInput as string[])
    if (!norm.ok) return fail(400, norm.error.code, norm.error.message, norm.error.details)
    runtimeTags.set(rt.id, norm.tags)
    const after = sortTags(norm.tags)
    const added = after.filter((t) => !before.some((b) => b.toLowerCase() === t.toLowerCase()))
    const removed = before.filter((t) => !after.some((a) => a.toLowerCase() === t.toLowerCase()))
    auditSuccess(ctx, 'runtime.tags.update', 'runtime', rt.id, { added, removed, tags_after: after }, rt.name)
    return ok({ runtime_id: rt.id, tags: after }, ctx.requestId)
  })),

  // 删除单个标签：大小写重复行整组删除（R1 MINOR m3）；未命中 404 TAG_NOT_FOUND
  http.delete(`${API}/runtimes/:id/tags/:tag`, guarded('runtimes:write', async (ctx, { params }) => {
    const rt = runtimes.find((r) => r.id === params.id)
    if (!rt) return fail(404, 'RUNTIME_NOT_FOUND', 'Runtime 不存在')
    if (!hasRuntimeScope(ctx.user, rt)) return fail(403, 'FORBIDDEN', '超出角色资源范围')
    // R6-FE-2 MINOR-5b：后端先 _normalize_tags([tag]) —— 非法字符 400 INVALID_TAG（先于 404）
    const norm = normalizeTags([String(params.tag)])
    if (!norm.ok) return fail(400, norm.error.code, norm.error.message, norm.error.details)
    // 匹配镜像 func.lower(tag) == func.lower(normalized)：SQL 侧 ASCII lower（两侧同函数，
    // 非 ASCII 大小写不参与折叠 —— 用 JS toLowerCase 会让 'Ä' 误匹配 'ä'）
    const target = sqliteLower(norm.tags[0])
    const cur = runtimeTags.get(rt.id) ?? []
    const matched = cur.filter((t) => sqliteLower(t) === target)
    if (matched.length === 0) return fail(404, 'TAG_NOT_FOUND', '该 Runtime 未使用此标签')
    const next = cur.filter((t) => sqliteLower(t) !== target)
    runtimeTags.set(rt.id, next)
    const after = sortTags(next)
    const removed = [...new Set(matched)].sort()
    auditSuccess(ctx, 'runtime.tags.delete', 'runtime', rt.id, { removed, tags_after: after }, rt.name)
    return ok({ runtime_id: rt.id, tags: after }, ctx.requestId)
  })),

  // --- Runtime Groups ----------------------------------------------------------
  http.get(`${API}/runtime-groups`, guarded('runtimes:read', async ({ requestId }, { request }) => {
    const url = new URL(request.url)
    const page = paginate(runtimeGroups, url, { sortFields: { name: (g) => g.name }, defaultSort: 'name' })
    return okPage(page, requestId)
  })),

  http.post(`${API}/runtime-groups`, guarded('runtimes:write', async (ctx, { request }) => {
    const body = (await request.json()) as CreateRuntimeGroupRequest
    if (!body.name?.trim()) return fail(400, 'VALIDATION_ERROR', '分组名称不能为空')
    if (runtimeGroups.some((g) => g.name === body.name.trim()))
      return fail(409, 'DUPLICATE', '同名分组已存在')
    const memberIds: string[] = []
    const group = {
      id: nextId('grp'),
      name: body.name.trim(),
      description: body.description ?? '',
      member_count: memberIds.length,
      member_ids: memberIds,
      created_at: nowIso(),
    }
    runtimeGroups.push(group)
    for (const rid of memberIds) {
      const rt = runtimes.find((r) => r.id === rid)
      if (rt) {
        rt.group_ids = rt.group_ids ?? []
        if (!rt.group_ids.includes(group.id)) rt.group_ids.push(group.id)
      }
    }
    auditSuccess(ctx, 'runtime_group.create', 'runtime_group', group.id, {}, group.name)
    return ok(group, ctx.requestId)
  })),

  http.delete(`${API}/runtime-groups/:id`, guarded('runtimes:write', async (ctx, { params }) => {
    const idx = runtimeGroups.findIndex((g) => g.id === params.id)
    if (idx < 0) return fail(404, 'NOT_FOUND', '分组不存在')
    const group = runtimeGroups[idx]
    if (runtimes.some((r) => (r.group_ids ?? []).includes(group.id)))
      return fail(409, 'IN_USE', '分组内仍有 Runtime，不可删除')
    runtimeGroups.splice(idx, 1)
    auditSuccess(ctx, 'runtime_group.delete', 'runtime_group', group.id, {}, group.name)
    return ok({ ok: true }, ctx.requestId)
  })),

  // --- 分组成员（MAJOR-2 / N-M2：镜像后端 POST/DELETE /runtime-groups/{id}/members） ----
  // 后端 groups.py：require_global(PERMISSION_RUNTIMES_WRITE)；404 GROUP_NOT_FOUND；
  // body=RuntimeGroupMembers{runtime_ids: string[] min1 max200}（pydantic 违例 → 400，镜像后端）。
  // add_members → {added, already_member(sorted), missing}；remove_members → {removed: n}。
  // mock 成员关系双表示：group.member_ids/member_count 与 runtime.group_ids 需同步。
  http.post(`${API}/runtime-groups/:id/members`, guarded('runtimes:write', async (ctx, { params, request }) => {
    const group = runtimeGroups.find((g) => g.id === params.id)
    if (!group) return fail(404, 'GROUP_NOT_FOUND', '分组不存在')
    const body = (await request.json()) as { runtime_ids?: unknown }
    const idsErr = validateMemberIds(body.runtime_ids)
    if (idsErr) return idsErr
    const ids = body.runtime_ids as string[]
    const existing = new Set(group.member_ids)
    const added: string[] = []
    const missing: string[] = []
    for (const rid of ids) {
      if (existing.has(rid)) continue
      const rt = runtimes.find((r) => r.id === rid)
      if (!rt) { missing.push(rid); continue }
      rt.group_ids = rt.group_ids ?? []
      if (!rt.group_ids.includes(group.id)) rt.group_ids.push(group.id)
      group.member_ids.push(rid)
      added.push(rid)
    }
    group.member_count = group.member_ids.length
    const result = {
      added,
      already_member: [...existing].filter((id) => ids.includes(id)).sort(),
      missing,
    }
    auditSuccess(ctx, 'runtime_group.members.add', 'runtime_group', group.id, result, group.name)
    return ok(result, ctx.requestId)
  })),

  http.delete(`${API}/runtime-groups/:id/members`, guarded('runtimes:write', async (ctx, { params, request }) => {
    const group = runtimeGroups.find((g) => g.id === params.id)
    if (!group) return fail(404, 'GROUP_NOT_FOUND', '分组不存在')
    const body = (await request.json()) as { runtime_ids?: unknown }
    const idsErr = validateMemberIds(body.runtime_ids)
    if (idsErr) return idsErr
    const ids = body.runtime_ids as string[]
    let removed = 0
    for (const rid of ids) {
      const idx = group.member_ids.indexOf(rid)
      if (idx >= 0) { group.member_ids.splice(idx, 1); removed += 1 }
      const rt = runtimes.find((r) => r.id === rid)
      if (rt?.group_ids) rt.group_ids = rt.group_ids.filter((g) => g !== group.id)
    }
    group.member_count = group.member_ids.length
    auditSuccess(ctx, 'runtime_group.members.remove', 'runtime_group', group.id, { removed }, group.name)
    return ok({ removed }, ctx.requestId)
  })),

  // --- Canary（镜像后端 canary_service：pilot → 25% → 50% → 100% → succeeded） ----
  http.post(`${API}/runtime-groups/:id/canary`, guarded('runtimes:write', async (ctx, { params, request }) => {
    const group = runtimeGroups.find((g) => g.id === params.id)
    if (!group) return fail(404, 'NOT_FOUND', '分组不存在')
    const body = (await request.json()) as GroupCanaryRequest
    // 契约同步（0011 canary batches）：batch_size 必填 1~100 整数，布尔拒绝（镜像 CanaryCreate 校验器）
    const batchSize = (body as { batch_size?: unknown }).batch_size
    if (batchSize !== undefined && (typeof batchSize !== 'number' || !Number.isInteger(batchSize) || batchSize < 1 || batchSize > 100)) {
      return fail(400, 'VALIDATION_ERROR', '请求参数校验失败', {
        fields: [{ loc: ['body', 'batch_size'], type: 'value_error', msg: 'batch_size 必须是 1~100 的整数' }],
      })
    }
    const version = configVersions.find((v) => v.id === body.config_version_id)
    if (!version) return fail(404, 'NOT_FOUND', '配置版本不存在')
    if (version.status !== 'published') return fail(409, 'VERSION_NOT_PUBLISHED', '灰度要求配置版本已发布')
    if (canaries.some((c) => c.group_id === group.id && !['succeeded', 'failed', 'stopped'].includes(c.status)))
      return fail(409, 'CANARY_ACTIVE', '该分组已有进行中的灰度')
    const members = runtimes.filter((r) => (r.group_ids ?? []).includes(group.id))
    if (members.length === 0) return fail(409, 'EMPTY_GROUP', '分组内没有 Runtime')
    const pilot = body.pilot_runtime_id
      ? members.find((r) => r.id === body.pilot_runtime_id)
      : members.find((r) => r.status === 'online') ?? members[0]
    if (!pilot) return fail(404, 'NOT_FOUND', '试点 Runtime 不在该分组内')
    pilot.desired_version_id = version.id
    pilot.applied_version_id = version.id
    pilot.config_status = 'applied'
    const canary = {
      id: nextId('canary'),
      group_id: group.id,
      config_version_id: version.id,
      // v1.3 方案甲：创建即落 version_no 快照（版本删除后 FK SET NULL，审计经快照追溯）
      config_version_no: version.version_no,
      pilot_runtime_id: pilot.id,
      batch_size: body.batch_size ?? 1,
      phase: 'pilot',
      status: 'in_progress',
      members: members.map((r) => r.id),
      member_count: members.length,
      applied_count: 1,
      results: { [pilot.id]: { status: 'applied', reason: null } },
      stop_reason: null,
      created_at: nowIso(),
      updated_at: nowIso(),
    }
    canaries.push(canary)
    auditSuccess(ctx, 'canary.create', 'canary', canary.id, { group_id: group.id, config_version_id: version.id }, group.name)
    return ok(canary, ctx.requestId)
  })),

  http.get(`${API}/canary/:id`, guarded('runtimes:read', async ({ requestId }, { params }) => {
    const canary = canaries.find((c) => c.id === params.id)
    if (!canary) return fail(404, 'NOT_FOUND', '灰度不存在')
    return ok(canary, requestId)
  })),

  http.post(`${API}/canary/:id/advance`, guarded('runtimes:write', async (ctx, { params }) => {
    const canary = canaries.find((c) => c.id === params.id)
    if (!canary) return fail(404, 'NOT_FOUND', '灰度不存在')
    if (['succeeded', 'failed', 'stopped'].includes(canary.status))
      return fail(409, 'CANARY_TERMINAL', '灰度已结束，不可推进')
    const phases = ['pilot', '25%', '50%', '100%']
    const nextPhase = phases[phases.indexOf(canary.phase) + 1] ?? 'succeeded'
    const targetCount = nextPhase === '25%' ? Math.max(1, Math.ceil(canary.member_count * 0.25))
      : nextPhase === '50%' ? Math.max(1, Math.ceil(canary.member_count * 0.5))
      : canary.member_count
    const version = configVersions.find((v) => v.id === canary.config_version_id)
    const results = canary.results ?? (canary.results = {})
    const appliedIds = Object.keys(results)
    for (const rid of canary.members ?? []) {
      if (appliedIds.includes(rid) || appliedIds.length >= targetCount) continue
      const rt = runtimes.find((r) => r.id === rid)
      if (!rt) continue
      if (version) {
        rt.desired_version_id = version.id
        rt.applied_version_id = version.id
        rt.config_status = 'applied'
      }
      appliedIds.push(rid)
      results[rid] = { status: 'applied', reason: null }
    }
    canary.phase = nextPhase
    canary.applied_count = appliedIds.length
    if (nextPhase === 'succeeded' || canary.applied_count >= canary.member_count) {
      canary.phase = 'succeeded'
      canary.status = 'succeeded'
    }
    canary.updated_at = nowIso()
    auditSuccess(ctx, 'canary.advance', 'canary', canary.id, { phase: canary.phase })
    return ok(canary, ctx.requestId)
  })),

  // --- Provider Presets ---------------------------------------------------------
  http.get(`${API}/provider-presets`, guarded('configs:read', async ({ requestId }, { request }) => {
    const url = new URL(request.url)
    const page = paginate(providers, url, { sortFields: { name: (p) => p.name, created_at: (p) => p.created_at }, defaultSort: 'name' })
    return okPage(page, requestId)
  })),

  http.get(`${API}/provider-presets/:id`, guarded('configs:read', async ({ requestId }, { params }) => {
    const p = providers.find((x) => x.id === params.id)
    if (!p) return fail(404, 'NOT_FOUND', 'Provider 预设不存在')
    return ok(p, requestId)
  })),

  http.post(`${API}/provider-presets`, guarded('configs:write', async (ctx, { request }) => {
    const body = (await request.json()) as ProviderPresetInput
    const errors = validateProviderForm(body)
    if (Object.keys(errors).length > 0)
      return providerFormError(errors)
    if (providers.some((p) => p.name === body.name.trim()))
      return fail(409, 'DUPLICATE', '同名预设已存在')
    const preset = {
      id: nextId('prov'),
      name: body.name.trim(),
      vendor: body.provider_kind === 'custom_adapter' ? 'custom' : 'openai',
      provider_kind: body.provider_kind,
      base_url: body.base_url,
      model_id: body.model_id,
      options: normalizePresetTokenOptions(body.options ?? {}),
      capabilities: {},
      secret_ref_id: body.secret_ref_id ?? null,
      secret_configured: Boolean(body.secret_ref_id),
      created_at: nowIso(),
      updated_at: nowIso(),
    }
    providers.push(preset)
    auditSuccess(ctx, 'provider.create', 'provider', preset.id, {}, preset.name)
    return ok(preset, ctx.requestId)
  })),

  // --- CR-003（PV-005）：Provider 模型发现 ------------------------------------------
  // 镜像后端 routes/resources.py::discover_provider_models + _resolve_discovery_target
  // + services/provider_discovery.py：
  //  - 请求校验（pydantic → 400 VALIDATION_ERROR）、目标/凭据互斥、preset/secret 解析；
  //  - 错误分类：400 鉴权/参数、502 网络/不兼容/上游错误、504 超时（错误码与文案同后端）；
  //  - 成功/失败均审计 provider.preset.discover_models（detail 无任何密钥材料）。
  // 权限镜像 require_any(providers:write, configs:write)：mock 角色矩阵中仅 system_admin
  // 有 providers:write 且其同时有 configs:write，故 guarded('configs:write') 等价。
  // MSW 无法真实外呼：上游结果按 hostname 场景标记确定性模拟（标记名与 Mock LLM
  // ?scenario= 同名，供演示失败路径）；其余校验/解析/信封/审计与真实后端同构。
  http.post(`${API}/provider-presets/discover-models`, guarded('configs:write', async (ctx, { request }) => {
    const body = (await request.json()) as ProviderDiscoverModelsInput
    const auditTarget = (typeof body.preset_id === 'string' && body.preset_id.trim()) || 'inline'
    const failDiscover = (status: number, code: string, message: string, details?: Record<string, unknown>): Response => {
      auditFailure(ctx, 'provider.preset.discover_models', 'provider_preset', auditTarget, { error_code: code, http_status: status })
      return fail(status, code, message, details)
    }

    // 1) schema 级校验（镜像 pydantic：maxLength/integer/range → 400 VALIDATION_ERROR）
    const fields: Array<{ loc: string[]; type: string; msg: string }> = []
    const strField = (v: unknown, name: string, max: number): string => {
      if (v == null) return ''
      if (typeof v !== 'string') {
        fields.push({ loc: ['body', name], type: 'string_type', msg: 'Input should be a valid string' })
        return ''
      }
      if (v.length > max)
        fields.push({ loc: ['body', name], type: 'string_too_long', msg: `String should have at most ${max} characters` })
      return v
    }
    const apiKey = strField(body.api_key, 'api_key', 8192)
    let baseUrl = strField(body.base_url, 'base_url', 500).trim()
    const presetId = strField(body.preset_id, 'preset_id', 64).trim()
    const secretRefId = strField(body.secret_ref_id, 'secret_ref_id', 64).trim()
    let timeoutMs = 5000 // DEFAULT_DISCOVERY_TIMEOUT_MS（后端 settings.provider_discovery_timeout_ms）
    if (body.timeout_ms != null) {
      if (!Number.isInteger(body.timeout_ms)) {
        fields.push({ loc: ['body', 'timeout_ms'], type: 'int_parsing', msg: 'Input should be a valid integer, unable to parse string as an integer' })
      } else if (body.timeout_ms < LIMITS.TIMEOUT_MS_MIN || body.timeout_ms > LIMITS.TIMEOUT_MS_MAX) {
        const low = body.timeout_ms < LIMITS.TIMEOUT_MS_MIN
        fields.push({
          loc: ['body', 'timeout_ms'],
          type: low ? 'greater_than_equal' : 'less_than_equal',
          msg: `Input should be ${low ? 'greater than or equal to 1000' : 'less than or equal to 600000'}`,
        })
      } else {
        timeoutMs = body.timeout_ms
      }
    }
    if (fields.length > 0) return failDiscover(400, 'VALIDATION_ERROR', '请求参数校验失败', { fields })

    // 2) 目标/凭据解析（镜像 _resolve_discovery_target）
    if (presetId && baseUrl) return failDiscover(400, 'DISCOVERY_TARGET_CONFLICT', 'preset_id 与 base_url 只能二选一（preset 已含 Base URL）')
    if (!presetId && !baseUrl) return failDiscover(400, 'DISCOVERY_TARGET_REQUIRED', '必须提供 base_url 或 preset_id 之一')
    if (apiKey && secretRefId) return failDiscover(400, 'DISCOVERY_CREDENTIAL_CONFLICT', 'api_key 与 secret_ref_id 只能二选一')
    let presetSecretRef: string | null = null
    if (presetId) {
      const preset = providers.find((p) => p.id === presetId)
      if (!preset) return failDiscover(404, 'PROVIDER_NOT_FOUND', '模型预设不存在')
      baseUrl = preset.base_url
      presetSecretRef = preset.secret_ref_id ?? null
    }

    // 3) URL 校验（镜像 resource_service._validate_url：http(s)、无内嵌凭据、去尾斜杠）
    let parsed: URL
    try {
      parsed = new URL(baseUrl)
    } catch {
      return failDiscover(400, 'INVALID_URL', 'base_url 必须是 http(s) URL')
    }
    if ((parsed.protocol !== 'http:' && parsed.protocol !== 'https:') || !parsed.host)
      return failDiscover(400, 'INVALID_URL', 'base_url 必须是 http(s) URL')
    if (parsed.username || parsed.password)
      return failDiscover(400, 'INVALID_URL', 'base_url 不允许内嵌用户名/密码，请使用 secret_ref_id')
    baseUrl = baseUrl.replace(/\/+$/, '')

    // 4) 凭据模式（inline / secret_ref / preset_secret_ref / none）
    let authMode: 'none' | 'inline' | 'secret_ref' | 'preset_secret_ref'
    if (apiKey) {
      authMode = 'inline'
    } else {
      const ref = secretRefId || presetSecretRef
      if (ref) {
        if (!secrets.some((s) => s.id === ref)) return failDiscover(400, 'SECRET_NOT_FOUND', 'secret_ref_id 指向的密钥不存在')
        authMode = secretRefId ? 'secret_ref' : 'preset_secret_ref'
      } else {
        authMode = 'none'
      }
    }

    // 5) 上游模拟（hostname 场景标记 → 后端错误分类；无标记 → 成功目录）
    const host = parsed.hostname.toLowerCase()
    const url = `${baseUrl}/models`
    if (host.includes('error-401'))
      return failDiscover(400, 'PROVIDER_DISCOVERY_UNAUTHORIZED', '上游拒绝了鉴权（HTTP 401）：请检查 API Key 是否正确或是否被吊销')
    if (host.includes('error-404'))
      return failDiscover(502, 'PROVIDER_DISCOVERY_INCOMPATIBLE', '上游没有 /models 端点（HTTP 404）：请确认 Base URL 是否包含正确的版本段（如 /v1）')
    if (host.includes('error-500'))
      return failDiscover(502, 'PROVIDER_DISCOVERY_UPSTREAM_ERROR', '上游返回 HTTP 500：请查看上游服务日志')
    if (host.includes('not-json'))
      return failDiscover(502, 'PROVIDER_DISCOVERY_INCOMPATIBLE', '上游返回的不是 JSON（可能不是 OpenAI 兼容端点）')
    if (host.includes('incompatible'))
      return failDiscover(502, 'PROVIDER_DISCOVERY_INCOMPATIBLE', `上游响应缺少 data 数组（${url}），可能不是 OpenAI 兼容端点`)
    if (host.includes('empty'))
      return failDiscover(502, 'PROVIDER_DISCOVERY_INCOMPATIBLE', `上游未返回任何可用 model id（${url}）`)
    if (host.includes('timeout'))
      return failDiscover(504, 'PROVIDER_DISCOVERY_TIMEOUT', `上游 ${url} 在 ${timeoutMs}ms 内没有响应，请检查服务负载或调大超时`)
    if (host.includes('unreachable'))
      return failDiscover(502, 'PROVIDER_DISCOVERY_NETWORK_ERROR', `无法连接上游 ${url}（ConnectError）：请检查 Base URL、网络与代理设置`)
    const models = MOCK_DISCOVERED_MODELS
    auditSuccess(ctx, 'provider.preset.discover_models', 'provider_preset', auditTarget, {
      base_url: baseUrl, auth_mode: authMode, model_count: models.length, upstream_status: 200,
    })
    return ok({
      base_url: baseUrl, preset_id: presetId || null, auth_mode: authMode,
      models, count: models.length, upstream_status: 200,
    }, ctx.requestId)
  })),

  http.patch(`${API}/provider-presets/:id`, guarded('configs:write', async (ctx, { request, params }) => {
    const p = providers.find((x) => x.id === params.id)
    if (!p) return fail(404, 'NOT_FOUND', 'Provider 预设不存在')
    const body = (await request.json()) as Partial<ProviderPresetInput>
    const merged = { ...p, ...body, options: { ...p.options, ...(body.options ?? {}) } }
    const errors = validateProviderForm(merged as ProviderPresetInput)
    if (Object.keys(errors).length > 0)
      return providerFormError(errors)
    // v1.2.1：单位字符串落库前归一为 int（镜像后端 _token_limit，存储恒为 int）
    merged.options = normalizePresetTokenOptions(merged.options)
    Object.assign(p, merged, {
      secret_configured: Boolean(p.secret_ref_id),
      updated_at: nowIso(),
    })
    auditSuccess(ctx, 'provider.update', 'provider', p.id, {}, p.name)
    return ok(p, ctx.requestId)
  })),

  http.delete(`${API}/provider-presets/:id`, guarded('configs:write', async (ctx, { params }) => {
    const idx = providers.findIndex((x) => x.id === params.id)
    if (idx < 0) return fail(404, 'NOT_FOUND', 'Provider 预设不存在')
    const p = providers[idx]
    if (configVersions.some((v) => v.status !== 'retired' && bodyReferences(v.body, p.id)))
      return fail(409, 'IN_USE', '预设仍被配置版本引用，不可删除')
    providers.splice(idx, 1)
    auditSuccess(ctx, 'provider.delete', 'provider', p.id, {}, p.name)
    return ok({ ok: true }, ctx.requestId)
  })),

  // --- Profiles / Artifacts ------------------------------------------------------
  http.get(`${API}/profiles`, guarded('profiles:read', async ({ requestId }, { request }) => {
    const url = new URL(request.url)
    const page = paginate(profiles, url, { sortFields: { name: (p) => p.name, created_at: (p) => p.created_at }, defaultSort: 'created_at' })
    return okPage(page, requestId)
  })),

  http.get(`${API}/profiles/:id`, guarded('profiles:read', async ({ requestId }, { params }) => {
    const p = profiles.find((x) => x.id === params.id)
    if (!p) return fail(404, 'PROFILE_NOT_FOUND', 'Profile 不存在')
    return ok(p, requestId)
  })),

  http.post(`${API}/profiles`, guarded('profiles:write', async (ctx, { request }) => {
    const body = (await request.json()) as CreateProfileRequest
    if (!body.name?.trim() || !body.slug?.trim())
      return fail(400, 'VALIDATION_ERROR', '名称与 slug 不能为空')
    if (!/^[a-z0-9][a-z0-9-]{1,63}$/.test(body.slug))
      return fail(400, 'VALIDATION_ERROR', 'slug 仅允许小写字母/数字/连字符')
    if (profiles.some((p) => p.slug === body.slug))
      return fail(409, 'DUPLICATE', 'slug 已存在')
    const profile = {
      id: nextId('prof'),
      name: body.name.trim(),
      slug: body.slug,
      description: body.description ?? '',
      created_by: ctx.user.id,
      created_at: nowIso(),
      updated_at: nowIso(),
    }
    profiles.push(profile)
    auditSuccess(ctx, 'profile.create', 'profile', profile.id, {}, profile.name)
    return ok(profile, ctx.requestId, { status: 201 })
  })),

  // B-11/N-M2：镜像后端 PATCH /profiles/{id}（仅 name/description；profiles:write）
  http.patch(`${API}/profiles/:id`, guarded('profiles:write', async (ctx, { request, params }) => {
    const p = profiles.find((x) => x.id === params.id)
    if (!p) return fail(404, 'PROFILE_NOT_FOUND', 'Profile 不存在')
    const body = (await request.json()) as { name?: string; description?: string }
    if (body.name !== undefined) p.name = body.name
    if (body.description !== undefined) p.description = body.description
    p.updated_at = nowIso()
    auditSuccess(ctx, 'profile.update', 'profile', p.id, {}, p.name)
    return ok(p, ctx.requestId)
  })),

  // B-11/N-M2：镜像后端 DELETE /profiles/{id}（仍有版本化文件 → 409 PROFILE_HAS_ARTIFACTS）
  http.delete(`${API}/profiles/:id`, guarded('profiles:write', async (ctx, { params }) => {
    const idx = profiles.findIndex((x) => x.id === params.id)
    if (idx < 0) return fail(404, 'PROFILE_NOT_FOUND', 'Profile 不存在')
    if (artifacts.some((a) => a.profile_id === params.id))
      return fail(409, 'PROFILE_HAS_ARTIFACTS', 'Profile 仍有版本化文件，禁止删除')
    const [removed] = profiles.splice(idx, 1)
    auditSuccess(ctx, 'profile.delete', 'profile', removed.id, {}, removed.name)
    return ok(removed, ctx.requestId)
  })),

  // B-11/N-M2：镜像后端 GET /profiles/{id}/artifacts ——
  // kind/status 过滤、latest_only 默认 true（各 path 仅最新版本）、effective_only（仅已发布）、
  // include_body 默认 false（列表不带 body）、page_size 默认 50、404 PROFILE_NOT_FOUND。
  http.get(`${API}/profiles/:id/artifacts`, guarded('profiles:read', async ({ requestId }, { request, params }) => {
    if (!profiles.some((p) => p.id === params.id))
      return fail(404, 'PROFILE_NOT_FOUND', 'Profile 不存在')
    const url = new URL(request.url)
    if (!url.searchParams.has('page_size')) url.searchParams.set('page_size', '50')
    const kind = url.searchParams.get('kind')
    const status = url.searchParams.get('status')
    const latestOnly = url.searchParams.get('latest_only') !== 'false'
    const effectiveOnly = url.searchParams.get('effective_only') === 'true'
    const includeBody = url.searchParams.get('include_body') === 'true'
    let rows = artifacts.filter((a) => a.profile_id === params.id)
    if (kind) rows = rows.filter((a) => a.kind === kind)
    if (status) rows = rows.filter((a) => a.status === status)
    if (effectiveOnly) rows = rows.filter((a) => a.status === 'published')
    // 后端排序：kind, path, version desc；latest_only 按 (kind,path) 去重保留最高版本
    rows = [...rows].sort(
      (a, b) => a.kind.localeCompare(b.kind) || a.path.localeCompare(b.path) || b.version - a.version,
    )
    if (latestOnly) {
      const seen = new Set<string>()
      rows = rows.filter((a) => {
        const key = `${a.kind}|${a.path}`
        if (seen.has(key)) return false
        seen.add(key)
        return true
      })
    }
    const page = paginate(rows, url)
    if (!includeBody) {
      page.items = page.items.map((a) => {
        const { body: _body, ...rest } = a
        return rest as typeof a
      })
    }
    return okPage(page, requestId)
  })),

  // B-11/N-M2：镜像后端 POST /profiles/{id}/artifacts ——
  // profiles:write；pydantic 字段校验 400 VALIDATION_ERROR → 业务 400 ARTIFACT_EMPTY/路径校验 → 413 超 256KB；201。
  http.post(`${API}/profiles/:id/artifacts`, guarded('profiles:write', async (ctx, { request, params }) => {
    const profile = profiles.find((p) => p.id === params.id)
    if (!profile) return fail(404, 'PROFILE_NOT_FOUND', 'Profile 不存在')
    const body = (await request.json()) as CreateArtifactRequest
    const invalid = validateArtifactCreate(body)
    if (invalid) return invalid
    if (!body.body.trim()) return fail(400, 'ARTIFACT_EMPTY', 'artifact 内容不能为空')
    if (new TextEncoder().encode(body.body).length > MAX_ARTIFACT_BYTES)
      return fail(413, 'ARTIFACT_TOO_LARGE', 'artifact 内容超过 256KB')
    const normalized = normalizeArtifactPath(body.kind, body.path)
    if ('error' in normalized) return normalized.error
    const sameLine = artifacts.filter(
      (a) => a.profile_id === profile.id && a.kind === body.kind && a.path === normalized.path,
    )
    const version = sameLine.reduce((m, a) => Math.max(m, a.version), 0) + 1
    const artifact = {
      id: nextId('art'),
      profile_id: profile.id,
      kind: body.kind,
      path: normalized.path,
      version,
      sha256: await sha256Hex(body.body),
      body: body.body,
      status: 'draft' as const,
      published_at: null,
      created_by: ctx.user.id,
      created_at: nowIso(),
    }
    artifacts.push(artifact)
    auditSuccess(ctx, 'profile.artifact.create', 'profile_artifact', artifact.id, { kind: body.kind, version }, profile.name)
    return ok(artifact, ctx.requestId, { status: 201 })
  })),

  // B-11 修复：镜像后端发布语义 —— POST /profiles/{pid}/artifacts/{aid}:publish，
  // profiles:write（与创建草稿同档）；artifact 不属于该 profile → 404 ARTIFACT_NOT_FOUND；
  // 重复发布幂等（刷新 published_at，重新确认为当前生效版本），无 409 状态限制。
  http.post(`${API}/profiles/:id/artifacts/:artifactId\\:publish`, guarded('profiles:write', async (ctx, { params }) => {
    const artifact = artifacts.find((a) => a.id === params.artifactId && a.profile_id === params.id)
    if (!artifact) return fail(404, 'ARTIFACT_NOT_FOUND', '文件版本不存在')
    artifact.status = 'published'
    artifact.published_at = nowIso()
    auditSuccess(ctx, 'profile.artifact.publish', 'profile_artifact', artifact.id, { version: artifact.version })
    return ok(artifact, ctx.requestId)
  })),

  // B-11/N-M2：镜像后端 GET /profile-artifacts/{id}（指定版本，含 body；profiles:read）
  http.get(`${API}/profile-artifacts/:id`, guarded('profiles:read', async ({ requestId }, { params }) => {
    const artifact = artifacts.find((a) => a.id === params.id)
    if (!artifact) return fail(404, 'ARTIFACT_NOT_FOUND', '文件版本不存在')
    return ok(artifact, requestId)
  })),

  // --- MCP -----------------------------------------------------------------------
  http.get(`${API}/mcp-servers`, guarded('configs:read', async ({ requestId }, { request }) => {
    const url = new URL(request.url)
    const page = paginate(mcpServers, url, { sortFields: { name: (m) => m.name }, defaultSort: 'name' })
    return okPage(page, requestId)
  })),

  http.get(`${API}/mcp-servers/:id`, guarded('configs:read', async ({ requestId }, { params }) => {
    const m = mcpServers.find((x) => x.id === params.id)
    if (!m) return fail(404, 'NOT_FOUND', 'MCP Server 不存在')
    return ok(m, requestId)
  })),

  http.post(`${API}/mcp-servers`, guarded('configs:write', async (ctx, { request }) => {
    const body = (await request.json()) as McpServerInput
    const errors = validateMcpForm(body)
    if (Object.keys(errors).length > 0) return fail(400, 'VALIDATION_ERROR', '表单校验失败', errors)
    // SEC-007 闸门（镜像 create_mcp_server）：新建无已发现工具，仅配置级 risk_level=privileged 设闸；
    // intent=显式提交的创建体，target_id=name。与后端一致：MCP 路径只 enforce 不 consume
    // （凭据保持 confirmed 至 TTL 到期），审计亦不附确认链。
    if (mcpChangeIsHighRisk(null, body.risk_level ?? null)) {
      await enforceConfirmation({
        user: ctx.user,
        requestId: ctx.requestId,
        action: 'mcp.server.create',
        targetType: 'mcp_server',
        targetId: body.name,
        intent: body,
        ...readConfirmationHeaders(request),
      })
    }
    // 镜像后端 validate_mcp_settings：allowed_tools 存于 settings，输出派生
    const settings = { allowed_tools: [] as string[], ...(body.settings ?? {}) }
    const server = {
      id: nextId('mcp'),
      name: body.name,
      transport: body.transport,
      endpoint: body.endpoint ?? null,
      risk_level: body.risk_level ?? 'read_only',
      allowed_tools: (settings.allowed_tools as string[]) ?? [],
      settings,
      secret_ref_id: body.secret_ref_id ?? null,
      secret_configured: Boolean(body.secret_ref_id),
      tools: [] as McpTool[],
      tool_cache_version: 0,
      tool_cache_discovered_at: null,
      created_at: nowIso(),
      updated_at: nowIso(),
    }
    mcpServers.push(server)
    auditSuccess(ctx, 'mcp.create', 'mcp_server', server.id, {}, server.name)
    return ok(server, ctx.requestId)
  })),

  http.patch(`${API}/mcp-servers/:id`, guarded('configs:write', async (ctx, { request, params }) => {
    const m = mcpServers.find((x) => x.id === params.id)
    if (!m) return fail(404, 'NOT_FOUND', 'MCP Server 不存在')
    // 镜像后端 McpServerPatch：仅已知字段；settings 整体替换语义；allowed_tools 由 settings 派生；无 etag
    const body = (await request.json()) as McpServerPatch
    // SEC-007 闸门（镜像 patch_mcp_server）：变更后有效风险级 = 变更后配置值与已发现工具
    // （settings.tool_cache.tools）最坏档取大者；intent={server_id, changes}。只 enforce 不 consume。
    const resultingRisk = body.risk_level ?? m.risk_level
    const cachedTools = (m.settings as { tool_cache?: { tools?: Array<McpTool | Record<string, unknown>> } } | null)?.tool_cache?.tools
    if (mcpChangeIsHighRisk(cachedTools, resultingRisk)) {
      await enforceConfirmation({
        user: ctx.user,
        requestId: ctx.requestId,
        action: 'mcp.server.update',
        targetType: 'mcp_server',
        targetId: m.id,
        intent: { server_id: m.id, changes: body },
        ...readConfirmationHeaders(request),
      })
    }
    const mergedSettings = { ...m.settings, ...(body.settings ?? {}) }
    const merged = {
      ...m,
      ...(body.name !== undefined ? { name: body.name } : {}),
      ...(body.transport !== undefined ? { transport: body.transport } : {}),
      ...(body.endpoint !== undefined ? { endpoint: body.endpoint } : {}),
      ...(body.risk_level !== undefined ? { risk_level: body.risk_level } : {}),
      ...(body.secret_ref_id !== undefined ? { secret_ref_id: body.secret_ref_id } : {}),
      settings: mergedSettings,
      allowed_tools: (mergedSettings.allowed_tools as string[] | undefined) ?? [],
    }
    const errors = validateMcpForm(merged as McpServerInput)
    if (Object.keys(errors).length > 0) return fail(400, 'VALIDATION_ERROR', '表单校验失败', errors)
    const toolErr = validateAllowedTools(merged.allowed_tools, (merged.tools ?? []).map((t) => t.name))
    if (toolErr) return fail(400, 'VALIDATION_ERROR', toolErr)
    Object.assign(m, merged, {
      secret_configured: Boolean(m.secret_ref_id),
      updated_at: nowIso(),
    })
    // clear_tool_cache=true：清空工具发现缓存（镜像后端 tool_cache 清理）
    if (body.clear_tool_cache) {
      m.tools = []
      m.tool_cache_version = 0
      m.tool_cache_discovered_at = null
    }
    auditSuccess(ctx, 'mcp.update', 'mcp_server', m.id, {}, m.name)
    return ok(m, ctx.requestId)
  })),

  http.delete(`${API}/mcp-servers/:id`, guarded('configs:write', async (ctx, { request, params }) => {
    const idx = mcpServers.findIndex((x) => x.id === params.id)
    if (idx < 0) return fail(404, 'NOT_FOUND', 'MCP Server 不存在')
    const m = mcpServers[idx]
    // SEC-007 闸门（镜像 delete_mcp_server）：当前有效风险级=privileged 设闸，intent={}；
    // 与后端一致：只 enforce 不 consume，审计不附确认链
    const cachedTools = (m.settings as { tool_cache?: { tools?: Array<McpTool | Record<string, unknown>> } } | null)?.tool_cache?.tools
    if (mcpChangeIsHighRisk(cachedTools, m.risk_level)) {
      await enforceConfirmation({
        user: ctx.user,
        requestId: ctx.requestId,
        action: 'mcp.server.delete',
        targetType: 'mcp_server',
        targetId: m.id,
        intent: {},
        ...readConfirmationHeaders(request),
      })
    }
    if (configVersions.some((v) => v.status !== 'retired' && bodyReferences(v.body, m.id)))
      return fail(409, 'IN_USE', 'MCP 仍被配置版本引用，不可删除')
    mcpServers.splice(idx, 1)
    auditSuccess(ctx, 'mcp.delete', 'mcp_server', m.id, {}, m.name)
    return ok({ ok: true }, ctx.requestId)
  })),

  http.post(`${API}/mcp-servers/:id/discover`, guarded('configs:write', async (ctx, { params }) => {
    const m = mcpServers.find((x) => x.id === params.id)
    if (!m) return fail(404, 'NOT_FOUND', 'MCP Server 不存在')
    m.tool_cache_discovered_at = nowIso()
    m.tool_cache_version = (m.tool_cache_version ?? 0) + 1
    m.updated_at = nowIso()
    auditSuccess(ctx, 'mcp.discover_tools', 'mcp_server', m.id, { tool_count: (m.tools ?? []).length }, m.name)
    return ok({ tools: m.tools ?? [], tool_cache_version: m.tool_cache_version }, ctx.requestId)
  })),

  // --- Channels（DEF-009：权限与 settings 契约逐条镜像后端） -------------------------
  http.get(`${API}/channels`, guarded('channels:read', async ({ requestId }, { request }) => {
    const url = new URL(request.url)
    const page = paginate(channels, url, { sortFields: { name: (c) => c.name }, defaultSort: 'name' })
    return okPage(page, requestId)
  })),

  // settings 契约权威声明（镜像 GET /channels/settings-schema；须在 :id 之前注册）
  http.get(`${API}/channels/settings-schema`, guarded('channels:read', ({ requestId }) =>
    ok(channelSettingsSchemaPayload(), requestId))),

  http.get(`${API}/channels/:id`, guarded('channels:read', async ({ requestId }, { params }) => {
    const c = channels.find((x) => x.id === params.id)
    if (!c) return fail(404, 'CHANNEL_NOT_FOUND', 'Channel 不存在')
    return ok(c, requestId)
  })),

  http.post(`${API}/channels`, guarded('channels:write', async (ctx, { request }) => {
    const body = (await request.json()) as ChannelInput
    // 镜像 ChannelCreate + create_channel：pydantic 字段校验 → 400 VALIDATION_ERROR
    //（实机口径，OpenAPI 静态声明的 FastAPI 默认校验状态码与运行时不符，见 validateChannelPydantic 注释）；
    // 重名 409、settings 契约归一化（未知键 400 INVALID_CHANNEL_SETTING）、SecretRef 存在性 400；
    // MAJOR-03 总数上限 16（400 CHANNEL_LIMIT_EXCEEDED）；MAJOR-02 归属解析
    //（404 RUNTIME_NOT_FOUND / 400 CHANNEL_RUNTIME_REQUIRED）+ bot_id 唯一（409）
    const invalid = validateChannelPydantic(body, false)
    if (invalid) return invalid
    const name = body.name ?? ''
    const channelType = body.channel_type ?? 'wecom'
    if (channels.some((c) => c.name === name))
      return fail(409, 'CHANNEL_NAME_TAKEN', 'Channel 名称已存在')
    let cleaned: Record<string, unknown>
    try {
      cleaned = normalizeChannelSettings(channelType, body.settings ?? {})
    } catch (e) {
      if (e instanceof ChannelSettingError) return fail(400, e.code, e.message)
      throw e
    }
    // R1 MINOR-1：bot_secret_ref 存在性（镜像后端 create_channel：归一化之后、密钥/归属校验之前）
    const secretRefError = validateChannelSecretRefs(cleaned)
    if (secretRefError) return secretRefError
    const secretRefId = body.secret_ref_id ?? null
    if (secretRefId && !secrets.some((s) => s.id === secretRefId))
      return fail(400, 'SECRET_NOT_FOUND', 'secret_ref_id 指向的密钥不存在')
    try {
      assertChannelLimit(channels.length)
      const runtimeId = resolveChannelRuntimeScope(body.runtime_id ?? null, runtimes)
      assertBotIdAvailable({ channelType, settings: cleaned, runtimeId, channels })
      const channel = {
        id: nextId('chan'),
        name,
        channel_type: channelType,
        settings: cleaned,
        secret_ref_id: secretRefId,
        secret_configured: Boolean(secretRefId),
        runtime_id: runtimeId,
        created_at: nowIso(),
        updated_at: nowIso(),
      }
      channels.push(channel)
      auditSuccess(ctx, 'channel.create', 'channel', channel.id, {}, channel.name)
      return ok(channel, ctx.requestId, { status: 201 })
    } catch (e) {
      if (e instanceof ChannelWriteError) return fail(e.status, e.code, e.message)
      throw e
    }
  })),

  http.patch(`${API}/channels/:id`, guarded('channels:write', async (ctx, { request, params }) => {
    const c = channels.find((x) => x.id === params.id)
    if (!c) return fail(404, 'CHANNEL_NOT_FOUND', 'Channel 不存在')
    const body = (await request.json()) as Partial<ChannelInput>
    // 镜像 update_channel：pydantic 字段校验 → 400 VALIDATION_ERROR（实机口径）；
    // settings 整体替换（非 merge）并按新类型重新归一化；未提供 settings 时也按新类型归一化现有值；
    // MAJOR-02：仅当 payload 含 runtime_id 时重新解析归属（含 null），否则保持原值
    const invalid = validateChannelPydantic(body, true)
    if (invalid) return invalid
    const channelType = body.channel_type ?? c.channel_type
    let cleaned: Record<string, unknown>
    try {
      cleaned = normalizeChannelSettings(channelType, body.settings ?? c.settings)
    } catch (e) {
      if (e instanceof ChannelSettingError) return fail(400, e.code, e.message)
      throw e
    }
    // R1 MINOR-1：bot_secret_ref 存在性（镜像后端 update_channel：归一化之后、改名查重之前）
    const secretRefError = validateChannelSecretRefs(cleaned)
    if (secretRefError) return secretRefError
    // 镜像 update_channel（MINOR-02）：改名时查重 → 409 CHANNEL_NAME_TAKEN
    //（顺序与后端一致：settings 归一化之后、归属解析之前；未改名不查重）
    const nextName = body.name ?? c.name
    if (nextName !== c.name && channels.some((x) => x.id !== c.id && x.name === nextName))
      return fail(409, 'CHANNEL_NAME_TAKEN', 'Channel 名称已存在')
    const secretRefId = body.secret_ref_id !== undefined ? body.secret_ref_id : c.secret_ref_id
    if (secretRefId && !secrets.some((s) => s.id === secretRefId))
      return fail(400, 'SECRET_NOT_FOUND', 'secret_ref_id 指向的密钥不存在')
    let runtimeId = c.runtime_id ?? null
    if (Object.prototype.hasOwnProperty.call(body, 'runtime_id')) {
      try {
        runtimeId = resolveChannelRuntimeScope(body.runtime_id ?? null, runtimes)
      } catch (e) {
        if (e instanceof ChannelWriteError) return fail(e.status, e.code, e.message)
        throw e
      }
    }
    try {
      assertBotIdAvailable({ channelType, settings: cleaned, runtimeId, excludeId: c.id, channels })
    } catch (e) {
      if (e instanceof ChannelWriteError) return fail(e.status, e.code, e.message)
      throw e
    }
    Object.assign(c, {
      name: body.name ?? c.name,
      channel_type: channelType,
      settings: cleaned,
      secret_ref_id: secretRefId,
      secret_configured: Boolean(secretRefId),
      runtime_id: runtimeId,
      updated_at: nowIso(),
    })
    auditSuccess(ctx, 'channel.update', 'channel', c.id, {}, c.name)
    return ok(c, ctx.requestId)
  })),

  http.delete(`${API}/channels/:id`, guarded('channels:write', async (ctx, { params }) => {
    const idx = channels.findIndex((x) => x.id === params.id)
    if (idx < 0) return fail(404, 'CHANNEL_NOT_FOUND', 'Channel 不存在')
    const c = channels[idx]
    if (configVersions.some((v) => v.status !== 'retired' && bodyReferences(v.body, c.id)))
      return fail(409, 'IN_USE', 'Channel 仍被配置版本引用，不可删除')
    channels.splice(idx, 1)
    auditSuccess(ctx, 'channel.delete', 'channel', c.id, {}, c.name)
    return ok({ ok: true }, ctx.requestId)
  })),

  // --- v1.3.1 F3 P1（t_25c04358）：通道运行态（长连接/心跳/卡片链路） --------------
  // 镜像 console/api/routes/resources.py channel_status：channels:read（scope 即可）；
  // action='state' → Runtime _channel_command → manager.state(name)（_describe）+
  // manager.snapshot()。非 wecom 通道无长连接记录 → {"name","status":"not_found"}；
  // Runtime 解析/离线语义与 approvals/approve 同一 _dispatch_channel_command 路径。
  http.get(`${API}/channels/:id/status`, guarded(null, async ({ user, requestId }, { params, request }) => {
    if (!hasPermission(user, 'channels:read'))
      return fail(403, 'FORBIDDEN', '缺少权限: channels:read')
    const c = channels.find((x) => x.id === params.id)
    if (!c) return fail(404, 'CHANNEL_NOT_FOUND', 'Channel 不存在')
    const url = new URL(request.url)
    const target = resolveApprovalRuntime(c, url.searchParams.get('runtime_id'))
    if (target instanceof Response) return target
    const offline = approvalOfflineGuard(target)
    if (offline) return offline
    const state = c.channel_type === 'wecom'
      ? wecomChannelSnapshot(c)
      : { name: c.name, status: 'not_found' }
    const snapshot = channels
      .filter((x) => x.channel_type === 'wecom')
      .map((x) => wecomChannelSnapshot(x))
    return ok({
      ok: true, action: 'state', channel_name: c.name, runtime_id: target.id,
      channel: state, channels: snapshot,
    }, requestId)
  })),

  // --- DEF-015 写审批控制面（WC-006）：列表 + 批准/拒绝 ------------------------------
  // 镜像 console/api/routes/resources.py channel_approvals：channels:read（scope 即可）；
  // FastAPI Query 校验先于 handler 内 require（400 优先于 403，文案逐字「缺少权限: …」）；
  // Runtime 离线 503；派生状态过滤 + reverse（最新在前）；平铺 PageEnvelope，
  // page_size 默认 50（与后端 Query 默认一致）。
  http.get(`${API}/channels/:id/approvals`, guarded(null, async ({ user, requestId }, { params, request }) => {
    const url = new URL(request.url)
    const query = validateApprovalsQuery(url)
    if (query instanceof Response) return query
    if (!hasPermission(user, 'channels:read'))
      return fail(403, 'FORBIDDEN', '缺少权限: channels:read')
    const c = channels.find((x) => x.id === params.id)
    if (!c) return fail(404, 'CHANNEL_NOT_FOUND', 'Channel 不存在')
    const target = resolveApprovalRuntime(c, url.searchParams.get('runtime_id'))
    if (target instanceof Response) return target
    const offline = approvalOfflineGuard(target)
    if (offline) return offline
    // 镜像 _approval_items：按派生状态过滤后 reverse（Console 先看待办）
    let items = channelApprovals.filter((a) => a.channel_id === c.id).map(approvalOut)
    if (query.status) items = items.filter((a) => a.status === query.status)
    items.reverse()
    const total = items.length
    const window = items.slice((query.pageNo - 1) * query.pageSize, query.pageNo * query.pageSize)
    return okPage({ items: window, total, page: query.pageNo, page_size: query.pageSize }, requestId)
  })),

  // 镜像 channel_approve：require_global(channels:write)（403 文案逐字）；body pydantic
  // 校验先于权限/查找；decided_by 取登录用户名（body 不采信）；状态机镜像 Runtime
  // ApprovalStore（decide 仅 pending 生效 / claim 原子领取 / executed 幂等重放 /
  // failed 可重试）；409 details 携带完整 body；成功/失败均审计 channel.approve。
  // mock runner 恒成功：failed 种子项镜像「执行失败已释放 claim」的落盘形态，再次批准
  // 即重试成功（MAJOR-01 修复语义）；runner 崩溃/no_runner 的活体失败路径由真实后端探针覆盖。
  http.post(`${API}/channels/:id/approve`, guarded(null, async (ctx, { params, request }) => {
    let raw: unknown
    try {
      raw = await request.json()
    } catch {
      raw = null
    }
    const parsed = validateApproveBody(raw)
    if (parsed instanceof Response) return parsed
    if (!hasGlobalPermission(ctx.user.grants, 'channels:write'))
      return fail(403, 'FORBIDDEN', '需要全局范围权限: channels:write')
    const c = channels.find((x) => x.id === params.id)
    if (!c) return fail(404, 'CHANNEL_NOT_FOUND', 'Channel 不存在')
    const url = new URL(request.url)
    const target = resolveApprovalRuntime(c, url.searchParams.get('runtime_id'))
    if (target instanceof Response) return target
    const offline = approvalOfflineGuard(target)
    if (offline) return offline
    const decidedBy = ctx.user.username
    const auditDetail = {
      channel_id: c.id, approval_id: parsed.approvalId,
      approved: parsed.approved, decided_by: decidedBy,
    }
    // Runtime 侧决策（镜像 wecom.approve + ApprovalStore.decide/claim/mark_executed）
    const item = channelApprovals.find((a) => a.channel_id === c.id && a.id === parsed.approvalId)
    if (!item) {
      // _dispatch_channel_command：runtime 失败无 message → 兜底「通道命令失败」；
      // _APPROVE_ERROR_STATUS 映射 APPROVAL_NOT_FOUND → 404；MINOR-01 失败留痕
      const result = { ok: false, error_code: 'APPROVAL_NOT_FOUND', action: 'approve' }
      auditFailure(ctx, 'channel.approve', 'channel_approval', parsed.approvalId,
        { ...auditDetail, runtime_id: target.id, error_code: 'APPROVAL_NOT_FOUND' })
      return fail(404, 'APPROVAL_NOT_FOUND', '通道命令失败',
        { runtime_id: target.id, action: 'approve', result })
    }
    let statusValue: string
    let delivery: Record<string, unknown> | null = null
    if (!parsed.approved) {
      // 拒绝只对派生 pending 生效；failed/executed/rejected 再拒绝 → already_decided
      if (approvalDerivedStatus(item) !== 'pending') {
        statusValue = 'already_decided'
      } else {
        item.status = 'rejected'
        item.decided_at = nowIso()
        item.decided_by = decidedBy
        // v1.3.1 fe-align（P3-2）：Console 拒绝也真实落库 decided_via='console'；
        // 拒绝路径不执行 → executed_at 保持 null
        item.decided_via = 'console'
        statusValue = 'rejected'
      }
    } else {
      // decide：仅 pending → approved（终态不可翻转）
      if (item.status === 'pending') {
        item.status = 'approved'
        item.decided_at = nowIso()
        item.decided_by = decidedBy
        // v1.3.1 fe-align（P3-2）：Console 批准决策真实落库 decided_via='console'
        // （与 decided_by 同语义：仅 decide 生效时改写决策元数据，重试不覆盖历史来源）
        item.decided_via = 'console'
      }
      // claim：executed/claimed/非 approved 一律领取失败
      if (item.executed || item.claimed || item.status !== 'approved') {
        statusValue = item.status !== 'approved' ? 'already_decided'
          : item.executed ? 'already_executed' : 'in_progress'
      } else {
        item.claimed = true
        // mock runner 成功路径：mark_executed（executed=true、failed 清除、result 落盘）
        const reply = `已执行写任务：${item.text}`
        item.executed = true
        item.failed = false
        item.failed_error = null
        // v1.3.1 fe-align（契约 394b7223…）：mark_executed 真实落库 executed_at
        item.executed_at = nowIso()
        item.result = { status: 'executed', reply, segments: [reply] }
        statusValue = 'executed'
        // manager.approve 执行成功后经 send 投递（delivery 镜像投递结果）
        delivery = {
          ok: true, action: 'send', chat_type: item.chat_type,
          chat_id: item.chat_id, user_id: item.user_id, segments: [reply],
        }
      }
    }
    const approval = approvalOut(item)
    const body = {
      ok: true,
      action: 'approve',
      approval_id: parsed.approvalId,
      status: statusValue,
      executed: statusValue === 'executed' || approval.executed,
      runtime_id: target.id,
      channel_name: c.name,
      approval,
      delivery,
      message: APPROVE_MESSAGES[statusValue] ?? '',
    }
    const httpStatus = statusValue === 'already_decided' || statusValue === 'in_progress' ? 409 : 200
    const detail = { ...auditDetail, runtime_id: target.id, status: statusValue, executed: body.executed }
    if (httpStatus === 200) auditSuccess(ctx, 'channel.approve', 'channel_approval', parsed.approvalId, detail)
    else auditFailure(ctx, 'channel.approve', 'channel_approval', parsed.approvalId, detail)
    if (httpStatus === 409) {
      const code = statusValue === 'already_decided' ? 'ALREADY_DECIDED' : 'APPROVAL_IN_PROGRESS'
      return fail(409, code, body.message, body)
    }
    return ok(body, ctx.requestId)
  })),

  // --- Secrets（值只写不读回，B-06） ---------------------------------------------------
  http.get(`${API}/secrets`, guarded('secrets:read', async ({ requestId }, { request }) => {
    const url = new URL(request.url)
    const page = paginate(secrets, url, { sortFields: { name: (s) => s.name }, defaultSort: 'name' })
    return okPage(page, requestId)
  })),

  // N-m3：原 GET /secrets/{id} 已删除——后端无此路由（SecretOut 仅列表/创建/rotate/reveal/rekey），
  // API 层 secretsApi.get 已显式降级 CapabilityUnavailableError，此 handler 为死代码。

  http.post(`${API}/secrets`, guarded('secrets:read', async (ctx, { request }) => {
    const body = (await request.json()) as CreateSecretRequest
    const nameErr = validateSecretName(body.name ?? '')
    const valueErr = validateSecretValue(body.value ?? '')
    if (nameErr || valueErr) return fail(400, 'VALIDATION_ERROR', nameErr ?? valueErr ?? '参数错误')
    if (secrets.some((s) => s.name === body.name.trim()))
      return fail(409, 'DUPLICATE', '同名 Secret 已存在')
    const meta = {
      id: nextId('sec'),
      name: body.name.trim(),
      key_version: 1,
      algorithm: 'AES-256-GCM',
      configured: true,
      fingerprint: await sha256Hex(body.value ?? ''),
      rotated_at: null,
      created_at: nowIso(),
      updated_at: nowIso(),
    }
    secrets.push(meta)
    // 审计绝不记录 secret value
    auditSuccess(ctx, 'secret.create', 'secret', meta.id, { message: '创建 Secret（值不落审计）' }, meta.name)
    return ok(meta, ctx.requestId)
  })),

  http.post(`${API}/secrets/:id/rotate`, guarded('secrets:read', async (ctx, { request, params }) => {
    const s = secrets.find((x) => x.id === params.id)
    if (!s) return fail(404, 'NOT_FOUND', 'Secret 不存在')
    const body = (await request.json()) as RotateSecretRequest
    // SEC-007 闸门（镜像 rotate_secret）：404 之后、值校验之前设闸；intent={"value": 新值}
    const confirmation = await enforceConfirmation({
      user: ctx.user,
      requestId: ctx.requestId,
      action: 'secret.rotate',
      targetType: 'secret',
      targetId: s.id,
      intent: { value: body.value },
      ...readConfirmationHeaders(request),
    })
    const valueErr = validateSecretValue(body.value ?? '')
    if (valueErr) return fail(400, 'VALIDATION_ERROR', valueErr)
    s.key_version += 1
    s.fingerprint = await sha256Hex(body.value ?? '')
    s.configured = true
    s.rotated_at = nowIso()
    s.updated_at = nowIso()
    // 成功才消费凭据（失败不消费，可重试）；审计记录确认链（confirmed_by 等）
    consumeConfirmation(ctx.user, ctx.requestId, confirmation)
    auditSuccess(ctx, 'secret.rotate', 'secret', s.id, { key_version: s.key_version, confirmation: confirmationAuditDetail(confirmation) }, s.name)
    return ok(s, ctx.requestId)
  })),

  http.post(`${API}/secrets/:id\\:reveal`, guarded('secrets:read', async (ctx, { params }) => {
    const s = secrets.find((x) => x.id === params.id)
    if (!s) return fail(404, 'NOT_FOUND', 'Secret 不存在')
    auditSuccess(ctx, 'secret.reveal', 'secret', s.id, { message: '明文揭示（审计记录）' }, s.name)
    // 仅 :reveal 响应携带 value（mock 以掩码占位，绝不回显真实明文）
    return ok({ ...s, value: '********' }, ctx.requestId)
  })),

  http.post(`${API}/secrets\\:rekey`, guarded('secrets:read', async (ctx, { request }) => {
    // SEC-007 闸门（镜像 rekey_secrets）：target_id="all"，intent={}
    const confirmation = await enforceConfirmation({
      user: ctx.user,
      requestId: ctx.requestId,
      action: 'secret.rekey',
      targetType: 'secret',
      targetId: 'all',
      intent: {},
      ...readConfirmationHeaders(request),
    })
    for (const s of secrets) {
      s.key_version += 1
      s.rotated_at = nowIso()
      s.updated_at = nowIso()
    }
    consumeConfirmation(ctx.user, ctx.requestId, confirmation)
    auditSuccess(ctx, 'secret.rekey', 'secret', '*', { message: '批量重加密', count: secrets.length, confirmation: confirmationAuditDetail(confirmation) })
    return ok({ rekeyed: secrets.length }, ctx.requestId)
  })),

  // DEF-016：配置引用查询（与删除守卫同源 computeSecretReferrers；权限 secrets:read）
  http.get(`${API}/secrets/:id/referrers`, guarded('secrets:read', async (ctx, { params }) => {
    const s = secrets.find((x) => x.id === params.id)
    if (!s) return fail(404, 'SECRET_NOT_FOUND', '密钥不存在')
    const references = computeSecretReferrers(s.id)
    return ok({ secret_id: s.id, references, references_count: references.length }, ctx.requestId)
  })),

  // DEF-016：删除守卫逐字镜像后端 delete_secret()——先显式绑定、后配置引用，
  // 409 码 SECRET_IN_USE（旧 mock 误用 IN_USE/NOT_FOUND，真实后端从不返回这两个码）
  http.delete(`${API}/secrets/:id`, guarded('secrets:write', async (ctx, { request, params }) => {
    // SEC-007 闸门（镜像 delete_secret）：先于 404/在用检查设闸；intent={}；
    // 失败（404/409 SECRET_IN_USE）不消费凭据，删除成功才 consume
    const confirmation = await enforceConfirmation({
      user: ctx.user,
      requestId: ctx.requestId,
      action: 'secret.delete',
      targetType: 'secret',
      targetId: String(params.id),
      intent: {},
      ...readConfirmationHeaders(request),
    })
    const idx = secrets.findIndex((x) => x.id === params.id)
    if (idx < 0) return fail(404, 'SECRET_NOT_FOUND', '密钥不存在')
    const s = secrets[idx]
    const bindings = secretBindings.filter((b) => b.secret_id === s.id)
    if (bindings.length > 0)
      return fail(409, 'SECRET_IN_USE', '密钥仍被资源绑定，先解除绑定再删除', { bindings: bindings.length })
    const refs = computeSecretReferrers(s.id)
    if (refs.length > 0)
      return fail(409, 'SECRET_IN_USE', '密钥仍被 Provider / MCP / 通道引用，先解除引用再删除', { references: refs, references_count: refs.length })
    secrets.splice(idx, 1)
    consumeConfirmation(ctx.user, ctx.requestId, confirmation)
    auditSuccess(ctx, 'secret.delete', 'secret', s.id, { confirmation: confirmationAuditDetail(confirmation) }, s.name)
    return ok({ ok: true }, ctx.requestId)
  })),

  // --- Secret Bindings（独立资源 /secret-bindings） ------------------------------------
  http.get(`${API}/secret-bindings`, guarded('configs:read', async ({ requestId }, { request }) => {
    const url = new URL(request.url)
    const secretId = url.searchParams.get('secret_id')
    const list = secretBindings.filter((b) => !secretId || b.secret_id === secretId)
    const page = paginate(list, url, { sortFields: { created_at: (b) => b.created_at }, defaultSort: 'created_at' })
    return okPage(page, requestId)
  })),

  http.post(`${API}/secret-bindings`, guarded('configs:write', async (ctx, { request }) => {
    const body = (await request.json()) as CreateSecretBindingRequest
    const s = secrets.find((x) => x.id === body.secret_id)
    // D2-INFO-2（t_da705439）：绑定目标密钥不存在 → 404 SECRET_NOT_FOUND
    // （后端 secret_service.py:259-263 bind_secret 实机；旧 mock 归 400 VALIDATION_ERROR）。
    // message 保持既有措辞（本卡只对齐状态码与错误码）。
    if (!s) return fail(404, 'SECRET_NOT_FOUND', 'Secret 不存在')
    const binding = {
      id: nextId('bind'),
      secret_id: body.secret_id,
      resource_type: body.resource_type,
      resource_id: body.resource_id,
      purpose: body.purpose ?? '',
      created_at: nowIso(),
    }
    secretBindings.push(binding)
    auditSuccess(ctx, 'secret_binding.create', 'secret_binding', binding.id, { secret_id: body.secret_id }, s.name)
    return ok(binding, ctx.requestId)
  })),

  http.delete(`${API}/secret-bindings/:id`, guarded('configs:write', async (ctx, { params }) => {
    const idx = secretBindings.findIndex((b) => b.id === params.id)
    if (idx < 0) return fail(404, 'NOT_FOUND', '绑定不存在')
    const b = secretBindings[idx]
    secretBindings.splice(idx, 1)
    auditSuccess(ctx, 'secret_binding.delete', 'secret_binding', b.id, {})
    return ok({ ok: true }, ctx.requestId)
  })),
]