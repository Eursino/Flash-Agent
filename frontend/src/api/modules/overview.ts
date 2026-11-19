/** 总览 API [EXT]：后端 OpenAPI 评审前的聚合端点（可由前端并发调用 §7.3 端点替代） */
import { apiGet } from '../client'
import type { DeviceStatus } from '../types'

export interface OverviewData {
  node_total: number
  node_online: number
  runtime_total: number
  runtime_by_status: Record<DeviceStatus, number>
  running_tasks: number
  failed_operations_24h: number
  success_rate_24h: number | null
  pending_publishes: number
  recent_audit_count_24h: number
  generated_at: string
}

export const overviewApi = {
  get: () => apiGet<OverviewData>('/overview'),
}