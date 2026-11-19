/**
 * Job 事件通道（§6.3 / §7.6，M-15 健壮性）：
 * - Mock 模式：订阅内存事件总线
 * - 真实后端：后端当前**无浏览器侧 /ws/events 端点**（仅设备控制 WS /control/connect），
 *   属后端缺口 → 显式降级：仅当显式配置 VITE_WS_URL 时启用 WS，
 *   否则以有界轮询（useJobWatch，150 次上限 + 可续期）为权威通道。
 * - WS 启用时的健壮性：指数退避重连（1s→2s→4s→8s→16s，30s 封顶；
 *   连续失败 5 次后停止重连交由轮询兜底，新订阅重置计数）、
 *   30s 应用层心跳 ping、引用计数管理连接生命周期（无订阅者即关闭）。
 */
import { useMock, apiBaseUrl, API_PREFIX } from '@/api/client'
import type { JobEvent } from '@/mocks/jobs'

export type JobEventListener = (ev: JobEvent) => void

let mockUnsub: (() => void) | null = null
let ws: WebSocket | null = null
let reconnectTimer: ReturnType<typeof setTimeout> | null = null
let heartbeatTimer: ReturnType<typeof setInterval> | null = null
let reconnectAttempts = 0
const MAX_RECONNECT_ATTEMPTS = 5
const listeners = new Set<JobEventListener>()

export function wsUrl(): string {
  const explicit = import.meta.env.VITE_WS_URL
  if (explicit) return explicit
  const base = apiBaseUrl()
  if (base.startsWith('http')) {
    return base.replace(/^http/, 'ws') + '/ws/events'
  }
  const proto = location.protocol === 'https:' ? 'wss' : 'ws'
  return `${proto}://${location.host}${API_PREFIX}/ws/events`
}

function clearTimers(): void {
  if (reconnectTimer) {
    clearTimeout(reconnectTimer)
    reconnectTimer = null
  }
  if (heartbeatTimer) {
    clearInterval(heartbeatTimer)
    heartbeatTimer = null
  }
}

/** 关闭连接并清理定时器（摘除 onclose 防止触发重连） */
function teardownWs(): void {
  clearTimers()
  if (ws) {
    ws.onclose = null
    ws.onmessage = null
    ws.onopen = null
    ws.close()
    ws = null
  }
}

function connectWs(): void {
  if (listeners.size === 0) return
  try {
    const sock = new WebSocket(wsUrl())
    ws = sock
    sock.onopen = () => {
      reconnectAttempts = 0 // 连接成功重置退避计数
      heartbeatTimer = setInterval(() => {
        if (sock.readyState === WebSocket.OPEN) {
          sock.send(JSON.stringify({ type: 'ping' }))
        }
      }, 30_000)
    }
    sock.onmessage = (msg) => {
      try {
        const ev = JSON.parse(String(msg.data)) as JobEvent
        if (ev && typeof ev.entity_id === 'string') {
          listeners.forEach((l) => l(ev))
        }
      } catch {
        // 非 JSON 帧忽略（心跳响应等）
      }
    }
    sock.onclose = () => {
      if (ws !== sock) return // 已被新连接/主动关闭取代
      ws = null
      clearTimers()
      if (listeners.size === 0) return
      if (reconnectAttempts >= MAX_RECONNECT_ATTEMPTS) return // 停止重连，轮询兜底
      const delay = Math.min(1000 * 2 ** reconnectAttempts, 30_000)
      reconnectAttempts += 1
      reconnectTimer = setTimeout(connectWs, delay)
    }
  } catch {
    ws = null
  }
}

/** 订阅 Job 事件；返回取消订阅函数（引用计数，末位订阅者退出即关闭通道） */
export async function subscribeJobEvents(listener: JobEventListener): Promise<() => void> {
  listeners.add(listener)
  if (useMock()) {
    if (!mockUnsub) {
      const { subscribeJobEvents: subscribeMock } = await import('@/mocks/jobs')
      mockUnsub = subscribeMock((ev) => listeners.forEach((l) => l(ev)))
    }
  } else if (import.meta.env.VITE_WS_URL) {
    // 后端缺口降级：未显式配置 VITE_WS_URL 时不尝试不存在的 /ws/events，轮询为权威通道
    if (!ws || ws.readyState === WebSocket.CLOSED) {
      reconnectAttempts = 0 // 新订阅重置退避
      connectWs()
    }
  }
  return () => {
    listeners.delete(listener)
    if (listeners.size === 0) {
      mockUnsub?.()
      mockUnsub = null
      teardownWs()
      reconnectAttempts = 0
    }
  }
}