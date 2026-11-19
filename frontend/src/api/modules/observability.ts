/** 指标 / 日志 API（§7.3）—— 指标为 per-runtime 分页（MetricOut）；
 * 2026-11-19 契约新增 GET /runtimes/{id}/logs（RuntimeLogOut，limit/before/level 参数）。 */
import { apiList } from '../client'
import type { LogEntry, LogQuery, MetricSample, PageQuery } from '../types'

export const observabilityApi = {
  metrics: (runtimeId: string, query: PageQuery = {}) =>
    apiList<MetricSample>(`/runtimes/${runtimeId}/metrics`, { ...query }),
  /** 日志检索（GET /runtimes/{id}/logs，2026-11-19 契约新增，M-07 解除降级） */
  logs: (runtimeId: string, query: LogQuery = {}) =>
    apiList<LogEntry>(`/runtimes/${runtimeId}/logs`, { ...query }),
}