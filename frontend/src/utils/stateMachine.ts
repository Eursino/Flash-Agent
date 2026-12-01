/**
 * 状态机纯逻辑（需求 §7.6）：Runtime / 配置版本 / 配置应用 / Operation / Test。
 * 所有展示标签与合法迁移集中在此，供组件与单测复用。
 */
import type {
  ConfigVersionStatus,
  DeviceStatus,
  OperationStatus,
  ReconcileStatus,
  TestStatus,
} from '@/api/types'

export type TagType = 'success' | 'warning' | 'danger' | 'info' | 'primary'

export interface StatusDisplay {
  label: string
  tag: TagType
}

// --- Runtime / Node 设备状态 -------------------------------------------------

export const DEVICE_TRANSITIONS: Record<DeviceStatus, readonly DeviceStatus[]> = {
  pending: ['online', 'degraded', 'offline', 'revoked'],
  online: ['degraded', 'offline', 'revoked'],
  degraded: ['online', 'offline', 'revoked'],
  offline: ['online', 'degraded', 'revoked'],
  revoked: [],
}

export const DEVICE_STATUS_DISPLAY: Record<DeviceStatus, StatusDisplay> = {
  pending: { label: '待注册', tag: 'info' },
  online: { label: '在线', tag: 'success' },
  degraded: { label: '降级', tag: 'warning' },
  offline: { label: '离线', tag: 'danger' },
  revoked: { label: '已注销', tag: 'info' },
}

// --- 配置版本生命周期（ConfigVersionOut.status = version_lifecycle()） --------
// BUG-R4-001：wire status 由后端 version_lifecycle() 派生——DB status='published'
// 且 apply_status 非空时返回 apply_status。逐字镜像后端 VERSION_LIFECYCLE_TRANSITIONS
// （console/services/config_service.py）；retired 为 DB CHECK 保留终态。

export const CONFIG_VERSION_TRANSITIONS: Record<ConfigVersionStatus, readonly ConfigVersionStatus[]> = {
  draft: ['validated'],
  validated: ['published'],
  published: ['applying'],
  applying: ['applied', 'failed'],
  applied: ['rolled_back'],
  failed: ['rolled_back', 'applying'],
  rolled_back: ['applying'],
  retired: [],
}

export const CONFIG_VERSION_DISPLAY: Record<ConfigVersionStatus, StatusDisplay> = {
  draft: { label: '草稿', tag: 'info' },
  validated: { label: '已校验', tag: 'primary' },
  published: { label: '已发布', tag: 'success' },
  applying: { label: '应用中', tag: 'primary' },
  applied: { label: '已应用', tag: 'success' },
  failed: { label: '应用失败', tag: 'danger' },
  rolled_back: { label: '已回滚', tag: 'warning' },
  retired: { label: '已停用', tag: 'info' },
}

/** DB status='published' 派生出的全部生命周期态（version_lifecycle：published +
 * 非空 apply_status）。后端 rollback_runtime / canary 的合法性校验判的是 DB 列
 * `version.status != "published"`，因此这些状态都是「已发布版本」，可作回滚/灰度目标。 */
export const PUBLISHED_LIFECYCLE_STATUSES: readonly ConfigVersionStatus[] = [
  'published',
  'applying',
  'applied',
  'failed',
  'rolled_back',
]

export function isPublishedVersion(status: string): boolean {
  return (PUBLISHED_LIFECYCLE_STATUSES as readonly string[]).includes(status)
}

/** D10：可删态（与后端 VERSION_DELETEABLE_STATUSES 同源）。
 * 「能不能删」的权威判定在后端 version_delete_blockers（409 details）——
 * 可删态版本仍可能因灰度目标/Runtime 引用被拒删；前端仅预判按钮可用性。 */
export const DELETABLE_VERSION_STATUSES: readonly ConfigVersionStatus[] = ['draft', 'validated', 'retired']

export function isDeletableVersion(status: string): boolean {
  return (DELETABLE_VERSION_STATUSES as readonly string[]).includes(status)
}

/** D10：受保护态（published 系生命周期）删除按钮置灰提示——镜像后端
 * VERSION_STATUS_PROTECTED 的 message/guidance 口径（审计与回滚依赖该版本）。
 * v1.3 方案甲：出路改为「先退役再删除」（POST /config-versions/{id}/retire），
 * 逐字同源后端 version_delete_blockers 的 guidance。 */
