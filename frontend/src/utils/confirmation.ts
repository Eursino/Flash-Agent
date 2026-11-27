/**
 * SEC-007 高风险操作二次确认 —— 共享口径（标签 / 闸门错误分类 / 风险级判定 / 审计确认链）。
 *
 * 后端强制闸（b6d7cf3）：高风险操作缺凭据 → 403 CONFIRMATION_REQUIRED；
 * 前端对话框只是交互糖，绕过前端直接打 API 一样被拒。本模块不做安全判定，
 * 只提供与后端逐字对齐的展示口径与错误分类。
 */
import { ApiError } from '@/api/client'
import type {
  AuditConfirmationDetail,
  ConfirmationAction,
  ConfirmationTargetType,
  McpTool,
  RiskLevel,
} from '@/api/types'

/** 动作中文名 —— 逐字镜像后端 GATED_ACTIONS.summary（confirmation_service.py） */
export const CONFIRMATION_ACTION_LABELS: Record<ConfirmationAction, string> = {
  'secret.rotate': '轮换密钥值',
  'secret.delete': '删除密钥',
  'secret.rekey': '主密钥 rekey（全库重加密）',
  'mcp.server.create': '新增高风险 MCP Server',
  'mcp.server.update': '高风险 MCP 变更',
  'mcp.server.delete': '删除高风险 MCP Server',
  'runtime.recreate': '容器重建（recreate）',
  /** v1.2 F1（D8-1/D8/D8-2）：provision 与 recreate 同级；deprovision 显式删卷；
   * purge force 仅超管（单独审计 runtime.purge_force） */
  'runtime.provision': '容器供给（provision）',
  'runtime.deprovision': '容器清理并删除数据卷（deprovision）',
  'runtime.purge_force': '强制物理删除（容器可能未清理）',
}

export const CONFIRMATION_TARGET_LABELS: Record<ConfirmationTargetType, string> = {
  secret: '密钥',
  mcp_server: 'MCP Server',
  runtime: 'Runtime',
}

/** 凭据默认有效期（秒）—— 镜像后端 DEFAULT_TTL_SECONDS */
export const CONFIRMATION_DEFAULT_TTL_SECONDS = 300

/** 确认流阶段（弹窗进度文案用） */
export type ConfirmationPhase = 'issue' | 'confirm' | 'execute' | null

/** 403 CONFIRMATION_REQUIRED：必须进入确认流程，**不得**显示成「权限不足」 */
export function isConfirmationRequired(e: unknown): e is ApiError {
  return e instanceof ApiError && e.code === 'CONFIRMATION_REQUIRED'
}

export interface ConfirmationRetry {
  /** 面向用户的提示文案 */
  message: string
  /** 需要重新发起凭据（create → confirm → execute 全链路重来） */
  restart: true
}

/**
 * 执行侧凭据错误分类（卡片错误码表）：命中 → 提示并重新发起；
 * 未命中（普通业务错误 / FORBIDDEN 等）→ null，按原错误路径展示。
 */
export function confirmationRetry(e: unknown): ConfirmationRetry | null {
  if (!(e instanceof ApiError)) return null
  switch (e.code) {
    case 'CONFIRMATION_INTENT_MISMATCH':
      return { message: '请求内容已变更，请重新确认', restart: true }
    case 'CONFIRMATION_NOT_CONFIRMED':
      return { message: '凭据尚未完成确认，请重新确认', restart: true }
    case 'CONFIRMATION_EXPIRED':
      return { message: '确认凭据已过期，请重新发起', restart: true }
    case 'CONFIRMATION_ALREADY_USED':
      return { message: '确认凭据已使用，请重新发起', restart: true }
    case 'CONFIRMATION_TOKEN_INVALID':
    case 'CONFIRMATION_OWNER_MISMATCH':
    case 'CONFIRMATION_MISMATCH':
    case 'CONFIRMATION_NOT_FOUND':
      return { message: '确认凭据无效，请重新发起', restart: true }
    default:
      return null
  }
}

/** 用户在确认弹窗取消 —— 原请求不得发送（幂等约束），调用方静默处理 */
export class ConfirmationCancelledError extends Error {
  constructor() {
    super('用户取消了高风险操作确认')
    this.name = 'ConfirmationCancelledError'
  }
}

export function isConfirmationCancelled(e: unknown): e is ConfirmationCancelledError {
  return e instanceof ConfirmationCancelledError
}

// ---------------------------------------------------------------------------
// MCP 有效风险级 —— 镜像 resource_service.classify_risk（配置级与工具最坏档取大）
// ---------------------------------------------------------------------------

const RISK_ORDER: Record<string, number> = { read_only: 0, business_write: 1, privileged: 2 }

/** 单个工具的风险级：_meta/annotations 优先（后端原始发现形状），
 * 其次顶层 risk_level（发现缓存快照 / 前端 McpTool 形状），最后按只读提示推导。 */
function toolRisk(tool: McpTool | Record<string, unknown>): RiskLevel {
  const t = tool as Record<string, unknown>
  const meta = (t._meta ?? t.annotations ?? {}) as Record<string, unknown>
  const level = meta.risk_level ?? t.risk_level
  if (typeof level === 'string' && level in RISK_ORDER) return level as RiskLevel
  const readOnly = meta.read_only ?? meta.readOnlyHint ?? true
  return readOnly ? 'read_only' : 'business_write'
}

/** 镜像 classify_risk：未知配置级按 read_only 兜底（与后端一致），工具取最坏档 */
export function classifyRisk(
  tools: Array<McpTool | Record<string, unknown>> | undefined | null,
  configured: string | undefined | null,
): RiskLevel {
  let worst: RiskLevel =
    configured && configured in RISK_ORDER ? (configured as RiskLevel) : 'read_only'
  for (const tool of tools ?? []) {
    const level = toolRisk(tool)
    if (RISK_ORDER[level] > RISK_ORDER[worst]) worst = level
  }
  return worst
}

/** MCP 变更后的有效风险级（闸门 privileged 口径的输入） */
export function mcpEffectiveRisk(server: {
  risk_level?: string | null
  tools?: McpTool[] | null
  settings?: Record<string, unknown> | null
}): RiskLevel {
  const cache = (server.settings?.tool_cache ?? {}) as { tools?: McpTool[] }
  const tools = server.tools?.length ? server.tools : (cache.tools ?? [])
  return classifyRisk(tools, server.risk_level)
}

// ---------------------------------------------------------------------------
// 审计确认链（detail.confirmation）—— 后端 audit_detail() 四字段
// ---------------------------------------------------------------------------

/** 从审计事件 detail 中提取确认链摘要；无确认链（普通操作）返回 null */
export function auditConfirmation(detail: unknown): AuditConfirmationDetail | null {
  if (!detail || typeof detail !== 'object') return null
  const c = (detail as Record<string, unknown>).confirmation
  if (!c || typeof c !== 'object') return null
  const rec = c as Record<string, unknown>
  if (typeof rec.confirmation_id !== 'string') return null
  return {
    confirmation_id: rec.confirmation_id,
    confirmed_by: typeof rec.confirmed_by === 'string' ? rec.confirmed_by : null,
    confirm_method: typeof rec.confirm_method === 'string' ? rec.confirm_method : '',
    intent_sha256: typeof rec.intent_sha256 === 'string' ? rec.intent_sha256 : '',
  }
}