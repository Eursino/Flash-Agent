/** Secret API（SEC-004）—— 路径修正 /secrets/{id}/rotate；新增 reveal/bindings/rekey（B-05/B-06）；
 * DEF-016：新增 referrers 查询（配置引用，与删除守卫 409 同源）；
 * SEC-007：rotate/delete/rekey 为高风险操作，执行需附二次确认凭据（cred → 两个 header） */
import { apiDelete, apiGet, apiList, apiListAll, apiPost, CapabilityUnavailableError } from '../client'
import type {
  ConfirmationCredential,
  CreateSecretBindingRequest,
  CreateSecretRequest,
  PageQuery,
  RotateSecretRequest,
  SecretBinding,
  SecretMeta,
  SecretReferrers,
} from '../types'

/** SEC-007 凭据 → 写操作 opts（无凭据保持原请求形状，由后端闸门 403 触发确认流程） */
function credOpts(cred?: ConfirmationCredential) {
  return cred ? { confirmation: cred } : undefined
}

export const secretsApi = {
  list: (query: PageQuery = {}) => apiList<SecretMeta>('/secrets', { ...query }),
  /** 全量密钥元数据（B-12：下拉引用，按契约上限 100 逐页取完） */
  listAll: () => apiListAll<SecretMeta>('/secrets'),
  /** [NOT_IMPLEMENTED] 后端无 GET /secrets/{id}（仅列表）—— 显式降级 */
  get: async (_id: string): Promise<never> => {
    throw new CapabilityUnavailableError('密钥详情 GET /secrets/{id}')
  },
  create: (body: CreateSecretRequest) => apiPost<SecretMeta>('/secrets', body),
  /** SEC-007 闸门：intent={"value": 新值}，target_id=密钥 id */
  rotate: (id: string, body: RotateSecretRequest, cred?: ConfirmationCredential) =>
    apiPost<SecretMeta>(`/secrets/${id}/rotate`, body, credOpts(cred)),
  /** 明文揭示（POST /secrets/{id}:reveal，审计记录） */
  reveal: (id: string) => apiPost<SecretMeta>(`/secrets/${id}:reveal`),
  /** SEC-007 闸门：intent={}，target_id=密钥 id */
  remove: (id: string, cred?: ConfirmationCredential) =>
    apiDelete<{ ok: boolean }>(`/secrets/${id}`, credOpts(cred)),
  /** DEF-016 配置引用查询（Provider/MCP/Channel 经 secret_ref_id 引用；与删除守卫同源） */
  referrers: (id: string) => apiGet<SecretReferrers>(`/secrets/${id}/referrers`),
  /** SEC-007 闸门：intent={}，target_id="all" */
  rekey: (cred?: ConfirmationCredential) =>
    apiPost<Record<string, unknown>>('/secrets:rekey', undefined, credOpts(cred)),
  bindings: {
    list: (query: PageQuery & { secret_id?: string } = {}) =>
      apiList<SecretBinding>('/secret-bindings', { ...query }),
    /** 全量绑定（B-12：按契约上限 100 逐页取完） */
    listAll: () => apiListAll<SecretBinding>('/secret-bindings'),
    create: (body: CreateSecretBindingRequest) => apiPost<SecretBinding>('/secret-bindings', body),
    remove: (id: string) => apiDelete<{ ok: boolean }>(`/secret-bindings/${id}`),
  },
}