/** 总览 API（B-08）：后端无 /overview 聚合端点。
 * 显式降级 get()；视图改用 maintenance/metrics + 各列表 total 组合真实数据。 */
import { apiGet, apiPost, CapabilityUnavailableError } from '../client'

export const overviewApi = {
  /** [NOT_IMPLEMENTED] /overview 聚合端点不存在 —— 显式降级，禁止 mock 假装 */
  get: async (): Promise<never> => {
    throw new CapabilityUnavailableError('总览聚合端点 /overview')
  },
  /** 真实端点：平台维护指标（GET /maintenance/metrics） */
  maintenanceMetrics: () => apiGet<Record<string, unknown>>('/maintenance/metrics'),
  /** 真实端点：指标清理（POST /maintenance/metrics:purge） */
  purgeMetrics: (body: Record<string, unknown>) =>
    apiPost<Record<string, unknown>>('/maintenance/metrics:purge', body),
}