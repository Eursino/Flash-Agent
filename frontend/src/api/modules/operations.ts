/** 远程操作 API（§7.3）—— 创建经 /runtimes/{id}/operations（operation_type+params，B-04）；
 * 写操作强制 Idempotency-Key（client 自动附带，B-10）。后端无全局 GET /operations 列表。 */
import { apiGet, apiPost, CapabilityUnavailableError } from '../client'
import type { CreateOperationRequest, Operation, OperationQuery } from '../types'
import type { RequestOptions } from '../client'

export const operationsApi = {
  /** [NOT_IMPLEMENTED] 后端无全局 GET /operations 列表 —— 显式降级 */
  list: async (_query: OperationQuery = {}): Promise<never> => {
    throw new CapabilityUnavailableError('全局操作列表 GET /operations')
  },
  get: (id: string) => apiGet<Operation>(`/operations/${id}`),
  createForRuntime: (runtimeId: string, body: CreateOperationRequest, opts?: RequestOptions) =>
    apiPost<Operation>(`/runtimes/${runtimeId}/operations`, body, opts),
  /** [NOT_IMPLEMENTED] 后端无 POST /nodes/{id}/operations —— 显式降级 */
  createForNode: async (_nodeId: string, _body: CreateOperationRequest, _opts?: RequestOptions): Promise<never> => {
    throw new CapabilityUnavailableError('Node 级操作 /nodes/{id}/operations')
  },
  reconcile: (id: string, opts?: RequestOptions) =>
    apiPost<Operation>(`/operations/${id}/reconcile`, undefined, opts),
}