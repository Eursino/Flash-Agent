/** 指标 / 日志 API（§7.3；日志只读、已脱敏） */
import { apiGet } from '../client'
import type { LogQuery, LogsResponse, MetricsResponse } from '../types'

export const observabilityApi = {
  metrics: (runtimeId: string, params: { bucket_minutes?: number; hours?: number } = {}) =>
    apiGet<MetricsResponse>(`/runtimes/${runtimeId}/metrics`, params),
  logs: (runtimeId: string, query: LogQuery = {}) =>
    apiGet<LogsResponse>(`/runtimes/${runtimeId}/logs`, { ...query }),
}