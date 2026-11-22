/** Secret API（SEC-004）—— 路径修正 /secrets/{id}/rotate；新增 reveal/bindings/rekey（B-05/B-06）；
 * DEF-016：新增 referrers 查询（配置引用，与删除守卫 409 同源） */
import { apiDelete, apiGet, apiList, apiListAll, apiPost, CapabilityUnavailableError } from '../client'
import type {
  CreateSecretBindingRequest,
  CreateSecretRequest,
  PageQuery,
  RotateSecretRequest,
  SecretBinding,
  SecretMeta,
  SecretReferrers,
} from '../types'

export const secretsApi = {
  list: (query: PageQuery = {}) => apiList<SecretMeta>('/secrets', { ...query }),
  /** 全量密钥元数据（B-12：下拉引用，按契约上限 100 逐页取完） */
  listAll: () => apiListAll<SecretMeta>('/secrets'),
  /** [NOT_IMPLEMENTED] 后端无 GET /secrets/{id}（仅列表）—— 显式降级 */
  get: async (_id: string): Promise<never> => {
    throw new CapabilityUnavailableError('密钥详情 GET /secrets/{id}')
  },
  create: (body: CreateSecretRequest) => apiPost<SecretMeta>('/secrets', body),
  rotate: (id: string, body: RotateSecretRequest) => apiPost<SecretMeta>(`/secrets/${id}/rotate`, body),
  /** 明文揭示（POST /secrets/{id}:reveal，审计记录） */
  reveal: (id: string) => apiPost<SecretMeta>(`/secrets/${id}:reveal`),
  remove: (id: string) => apiDelete<{ ok: boolean }>(`/secrets/${id}`),
  /** DEF-016 配置引用查询（Provider/MCP/Channel 经 secret_ref_id 引用；与删除守卫同源） */
  referrers: (id: string) => apiGet<SecretReferrers>(`/secrets/${id}/referrers`),
  rekey: () => apiPost<Record<string, unknown>>('/secrets:rekey'),
  bindings: {
    list: (query: PageQuery & { secret_id?: string } = {}) =>
      apiList<SecretBinding>('/secret-bindings', { ...query }),
    /** 全量绑定（B-12：按契约上限 100 逐页取完） */
    listAll: () => apiListAll<SecretBinding>('/secret-bindings'),
    create: (body: CreateSecretBindingRequest) => apiPost<SecretBinding>('/secret-bindings', body),
    remove: (id: string) => apiDelete<{ ok: boolean }>(`/secret-bindings/${id}`),
  },
}