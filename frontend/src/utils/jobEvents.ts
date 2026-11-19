/**
 * Job 事件通道（§6.3 / §7.6）：
 * - Mock 模式：订阅内存事件总线（与轮询共享同一状态推导，两通道一致）
 * - 真实后端：WebSocket（VITE_WS_URL 或按 API 基址推导），断线自动降级为有界轮询
 * UI 组件统一通过 useJobWatch 消费，不直接依赖本模块实现。
 */
import { useMock, apiBaseUrl, API_PREFIX } from '@/api/client'
import type { JobEvent } from '@/mocks/jobs'

export type JobEventListener = (ev: JobEvent) => void

let mockUnsub: (() => void) | null = null
let ws: WebSocket | null = null
const listeners = new Set<JobEventListener>()

export function wsUrl(): string {
  const explicit = import.meta.env.VITE_WS_URL
  if (explicit) return explicit
  const base = apiBaseUrl() || window.location.origin
  const url = new URL(base)
  url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:'
  return `${url.origin}${API_PREFIX}/ws/events`
}

/** 订阅 Job 事件；返回取消函数。幂等：重复调用共享同一连接 */
export async function subscribeJobEvents(listener: JobEventListener): Promise<() => void> {
  listeners.add(listener)
  if (useMock()) {
    if (!mockUnsub) {
      const { subscribeJobEvents: sub } = await import('@/mocks/jobs')
      mockUnsub = sub((ev) => listeners.forEach((l) => l(ev)))
    }
  } else if (!ws || ws.readyState === WebSocket.CLOSED) {
    try {
      ws = new WebSocket(wsUrl())
      ws.onmessage = (msg) => {
        try {
          const ev = JSON.parse(String(msg.data)) as JobEvent
          listeners.forEach((l) => l(ev))
        } catch {
          /* 忽略非法帧 */
        }
      }
      ws.onclose = () => {
        ws = null
        // 断线后由 useJobWatch 的有界轮询兜底（§6.3）
      }
    } catch {
      ws = null
    }
  }
  return () => {
    listeners.delete(listener)
    if (listeners.size === 0) {
      mockUnsub?.()
      mockUnsub = null
      ws?.close()
      ws = null
    }
  }
}