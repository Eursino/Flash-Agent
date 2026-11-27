/**
 * SEC-007 Mock 确认凭据服务：逐条镜像后端 console/services/confirmation_service.py（b6d7cf3）。
 * - GATED_ACTIONS / TTL 边界 / 状态机 / 错误码与文案与实机一致；
 * - intent_sha256 规范化镜像 json.dumps(sort_keys=True, ensure_ascii=False)
 *   （Python 默认分隔符 ', ' / ': '）；Mock 自洽闭环：issue/enforce 同层重算；
 * - token 只存 sha256，任何响应不回显；拒绝也留痕（confirmation.denied，先审计后抛错）。
 */
import type {
  Confirmation,
  ConfirmationAction,
  ConfirmationTargetType,
} from '@/api/types'
import { hasPermission, type Permission } from '@/utils/permissions'
import { classifyRisk } from '@/utils/confirmation'
import type { McpTool } from '@/api/types'
import {
  appendAudit,
  confirmationSettings,
  confirmations,
  nowIso,
  sha256Hex,
  uuid,
  type MockConfirmation,
  type MockUser,
} from './db'
import { fail } from './helpers'

export const MIN_TTL_SECONDS = 30
export const MAX_TTL_SECONDS = 3600

/** SEC-007 执行请求携带的凭据头（契约固定头名；经具名常量读取） */
export const CONFIRMATION_ID_HEADER = 'X-Confirmation-Id'
export const CONFIRM_TOKEN_HEADER = 'X-Confirm-Token'

/** 从执行请求读取两个凭据头（缺失为 null → enforce 判 CONFIRMATION_REQUIRED） */
export function readConfirmationHeaders(request: Request): { confirmationId: string | null; token: string | null } {
  const headers = request.headers
  const tokenName = CONFIRM_TOKEN_HEADER
  return {
    confirmationId: headers.get(CONFIRMATION_ID_HEADER),
    token: headers.get(tokenName),
  }
}

/** 镜像 GATED_ACTIONS（权限/目标类型；runtime.recreate 为 scoped，由 ops handler 先行校验范围） */
const GATED_ACTIONS: Record<string, { permission: Permission; target_type: ConfirmationTargetType }> = {
  'secret.rotate': { permission: 'secrets:write', target_type: 'secret' },
  'secret.delete': { permission: 'secrets:write', target_type: 'secret' },
  'secret.rekey': { permission: 'secrets:write', target_type: 'secret' },
  'mcp.server.create': { permission: 'mcp:write', target_type: 'mcp_server' },
  'mcp.server.update': { permission: 'mcp:write', target_type: 'mcp_server' },
  'mcp.server.delete': { permission: 'mcp:write', target_type: 'mcp_server' },
  'runtime.recreate': { permission: 'runtimes:operate', target_type: 'runtime' },
  // v1.2 F1（W2-9-UI 补齐）：三动作均 RUNTIMES_WRITE + scoped（global_scope=False，
  // 由 handler 先行校验资源范围）；provision/deprovision 的 intent 形状见 handlers/provisioning.ts
  'runtime.provision': { permission: 'runtimes:write', target_type: 'runtime' },
  'runtime.deprovision': { permission: 'runtimes:write', target_type: 'runtime' },
  'runtime.purge_force': { permission: 'runtimes:write', target_type: 'runtime' },
}

/** Python json.dumps(sort_keys=True) 等价序列化（默认分隔符 ', ' / ': '，非 ASCII 不转义） */
function pyJson(value: unknown): string {
  if (value === null || value === undefined) return 'null'
  if (typeof value === 'string') return JSON.stringify(value)
  if (typeof value === 'number' || typeof value === 'boolean') return String(value)
  if (Array.isArray(value)) return `[${value.map(pyJson).join(', ')}]`
  const obj = value as Record<string, unknown>
  const keys = Object.keys(obj).sort()
  return `{${keys.map((k) => `${JSON.stringify(k)}: ${pyJson(obj[k])}`).join(', ')}}`
}

/** 镜像 intent_sha256()：payload={action,target_type,target_id,intent or {}} */
export async function intentSha256(
  action: string,
  targetType: string,
  targetId: string,
  intent: unknown,
): Promise<string> {
  return sha256Hex(pyJson({
    action,
    target_type: targetType,
    target_id: targetId,
    intent: intent ?? {},
  }))
}

/** 镜像 secrets.token_urlsafe(32) */
function randomToken(): string {
  const bytes = new Uint8Array(32)
  crypto.getRandomValues(bytes)
  return btoa(String.fromCharCode(...bytes))
    .replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '')
}

function audit(
  user: MockUser | null,
  requestId: string,
  action: string,
  targetType: string,
  targetId: string,
  detail: Record<string, unknown>,
  outcome: 'success' | 'denied',
): void {
  appendAudit({
    actor_id: user?.id ?? '',
    actor_name: user?.display_name ?? '',
    actor_type: 'user',
    action,
    target_type: targetType,
    target_id: targetId,
    request_id: requestId,
    ip_address: '10.20.3.100',
    before_sha256: null,
    after_sha256: null,
    detail,
    outcome,
  })
}

