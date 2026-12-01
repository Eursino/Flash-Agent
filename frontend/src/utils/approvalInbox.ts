/**
 * D8 统一审批 inbox —— 两大审批来源的共享聚合模型（v1.1.1 FIX-D8）。
 *
 * 来源 1：SEC-007 高风险确认凭据 GET /confirmations（audit:read，四眼原则）；
 * 来源 2：WC-006 通道写审批 GET /channels/{id}/approvals（channels:read，遍历通道列表）。
 * 两来源归一为 ApprovalInboxItem，供统一 inbox 视图与审批决策框共用。
 *
 * 安全口径（与后端契约逐字对齐）：
 *  - 确认凭据明文（confirm_token）永不回显；intent 后端只存 sha256，参数值不可得；
 *  - 通道审批的 result（执行结果明细）不参与渲染，防凭据/敏感值泄漏；
 *  - 本模块只聚合契约已返回字段，不新增任何敏感面。
 */
import type {
  ApprovalStatus,
  ChannelApproval,
  ChannelApproveResult,
  Confirmation,
  ConfirmationAction,
  ConfirmationStatus,
  ConfirmationTargetType,
} from '@/api/types'
import {
  CONFIRMATION_ACTION_LABELS,
  CONFIRMATION_TARGET_LABELS,
} from './confirmation'

export type ApprovalSource = 'confirmation' | 'channel'

export const SOURCE_LABELS: Record<ApprovalSource, string> = {
  confirmation: '高风险确认单',
  channel: '通道写审批',
}

/** 确认单五态展示口径（原 ApprovalWorkbenchView 本地 map，D8 上移共享） */
export const CONFIRMATION_STATUS_LABELS: Record<ConfirmationStatus, string> = {
  pending: '待确认',
  confirmed: '已确认（待执行）',
  consumed: '已执行',
  expired: '已过期',
  cancelled: '已取消',
}
export const CONFIRMATION_STATUS_TAGS: Record<ConfirmationStatus, 'warning' | 'success' | 'info' | 'danger'> = {
  pending: 'warning',
  confirmed: 'success',
  consumed: 'info',
  expired: 'danger',
  cancelled: 'info',
}

/** 通道审批五态展示口径（原 ChannelApprovalsView 本地 map，D8 上移共享） */
export const CHANNEL_STATUS_LABELS: Record<ApprovalStatus, string> = {
  pending: '待审批',
  approved: '已批准',
  rejected: '已拒绝',
  executed: '已执行',
  failed: '执行失败',
}
export const CHANNEL_STATUS_TAGS: Record<ApprovalStatus, 'primary' | 'success' | 'warning' | 'info' | 'danger'> = {
  pending: 'warning',
  approved: 'primary',
  rejected: 'info',
  executed: 'success',
  failed: 'danger',
}

/**
 * 各动作 intent 的**参数键名**摘要（镜像 utils/confirmation.ts 注释的 intent 形状）。
 * 后端只存 intent_sha256、列表/详情永不回显参数值 —— 决策框仅展示键名，
 * 让审批人知道「将改动什么字段」，而看不到（也不应看到）具体值。
 */
export const CONFIRMATION_INTENT_KEYS: Record<ConfirmationAction, readonly string[]> = {
  'secret.rotate': ['value'],
  'secret.delete': [],
  'secret.rekey': [],
  'mcp.server.create': ['name', 'transport', 'endpoint', 'risk_level', 'secret_ref_id', 'settings'],
  'mcp.server.update': ['server_id', 'changes'],
  'mcp.server.delete': [],
  'runtime.recreate': ['params.reason', 'params.grace_period_seconds', 'params.require_healthy_after'],
  // v1.2 F1：三动作 intent 键名（镜像 utils/provisioning.ts provisionIntent/deprovisionIntent
  // 与 fleet.py purge_force intent；永不回显参数值）
  'runtime.provision': ['params.image', 'params.timeout_seconds'],
  'runtime.deprovision': ['remove_volumes', 'volume_names'],
  'runtime.purge_force': ['force', 'container_presence', 'container_name'],
}

