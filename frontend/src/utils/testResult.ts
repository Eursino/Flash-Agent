/**
 * 测试中心 FA-03（实际配置差异）/ FA-05（业务结果）展示纯逻辑。
 *
 * 判定口径与后端同源，展示层不做二次判定：
 *  - 业务枚举：runtime/task_result.py TASK_STATUSES / EVALUATION_BASES 与 evaluate_task() 的原因码；
 *  - 旧记录兜底：console/services/test_service.py::business_result_view 对缺字段记录投影
 *    task_status=unknown / task_reason=not_evaluated / evaluation_basis=unverified / missing_steps=[]；
 *  - 差异结构：runtime/test_executor.py::_execution_differences（requested/effective/visible + differs + flags）；
 *  - 未知枚举：后端原样透传不重分类（fa05 MINOR-3），前端同样原样展示 + 中性色，禁止归入已知语义。
 */
import type {
  DifferenceEntry,
  EffectiveBudget,
  ExecutionDifferences,
  ExecutionProfile,
  ProfileSummary,
  TestResult,
} from '@/api/types'
import type { StatusDisplay } from './stateMachine'

/** 后端 shared/protocols/tests.py::RUNTIME_EQUIVALENT_CAPABILITY（Runtime 能力声明） */
export const EXECUTION_PROFILE_CAPABILITY = 'test_execution_profile'

/** 后端 shared/protocols/tests.py::EXECUTION_PROFILES */
export const EXECUTION_PROFILES: readonly ExecutionProfile[] = ['runtime_equivalent', 'explicit']

/** execution_profile 仅适用于 L4（后端 create_test_run：否则 400 EXECUTION_PROFILE_REQUIRES_L4） */
export const EXECUTION_PROFILE_LEVELS: readonly string[] = ['agent_e2e', 'release_smoke']

export const EXECUTION_PROFILE_LABELS: Record<string, string> = {
  runtime_equivalent: '按运行时配置复现',
  explicit: '显式指定',
}

/** 省略字段 = 旧客户端行为（后端仅在字段非空时启用新口径） */
export const EXECUTION_PROFILE_OMITTED_LABEL = '不指定（兼容旧行为）'

// --- FA-05 业务结果 -----------------------------------------------------------

export const TASK_STATUS_DISPLAY: Record<string, StatusDisplay> = {
  success: { label: '业务成功', tag: 'success' },
  partial: { label: '部分完成', tag: 'warning' },
  failed: { label: '业务失败', tag: 'danger' },
  pending_approval: { label: '待审批（未完成）', tag: 'warning' },
  unknown: { label: '业务状态未知', tag: 'warning' },
}

/** 旧记录 / 等价 L4 无业务字段：如实显示「未评估」，不得推断为成功 */
export const NOT_EVALUATED_DISPLAY: StatusDisplay = { label: '未评估', tag: 'info' }

/** 规格 §4.2：一般对话无判据时只显示「已回复」 */
export const REPLIED_DISPLAY: StatusDisplay = { label: '已回复（未绑定业务断言）', tag: 'info' }

export const EVALUATION_BASIS_LABELS: Record<string, string> = {
  assertion: '业务断言',
  tool_evidence: '工具回执',
  unverified: '未验证',
}

export const TASK_REASON_LABELS: Record<string, string> = {
  not_evaluated: '未评估',
  required_evidence_matched: '必要证据齐备',
  clarified_empty_result: '已如实澄清（空结果）',
  missing_required_result: '缺少必要回执',
  customer_not_found: '客户不存在',
  customer_ambiguous: '客户重名（多条）',
  wrong_customer_id: '使用了错误的客户 ID',
  answer_mismatch: '回答与回执不一致',
  approval_pending: '审批挂起',
  effect_outcome_unknown: '写入效果未知',
  execution_outcome_unknown: '执行结果未知（取消/断线）',
  tool_execution_failed: '工具执行失败',
  execution_incomplete: '执行未完成',
  technical_check_failed: '技术判据未通过',
  no_business_assertion: '未绑定业务断言',
  unsupported_assertion: '不支持的业务断言',
}

const NOT_EVALUATED_REASON = 'not_evaluated'

/** 是否存在可信的业务评估结论（缺字段或后端兜底投影 → 未评估） */
export function isBusinessEvaluated(result: TestResult | null | undefined): boolean {
  if (!result) return false
  const status = result.task_status
  if (status === null || status === undefined || status === '') return false
  // 后端 business_result_view 对旧记录的兜底：unknown + not_evaluated
  if (status === 'unknown' && (result.task_reason ?? NOT_EVALUATED_REASON) === NOT_EVALUATED_REASON) {
    return false
  }
  return true
}

