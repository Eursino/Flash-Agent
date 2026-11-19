/** 远程操作 API（§7.3；写操作必须携带 Idempotency-Key） */
import { apiGet, apiPost } from '../client'
import type { CreateOperationRequest, Operation, OperationQuery, Page } from '../types'
import type { RequestOptions } from '../client'

export const operationsApi = {
  list: (query: OperationQuery = {}) => apiGet<Page<Operation>>('/operations', { ...query }),
  get: (id: string) => apiGet<Operation>(`/operations/${id}`),
  createForRuntime: (runtimeId: string, body: CreateOperationRequest, opts: RequestOptions) =>
    apiPost<Operation>(`/runtimes/${runtimeId}/operations`, body, opts),
  createForNode: (nodeId: string, body: CreateOperationRequest, opts: RequestOptions) =>
    apiPost<Operation>(`/nodes/${nodeId}/operations`, body, opts),
}