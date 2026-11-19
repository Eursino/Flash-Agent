/** 测试中心 API（§7.3）—— 列表为 per-runtime（后端无全局 /tests 列表）；
 * 创建经 POST /runtimes/{id}/tests（强制 Idempotency-Key，client 自动附带，B-10）。 */
import { apiGet, apiList, apiPost, CapabilityUnavailableError } from '../client'
import type { CreateTestRequest, PageQuery, TestQuery, TestRun } from '../types'
import type { RequestOptions } from '../client'

export const testsApi = {
  /** 按 Runtime 列表（GET /runtimes/{id}/tests 仅支持 page/page_size；
   * level/status 为前端内存过滤，M-04） */
  listByRuntime: (runtimeId: string, query: TestQuery = {}) => {
    const { page, page_size } = query
    return apiList<TestRun>(`/runtimes/${runtimeId}/tests`, { page, page_size })
  },
  /** [NOT_IMPLEMENTED] 后端无全局 GET /tests —— 显式降级 */
  list: async (_query: TestQuery = {}): Promise<never> => {
    throw new CapabilityUnavailableError('全局测试列表 GET /tests')
  },
  get: (id: string) => apiGet<TestRun>(`/tests/${id}`),
  create: (runtimeId: string, body: CreateTestRequest, opts?: RequestOptions) =>
    apiPost<TestRun>(`/runtimes/${runtimeId}/tests`, body, opts),
  /** [NOT_IMPLEMENTED] 后端无 POST /tests/{id}:cancel —— 显式降级 */
  cancel: async (_id: string): Promise<never> => {
    throw new CapabilityUnavailableError('测试取消 /tests/{id}:cancel')
  },
}

export type { PageQuery }