export function versionDeleteProtectedHint(status: string): string {
  return `当前状态「${configVersionDisplay(status).label}」已进入发布/下发链，不能直接删除（审计与回滚依赖该版本）。先退役（POST /config-versions/{id}/retire）停用该版本，再删除。`
}

/** v1.3 A：可退役状态 —— 逐字镜像后端 VERSION_LIFECYCLE_TRANSITIONS 中目标集含
 * 'retired' 的五个状态（published/applying/applied/failed/rolled_back）。
 * draft/validated 未进入发布链直接删除即可（后端 409 VERSION_STATE_INVALID 引导），
 * retired 为终态（重复退役 409）。 */
export const RETIRABLE_VERSION_STATUSES: readonly string[] = [
  'published', 'applying', 'applied', 'failed', 'rolled_back',
]

export function isRetirableVersion(status: string): boolean {
  return RETIRABLE_VERSION_STATUSES.includes(status)
}

// --- 配置应用对账（desired/applied，§7.6 applying/applied/failed/rolled_back） ---

export type ApplyStatus = 'pending' | 'applying' | 'applied' | 'failed' | 'rolled_back'

export const APPLY_TRANSITIONS: Record<ApplyStatus, readonly ApplyStatus[]> = {
  pending: ['applying'],
  applying: ['applied', 'failed'],
  applied: ['rolled_back', 'applying'],
  failed: ['rolled_back', 'applying'],
  rolled_back: ['applying'],
}

export const APPLY_DISPLAY: Record<ApplyStatus, StatusDisplay> = {
  pending: { label: '待应用', tag: 'info' },
  applying: { label: '应用中', tag: 'primary' },
  applied: { label: '已应用', tag: 'success' },
  failed: { label: '应用失败', tag: 'danger' },
  rolled_back: { label: '已回滚', tag: 'warning' },
}

export const RECONCILE_DISPLAY: Record<ReconcileStatus, StatusDisplay> = {
  in_sync: { label: '已同步', tag: 'success' },
  pending: { label: '待下发', tag: 'info' },
  applying: { label: '应用中', tag: 'primary' },
  drift: { label: '漂移', tag: 'warning' },
  failed: { label: '应用失败', tag: 'danger' },
  unknown: { label: '未知', tag: 'warning' },
}

// --- Operation 状态机（OPS-002） ---------------------------------------------

export const OPERATION_TRANSITIONS: Record<OperationStatus, readonly OperationStatus[]> = {
  queued: ['accepted', 'cancelled', 'failed'],
  accepted: ['running', 'cancelled', 'failed'],
  running: ['succeeded', 'failed', 'timed_out', 'cancelled', 'unknown'],
  unknown: ['reconcile_required', 'succeeded', 'failed'],
  reconcile_required: ['succeeded', 'failed', 'cancelled'],
  succeeded: [],
  failed: [],
  timed_out: [],
  cancelled: [],
}

export const OPERATION_TERMINAL: readonly OperationStatus[] = [
  'succeeded',
  'failed',
  'timed_out',
  'cancelled',
]

export const OPERATION_DISPLAY: Record<OperationStatus, StatusDisplay> = {
  queued: { label: '排队中', tag: 'info' },
  accepted: { label: '已接受', tag: 'primary' },
  running: { label: '进行中', tag: 'primary' },
  succeeded: { label: '成功', tag: 'success' },
  failed: { label: '失败', tag: 'danger' },
  timed_out: { label: '超时', tag: 'danger' },
  cancelled: { label: '已取消', tag: 'info' },
  unknown: { label: '未知', tag: 'warning' },
  reconcile_required: { label: '待对账', tag: 'warning' },
}

export const OPERATION_TYPE_LABELS: Record<string, string> = {
  config_apply: '配置应用',
  config_rollback: '配置回滚',
  restart: '重启',
  start: '启动',
  stop: '停止',
  recreate: '容器重建',
  upgrade: '升级',
  rollback: '镜像回滚',
  /** v1.2 F1：Node 驱动的容器供给/清理（专用 :provision/:deprovision 端点） */
  provision: '容器供给',
  deprovision: '容器清理',
}