/** 业务状态展示：已知枚举给中文语义+色彩；未知枚举原样透传（中性色，不重分类） */
export function businessStatusDisplay(result: TestResult | null | undefined): StatusDisplay {
  if (!isBusinessEvaluated(result)) return NOT_EVALUATED_DISPLAY
  const status = String(result?.task_status)
  if (status === 'unknown' && result?.task_reason === 'no_business_assertion') return REPLIED_DISPLAY
  return TASK_STATUS_DISPLAY[status] ?? { label: status, tag: 'info' }
}

export function taskReasonLabel(reason: string | null | undefined): string {
  if (reason === null || reason === undefined || reason === '') return '—'
  return TASK_REASON_LABELS[reason] ?? reason
}

export function evaluationBasisLabel(basis: string | null | undefined): string {
  if (basis === null || basis === undefined || basis === '') return '—'
  return EVALUATION_BASIS_LABELS[basis] ?? basis
}

/** 技术判据（L4 原有判据），与业务 passed 分离展示 */
export function technicalPassDisplay(result: TestResult | null | undefined): StatusDisplay {
  const value = result?.technical_passed
  if (value === true) return { label: '技术通过', tag: 'success' }
  if (value === false) return { label: '技术未通过', tag: 'danger' }
  return { label: '技术未评估', tag: 'info' }
}

/** 技术通过但业务未成功（partial / failed / pending_approval）——须醒目提示 */
export function isTechnicalBusinessDivergence(result: TestResult | null | undefined): boolean {
  if (!result || result.technical_passed !== true) return false
  if (!isBusinessEvaluated(result)) return false
  return ['partial', 'failed', 'pending_approval'].includes(String(result.task_status))
}

export function missingStepsOf(result: TestResult | null | undefined): string[] {
  const steps = result?.missing_steps
  if (!Array.isArray(steps)) return []
  return steps.filter((s): s is string => typeof s === 'string' && s !== '')
}

// --- 模型来源（预置用例 = 模拟模型） -------------------------------------------

export type ModelSource = 'fixture' | 'runtime' | 'unknown'

export const MODEL_SOURCE_DISPLAY: Record<ModelSource, StatusDisplay> = {
  fixture: { label: '模拟模型', tag: 'warning' },
  runtime: { label: '真实模型', tag: 'success' },
  unknown: { label: '未标注', tag: 'info' },
}

export function modelSourceOf(result: TestResult | null | undefined): ModelSource {
  const source = result?.model_source
  if (source === 'fixture' || source === 'runtime') return source
  return 'unknown'
}

export function modelSourceDisplay(result: TestResult | null | undefined): StatusDisplay {
  return MODEL_SOURCE_DISPLAY[modelSourceOf(result)]
}

// --- FA-03 实际配置差异 --------------------------------------------------------

export const DIFFERENCE_FLAG_LABELS: Record<string, string> = {
  mode_from_config: '模式取自生效配置',
  tools_filtered: '工具被裁剪',
  tools_from_config: '工具取自生效配置',
  budget_clamped: '预算被收敛',
  profile_from_config: 'Profile 取自生效配置',
  profile_mismatch: 'Profile 与请求不一致',
  zero_tools_model_only: '零工具（仅测模型回复）',
  provider_injected: 'Provider 由测试注入',
}

export interface DifferenceRow {
  key: string
  label: string
  requested: string
  effective: string
  differs: boolean
}

const UNSPECIFIED = '未指定'

function scalarText(value: unknown): string {
  if (value === null || value === undefined || value === '') return UNSPECIFIED
  if (typeof value === 'string' || typeof value === 'number' || typeof value === 'boolean') return String(value)
  return JSON.stringify(value)
}

function listText(value: unknown): string {
  if (!Array.isArray(value)) return scalarText(value)
  const items = value.filter((v) => v !== null && v !== undefined && v !== '')
  return items.length ? items.map((v) => scalarText(v)).join('、') : '（无）'
}

const BUDGET_FIELDS: ReadonlyArray<[keyof EffectiveBudget, string]> = [
  ['max_model_calls', '模型调用'],
  ['max_tool_rounds', '工具轮'],
  ['max_recovery_calls', '恢复调用'],
]

function budgetText(value: unknown): string {
  if (value === null || value === undefined) return UNSPECIFIED
  if (typeof value !== 'object' || Array.isArray(value)) return scalarText(value)
  const budget = value as EffectiveBudget
  const parts = BUDGET_FIELDS
    .filter(([key]) => budget[key] !== null && budget[key] !== undefined)
    .map(([key, label]) => `${label} ${String(budget[key])}`)
  return parts.length ? parts.join(' · ') : UNSPECIFIED
}

function entryOf(differences: ExecutionDifferences | null | undefined, key: string): DifferenceEntry | null {
  const entry = (differences as Record<string, unknown> | null | undefined)?.[key]
  if (!entry || typeof entry !== 'object' || Array.isArray(entry)) return null
  return entry as DifferenceEntry
}

