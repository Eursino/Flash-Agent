/**
 * SEC-007 二次确认凭据 API（契约 /confirmations 四端点，后端 b6d7cf3）。
 *
 * 三段式流程：
 *  1) create  → 201，唯一回显一次性 confirm_token（敏感值：只可内存短暂持有，
 *     禁止写入日志/持久化/审计展示）；
 *  2) confirm → 本人持 token 确认（method=token）；审批工作台空 body 由另一位
 *     管理员确认（method=approver，后端强制 approver ≠ 发起人）；
 *  3) 原请求附 X-Confirmation-Id / X-Confirm-Token 执行（client RequestOptions.confirmation）。
 *
 * intent 必须与执行请求体同形（后端只存 sha256，执行时重算比对），
 * 各动作的 intent 形状见 utils/confirmation.ts。
 */
import { apiGet, apiList, apiPost } from '../client'
import type {
  Confirmation,
  ConfirmationCreate,
  ConfirmationCreated,
  Page,
} from '../types'

export type ConfirmationQuery = {
  status?: string
  action?: string
  page?: number
  page_size?: number
}

export const confirmationsApi = {
  /** 发起确认（权限按 action 映射：secret.*→secrets:write，mcp.*→mcp:write，runtime.recreate→runtimes:operate+scope） */
  create: (input: ConfirmationCreate) => apiPost<ConfirmationCreated>('/confirmations', input),
  /** 确认：token=本人二次确认；缺省空 body=另一位管理员审批（四眼） */
  confirm: (id: string, body: { token?: string | null } = {}) =>
    apiPost<Confirmation>(`/confirmations/${id}/confirm`, body),
  /** 单条回读（不含 token） */
  get: (id: string) => apiGet<Confirmation>(`/confirmations/${id}`),
  /** 列表（审批工作台用 status=pending；需 audit:read） */
  list: (params?: ConfirmationQuery) => apiList<Confirmation>('/confirmations', params),
}

export type { Page }