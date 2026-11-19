/** Secret API（SEC-004：值只写不读回；本模块不存在任何读取明文的方法） */
import { apiDelete, apiGet, apiPost } from '../client'
import type { CreateSecretRequest, Page, PageQuery, RotateSecretRequest, SecretMeta } from '../types'

export const secretsApi = {
  list: (query: PageQuery = {}) => apiGet<Page<SecretMeta>>('/secrets', { ...query }),
  get: (id: string) => apiGet<SecretMeta>(`/secrets/${id}`),
  create: (body: CreateSecretRequest) => apiPost<SecretMeta>('/secrets', body),
  rotate: (id: string, body: RotateSecretRequest) =>
    apiPost<SecretMeta>(`/secrets/${id}:rotate`, body),
  remove: (id: string) => apiDelete<{ ok: boolean }>(`/secrets/${id}`),
}