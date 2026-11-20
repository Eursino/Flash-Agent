/** 远程操作 API（§7.3）—— 创建经 /runtimes/{id}/operations（operation_type+params，B-04）；
 * 写操作强制 Idempotency-Key（client 自动附带，B-10）。
 * 2026-11-19 契约新增 GET /operations 全局列表（runtime_id/status/operation_type 过滤）。 */
import { apiGet, apiList, apiListAll, apiPost, CapabilityUnavailableError } from '../client'
import type { CreateOperationRequest, Operation, OperationQuery } from '../types'
import type { RequestOptions } from '../client'

export const operationsApi = {
  /** 全局操作列表（GET /operations，2026-11-19 契约新增；C-02 在途任务计数数据源） */
  list: (query: OperationQuery = {}) => apiList<Operation>('/operations', { ...query }),
  /** 全量操作（B-12：按契约上限 100 逐页取完） */
  listAll: (query: OperationQuery = {}) => apiListAll<Operation>('/operations', { ...query }),
  get: (id: string) => apiGet<Operation>(`/operations/${id}`),
  createForRuntime: (runtimeId: string, body: CreateOperationRequest, opts?: RequestOptions) =>
    apiPost<Operation>(`/runtimes/${runtimeId}/operations`, body, opts),
  /** [NOT_IMPLEMENTED] 后端无 POST /nodes/{id}/operations —— 显式降级 */
  createForNode: async (_nodeId: string, _body: CreateOperationRequest, _opts?: RequestOptions): Promise<never> => {
    throw new CapabilityUnavailableError('Node 级操作 /nodes/{id}/operations')
  },
  // R3-m2：原 reconcile（POST /operations/{id}/reconcile）为契约内端点，但视图 0 调用
  // 且 Mock 无 handler（演示时必 404）——按审查建议删除（同 N-m4 先例）；
  // 需要时按 docs/contracts/openapi.json 重建并同步补 Mock handler。
}