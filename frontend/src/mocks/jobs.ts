/**
 * Mock 异步 Job 引擎：Operation / Test 的状态是“经过时间”的纯函数，
 * GET 轮询与 WebSocket 推送共享同一状态推导，保证两条通道一致（§6.3）。
 * 支持演示开关：request.simulate = 'fail' | 'timeout' | 'unknown'。
 */
import type {
  Operation,
  OperationEvent,
  OperationStatus,
  TestRun,
} from '@/api/types'
import { nowIso, runtimes } from './db'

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
  if (simulate === 'timeout') {
    base.push({ phase: 'health_check', status: 'timed_out', durationMs: 2500, message: '健康检查超时（演示）' })
  } else if (simulate === 'unknown') {
    base.push({ phase: 'reconciling', status: 'unknown', durationMs: 2500, message: 'Gateway 连接中断，结果未知（演示）' })
  } else if (simulate === 'fail') {
    base.push({ phase: 'failed', status: 'failed', durationMs: 2000, message: '健康检查未通过（演示失败）' })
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

/** 将推导结果写回 Operation（含终态 result），返回是否发生状态变化 */
export function advanceOperation(op: Operation, now = Date.now()): boolean {
  const before = op.status
  const computed = computeOperation(op, now)
  op.status = computed.status
  op.phase = computed.phase
  op.events = computed.events
  if (computed.finished && !op.finished_at) {
    op.finished_at = nowIso()
    op.started_at = op.started_at ?? op.created_at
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
  if (before !== op.status) {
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
  if (simulate === 'fail') return { status: 'failed', finished: true }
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
  test.result = {
    passed: ok,
    finish_reason: ok ? 'stop' : simulate === 'timeout' ? 'timeout' : 'error',
    state: ok ? 'completed' : simulate === 'timeout' ? 'timed_out' : 'failed',
    stop_reason: ok ? 'stop' : simulate === 'timeout' ? 'timeout' : 'error',
    errors: ok ? [] : [simulate === 'timeout' ? '测试超时（演示开关）' : '模拟失败（演示开关）'],
    engine: 'mock-runner',
    summary: ok
      ? level === 'health'
        ? '健康检查全部通过。'
        : `【Mock 回答】已完成「${(testReq(test).prompt as string | undefined) ?? ''}」。发票 INV-2026-0001 状态：已入账，金额 ¥12,800.00。`
      : '',
    test_session_id: test.test_session_id ?? null,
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