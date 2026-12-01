/**
 * v1.3.1 F3 P1（t_25c04358）：企微长连接状态 + 原生审批卡片展示镜像。
 *
 * 权威源（逐字同源，漂移护栏 tests/f3CardFe.test.ts）：
 * - runtime/channels/manager.py：_card_attention / _describe / STATUS_* 常量
 * - runtime/channels/wecom.py：CARD_TITLES / CARD_STATUS_LINES /
 *   approval_expires_at / approval_remaining_seconds / build_approval_card 时效文案
 * - docs/f3_u1_probe_report.md 约束4（§5.5）：离线期间点击事件**不会补投**，
 *   Console 必须醒目提示「企微离线，卡片点击可能丢失」。
 */
import type {
  ApprovalCardState,
  ChannelApproval,
  WecomCardAttention,
  WecomConnectionState,
} from '@/api/types'

// ---------------------------------------------------------------------------
// 约束4：长连接断开醒目标识（offline/kicked 时 alert=true）
// ---------------------------------------------------------------------------

/** 任务卡指定醒目标识文案（逐字） */
export const WECOM_OFFLINE_TITLE = '企微离线，卡片点击可能丢失'

export const WECOM_OFFLINE_DETAIL =
  '长连接已断开：卡片仍可点击，但点击事件只推送给活动长连接，离线期间的点击不会补投（真机取证约束4）。请改用 Console 审批，或等待重连后再操作卡片。'

export const WECOM_KICKED_TITLE = '企微连接被踢，卡片点击可能丢失'

export const WECOM_KICKED_DETAIL =
  '长连接被企微服务端踢下线（常见于凭据失效/多端抢占）：离线期间的卡片点击不会补投。请检查凭据并等待重连，期间改用 Console 审批。'

export interface CardAttentionInfo {
  attention: WecomCardAttention
  /** true = 需要醒目告警（取证约束4：offline/kicked） */
  alert: boolean
  /** 告警/状态短文案（alert 时即横幅标题） */
  label: string
  /** 补充说明（横幅正文/tooltip） */
  detail: string
}

/**
 * 镜像 manager._card_attention 的五态消费面。
 * 状态未知（null/undefined，如 status 端点失败）返回 null —— 不臆造告警。
 */
export function cardAttentionInfo(
  state: WecomConnectionState | null | undefined,
): CardAttentionInfo | null {
  if (!state) return null
  switch (state.card_attention) {
    case 'offline':
      return { attention: 'offline', alert: true, label: WECOM_OFFLINE_TITLE, detail: WECOM_OFFLINE_DETAIL }
    case 'kicked':
      return { attention: 'kicked', alert: true, label: WECOM_KICKED_TITLE, detail: WECOM_KICKED_DETAIL }
    case 'disabled':
      return {
        attention: 'disabled', alert: false, label: '原生卡片已关闭',
        detail: '审批回退 v1.1.1 文本指令审批（P0 兜底），审批链路不受影响。',
      }
    case 'outbound_only':
      return {
        attention: 'outbound_only', alert: false, label: '仅出站模式',
        detail: '未配置长连接网关，无法接收卡片点击事件；请在通道设置中配置 long_connection_url。',
      }
    case 'ok':
    default:
      return { attention: state.card_attention ?? 'ok', alert: false, label: '卡片链路正常', detail: '' }
  }
}

/** 长连接状态机 → 中文标签（镜像 manager.STATUS_*；未知值原样透传） */
export const CONNECTION_STATUS_LABELS: Record<string, string> = {
  connected: '已连接',
  connecting: '连接中',
  reconnecting: '重连中',
  kicked: '被踢下线',
  credential_missing: '凭据缺失',
  error: '异常',
  disabled: '已停用',
  idle: '仅出站',
  not_found: '未找到',
}

export function connectionStatusLabel(status: string | null | undefined): string {
  if (!status) return '未知'
  return CONNECTION_STATUS_LABELS[status] ?? status
}

// ---------------------------------------------------------------------------
// 决策来源（decided_via）：卡片 vs P0 文本指令 vs Console
// ---------------------------------------------------------------------------

export const DECISION_VIA_LABELS: Record<string, string> = {
  wecom_card: '企微卡片审批',
  wecom_command: '企微文本指令',
  // v1.3.1 fe-align（P3-2）：Console 决策真实落库 decided_via='console'，
  // 来源标签据真实值展示（不再仅靠 decided_at 推断）。
  console: 'Console 审批',
}

