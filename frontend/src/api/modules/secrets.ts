/** Secret API（SEC-004）—— 路径修正 /secrets/{id}/rotate；新增 reveal/bindings/rekey（B-05/B-06） */
import { apiDelete, apiList, apiPost, CapabilityUnavailableError } from '../client'
import type {
  CreateSecretBindingRequest,
  CreateSecretRequest,
  PageQuery,
  RotateSecretRequest,
  SecretBinding,
  SecretMeta,
} from '../types'

export const secretsApi = {
  list: (query: PageQuery = {}) => apiList<SecretMeta>('/secrets', { ...query }),
  /** [NOT_IMPLEMENTED] 后端无 GET /secrets/{id}（仅列表）—— 显式降级 */
  get: async (_id: string): Promise<never> => {
    throw new CapabilityUnavailableError('密钥详情 GET /secrets/{id}')
  },
  create: (body: CreateSecretRequest) => apiPost<SecretMeta>('/secrets', body),
  rotate: (id: string, body: RotateSecretRequest) => apiPost<SecretMeta>(`/secrets/${id}/rotate`, body),
  /** 明文揭示（POST /secrets/{id}:reveal，审计记录） */
  reveal: (id: string) => apiPost<SecretMeta>(`/secrets/${id}:reveal`),
  remove: (id: string) => apiDelete<{ ok: boolean }>(`/secrets/${id}`),
  rekey: () => apiPost<Record<string, unknown>>('/secrets:rekey'),
  bindings: {
    list: (query: PageQuery & { secret_id?: string } = {}) =>
      apiList<SecretBinding>('/secret-bindings', { ...query }),
    create: (body: CreateSecretBindingRequest) => apiPost<SecretBinding>('/secret-bindings', body),
    remove: (id: string) => apiDelete<{ ok: boolean }>(`/secret-bindings/${id}`),
  },
}