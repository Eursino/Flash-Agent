/** Channel API（§7.3） */
import { apiDelete, apiGet, apiPatch, apiPost } from '../client'
import type { Channel, ChannelInput, Page, PageQuery } from '../types'
import type { RequestOptions } from '../client'

export const channelsApi = {
  list: (query: PageQuery = {}) => apiGet<Page<Channel>>('/channels', { ...query }),
  get: (id: string) => apiGet<Channel>(`/channels/${id}`),
  create: (body: ChannelInput) => apiPost<Channel>('/channels', body),
  update: (id: string, body: Partial<ChannelInput>, opts?: RequestOptions) =>
    apiPatch<Channel>(`/channels/${id}`, body, opts),
  remove: (id: string) => apiDelete<{ ok: boolean }>(`/channels/${id}`),
}