/**
 * 决策来源展示名（镜像 DECISION_VIA_LABELS）。
 * R1 MINOR-3：空态按「是否已决策」门控 —— 未决策（pending/expired，
 * decided_at=null）的 decided_via 恒 null，不得误标「Console 审批」，展示「—」。
 * v1.3.1 fe-align（P3-2）：后端对 Console 决策也落库 decided_via='console'，
 * 优先按真实值展示；历史数据 via=null 且已决策时仍兼容推断为 Console 审批。
 * 未知值原样透传（不伪装成已知来源）。
 */
export function decisionViaLabel(
  via: string | null | undefined,
  decidedAt?: string | null,
): string {
  if (!via) return decidedAt ? 'Console 审批' : '—'
  return DECISION_VIA_LABELS[via] ?? via
}

/** 决策人展示：企微路径给 userid（decided_actor），Console 路径给登录名（decided_by） */
export function decisionActorLabel(row: Pick<ChannelApproval, 'decided_actor' | 'decided_by' | 'decided_via'>): string {
  if (row.decided_via === 'wecom_card' || row.decided_via === 'wecom_command') {
    return row.decided_actor || row.decided_by || '—'
  }
  return row.decided_by || row.decided_actor || '—'
}

// ---------------------------------------------------------------------------
// 卡片状态（逐字镜像 CARD_TITLES / CARD_STATUS_LINES）
// ---------------------------------------------------------------------------

export const CARD_TITLES: Record<ApprovalCardState, string> = {
  pending: 'FlashAgent 高危操作待审批',
  processing: 'FlashAgent 审批处理中',
  approved: 'FlashAgent 审批已同意',
  rejected: 'FlashAgent 审批已拒绝',
  expired: 'FlashAgent 审批已过期',
  decided: 'FlashAgent 审批已处理',
  denied: 'FlashAgent 审批未执行',
  self_forbidden: 'FlashAgent 审批未执行（四眼）',
  failed: 'FlashAgent 审批执行失败',
}

export const CARD_STATUS_LINES: Record<ApprovalCardState, string> = {
  pending: '请点击下方「同意」或「拒绝」按钮；本卡片在有效期内可用。',
  processing: '已收到你的点击，正在处理，请稍候…',
  approved: '已同意，审批通过（任务已/正在执行）。',
  rejected: '已拒绝，本次写操作不会执行。',
  expired: '已过期，本次点击未执行；请让发起人重新发起任务。',
  decided: '该审批单已被处理（重复点击不会重复执行）。',
  denied: '你不在本通道审批人名单内（或身份无法识别），本次点击未执行。',
  self_forbidden: '四眼原则：发起人不能审批自己发起的任务，本次点击未执行。',
  failed: '审批已通过，但本次执行失败（可再次点击「同意」重试）。',
}

/** 卡片状态 → 表格短标签（标题去 FlashAgent 前缀的压缩面） */
export const CARD_STATE_LABELS: Record<ApprovalCardState, string> = {
  pending: '待点击',
  processing: '处理中',
  approved: '已同意',
  rejected: '已拒绝',
  expired: '已过期',
  decided: '已处理',
  denied: '未执行',
  self_forbidden: '四眼拒绝',
  failed: '执行失败',
}

/** EP tag type（与审批派生状态标签色系一致：终态成功=success，失败/拒绝执行=danger） */
export const CARD_STATE_TAG_TYPES: Record<ApprovalCardState, 'primary' | 'success' | 'warning' | 'info' | 'danger'> = {
  pending: 'warning',
  processing: 'primary',
  approved: 'success',
  rejected: 'info',
  expired: 'info',
  decided: 'info',
  denied: 'danger',
  self_forbidden: 'danger',
  failed: 'danger',
}

/** 副标题拼装（镜像 build_approval_card：status_line +（操作人：actor）） */
export function cardStatusLine(state: ApprovalCardState | null | undefined, actor = ''): string {
  const line = CARD_STATUS_LINES[state ?? 'pending'] ?? CARD_STATUS_LINES.pending
  return actor ? `${line}（操作人：${actor}）` : line
}