/** 高风险操作（需要二次确认，OPS-004 / SEC-007；v1.2 D8-1：provision 与 recreate
 * 同级；deprovision 显式删卷同样需确认，保留卷的清理走轻确认） */
export const HIGH_RISK_OPERATIONS: readonly string[] = ['restart', 'recreate', 'upgrade', 'stop', 'rollback', 'provision', 'deprovision']

/** [WIRE] 后端 operation_service.OPERATION_TYPES（非法类型 → 400 INVALID_OPERATION_TYPE；
 * v1.2 F1 迁移 0017 DB CHECK 追加 provision/deprovision，由专用端点创建） */
export const OPERATION_TYPES: readonly string[] = [
  'config_apply', 'config_rollback', 'restart', 'start', 'stop', 'recreate', 'upgrade', 'rollback',
  'provision', 'deprovision',
]

/** [WIRE] 后端 operation_service.ALLOWED_OPERATION_PARAMS（与 node.supervisor allowed_keys 对齐；
 * 未知键 → 400 INVALID_OPERATION_PARAMS「包含未授权的操作参数」） */
export const ALLOWED_OPERATION_PARAMS: readonly string[] = [
  'grace_period_seconds', 'target_image', 'backup_id', 'reason', 'require_healthy_after', 'skip_backup',
]

// --- Test 状态机 --------------------------------------------------------------

export const TEST_TRANSITIONS: Record<TestStatus, readonly TestStatus[]> = {
  queued: ['running', 'cancelled'],
  running: ['succeeded', 'failed', 'timed_out', 'cancelled'],
  succeeded: [],
  failed: [],
  timed_out: [],
  cancelled: [],
}

export const TEST_TERMINAL: readonly TestStatus[] = ['succeeded', 'failed', 'timed_out', 'cancelled']

export const TEST_DISPLAY: Record<TestStatus, StatusDisplay> = {
  queued: { label: '排队中', tag: 'info' },
  running: { label: '进行中', tag: 'primary' },
  succeeded: { label: '成功', tag: 'success' },
  failed: { label: '失败', tag: 'danger' },
  timed_out: { label: '超时', tag: 'danger' },
  cancelled: { label: '已取消', tag: 'info' },
}

// --- v1.3.4 P3-4：unresolved_tool_intent 是 fail-closed 正确拦截，非产品故障 ------
/** 后端 StopReason.UNRESOLVED_TOOL_INTENT（runtime/types.py）：无法解析为受支持工具调用 → 拦截 */
export const UNRESOLVED_TOOL_INTENT = 'unresolved_tool_intent'
export const UNRESOLVED_FINISH_LABEL = '未解析工具意图（fail-closed 拦截）'
export const UNRESOLVED_STATUS_DISPLAY: StatusDisplay = { label: '未解析工具意图（已拦截）', tag: 'warning' }

type TestResultLike = { finish_reason?: string | null; stop_reason?: string | null } | null | undefined

/** status 仍为 failed（不改后端判定），仅按 finish_reason/stop_reason 识别拦截语义 */
export function isUnresolvedIntercept(
  t: { status?: string | null; result?: TestResultLike } | null | undefined,
): boolean {
  if (!t || t.status !== 'failed') return false
  return t.result?.finish_reason === UNRESOLVED_TOOL_INTENT
    || t.result?.stop_reason === UNRESOLVED_TOOL_INTENT
}

/** 测试状态展示：unresolved 拦截 → 警示色标注；其余沿用 TEST_DISPLAY（普通失败仍红） */
export function testStatusDisplay(
  t: { status?: string | null; result?: TestResultLike } | null | undefined,
): StatusDisplay {
  if (isUnresolvedIntercept(t)) return UNRESOLVED_STATUS_DISPLAY
  return TEST_DISPLAY[(t?.status ?? '') as TestStatus] ?? { label: String(t?.status ?? '未知'), tag: 'info' }
}

export const TEST_LEVEL_LABELS: Record<string, string> = {
  health: 'L1 健康检查',
  provider: 'L2 Provider',
  mcp: 'L3 MCP',
  agent_e2e: 'L4 Agent E2E',
  release_smoke: 'L5 发布冒烟',
}

