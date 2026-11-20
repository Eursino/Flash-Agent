/** Provider 预设 API（§7.3）—— :test-connection 仍未实现（M-10），显式降级；
 * 连接发现走 CR-003 新端点 discover-models（PV-005）。 */
import { apiDelete, apiGet, apiList, apiPatch, apiPost, CapabilityUnavailableError } from '../client'
import type {
  PageQuery,
  ProviderDiscoverModelsInput,
  ProviderModelsResult,
  ProviderPreset,
  ProviderPresetInput,
} from '../types'
import type { RequestOptions } from '../client'

export const providersApi = {
  list: (query: PageQuery = {}) => apiList<ProviderPreset>('/provider-presets', { ...query }),
  get: (id: string) => apiGet<ProviderPreset>(`/provider-presets/${id}`),
  create: (body: ProviderPresetInput) => apiPost<ProviderPreset>('/provider-presets', body),
  update: (id: string, body: Partial<ProviderPresetInput>, opts?: RequestOptions) =>
    apiPatch<ProviderPreset>(`/provider-presets/${id}`, body, opts),
  remove: (id: string) => apiDelete<{ ok: boolean }>(`/provider-presets/${id}`),
  /** CR-003（PV-005）：连接上游并加载模型 ID 列表。
   * 未保存草稿传 base_url（+secret_ref_id 或留空=无密钥）；已存预设传 preset_id。
   * 失败由后端分类：400 鉴权/参数、502 网络/不兼容/上游错误、504 超时。 */
  discoverModels: (body: ProviderDiscoverModelsInput) =>
    apiPost<ProviderModelsResult>('/provider-presets/discover-models', body),
  /** [NOT_IMPLEMENTED] 后端无 :test-connection —— 显式降级（M-10）；
   * 连接验证交互请改用 discoverModels（preset_id 模式）。 */
  testConnection: async (_id: string): Promise<never> => {
    throw new CapabilityUnavailableError('Provider 连接验证 :test-connection')
  },
}