/** Channel API（§7.3）—— settings 为自由 dict；列表解包平铺信封（B-01/B-09）。 */
import { apiDelete, apiGet, apiList, apiPatch, apiPost } from '../client'
import type { Channel, ChannelInput, PageQuery } from '../types'
import type { RequestOptions } from '../client'

export const channelsApi = {
  list: (query: PageQuery = {}) => apiList<Channel>('/channels', { ...query }),
  get: (id: string) => apiGet<Channel>(`/channels/${id}`),
  create: (body: ChannelInput) => apiPost<Channel>('/channels', body),
  update: (id: string, body: Partial<ChannelInput>, opts?: RequestOptions) =>
    apiPatch<Channel>(`/channels/${id}`, body, opts),
  remove: (id: string) => apiDelete<{ ok: boolean }>(`/channels/${id}`),
}