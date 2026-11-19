/** Node API（§7.3）—— 注册凭证路径修正为 /nodes/{id}/enrollment（B-05） */
import { apiGet, apiList, apiPost } from '../client'
import type { CreateNodeRequest, EnrollmentCreated, NodeInfo, PageQuery } from '../types'

export const nodesApi = {
  list: (query: PageQuery & { status?: string; keyword?: string } = {}) =>
    apiList<NodeInfo>('/nodes', { ...query }),
  get: (id: string) => apiGet<NodeInfo>(`/nodes/${id}`),
  create: (body: CreateNodeRequest) => apiPost<NodeInfo>('/nodes', body),
  createEnrollment: (id: string) => apiPost<EnrollmentCreated>(`/nodes/${id}/enrollment`),
}