/** Channel API（§7.3）—— settings 为自由 dict；列表解包平铺信封（B-01/B-09）。 */
import { apiDelete, apiGet, apiList, apiPatch, apiPost } from '../client'
import type {
  ApprovalStatus,
  Channel,
  ChannelApproval,
  ChannelApproveRequest,
  ChannelApproveResult,
  ChannelInput,
  ChannelStatusResult,
  PageQuery,
} from '../types'
import type { RequestOptions } from '../client'

/** GET /channels/{id}/approvals 查询参数（契约：status pattern 五态；page≥1；page_size 1~100） */
export interface ApprovalListQuery extends PageQuery {
  status?: ApprovalStatus
  /** 指定 Runtime（默认取通道归属实例） */
  runtime_id?: string
}

export const channelsApi = {
  list: (query: PageQuery = {}) => apiList<Channel>('/channels', { ...query }),
  get: (id: string) => apiGet<Channel>(`/channels/${id}`),
  /**
   * 通道运行态（长连接/心跳/重连/去重计数 + F3 P1 原生卡片可观测）。
   * GET /channels/{id}/status → DataEnvelope_ChannelCommandOut_，action='state'
   * 时 data.channel 为 manager._describe 快照（connected/subscribed/card_attention…）。
   * 需要 channels:read；Runtime 离线 → 503 CHANNEL_RUNTIME_OFFLINE。
   */
  status: (id: string, query: { runtime_id?: string } = {}, opts?: RequestOptions) =>
    apiGet<ChannelStatusResult>(`/channels/${id}/status`, { ...query }, opts),
  create: (body: ChannelInput) => apiPost<Channel>('/channels', body),
  update: (id: string, body: Partial<ChannelInput>, opts?: RequestOptions) =>
    apiPatch<Channel>(`/channels/${id}`, body, opts),
  remove: (id: string) => apiDelete<{ ok: boolean }>(`/channels/${id}`),

  // -------------------------------------------------------------------------
  // 写审批控制面（DEF-015 / WC-006）
  // -------------------------------------------------------------------------

  /**
   * 写审批列表（平铺 PageEnvelope）。status 为 Runtime 派生状态
   * （pending/approved/rejected/executed/failed）；最新在前（后端 items.reverse()）。
   * 需要 channels:read；Runtime 离线 → 503 CHANNEL_RUNTIME_OFFLINE。
   */
  approvals: (id: string, query: ApprovalListQuery = {}, opts?: RequestOptions) =>
    apiList<ChannelApproval>(`/channels/${id}/approvals`, { ...query }, opts),

  /**
   * 批准（approved=true）/拒绝（approved=false）一条写审批。
   * 需要 channels:write 且全局范围（403）；CSRF 由 client 统一携带。
   * 200 → status ∈ executed|rejected|already_executed（幂等重放不重复执行）；
   * 409 ALREADY_DECIDED/APPROVAL_IN_PROGRESS；404 APPROVAL_NOT_FOUND；
   * 503 APPROVAL_RUNNER_UNAVAILABLE/CHANNEL_RUNTIME_OFFLINE；502 runner 异常。
   * 失败（502/503）后该项派生状态为 failed，可再次批准重试（MAJOR-01 修复语义）。
   * decided_by 由服务端取登录用户名，body 同名参数不采信。
   */
  approve: (id: string, body: ChannelApproveRequest, opts?: RequestOptions) =>
    apiPost<ChannelApproveResult>(`/channels/${id}/approve`, body, opts),
}