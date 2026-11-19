/** Runtime / 分组 / 注册 API（§7.3） */
import { apiDelete, apiGet, apiPost } from '../client'
import type {
  CreateRuntimeGroupRequest,
  CreateRuntimeRequest,
  EffectiveConfig,
  EnrollmentCreated,
  Page,
  RuntimeConfigDiff,
  RuntimeGroup,
  RuntimeInfo,
  RuntimeQuery,
} from '../types'

export const runtimesApi = {
  list: (query: RuntimeQuery = {}) => apiGet<Page<RuntimeInfo>>('/runtimes', { ...query }),
  get: (id: string) => apiGet<RuntimeInfo>(`/runtimes/${id}`),
  create: (body: CreateRuntimeRequest) => apiPost<RuntimeInfo>('/runtimes', body),
  remove: (id: string) => apiDelete<{ ok: boolean }>(`/runtimes/${id}`),
  /** 一次性注册 Token：仅本响应返回，之后不回显（CM-001；§7.3 POST /runtimes/{id}/enrollment） */
  createEnrollment: (id: string) =>
    apiPost<EnrollmentCreated>(`/runtimes/${id}/enrollment`),
  configDiff: (id: string) => apiGet<RuntimeConfigDiff>(`/runtimes/${id}/config:diff`),
  effectiveConfig: (id: string) => apiGet<EffectiveConfig>(`/runtimes/${id}/config:effective`),
  groups: {
    list: () => apiGet<Page<RuntimeGroup>>('/runtime-groups', { page_size: 100 }),
    create: (body: CreateRuntimeGroupRequest) => apiPost<RuntimeGroup>('/runtime-groups', body),
    remove: (id: string) => apiDelete<{ ok: boolean }>(`/runtime-groups/${id}`),
  },
}