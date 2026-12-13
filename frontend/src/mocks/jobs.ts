/**
 * Mock 异步 Job 引擎：Operation / Test 的状态是“经过时间”的纯函数，
 * GET 轮询与 WebSocket 推送共享同一状态推导，保证两条通道一致（§6.3）。
 * 支持演示开关：request.simulate = 'fail' | 'timeout' | 'tool_failed' | 'unknown'。
 */
import type {
  Operation,
  OperationEvent,
  OperationStatus,
  TestRun,
} from '@/api/types'
import { nowIso, runtimes } from './db'
import {
  runtimeContainerName,
  runtimeVolumeNames,
} from '@/utils/provisioning'
import { manualFallback } from './provisioningState'
import { buildExecutionProfileResult, evaluateBusinessResult } from './testContract'

/** Operation.params / TestRun.request 在契约中为自由 dict，安全取演示开关字段 */
const opParams = (op: Operation): Record<string, unknown> =>
  (op.params ?? {}) as Record<string, unknown>
const testReq = (t: TestRun): Record<string, unknown> =>
  (t.request ?? {}) as Record<string, unknown>

// ---------------------------------------------------------------------------
// 事件总线（Mock WebSocket 订阅）
// ---------------------------------------------------------------------------

export interface JobEvent {
  type: 'operation_progress' | 'test_progress' | 'runtime_status'
  entity_id: string
  payload: Record<string, unknown>
  sent_at: string
}

type Listener = (ev: JobEvent) => void
const listeners = new Set<Listener>()

export function subscribeJobEvents(fn: Listener): () => void {
  listeners.add(fn)
  return () => listeners.delete(fn)
}

export function emitJobEvent(ev: Omit<JobEvent, 'sent_at'>): void {
  const full: JobEvent = { ...ev, sent_at: nowIso() }
  for (const fn of [...listeners]) {
    try {
      fn(full)
    } catch {
      /* listener 异常不影响其他订阅者 */
    }
  }
}

// ---------------------------------------------------------------------------
// Operation 时间线
// ---------------------------------------------------------------------------

interface PhaseStep {
  phase: string
  status: OperationStatus
  durationMs: number
  message: string
}

