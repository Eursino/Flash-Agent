/** Node API（§7.3）—— 注册凭证路径修正为 /nodes/{id}/enrollment（B-05） */
import { apiGet, apiList, apiListAll, apiPost } from '../client'
import type { CreateNodeRequest, EnrollmentCreated, NodeInfo, PageQuery } from '../types'

export const nodesApi = {
  /** GET /nodes 仅支持 page/page_size；status/keyword 为前端内存过滤（M-04） */
  list: (query: PageQuery & { status?: string; keyword?: string } = {}) => {
    const { page, page_size } = query
    return apiList<NodeInfo>('/nodes', { page, page_size })
  },
  /** 全量 Node（B-12：下拉引用，按契约上限 100 逐页取完） */
  listAll: () => apiListAll<NodeInfo>('/nodes'),
  get: (id: string) => apiGet<NodeInfo>(`/nodes/${id}`),
  create: (body: CreateNodeRequest) => apiPost<NodeInfo>('/nodes', body),
  createEnrollment: (id: string) => apiPost<EnrollmentCreated>(`/nodes/${id}/enrollment`),
}