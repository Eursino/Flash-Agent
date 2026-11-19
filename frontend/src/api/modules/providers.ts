/** Provider 预设 API（§7.3） */
import { apiDelete, apiGet, apiPatch, apiPost } from '../client'
import type {
  ConnectionTestResult,
  Page,
  PageQuery,
  ProviderPreset,
  ProviderPresetInput,
} from '../types'
import type { RequestOptions } from '../client'

export const providersApi = {
  list: (query: PageQuery = {}) => apiGet<Page<ProviderPreset>>('/provider-presets', { ...query }),
  get: (id: string) => apiGet<ProviderPreset>(`/provider-presets/${id}`),
  create: (body: ProviderPresetInput) => apiPost<ProviderPreset>('/provider-presets', body),
  update: (id: string, body: Partial<ProviderPresetInput>, opts?: RequestOptions) =>
    apiPatch<ProviderPreset>(`/provider-presets/${id}`, body, opts),
  remove: (id: string) => apiDelete<{ ok: boolean }>(`/provider-presets/${id}`),
  testConnection: (id: string) =>
    apiPost<ConnectionTestResult>(`/provider-presets/${id}:test-connection`),
}