function operationTimeline(op: Operation): PhaseStep[] {
  const simulate = (opParams(op).simulate as string | undefined) ?? ''
  const base: PhaseStep[] = [{ phase: 'accepted', status: 'accepted', durationMs: 600, message: '操作已接受，等待 Gateway 调度' }]
  // v1.2 F1（W2-9-UI）：provision/deprovision 阶段时间线逐字镜像 node/provisioner.py
  // PHASE_ORDER（D14 预构建镜像 image_pull_policy=Never → 默认无 image_pulling 阶段）
  if (op.operation_type === 'provision') {
    base.push(
      { phase: 'image_present', status: 'running', durationMs: 800, message: '镜像就绪（预构建镜像，不拉取）' },
      { phase: 'volume_preparing', status: 'running', durationMs: 900, message: '准备数据卷' },
      { phase: 'volume_initializing', status: 'running', durationMs: 900, message: '初始化数据卷（首启种子数据）' },
      { phase: 'container_creating', status: 'running', durationMs: 1200, message: '创建容器' },
      { phase: 'container_starting', status: 'running', durationMs: 1000, message: '启动容器' },
      { phase: 'health_checking', status: 'running', durationMs: 1500, message: '等待 Runtime 健康检查通过' },
    )
    // R2-MAJOR-1：终态步 durationMs 恒 0 —— status 与 result_json 同刻落地（镜像后端
    // 同事务写 status+result_json 的原子性）。非零时长会制造「status 已终态 / result 未写入」
    // 窗口，消费侧以 status 判终态停轮询即永久丢失 result（失败人工出口不可达）。
    if (simulate === 'timeout') {
      base.push({ phase: 'health_checking', status: 'timed_out', durationMs: 0, message: '健康检查超时（演示）' })
    } else if (simulate === 'unknown') {
      base.push({ phase: 'reconcile_required', status: 'unknown', durationMs: 0, message: 'Node 连接中断，容器结果未知（演示）' })
    } else if (simulate === 'fail') {
      base.push({ phase: 'failed', status: 'failed', durationMs: 0, message: '容器启动失败（演示失败）' })
    } else {
      base.push({ phase: 'online', status: 'succeeded', durationMs: 0, message: '上线完成' })
    }
    return base
  }
  if (op.operation_type === 'deprovision') {
    base.push({ phase: 'deprovisioning', status: 'running', durationMs: 1800, message: '停止并删除容器（卷默认保留）' })
    // R2-MAJOR-1：终态步 durationMs 恒 0（同 provision，status 与 result 同刻落地）
    if (simulate === 'timeout') {
      base.push({ phase: 'deprovisioning', status: 'timed_out', durationMs: 0, message: '清理超时（演示）' })
    } else if (simulate === 'unknown') {
      base.push({ phase: 'reconcile_required', status: 'unknown', durationMs: 0, message: 'Node 连接中断，清理结果未知（演示）' })
    } else if (simulate === 'fail') {
      base.push({ phase: 'failed', status: 'failed', durationMs: 0, message: '容器清理失败（演示失败）' })
    } else {
      base.push({ phase: 'deprovisioned', status: 'succeeded', durationMs: 0, message: '清理完成' })
    }
    return base
  }
  switch (op.operation_type) {
    case 'restart':
    case 'start':
    case 'stop':
      base.push(
        { phase: 'draining', status: 'running', durationMs: 1400, message: '排空在途任务（grace period）' },
        { phase: 'stopping', status: 'running', durationMs: 1200, message: '停止容器' },
        { phase: 'starting', status: 'running', durationMs: 1600, message: '启动容器' },
        { phase: 'health_check', status: 'running', durationMs: 1800, message: '健康检查中' },
      )
      break
    case 'recreate':
      // [WIRE] 镜像 node.supervisor._recreate：排空→停止→按原配置重建（保留数据卷）→健康检查；
      // 不拉取新镜像（与 upgrade/rollback 区分），失败自动回滚原容器
      base.push(
        { phase: 'draining', status: 'running', durationMs: 1400, message: '停止接收新任务，等待在途任务排空' },
        { phase: 'stopping', status: 'running', durationMs: 1000, message: '停止 Runtime 容器' },
        { phase: 'recreating', status: 'running', durationMs: 1600, message: '按原配置重建容器（保留数据卷）' },
        { phase: 'health_checking', status: 'running', durationMs: 1800, message: '等待 Runtime 健康检查通过' },
      )
      break
    case 'upgrade':
    case 'rollback':
      base.push(
        { phase: 'draining', status: 'running', durationMs: 1400, message: '排空在途任务' },
        { phase: 'pulling', status: 'running', durationMs: 2000, message: '拉取目标镜像' },
        { phase: 'stopping', status: 'running', durationMs: 1000, message: '停止旧容器' },
        { phase: 'starting', status: 'running', durationMs: 1600, message: '以新镜像启动容器' },
        { phase: 'health_check', status: 'running', durationMs: 1800, message: '健康检查中' },
      )
      break
    case 'config_apply':
    case 'config_rollback':
      base.push(
        { phase: 'config_preparing', status: 'running', durationMs: 1000, message: '准备配置快照与差异' },
        { phase: 'config_applying', status: 'running', durationMs: 1800, message: '下发并应用配置' },
        { phase: 'config_verifying', status: 'running', durationMs: 1400, message: '校验生效配置 SHA-256' },
      )
      break
    default:
      base.push({ phase: 'running', status: 'running', durationMs: 3000, message: '执行中' })
  }
  // R2-MAJOR-1：终态步 durationMs 恒 0（同 provision/deprovision，status 与 result 同刻落地）
  if (simulate === 'timeout') {
    base.push({ phase: 'health_check', status: 'timed_out', durationMs: 0, message: '健康检查超时（演示）' })
  } else if (simulate === 'unknown') {
    base.push({ phase: 'reconciling', status: 'unknown', durationMs: 0, message: 'Gateway 连接中断，结果未知（演示）' })
  } else if (simulate === 'fail') {
    base.push({ phase: 'failed', status: 'failed', durationMs: 0, message: '健康检查未通过（演示失败）' })
  } else {
    base.push({ phase: 'done', status: 'succeeded', durationMs: 0, message: '操作完成' })
  }
  return base
}

export interface OperationComputed {
  status: OperationStatus
  phase: string
  events: OperationEvent[]
  finished: boolean
}

/** 依据经过时间推导 Operation 当前状态（纯函数式，幂等） */
export function computeOperation(op: Operation, now = Date.now()): OperationComputed {
  const start = new Date(op.created_at).getTime()
  const elapsed = now - start
  const timeline = operationTimeline(op)
  const events: OperationEvent[] = []
  let cursor = 0
  let status: OperationStatus = 'queued'
  let phase = ''
  let seq = 0
  for (const step of timeline) {
    if (elapsed < cursor) break
    seq += 1
    status = step.status
    phase = step.phase
    events.push({
      id: `${op.id}-ev-${seq}`,
      sequence: seq,
      phase: step.phase,
      status: step.status,
      message: step.message,
      created_at: new Date(start + cursor).toISOString(),
    })
    cursor += step.durationMs
  }
  const total = timeline.reduce((s, t) => s + t.durationMs, 0)
  const finished = elapsed >= total
  return { status, phase, events, finished }
}

