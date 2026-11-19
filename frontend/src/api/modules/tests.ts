/** 测试中心 API（§7.3、§7.4 D） */
import { apiGet, apiPost } from '../client'
import type { CreateTestRequest, Page, TestQuery, TestRun } from '../types'
import type { RequestOptions } from '../client'

export const testsApi = {
  list: (query: TestQuery = {}) => apiGet<Page<TestRun>>('/tests', { ...query }),
  get: (id: string) => apiGet<TestRun>(`/tests/${id}`),
  create: (runtimeId: string, body: CreateTestRequest, opts?: RequestOptions) =>
    apiPost<TestRun>(`/runtimes/${runtimeId}/tests`, body, opts),
  cancel: (id: string) => apiPost<TestRun>(`/tests/${id}:cancel`),
}