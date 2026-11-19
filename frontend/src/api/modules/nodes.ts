/** Node API（§7.3） */
import { apiGet, apiPost } from '../client'
import type { CreateNodeRequest, EnrollmentCreated, NodeInfo, Page, PageQuery } from '../types'

export const nodesApi = {
  list: (query: PageQuery & { status?: string; keyword?: string } = {}) =>
    apiGet<Page<NodeInfo>>('/nodes', { ...query }),
  get: (id: string) => apiGet<NodeInfo>(`/nodes/${id}`),
  create: (body: CreateNodeRequest) => apiPost<NodeInfo>('/nodes', body),
  createEnrollment: (id: string) => apiPost<EnrollmentCreated>(`/nodes/${id}/enrollment-token`),
}