/**
 * v1.2 F1：provision/deprovision 终态落地（镜像 node/provisioner.py 语义）。
 * - provision 成功 → Runtime online + result 带 container_name/image/volume_names；
 * - provision 失败 → 容器已回滚删除、卷保留，result.manual_fallback 人工出口；
 * - deprovision 成功 → 容器删除、卷默认保留（remove_volumes=true 才删卷）；
 * - 失败/unknown → manual_fallback 携带可复制人工命令（§5.1）。
 */
function finalizeProvisionOperation(op: Operation, computed: OperationComputed): void {
  const simulate = (opParams(op).simulate as string | undefined) ?? ''
  const ok = computed.status === 'succeeded'
  const runtimeId = op.runtime_id ?? ''
  const rt = runtimes.find((r) => r.id === op.runtime_id)
  const summary = computed.events.at(-1)?.message ?? (ok ? '操作完成' : '操作未成功')
  const perRuntime = op.runtime_id
    ? [{
        runtime_id: op.runtime_id,
        runtime_name: rt?.name ?? '',
        status: ok ? 'applied' : 'failed',
        version_no: null,
        error_code: null,
        message: summary,
      }]
    : []

  if (op.operation_type === 'provision') {
    const containerName = runtimeContainerName(runtimeId)
    const volumeNames = runtimeVolumeNames(runtimeId)
    if (ok) {
      if (rt) {
        rt.status = 'online'
        rt.last_seen_at = nowIso()
        rt.runtime_version = '1.2.0'
        emitJobEvent({ type: 'runtime_status', entity_id: rt.id, payload: { status: 'online' } })
      }
      op.result = {
        summary: '容器供给完成，健康检查通过',
        healthy_after: true,
        container_name: containerName,
        image: (opParams(op).image as string | undefined) ?? '',
        volume_names: volumeNames,
        per_runtime: perRuntime,
      }
      return
    }
    const errorCode = simulate === 'timeout'
      ? 'PROVISION_HEALTH_TIMEOUT'
      : simulate === 'unknown'
        ? 'PROVISION_UNKNOWN'
        : 'PROVISION_START_FAILED'
    op.error_code = errorCode
    op.error_message = summary
    op.result = {
      summary,
      healthy_after: simulate === 'unknown' ? null : false,
      // 失败时本次容器已删除、卷保留（设计 §5.1）；人工出口给清理/重建命令
      // MAJOR-3：镜像 backend manual_fallback —— provision 失败刻意 command=""，
      // message 引导去 POST /runtimes/{id}/enrollment 取 docker run 命令（不渲染空命令框）。
      manual_fallback: manualFallback(runtimeId, 'provision', errorCode, summary),
      per_runtime: perRuntime.map((p) => ({ ...p, error_code: errorCode })),
    }
    return
  }

  // deprovision
  const removeVolumes = opParams(op).remove_volumes === true
  const volumeNames = (opParams(op).volume_names as string[] | undefined) ?? []
  if (ok) {
    op.result = {
      summary: removeVolumes ? '容器与指定数据卷已删除' : '容器已删除，数据卷保留',
      healthy_after: null,
      container_removed: true,
      volumes_removed: removeVolumes,
      volume_names: removeVolumes ? volumeNames : [],
      per_runtime: perRuntime,
    }
    return
  }
  const errorCode = simulate === 'timeout'
    ? 'DEPROVISION_FAILED'
    : simulate === 'unknown'
      ? 'PROVISION_UNKNOWN'
      : removeVolumes
        ? 'DEPROVISION_VOLUME_REMOVE_FAILED'
        : 'DEPROVISION_FAILED'
  op.error_code = errorCode
  op.error_message = summary
  op.result = {
    summary,
    healthy_after: simulate === 'unknown' ? null : false,
    // W4-FIX 镜像对齐：teardown 命令由 manualFallback 内部按后端同源规则派生
    // （默认保留卷；删卷需显式卷名），不再在此重复传命令字符串
    manual_fallback: manualFallback(runtimeId, 'deprovision', errorCode, summary, {
      removeVolumes,
      volumeNames,
    }),
    per_runtime: perRuntime.map((p) => ({ ...p, error_code: errorCode })),
  }
}

