/** 指标 / 日志 API（§7.3）—— 指标为 per-runtime 分页（MetricOut）；日志端点未实现（M-07）。 */
import { apiList, CapabilityUnavailableError } from '../client'
import type { LogQuery, MetricSample, PageQuery } from '../types'

export const observabilityApi = {
  metrics: (runtimeId: string, query: PageQuery = {}) =>
    apiList<MetricSample>(`/runtimes/${runtimeId}/metrics`, { ...query }),
  /** [NOT_IMPLEMENTED] 后端无 /runtimes/{id}/logs —— 显式降级 */
  logs: async (_runtimeId: string, _query: LogQuery = {}): Promise<never> => {
    throw new CapabilityUnavailableError('日志检索 /runtimes/{id}/logs')
  },
}