/** 镜像 serialize()：永不回显 token / token_sha256 */
export function serializeConfirmation(row: MockConfirmation): Confirmation {
  return {
    id: row.id,
    action: row.action,
    target_type: row.target_type,
    target_id: row.target_id,
    intent_sha256: row.intent_sha256,
    reason: row.reason,
    status: row.status,
    requested_by: row.requested_by,
    requested_at: row.requested_at,
    expires_at: row.expires_at,
    confirmed_by: row.confirmed_by,
    confirmed_at: row.confirmed_at,
    confirm_method: row.confirm_method ?? '',
    consumed_by: row.consumed_by,
    consumed_at: row.consumed_at,
  }
}

export interface IssueInput {
  action: string
  target_type: string
  target_id: string
  intent?: unknown
  reason?: string
  ttl_seconds?: number
}

/** 镜像 issue()：校验顺序 action → target_type → target_id → 权限 → TTL */
export async function issueConfirmation(
  user: MockUser,
  requestId: string,
  input: IssueInput,
): Promise<{ row: MockConfirmation; token: string }> {
  const spec = GATED_ACTIONS[input.action]
  if (!spec) {
    throw fail(400, 'CONFIRMATION_ACTION_UNKNOWN', `未知的需要二次确认的动作: ${input.action}`, {
      allowed: Object.keys(GATED_ACTIONS).sort(),
    })
  }
  if (input.target_type !== spec.target_type) {
    throw fail(400, 'CONFIRMATION_TARGET_TYPE_INVALID', `动作 ${input.action} 的目标类型必须是 ${spec.target_type}`)
  }
  if (!input.target_id || !input.target_id.trim()) {
    throw fail(400, 'CONFIRMATION_TARGET_REQUIRED', '缺少 target_id')
  }
  if (!hasPermission(user, spec.permission)) {
    throw fail(403, 'FORBIDDEN', `权限不足：需要 ${spec.permission}`)
  }
  const ttl = input.ttl_seconds ?? confirmationSettings.ttl_seconds
  if (ttl < MIN_TTL_SECONDS || ttl > MAX_TTL_SECONDS) {
    throw fail(400, 'CONFIRMATION_TTL_INVALID', `ttl_seconds 必须在 ${MIN_TTL_SECONDS}~${MAX_TTL_SECONDS} 之间`)
  }
  const token = randomToken()
  const targetId = input.target_id.trim()
  const row: MockConfirmation = {
    id: uuid(),
    action: input.action as ConfirmationAction,
    target_type: spec.target_type,
    target_id: targetId,
    intent_sha256: await intentSha256(input.action, spec.target_type, targetId, input.intent),
    reason: (input.reason ?? '').slice(0, 500),
    status: 'pending',
    requested_by: user.id,
    requested_at: nowIso(),
    expires_at: new Date(Date.now() + ttl * 1000).toISOString(),
    confirmed_by: null,
    confirmed_at: null,
    confirm_method: null,
    consumed_by: null,
    consumed_at: null,
    token_sha256: await sha256Hex(token),
  }
  confirmations.unshift(row)
  audit(user, requestId, 'confirmation.create', spec.target_type, targetId, {
    confirmation_id: row.id,
    action: input.action,
    intent_sha256: row.intent_sha256,
    expires_at: row.expires_at,
  }, 'success')
  return { row, token }
}

function load(confirmationId: string): MockConfirmation {
  const row = confirmations.find((c) => c.id === confirmationId)
  if (!row) throw fail(404, 'CONFIRMATION_NOT_FOUND', '确认记录不存在')
  return row
}

/** 镜像 confirm()：带 token=本人二次确认；空 body=另一位管理员审批（approver ≠ 发起人） */
export async function confirmConfirmation(
  user: MockUser,
  requestId: string,
  confirmationId: string,
  token?: string | null,
): Promise<MockConfirmation> {
  const row = load(confirmationId)
  const spec = GATED_ACTIONS[row.action]
  if (!hasPermission(user, spec.permission)) {
    throw fail(403, 'FORBIDDEN', `权限不足：需要 ${spec.permission}`)
  }
  if (row.status === 'consumed') throw fail(409, 'CONFIRMATION_ALREADY_USED', '确认凭据已被使用，需重新发起')
  if (row.status === 'confirmed') throw fail(409, 'CONFIRMATION_ALREADY_DECIDED', '确认凭据已确认，可直接执行')
  if (row.status === 'cancelled') throw fail(409, 'CONFIRMATION_CANCELLED', '确认凭据已撤销')
  if (new Date(row.expires_at).getTime() <= Date.now()) {
    throw fail(409, 'CONFIRMATION_EXPIRED', '确认凭据已过期，需重新发起')
  }
  let method: 'token' | 'approver' = 'approver'
  if (token) {
    if ((await sha256Hex(token)) !== row.token_sha256) {
      throw fail(403, 'CONFIRMATION_TOKEN_INVALID', '确认 token 不正确')
    }
    method = 'token'
  } else if (row.requested_by === user.id) {
    throw fail(403, 'CONFIRMATION_TOKEN_REQUIRED', '二次确认必须携带发起时下发的 token；无 token 的确认只能由另一位管理员执行')
  }
  if (confirmationSettings.require_second_approver && row.requested_by === user.id) {
    throw fail(403, 'CONFIRMATION_SELF_APPROVAL_FORBIDDEN', '本部署要求四眼原则：高风险操作的确认人不能是发起人')
  }
  row.confirmed_by = user.id
  row.confirmed_at = nowIso()
  row.confirm_method = method
  row.status = 'confirmed'
  audit(user, requestId, 'confirmation.confirm', row.target_type, row.target_id, {
    confirmation_id: row.id,
    action: row.action,
    method,
    requested_by: row.requested_by,
    confirmed_by: row.confirmed_by,
    target_id: row.target_id,
  }, 'success')
  return row
}

