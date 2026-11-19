/** Provider 预设 API（§7.3）—— 连接验证端点未实现（M-05），显式降级。 */
import { apiDelete, apiGet, apiList, apiPatch, apiPost, CapabilityUnavailableError } from '../client'
import type { PageQuery, ProviderPreset, ProviderPresetInput } from '../types'
import type { RequestOptions } from '../client'

export const providersApi = {
  list: (query: PageQuery = {}) => apiList<ProviderPreset>('/provider-presets', { ...query }),
  get: (id: string) => apiGet<ProviderPreset>(`/provider-presets/${id}`),
  create: (body: ProviderPresetInput) => apiPost<ProviderPreset>('/provider-presets', body),
  update: (id: string, body: Partial<ProviderPresetInput>, opts?: RequestOptions) =>
    apiPatch<ProviderPreset>(`/provider-presets/${id}`, body, opts),
  remove: (id: string) => apiDelete<{ ok: boolean }>(`/provider-presets/${id}`),
  /** [NOT_IMPLEMENTED] 后端无 :test-connection —— 显式降级（M-05） */
  testConnection: async (_id: string): Promise<never> => {
    throw new CapabilityUnavailableError('Provider 连接验证 :test-connection')
  },
}