/** 将推导结果写回 Operation（含终态 result），返回是否发生状态变化 */
export function advanceOperation(op: Operation, now = Date.now()): boolean {
  const before = op.status
  const wasFinished = Boolean(op.finished_at)
  const computed = computeOperation(op, now)
  op.status = computed.status
  op.phase = computed.phase
  op.events = computed.events
  if (computed.finished && !op.finished_at) {
    op.finished_at = nowIso()
    op.started_at = op.started_at ?? op.created_at
    if (op.operation_type === 'provision' || op.operation_type === 'deprovision') {
      finalizeProvisionOperation(op, computed)
    } else {
      const simulate = (opParams(op).simulate as string | undefined) ?? ''
      const ok = computed.status === 'succeeded'
      const perRuntime = op.runtime_id
        ? [{
            runtime_id: op.runtime_id,
            runtime_name: runtimes.find((r) => r.id === op.runtime_id)?.name ?? '',
            status: ok ? 'applied' : 'failed',
            version_no: null,
            error_code: ok ? null : simulate === 'timeout' ? 'HEALTH_CHECK_TIMEOUT' : simulate === 'unknown' ? 'GATEWAY_DISCONNECTED' : 'HEALTH_CHECK_FAILED',
            message: computed.events.at(-1)?.message ?? '',
          }]
        : []
      const summary = ok ? '操作完成，健康检查通过' : computed.events.at(-1)?.message ?? '操作未成功'
      op.result = {
        summary,
        healthy_after: ok ? true : simulate === 'unknown' ? null : false,
        per_runtime: perRuntime,
      }
      if (!ok) {
        op.error_code = perRuntime[0]?.error_code ?? 'OPERATION_FAILED'
        op.error_message = summary
      }
    }
  }
  // R2-MAJOR-1：emit 必须覆盖「finished 落地」——终态 result 就绪即使 status 未变也要 emit。
  // 否则残留时序（status 已终态 / result 后到）下消费侧以 status 判终态停轮询，
  // 永远拿不到 result_json（失败人工出口丢失）。
  if (before !== op.status || (!wasFinished && computed.finished)) {
    emitJobEvent({
      type: 'operation_progress',
      entity_id: op.id,
      payload: { status: op.status, phase: op.phase, finished: computed.finished },
    })
    return true
  }
  return false
}

/** 为新建 Operation 安排 WS 推送（浏览器演示用；轮询不依赖它） */
export function scheduleOperationPushes(op: Operation): void {
  if (typeof setTimeout === 'undefined') return
  const timeline = operationTimeline(op)
  let cursor = 0
  for (const step of timeline) {
    cursor += step.durationMs
    const delay = cursor
    setTimeout(() => {
      advanceOperation(op)
    }, delay + 30)
  }
}

// ---------------------------------------------------------------------------
// Test 时间线
// ---------------------------------------------------------------------------

const TEST_RUNNING_MS = 4200

export function computeTest(test: TestRun, now = Date.now()): { status: TestRun['status']; finished: boolean } {
  const start = new Date(test.created_at).getTime()
  const elapsed = now - start
  const simulate = (testReq(test).simulate as string | undefined) ?? ''
  if (elapsed < 500) return { status: 'queued', finished: false }
  const runMs = simulate === 'timeout' ? TEST_RUNNING_MS + 2000 : TEST_RUNNING_MS
  if (elapsed < 500 + runMs) return { status: 'running', finished: false }
  if (simulate === 'fail' || simulate === 'tool_failed') return { status: 'failed', finished: true }
  if (simulate === 'timeout') return { status: 'timed_out', finished: true }
  return { status: 'succeeded', finished: true }
}