// --- 通用迁移判断 --------------------------------------------------------------

export function canTransition<T extends string>(
  transitions: Record<T, readonly T[]>,
  from: T,
  to: T,
): boolean {
  return (transitions[from] ?? []).includes(to)
}

/** 后端 OperationOut.status 为自由 string（非枚举），入参放宽避免越界（M-04） */
export function isTerminalOperation(status: string): boolean {
  return (OPERATION_TERMINAL as readonly string[]).includes(status)
}

export function isTerminalTest(status: TestStatus): boolean {
  return TEST_TERMINAL.includes(status)
}

/** 操作是否处于“不确定”状态（OPS-007：不得显示为成功） */
export function isUncertainOperation(status: string): boolean {
  return status === 'unknown' || status === 'reconcile_required'
}

/** 操作阶段中文标签 */
export const OPERATION_PHASE_LABELS: Record<string, string> = {
  '': '等待调度',
  queued: '排队',
  accepted: '已接受',
  draining: '排空在途任务',
  stopping: '停止容器',
  pulling: '拉取镜像',
  starting: '启动容器',
  /** BUG-R4-004：Node supervisor _recreate 真实阶段（PHASE_RECREATING / PHASE_HEALTH_CHECKING） */
  recreating: '重建容器',
  health_checking: '健康检查',
  health_check: '健康检查',
  config_preparing: '配置准备',
  config_applying: '配置应用',
  config_verifying: '配置校验',
  reconciling: '对账',
  done: '完成',
  failed: '失败',
  cancelled: '取消',
  /** v1.2 F1：provisioning 阶段（node/provisioner.py PHASE_ORDER 逐字同源；
   * image_pulling 仅 image_pull_policy != Never 时出现，D14 默认不拉取） */
  image_present: '镜像就绪',
  image_pulling: '拉取镜像',
  volume_preparing: '准备数据卷',
  volume_initializing: '初始化数据卷',
  container_creating: '创建容器',
  container_starting: '启动容器',
  online: '上线完成',
  /** v1.2 F1：deprovision 阶段（node/supervisor.py PHASE_DEPROVISIONING/DEPROVISIONED） */
  deprovisioning: '清理容器',
  deprovisioned: '清理完成',
  reconcile_required: '待对账',
}

export function phaseLabel(phase: string): string {
  return OPERATION_PHASE_LABELS[phase] ?? phase
}

// --- lean 契约安全展示（M-04）------------------------------------------------
// 后端 Out 的 status/config_status 为自由 string（非枚举），展示层一律经
// 安全查表：未知值原样展示 + info 标签，禁止 Record<枚举> 直接索引越界。

const UNKNOWN_DISPLAY: StatusDisplay = { label: '未知', tag: 'info' }

export function deviceStatusDisplay(status: string | null | undefined): StatusDisplay {
  if (!status) return UNKNOWN_DISPLAY
  return DEVICE_STATUS_DISPLAY[status as DeviceStatus] ?? { label: status, tag: 'info' }
}

export function reconcileDisplay(status: string | null | undefined): StatusDisplay {
  if (!status) return UNKNOWN_DISPLAY
  return RECONCILE_DISPLAY[status as ReconcileStatus] ?? { label: status, tag: 'info' }
}

export function operationDisplay(status: string | null | undefined): StatusDisplay {
  if (!status) return UNKNOWN_DISPLAY
  return OPERATION_DISPLAY[status as OperationStatus] ?? { label: status, tag: 'info' }
}

export function testDisplay(status: string | null | undefined): StatusDisplay {
  if (!status) return UNKNOWN_DISPLAY
  return TEST_DISPLAY[status as TestStatus] ?? { label: status, tag: 'info' }
}

export function configVersionDisplay(status: string | null | undefined): StatusDisplay {
  if (!status) return UNKNOWN_DISPLAY
  return CONFIG_VERSION_DISPLAY[status as ConfigVersionStatus] ?? { label: status, tag: 'info' }
}

export function applyStatusDisplay(status: string | null | undefined): StatusDisplay {
  if (!status) return UNKNOWN_DISPLAY
  return APPLY_DISPLAY[status as ApplyStatus] ?? { label: status, tag: 'info' }
}