/** 实际执行与请求的逐项差异（仅按后端给出的字段渲染，不推断未提供的项） */
export function differenceRows(differences: ExecutionDifferences | null | undefined): DifferenceRow[] {
  const rows: DifferenceRow[] = []
  const mode = entryOf(differences, 'mode')
  if (mode) {
    rows.push({
      key: 'mode', label: 'Runner 模式',
      requested: scalarText(mode.requested), effective: scalarText(mode.effective),
      differs: mode.differs === true,
    })
  }
  const tools = entryOf(differences, 'tools')
  if (tools) {
    rows.push({
      key: 'tools', label: '可见工具',
      requested: listText(tools.requested), effective: listText(tools.visible ?? tools.effective),
      differs: tools.differs === true,
    })
  }
  const budget = entryOf(differences, 'budget')
  if (budget) {
    rows.push({
      key: 'budget', label: '预算',
      requested: budgetText(budget.requested), effective: budgetText(budget.effective),
      differs: budget.differs === true,
    })
  }
  const profile = entryOf(differences, 'profile')
  if (profile) {
    rows.push({
      key: 'profile', label: 'Profile',
      requested: scalarText(profile.requested), effective: scalarText(profile.effective),
      differs: profile.differs === true,
    })
  }
  const engine = entryOf(differences, 'engine')
  if (engine) {
    const fallback = engine.fallback_reason ? `（回退：${scalarText(engine.fallback_reason)}）` : ''
    rows.push({
      key: 'engine', label: '引擎',
      requested: scalarText(engine.requested), effective: `${scalarText(engine.effective)}${fallback}`,
      differs: engine.differs === true,
    })
  }
  return rows
}

export function differenceFlags(differences: ExecutionDifferences | null | undefined): string[] {
  const flags = differences?.flags
  if (!Array.isArray(flags)) return []
  return flags.filter((f): f is string => typeof f === 'string' && f !== '')
}

export function differenceFlagLabel(flag: string): string {
  return DIFFERENCE_FLAG_LABELS[flag] ?? flag
}

/** 实际可见工具（结果字段优先，回退差异条目） */
export function visibleToolsOf(result: TestResult | null | undefined): string[] {
  if (Array.isArray(result?.visible_tools)) {
    return result!.visible_tools.filter((t): t is string => typeof t === 'string')
  }
  const tools = entryOf(result?.differences, 'tools')
  const visible = tools?.visible
  return Array.isArray(visible) ? visible.filter((t): t is string => typeof t === 'string') : []
}

export function formatBudget(value: unknown): string {
  return budgetText(value)
}

/** 有效预算（结果字段优先，回退差异条目） */
export function effectiveBudgetOf(result: TestResult | null | undefined): EffectiveBudget | null {
  const budget = result?.effective_budget
  if (budget && typeof budget === 'object' && !Array.isArray(budget)) return budget
  const entry = entryOf(result?.differences, 'budget')
  const effective = entry?.effective
  if (effective && typeof effective === 'object' && !Array.isArray(effective)) return effective as EffectiveBudget
  return null
}

export function profileSummaryOf(result: TestResult | null | undefined): ProfileSummary | null {
  const profile = result?.profile
  if (profile && typeof profile === 'object' && !Array.isArray(profile)) return profile
  return null
}

/** 实际 Profile ID（摘要优先，回退差异条目 effective） */
export function effectiveProfileIdOf(result: TestResult | null | undefined): string {
  const summary = profileSummaryOf(result)
  if (summary?.profile_id) return String(summary.profile_id)
  const profile = entryOf(result?.differences, 'profile')
  return scalarText(profile?.effective)
}

/** 零工具标记：后端 zero_tool_reason=model_only + display_note「本次仅测模型回复」 */
export function zeroToolNoteOf(result: TestResult | null | undefined): string | null {
  if (result?.display_note) return String(result.display_note)
  if (result?.zero_tool_reason === 'model_only') return '本次仅测模型回复'
  if (differenceFlags(result?.differences).includes('zero_tools_model_only')) return '本次仅测模型回复'
  return null
}

/** 差异面板门控：仅在实际执行口径存在时出现（后端按 execution_profile 门控写入） */
export function hasExecutionProfile(result: TestResult | null | undefined): boolean {
  const profile = result?.execution_profile as string | null | undefined
  return profile !== null && profile !== undefined && profile !== ''
}

export function executionProfileLabel(profile: string | null | undefined): string {
  if (profile === null || profile === undefined || profile === '') return EXECUTION_PROFILE_OMITTED_LABEL
  return EXECUTION_PROFILE_LABELS[profile] ?? profile
}

/** Runtime 是否声明 execution_profile 能力；capabilities 缺失时返回 null（未知，交后端裁决） */
export function runtimeSupportsExecutionProfile(
  runtime: { capabilities?: string[] | null } | null | undefined,
): boolean | null {
  const capabilities = runtime?.capabilities
  if (capabilities === null || capabilities === undefined) return null
  if (!Array.isArray(capabilities)) return null
  return capabilities.includes(EXECUTION_PROFILE_CAPABILITY)
}
