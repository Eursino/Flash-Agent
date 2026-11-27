/**
 * Job 观察 composable 单测（D-07 / OPS-004 / TEST-004）：
 * - 异步任务进度：事件优先 + 有界轮询兜底（2s × 150 次上限）
 * - 终态停止轮询；stop() 可手动停止；错误可见不吞掉
 * WebSocket 订阅被 mock（不触网），只验证编排逻辑。
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ref } from 'vue'

const h = vi.hoisted(() => ({
  listener: null as null | ((ev: { type: string; entity_id: string }) => void),
  unsubCalls: 0,
}))

vi.mock('@/utils/jobEvents', () => ({
  subscribeJobEvents: vi.fn(async (listener: (ev: { type: string; entity_id: string }) => void) => {
    h.listener = listener
    return () => {
      h.unsubCalls += 1
    }
  }),
}))

import { useJobWatch } from '@/composables/useJobWatch'

/** 需求 §7.5 / OPS-004：轮询 2s × 150 次（约 5 分钟） */
const POLL_INTERVAL_MS = 2000
const POLL_MAX = 150

interface FakeJob {
  id: string
  status: string
  result?: Record<string, unknown> | null
}

/** 按序返回预设响应；耗尽后按请求 id 回显最后一个状态 */
function makeFetcher(responses: Array<FakeJob | Error>) {
  const fn = vi.fn<(id: string) => Promise<FakeJob>>()
  for (const r of responses) {
    if (r instanceof Error) fn.mockRejectedValueOnce(r)
    else fn.mockResolvedValueOnce(r)
  }
  const last = responses[responses.length - 1]
  fn.mockImplementation(async (id: string) => {
    if (last instanceof Error) throw last
    return { ...last, id }
  })
  return fn
}

const isTerminal = (s: string) => s === 'succeeded' || s === 'failed'
const flush = () => vi.advanceTimersByTimeAsync(0)

beforeEach(() => {
  vi.useFakeTimers()
  h.listener = null
  h.unsubCalls = 0
})

afterEach(() => {
  vi.useRealTimers()
})

describe('useJobWatch 基本编排', () => {
  it('挂载即拉取一次；运行中每 2s 轮询', async () => {
    const id = ref<string | null>('job-1')
    const fetcher = makeFetcher([{ id: 'job-1', status: 'running' }])
    const w = useJobWatch(id, fetcher, isTerminal, 'operation_progress')
    await flush()
    expect(fetcher).toHaveBeenCalledTimes(1)
    expect(w.data.value).toEqual({ id: 'job-1', status: 'running' })
    expect(w.polling.value).toBe(true)
    expect(w.error.value).toBeNull()

    await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS)
    expect(fetcher).toHaveBeenCalledTimes(2)
    await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS)
    expect(fetcher).toHaveBeenCalledTimes(3)
    expect(w.pollsUsed.value).toBe(2)
    w.stop()
  })

  it('到达终态后停止轮询（成功/失败均停）', async () => {
    const id = ref<string | null>('job-1')
    const fetcher = makeFetcher([
      { id: 'job-1', status: 'running' },
      { id: 'job-1', status: 'succeeded' },
    ])
    const w = useJobWatch(id, fetcher, isTerminal, 'operation_progress')
    await flush()
    expect(w.terminal.value).toBe(false)
    await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS)
    expect(w.terminal.value).toBe(true)
    expect(w.polling.value).toBe(false)
    await vi.advanceTimersByTimeAsync(20000)
    expect(fetcher).toHaveBeenCalledTimes(2) // 终态后不再拉取
    w.stop()
  })

  it('有界轮询：150 次后自动停止并给出可操作提示，不无限轮询', async () => {
    const id = ref<string | null>('job-1')
    const fetcher = makeFetcher([{ id: 'job-1', status: 'running' }])
    const w = useJobWatch(id, fetcher, isTerminal, 'operation_progress')
    await flush()
    for (let i = 0; i < POLL_MAX; i += 1) {
      await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS)
    }
    expect(w.pollsUsed.value).toBe(POLL_MAX)
    expect(w.polling.value).toBe(false)
    expect(w.error.value).toContain('轮询已达上限')
    expect(fetcher).toHaveBeenCalledTimes(POLL_MAX + 1) // 首次 + 150 次轮询
    await vi.advanceTimersByTimeAsync(60000)
    expect(fetcher).toHaveBeenCalledTimes(POLL_MAX + 1) // 不再增长
    w.stop()
  })

  it('stop() 立即停止并取消事件订阅', async () => {
    const id = ref<string | null>('job-1')
    const fetcher = makeFetcher([{ id: 'job-1', status: 'running' }])
    const w = useJobWatch(id, fetcher, isTerminal, 'operation_progress')
    await flush()
    expect(h.unsubCalls).toBe(0)
    w.stop()
    expect(h.unsubCalls).toBe(1)
    await vi.advanceTimersByTimeAsync(10000)
    expect(fetcher).toHaveBeenCalledTimes(1)
  })

  it('拉取失败时错误可见且轮询继续（不静默吞错）', async () => {
    const id = ref<string | null>('job-1')
    const fetcher = makeFetcher([
      new Error('网络中断'),
      { id: 'job-1', status: 'running' },
    ])
    const w = useJobWatch(id, fetcher, isTerminal, 'operation_progress')
    await flush()
    expect(w.error.value).toBe('网络中断')
    expect(w.polling.value).toBe(true)
    await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS)
    expect(w.error.value).toBeNull() // 恢复后清除错误
    expect(w.data.value?.status).toBe('running')
    w.stop()
  })
})