/** 生成确定性演示结果（指标/trace/工具记录） */
export function finalizeTest(test: TestRun): void {
  const computed = computeTest(test)
  test.status = computed.status
  if (!computed.finished || test.finished_at) return
  test.finished_at = nowIso()
  const simulate = (testReq(test).simulate as string | undefined) ?? ''
  const ok = computed.status === 'succeeded'
  const level = test.level
  const total = ok ? 2400 + level.length * 300 : 120000
  const ttft = ok ? 320 : null
  const ttfv = ok ? 410 : null

  test.metrics = {
    model_calls: level === 'health' ? 0 : ok ? 2 : 1,
    tool_rounds: level === 'mcp' || level === 'agent_e2e' ? (ok ? 1 : 0) : 0,
    ttft_ms: ttft,
    ttfv_ms: ttfv,
    total_ms: total,
    recovery_calls: 0,
    prompt_tokens: ok ? 1850 : 900,
    completion_tokens: ok ? 240 : 0,
    level,
    test_session_id: test.test_session_id ?? null,
  }

  // 镜像后端 test_service.apply_result：无 trace/checks/tools/final_answer/baseline_diff
  const request = testReq(test)
  // R1-MAJOR-2：业务字段只由 L4 执行路径（test_executor.py:554-590）与预置用例路径
  // （case_runner.py:196-218）产出；L1~L3 走 _health/_provider_check/_mcp_check
  // （test_executor.py:198-204）不写任何 FA-05 字段，serialize→business_result_view
  // 投影为 unknown/not_evaluated/unverified/[] 且无 technical_passed（test_service.py:413-424,439）。
  const isL4 = level === 'agent_e2e' || level === 'release_smoke'
  const isCase = Boolean(request.case_id || request.case)
  // FA-05：技术判据与业务状态分离（无业务断言 → unknown，不得因非空回答推断成功）
  const business = isCase || isL4 ? evaluateBusinessResult(ok, simulate) : null
  test.result = {
    passed: ok,
    finish_reason: ok ? 'stop' : simulate === 'timeout' ? 'timeout' : 'error',
    state: ok ? 'completed' : simulate === 'timeout' ? 'timed_out' : 'failed',
    stop_reason: ok ? 'stop' : simulate === 'timeout' ? 'timeout' : 'error',
    errors: ok
      ? []
      : simulate === 'timeout'
        ? ['测试超时（演示开关）']
        : simulate === 'tool_failed'
          ? ['TOOL_EXECUTION_FAILED: 模拟工具执行失败（演示开关）']
          : ['模拟失败（演示开关）'],
    engine: 'mock-runner',
    summary: ok
      ? level === 'health'
        ? '健康检查全部通过。'
        : `【Mock 回答】已完成「${(request.prompt as string | undefined) ?? ''}」。发票 INV-2026-0001 状态：已入账，金额 ¥12,800.00。`
      : '',
    test_session_id: test.test_session_id ?? null,
    // 镜像 apply_result：预置用例（case_id/case）= fixture，其余 = runtime
    model_source: request.case_id || request.case ? 'fixture' : 'runtime',
    // 非 L4 / 非预置用例：后端不产出 model_finish_reason（business_result_view 亦不会补）
    ...(business ? { model_finish_reason: ok ? 'stop' : '', ...business } : {}),
  }
  // FA-03：仅在实际执行口径存在时补差异字段（后端按 execution_profile 门控写入）
  const profile = request.execution_profile
  if (typeof profile === 'string' && profile) {
    const requestedTools = Array.isArray(request.tools)
      ? (request.tools as Array<Record<string, unknown>>)
          .map((tool) => String(tool.name ?? tool.tool ?? ''))
          .filter((name) => name !== '')
      : []
    const equivalent = profile === 'runtime_equivalent'
    Object.assign(test.result, buildExecutionProfileResult({
      profile,
      modelSource: test.result.model_source === 'fixture' ? 'fixture' : 'runtime',
      requestedTools,
      requestedMode: (request.mode as string | undefined) ?? null,
      requestedProfileId: (request.profile_id as string | undefined) ?? null,
      // 演示值：runtime_equivalent 按生效配置的授权工具复现；explicit 保留调用者显式工具
      visibleTools: equivalent ? ['company_query_list', 'purchase_contract_list'] : requestedTools,
      effectiveMode: equivalent ? 'fast_tool' : ((request.mode as string | undefined) ?? 'direct'),
      effectiveBudget: equivalent
        ? { max_model_calls: 3, max_tool_rounds: 2, max_recovery_calls: 1 }
        : { max_model_calls: 1, max_tool_rounds: 1, max_recovery_calls: 0 },
    }))
  }
  emitJobEvent({
    type: 'test_progress',
    entity_id: test.id,
    payload: { status: test.status, finished: true },
  })
}

export function advanceTest(test: TestRun, now = Date.now()): boolean {
  const before = test.status
  const computed = computeTest(test, now)
  if (computed.finished) {
    finalizeTest(test)
  } else {
    test.status = computed.status
  }
  if (before !== test.status) {
    emitJobEvent({ type: 'test_progress', entity_id: test.id, payload: { status: test.status, finished: computed.finished } })
    return true
  }
  return false
}

export function scheduleTestPushes(test: TestRun): void {
  if (typeof setTimeout === 'undefined') return
  setTimeout(() => advanceTest(test), 600)
  setTimeout(() => advanceTest(test), TEST_RUNNING_MS + 600)
}