// --- v1.3.4 P3-2：Console 已决策 + 卡片态滞后标注（不伪造通道回帧） ---------------
/** Console 决策不回写企微卡片态（mock 通道无卡片更新回帧）→ 显式标注消除「待点击」误读 */
export const CONSOLE_DECIDED_CARD_LABEL = 'Console 已决策'
export const CONSOLE_DECIDED_CARD_LINE = 'Console 已决策（企微卡片态以通道回帧为准）'

/** Console 已决策且卡片态仍滞后（pending/processing）。
 *  via=null 但已决策的历史数据按 decisionViaLabel 同口径兼容推断为 Console。 */
export function consoleDecidedCardState(a: ChannelApproval | null | undefined): boolean {
  if (!a || !a.decided_at) return false
  const via = a.decided_via ?? null
  const isConsole = via === 'console' || via === null
  return isConsole && (a.card_state === 'pending' || a.card_state === 'processing')
}

/** 卡片态列展示（label/tag/tooltip line）：Console 决策滞后 → 标注；其余原卡片态；
 *  card_state=null（卡片从未发出）→ null（不臆造）。 */
export function cardStateDisplay(
  a: ChannelApproval | null | undefined,
): { label: string; tag: 'primary' | 'success' | 'warning' | 'info' | 'danger'; line: string } | null {
  const state = a?.card_state as ApprovalCardState | null | undefined
  if (!a || !state) return null
  if (consoleDecidedCardState(a)) {
    return { label: CONSOLE_DECIDED_CARD_LABEL, tag: 'info', line: CONSOLE_DECIDED_CARD_LINE }
  }
  return { label: CARD_STATE_LABELS[state], tag: CARD_STATE_TAG_TYPES[state], line: CARD_STATUS_LINES[state] }
}

// ---------------------------------------------------------------------------
// 卡片时效（逐字镜像 approval_expires_at / approval_remaining_seconds / window 文案）
// ---------------------------------------------------------------------------

/** 契约运行期默认 TTL（wecom.approval_ttl_seconds default=900） */
export const DEFAULT_APPROVAL_TTL_SECONDS = 900

/**
 * 镜像 approval_expires_at：显式 expires_at 优先；历史项按 created_at + ttl 现算；
 * 时间不可解析返回空串（= 不做过期判定，绝不因脏数据把审批卡成永久不可批）。
 */
export function approvalExpiresAt(
  row: Pick<ChannelApproval, 'expires_at' | 'created_at'>,
  ttlSeconds: number,
): string {
  const explicit = String(row.expires_at ?? '').trim()
  if (explicit) return explicit
  const created = Date.parse(String(row.created_at ?? ''))
  if (Number.isNaN(created)) return ''
  return new Date(created + ttlSeconds * 1000).toISOString().replace('.000Z', 'Z')
}

/** 镜像 approval_remaining_seconds：真实剩余秒数；不可解析返回 null */
export function approvalRemainingSeconds(
  row: Pick<ChannelApproval, 'expires_at' | 'created_at'>,
  ttlSeconds: number,
  nowMs: number = Date.now(),
): number | null {
  const expires = Date.parse(approvalExpiresAt(row, ttlSeconds))
  if (Number.isNaN(expires)) return null
  return (expires - nowMs) / 1000
}

/** Python round() 是银行家舍入（round-half-to-even），Math.round 是 half-up —— 逐字镜像 */
function pyRound(x: number): number {
  const floor = Math.floor(x)
  const diff = x - floor
  if (diff > 0.5) return floor + 1
  if (diff < 0.5) return floor
  return floor % 2 === 0 ? floor : floor + 1
}

/**
 * 时效窗口文案（逐字镜像 build_approval_card）：
 * remaining=None → 「约 N 分钟内有效」（N 按配置 TTL）；
 * remaining<=0 → 「已过期」；否则按真实剩余扣时。
 */
export function approvalTtlWindow(
  row: Pick<ChannelApproval, 'expires_at' | 'created_at'>,
  ttlSeconds: number = DEFAULT_APPROVAL_TTL_SECONDS,
  nowMs: number = Date.now(),
): string {
  const ttl = ttlSeconds || DEFAULT_APPROVAL_TTL_SECONDS
  const remaining = approvalRemainingSeconds(row, ttl, nowMs)
  if (remaining === null) return `约 ${Math.max(1, pyRound(ttl / 60))} 分钟内有效`
  if (remaining <= 0) return '已过期'
  return `约 ${Math.max(1, pyRound(remaining / 60))} 分钟内有效`
}
