/**
 * Job 跟踪 composable（§6.3）：WebSocket 事件即时更新 + 有界轮询兜底。
 * - 轮询间隔 2s，上限 150 次（约 5 分钟）；到达终态立即停止
 * - 事件通道失败不影响轮询；两者读取同一 GET 端点，状态一致
 * - R2-MAJOR-1：提供 resultReady 时，终态但 result 未就绪会先有界补拉完整
 *   result_json 再停轮询（不以 status 早退丢 result，如失败人工出口 manual_fallback）
 */
import { onBeforeUnmount, ref, watch, type Ref } from 'vue'
import { subscribeJobEvents } from '@/utils/jobEvents'
import { errorMessage } from './useAsyncData'

const POLL_INTERVAL_MS = 2000
const MAX_POLLS = 150
/** R2-MAJOR-1：终态但 result 未就绪时的有界补拉次数（防写入时差导致无限轮询） */
const MAX_FINAL_FETCHES = 3

export interface JobWatch<T extends { status: string }> {
  data: Ref<T | null>
  error: Ref<string | null>
  polling: Ref<boolean>
  pollsUsed: Ref<number>
  terminal: Ref<boolean>
  refresh: () => Promise<void>
  stop: () => void
  /** 轮询达上限后手动续期（M-15）：重置计数并恢复轮询 */
  renew: () => void
}

export function useJobWatch<T extends { id: string; status: string }>(
  id: Ref<string | null>,
  fetcher: (id: string) => Promise<T>,
  isTerminal: (status: string) => boolean,
  eventType: 'operation_progress' | 'test_progress',
  /** R2-MAJOR-1：终态 result 就绪判定（可选，如 op.result != null）。
   *  提供时：终态但 result 未就绪 → 有界补拉（≤3 次）至完整再停轮询。 */
  resultReady?: (data: T) => boolean,
): JobWatch<T> {
  const data = ref<T | null>(null) as Ref<T | null>
  const error = ref<string | null>(null)
  const polling = ref(false)
  const pollsUsed = ref(0)
  const terminal = ref(false)

  let timer: ReturnType<typeof setTimeout> | null = null
  let unsub: (() => void) | null = null
  let stopped = false
  let finalFetches = 0

  async function refresh(): Promise<void> {
    if (!id.value || stopped) return
    try {
      const fresh = await fetcher(id.value)
      data.value = fresh
      error.value = null
      if (isTerminal(fresh.status)) {
        terminal.value = true
        // R2-MAJOR-1：终态但 result 未就绪 → 有界补拉完整 result 再停（不以 status 早退丢 result）
        if (resultReady && !resultReady(fresh) && finalFetches < MAX_FINAL_FETCHES) {
          finalFetches += 1
          scheduleFinalFetch()
          return
        }
        stopPolling()
      }
    } catch (e) {
      error.value = errorMessage(e)
      // 已终态后的补拉失败：不恢复常规轮询（终态不可逆），错误可见、可手动 refresh
      if (terminal.value) stopPolling()
    }
  }

  function stopPolling(): void {
    polling.value = false
    if (timer) {
      clearTimeout(timer)
      timer = null
    }
  }

  function scheduleNext(): void {
    if (stopped || terminal.value) return
    if (pollsUsed.value >= MAX_POLLS) {
      // 有界轮询到达上限：停止并提示（状态可能为 unknown，需人工刷新）
      stopPolling()
      error.value = '轮询已达上限（5 分钟），任务状态可能滞后，请手动刷新'
      return
    }
    timer = setTimeout(async () => {
      pollsUsed.value += 1
      await refresh()
      scheduleNext()
    }, POLL_INTERVAL_MS)
  }

  /** R2-MAJOR-1：终态补拉定时器（独立于 scheduleNext——后者见 terminal 即止步） */
  function scheduleFinalFetch(): void {
    if (stopped) return
    if (timer) clearTimeout(timer)
    timer = setTimeout(async () => {
      pollsUsed.value += 1
      await refresh()
    }, POLL_INTERVAL_MS)
  }

  function stop(): void {
    stopped = true
    stopPolling()
    unsub?.()
    unsub = null
  }

  /** M-15：轮询上限到达后手动续期——重置计数、恢复轮询（终态/已停止时不可续期） */
  function renew(): void {
    if (stopped || terminal.value || !id.value) return
    stopPolling()
    pollsUsed.value = 0
    error.value = null
    polling.value = true
    void refresh().then(() => {
      if (!stopped) scheduleNext()
    })
  }

  watch(
    id,
    async (newId) => {
      stop()
      stopped = false
      data.value = null
      error.value = null
      terminal.value = false
      pollsUsed.value = 0
      finalFetches = 0
      if (!newId) return
      polling.value = true
      await refresh()
      if (!terminal.value) scheduleNext()
      unsub = await subscribeJobEvents((ev) => {
        if (ev.type === eventType && ev.entity_id === newId) {
          void refresh()
        }
      })
    },
    { immediate: true },
  )

  onBeforeUnmount(stop)

  return { data, error, polling, pollsUsed, terminal, refresh, stop, renew }
}