export interface EnforceInput {
  user: MockUser
  requestId: string
  action: ConfirmationAction
  targetType: ConfirmationTargetType
  targetId: string
  intent: unknown
  confirmationId: string | null
  token: string | null
}

/**
 * 镜像 enforce()：缺凭据 → 不存在 → 动作/目标 → 归属 → token → 状态 → 过期 → 摘要。
 * 任一失败先写 confirmation.denied 审计再抛错（MSW resolver 内 throw Response 即响应）。
 */
export async function enforceConfirmation(i: EnforceInput): Promise<MockConfirmation> {
  function deny(status: number, code: string, message: string, details?: Record<string, unknown>): never {
    audit(i.user, i.requestId, 'confirmation.denied', i.targetType, i.targetId, {
      attempted_action: i.action,
      confirmation_id: i.confirmationId ?? '',
      code,
      status_code: status,
      decision: 'denied',
    }, 'denied')
    throw fail(status, code, message, details)
  }
  if (!i.confirmationId || !i.token) {
    deny(403, 'CONFIRMATION_REQUIRED',
      '该操作被判定为高风险，需要二次确认：请先 POST /api/v1/confirmations 发起确认，并携带 X-Confirmation-Id / X-Confirm-Token 重试',
      { action: i.action, target_type: i.targetType, target_id: i.targetId })
  }
  const row = confirmations.find((c) => c.id === i.confirmationId)
  if (!row) deny(404, 'CONFIRMATION_NOT_FOUND', '确认记录不存在')
  if (row.action !== i.action || row.target_type !== i.targetType || row.target_id !== i.targetId) {
    deny(403, 'CONFIRMATION_MISMATCH', '确认凭据与本次操作的动作/目标不一致', {
      confirmation_action: row.action,
      confirmation_target_id: row.target_id,
    })
  }
  if (row.requested_by !== i.user.id) deny(403, 'CONFIRMATION_OWNER_MISMATCH', '确认凭据只能由其发起人使用')
  if ((await sha256Hex(i.token)) !== row.token_sha256) deny(403, 'CONFIRMATION_TOKEN_INVALID', '确认 token 不正确')
  if (row.status === 'consumed') deny(409, 'CONFIRMATION_ALREADY_USED', '确认凭据已被使用，需重新发起')
  if (row.status !== 'confirmed') {
    deny(409, 'CONFIRMATION_NOT_CONFIRMED', '确认凭据尚未确认：请先 POST /confirmations/{id}/confirm', { status: row.status })
  }
  if (new Date(row.expires_at).getTime() <= Date.now()) deny(409, 'CONFIRMATION_EXPIRED', '确认凭据已过期，需重新发起')
  if (row.intent_sha256 !== (await intentSha256(i.action, i.targetType, i.targetId, i.intent))) {
    deny(403, 'CONFIRMATION_INTENT_MISMATCH', '本次请求的内容与确认时的内容不一致（确认凭据绑定具体变更）')
  }
  return row
}

/** 镜像 consume()：执行成功后一次性消费 */
export function consumeConfirmation(user: MockUser, requestId: string, row: MockConfirmation): void {
  row.status = 'consumed'
  row.consumed_by = user.id
  row.consumed_at = nowIso()
  audit(user, requestId, 'confirmation.consume', row.target_type, row.target_id, {
    confirmation_id: row.id,
    action: row.action,
    consumed_by: user.id,
  }, 'success')
}

/** 镜像 audit_detail()：挂到业务审计 detail.confirmation 的四字段 */
export function confirmationAuditDetail(row: MockConfirmation | null): Record<string, unknown> | null {
  if (!row) return null
  return {
    confirmation_id: row.id,
    confirmed_by: row.confirmed_by,
    confirm_method: row.confirm_method ?? '',
    intent_sha256: row.intent_sha256,
  }
}

/** 镜像 mcp_change_is_high_risk：变更后有效风险级（配置值与工具最坏档取大者）== privileged */
export function mcpChangeIsHighRisk(
  tools: Array<McpTool | Record<string, unknown>> | undefined | null,
  resultingRisk: string | undefined | null,
): boolean {
  return classifyRisk(tools, resultingRisk) === 'privileged'
}