describe('事件驱动刷新（WS 优先于轮询）', () => {
  it('匹配的进度事件触发即时刷新', async () => {
    const id = ref<string | null>('job-1')
    const fetcher = makeFetcher([{ id: 'job-1', status: 'running' }])
    const w = useJobWatch(id, fetcher, isTerminal, 'operation_progress')
    await flush()
    expect(fetcher).toHaveBeenCalledTimes(1)
    expect(h.listener).not.toBeNull()
    h.listener!({ type: 'operation_progress', entity_id: 'job-1' })
    await flush()
    expect(fetcher).toHaveBeenCalledTimes(2)
    w.stop()
  })

  it('不匹配的事件（类型/实体）不触发刷新', async () => {
    const id = ref<string | null>('job-1')
    const fetcher = makeFetcher([{ id: 'job-1', status: 'running' }])
    const w = useJobWatch(id, fetcher, isTerminal, 'operation_progress')
    await flush()
    h.listener!({ type: 'operation_progress', entity_id: 'job-other' })
    h.listener!({ type: 'test_progress', entity_id: 'job-1' })
    await flush()
    expect(fetcher).toHaveBeenCalledTimes(1)
    w.stop()
  })

  it('事件推送终态后停止轮询', async () => {
    const id = ref<string | null>('job-1')
    const fetcher = makeFetcher([
      { id: 'job-1', status: 'running' },
      { id: 'job-1', status: 'failed' },
    ])
    const w = useJobWatch(id, fetcher, isTerminal, 'operation_progress')
    await flush()
    h.listener!({ type: 'operation_progress', entity_id: 'job-1' })
    await flush()
    expect(w.terminal.value).toBe(true)
    expect(w.polling.value).toBe(false)
    await vi.advanceTimersByTimeAsync(10000)
    expect(fetcher).toHaveBeenCalledTimes(2)
    w.stop()
  })
})

describe('Job 切换', () => {
  it('id 变化时重置计数与数据并重新观察', async () => {
    const id = ref<string | null>('job-1')
    const fetcher = makeFetcher([{ id: 'job-1', status: 'running' }])
    const w = useJobWatch(id, fetcher, isTerminal, 'operation_progress')
    await flush()
    await vi.advanceTimersByTimeAsync(4000)
    expect(w.pollsUsed.value).toBe(2)

    id.value = 'job-2'
    await flush()
    expect(w.pollsUsed.value).toBe(0)
    expect(fetcher).toHaveBeenLastCalledWith('job-2')
    expect(w.data.value?.id).toBe('job-2') // 已切换到新 Job 的数据
    expect(w.error.value).toBeNull()
    w.stop()
  })

  it('id 置空时停止观察', async () => {
    const id = ref<string | null>('job-1')
    const fetcher = makeFetcher([{ id: 'job-1', status: 'running' }])
    const w = useJobWatch(id, fetcher, isTerminal, 'operation_progress')
    await flush()
    id.value = null
    await flush()
    const calls = fetcher.mock.calls.length
    await vi.advanceTimersByTimeAsync(10000)
    expect(fetcher).toHaveBeenCalledTimes(calls)
    expect(w.polling.value).toBe(false)
  })
})

describe('useJobWatch — 终态 result 补拉（R2-MAJOR-1：不以 status 早退丢 result）', () => {
  const resultReady = (j: FakeJob) => j.result != null

  it('终态但 result 未就绪 → 有界补拉至 result 完整再停轮询', async () => {
    const id = ref<string | null>('job-1')
    const fetcher = makeFetcher([
      { id: 'job-1', status: 'running' },
      { id: 'job-1', status: 'failed', result: null },
      { id: 'job-1', status: 'failed', result: { manual_fallback: { command: '' } } },
    ])
    const w = useJobWatch(id, fetcher, isTerminal, 'operation_progress', resultReady)
    await flush()
    expect(fetcher).toHaveBeenCalledTimes(1)
    await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS)
    // 终态已到但 result=null：不得立即停轮询（基线在此早退，result 永不入 UI）
    expect(w.terminal.value).toBe(true)
    expect(w.polling.value).toBe(true)
    expect(w.data.value?.result).toBeNull()
    await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS)
    expect(fetcher).toHaveBeenCalledTimes(3)
    expect(w.data.value?.result).toEqual({ manual_fallback: { command: '' } })
    expect(w.polling.value).toBe(false)
    await vi.advanceTimersByTimeAsync(20000)
    expect(fetcher).toHaveBeenCalledTimes(3) // result 就绪后不再拉取
    w.stop()
  })

  it('result 始终未就绪 → 补拉有界（不无限轮询），预算耗尽即停', async () => {
    const fetcher = makeFetcher([{ id: 'job-1', status: 'failed', result: null }])
    const w = useJobWatch(ref<string | null>('job-1'), fetcher, isTerminal, 'operation_progress', resultReady)
    await flush()
    for (let i = 0; i < 3; i++) await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS)
    expect(fetcher).toHaveBeenCalledTimes(4) // 首次 + 3 次有界补拉
    expect(w.polling.value).toBe(false)
    await vi.advanceTimersByTimeAsync(60000)
    expect(fetcher).toHaveBeenCalledTimes(4)
    w.stop()
  })

  it('终态且 result 已就绪 → 立即停止（不多余拉取）', async () => {
    const fetcher = makeFetcher([{ id: 'job-1', status: 'succeeded', result: { summary: 'ok' } }])
    const w = useJobWatch(ref<string | null>('job-1'), fetcher, isTerminal, 'operation_progress', resultReady)
    await flush()
    expect(w.terminal.value).toBe(true)
    expect(w.polling.value).toBe(false)
    await vi.advanceTimersByTimeAsync(20000)
    expect(fetcher).toHaveBeenCalledTimes(1)
    w.stop()
  })
})