/** 统一 inbox 行（两来源归一；原始对象保留供决策/回写用） */
export interface ApprovalInboxItem {
  source: ApprovalSource
  /** 确认单 id 或通道审批 id（同源内唯一） */
  id: string
  channelId: string | null
  channelName: string | null
  /** 操作：确认单=动作中文名；通道=写任务内容 */
  title: string
  /** 风险级文案（确认单=高风险四眼；通道=后端权威 risk_level 映射，v1.3.4 P3-1） */
  riskLabel: string
  riskTag: 'danger' | 'warning' | 'info'
  /** 参数键名摘要（永不含参数值） */
  paramKeys: readonly string[]
  targetLabel: string
  /** 发起人（确认单）/ 提交用户（通道） */
  actor: string
  status: string
  statusLabel: string
  statusTag: 'primary' | 'success' | 'warning' | 'info' | 'danger'
  createdAt: string
  decidedBy: string | null
  reason: string
  expiresAt: string | null
  /** 可「同意」决策：确认单=pending 且未过期；通道=pending/approved/failed（失败可重试） */
  actionable: boolean
  /** 可「拒绝」决策：确认单=pending 且未过期（拒绝=不批准，见 rejectMode）；通道=仅 pending */
  rejectable: boolean
  /** api=有服务端拒绝端点（通道 approve approved=false）；
   *  decline-only=无服务端拒绝接口（确认单）：拒绝仅表示不批准，凭据到期自动失效 */
  rejectMode: 'api' | 'decline-only'
  confirmation: Confirmation | null
  approval: ChannelApproval | null
}

/** pending 但已过期 → 展示为已过期（后端惰性标记，执行/确认时才落库） */
export function effectiveConfirmationStatus(c: Confirmation): ConfirmationStatus {
  if (c.status === 'pending' && c.expires_at && new Date(c.expires_at).getTime() <= Date.now()) {
    return 'expired'
  }
  return c.status as ConfirmationStatus
}

// --- v1.3.4 P3-1：通道审批权威风险级（对齐后端 resources.py _approval_risk_level） ---
/** 权威风险级 → 展示文案。空串=无待执行调用/历史数据，不得当 business_write 展示 */
export const RISK_LEVEL_LABELS: Record<string, string> = {
  privileged: '高危（privileged）',
  business_write: '中危（business_write）',
  read_only: '低危（read_only）',
  '': '未评级（无待执行调用）',
}
export const RISK_LEVEL_TAGS: Record<string, 'danger' | 'warning' | 'info'> = {
  privileged: 'danger',
  business_write: 'warning',
  read_only: 'info',
  '': 'info',
}
const RISK_ORDER: Record<string, number> = { read_only: 0, business_write: 1, privileged: 2 }

/**
 * 权威风险级判定（逐字镜像后端 v1.3.4/be-minor-fix @33d0040）：
 * stored risk_level 命中三档 → 原样；否则按 pending_tool_calls 最高档回填；
 * 工具项风险级未知/缺失 → privileged（fail-closed，绝不降级成业务写）；
 * 无 pending 且 stored 无效 → ""（未评级）。
 */
export function channelRiskLevel(a: ChannelApproval): string {
  const stored = String(a.risk_level ?? '').trim().toLowerCase()
  if (stored in RISK_ORDER) return stored
  const pending = Array.isArray(a.pending_tool_calls) ? a.pending_tool_calls : []
  if (pending.length === 0) return ''
  let level = 'read_only'
  for (const tool of pending) {
    const r = String((tool as Record<string, unknown>)?.risk_level ?? '').trim().toLowerCase()
    if (!(r in RISK_ORDER)) return 'privileged'
    if (RISK_ORDER[r] > RISK_ORDER[level]) level = r
  }
  return level
}

export function fromConfirmation(c: Confirmation): ApprovalInboxItem {
  const status = effectiveConfirmationStatus(c)
  const actionable = c.status === 'pending' && status !== 'expired'
  const action = c.action as ConfirmationAction
  const targetType = c.target_type as ConfirmationTargetType
  return {
    source: 'confirmation',
    id: c.id,
    channelId: null,
    channelName: null,
    title: CONFIRMATION_ACTION_LABELS[action] ?? c.action,
    riskLabel: '高风险（四眼原则：审批人 ≠ 发起人）',
    riskTag: 'danger',
    paramKeys: CONFIRMATION_INTENT_KEYS[action] ?? [],
    targetLabel: `${CONFIRMATION_TARGET_LABELS[targetType] ?? c.target_type}：${c.target_id}`,
    actor: c.requested_by ?? '—',
    status,
    statusLabel: CONFIRMATION_STATUS_LABELS[status],
    statusTag: CONFIRMATION_STATUS_TAGS[status],
    createdAt: c.requested_at,
    decidedBy: c.confirmed_by ?? null,
    reason: c.reason ?? '',
    expiresAt: c.expires_at ?? null,
    actionable,
    rejectable: actionable,
    rejectMode: 'decline-only',
    confirmation: c,
    approval: null,
  }
}

export function fromChannelApproval(
  a: ChannelApproval,
  channel: { id: string; name: string },
): ApprovalInboxItem {
  const status = a.status as ApprovalStatus
  const risk = channelRiskLevel(a)
  return {
    source: 'channel',
    id: a.id,
    channelId: channel.id,
    channelName: channel.name,
    title: a.text ?? '（无任务内容）',
    riskLabel: RISK_LEVEL_LABELS[risk] ?? RISK_LEVEL_LABELS[''],
    riskTag: RISK_LEVEL_TAGS[risk] ?? 'info',
    // 通道写审批无结构化参数：任务内容即 text；执行结果 result 明细不展示
    paramKeys: [],
    targetLabel: `通道：${channel.name}`,
    actor: a.user_id ?? '—',
    status,
    statusLabel: CHANNEL_STATUS_LABELS[status] ?? status,
    statusTag: CHANNEL_STATUS_TAGS[status] ?? 'info',
    createdAt: a.created_at ?? '',
    decidedBy: a.decided_by ?? null,
    // v1.3.1 F3 P1：approval_reason / expires_at 为契约运行期字段（卡片时效与原因展示）
    reason: a.approval_reason ?? '',
    expiresAt: a.expires_at ?? null,
    // 可批准：pending（首次）/ approved（领取执行）/ failed（失败重试，MAJOR-01）
    actionable: status === 'pending' || status === 'approved' || status === 'failed',
    // 可拒绝：仅 pending（终态再拒绝 → 409 ALREADY_DECIDED）
    rejectable: status === 'pending',
    rejectMode: 'api',
    confirmation: null,
    approval: a,
  }
}

/** 待办优先（可决策在前），其余按提交时间倒序；id 兜底保证排序稳定 */
export function sortInboxItems(items: ApprovalInboxItem[]): ApprovalInboxItem[] {
  return [...items].sort((a, b) => {
    if (a.actionable !== b.actionable) return a.actionable ? -1 : 1
    const t = String(b.createdAt).localeCompare(String(a.createdAt))
    return t !== 0 ? t : a.id.localeCompare(b.id)
  })
}

/** POST approve 的结果状态 → 审批派生状态（already_executed=幂等重放，仍为 executed） */
export function channelStatusFromApprove(status: ChannelApproveResult['status']): ApprovalStatus {
  switch (status) {
    case 'executed':
    case 'already_executed':
      return 'executed'
    case 'rejected':
      return 'rejected'
    case 'failed':
      return 'failed'
    default:
      return 'approved'
  }
}

/** 决策框 → 父视图的成功回执（D8：父视图据此**原位保留**已决策记录，不再被 pending 过滤吞掉） */
export interface ApprovalDecisionPayload {
  item: ApprovalInboxItem
  approved: boolean
  /** 确认单同意：confirm 回读（不含 token） */
  confirmation: Confirmation | null
  /** 通道决策：approve 结果（approval 可能为空，按 status 派生回写） */
  approveResult: ChannelApproveResult | null
}

/** 决策框 → 父视图的失败回执（503 离线等：父视图明示来源错误） */
export interface ApprovalDecisionFailure {
  item: ApprovalInboxItem
  code: string
  message: string
  status: number
}