/** Runtime / 分组 / 注册 API（§7.3）—— 路径与负载镜像后端真实路由 */
import { apiDelete, apiGet, apiList, apiListAll, apiPost } from '../client'
import type {
  Canary,
  ConfigReconcile,
  CreateRuntimeGroupRequest,
  CreateRuntimeRequest,
  DriftCorrectionRequest,
  EffectiveConfig,
  EnrollmentCreated,
  GroupCanaryRequest,
  GroupPublishRequest,
  MetricSample,
  RuntimeConfigDiff,
  RuntimeGroup,
  RuntimeInfo,
  RuntimeQuery,
  RuntimeState,
} from '../types'

export const runtimesApi = {
  /** GET /runtimes 仅支持 page/page_size；status/node_id/keyword 为前端内存过滤（M-04） */
  list: (query: RuntimeQuery = {}) => {
    const { page, page_size } = query
    return apiList<RuntimeInfo>('/runtimes', { page, page_size })
  },
  /** 全量 Runtime（B-12：下拉/引用数据，按契约上限 100 逐页取完） */
  listAll: () => apiListAll<RuntimeInfo>('/runtimes'),
  get: (id: string) => apiGet<RuntimeInfo>(`/runtimes/${id}`),
  create: (body: CreateRuntimeRequest) => apiPost<RuntimeInfo>('/runtimes', body),
  remove: (id: string) => apiDelete<{ ok: boolean }>(`/runtimes/${id}`),
  /** 一次性注册 Token（POST /runtimes/{id}/enrollment，CM-001） */
  createEnrollment: (id: string) => apiPost<EnrollmentCreated>(`/runtimes/${id}/enrollment`),
  state: (id: string) => apiGet<RuntimeState>(`/runtimes/${id}/state`),
  upgradeReadiness: (id: string) => apiGet<Record<string, unknown>>(`/runtimes/${id}/upgrade-readiness`),
  metrics: (id: string, query: { page?: number; page_size?: number } = {}) =>
    apiList<MetricSample>(`/runtimes/${id}/metrics`, { ...query }),
  configDiff: (id: string, query: { left?: string; right?: string } = {}) =>
    apiGet<RuntimeConfigDiff>(`/runtimes/${id}/config:diff`, { ...query }),
  effectiveConfig: (id: string) => apiGet<EffectiveConfig>(`/runtimes/${id}/config:effective`),
  configReconcile: (id: string) => apiGet<ConfigReconcile>(`/runtimes/${id}/config:reconcile`),
  configCorrect: (id: string, body: DriftCorrectionRequest) =>
    apiPost<Record<string, unknown>>(`/runtimes/${id}/config:correct`, body),
  groups: {
    list: (query: { page?: number; page_size?: number } = {}) =>
      apiList<RuntimeGroup>('/runtime-groups', { page_size: 100, ...query }),
    /** 全量分组（B-12：下拉引用，按契约上限 100 逐页取完） */
    listAll: () => apiListAll<RuntimeGroup>('/runtime-groups'),
    get: (id: string) => apiGet<RuntimeGroup>(`/runtime-groups/${id}`),
    create: (body: CreateRuntimeGroupRequest) => apiPost<RuntimeGroup>('/runtime-groups', body),
    remove: (id: string) => apiDelete<{ ok: boolean }>(`/runtime-groups/${id}`),
    addMembers: (id: string, runtimeIds: string[]) =>
      apiPost<Record<string, unknown>>(`/runtime-groups/${id}/members`, { runtime_ids: runtimeIds }),
    removeMembers: (id: string, runtimeIds: string[]) =>
      // 后端 DELETE /runtime-groups/{id}/members 接收 JSON body（RuntimeGroupMembers）
      apiDelete<Record<string, unknown>>(`/runtime-groups/${id}/members`, undefined, {
        runtime_ids: runtimeIds,
      }),
    publish: (id: string, body: GroupPublishRequest) =>
      apiPost<Record<string, unknown>>(`/runtime-groups/${id}/publish`, body),
    canary: (id: string, body: GroupCanaryRequest) =>
      apiPost<Canary>(`/runtime-groups/${id}/canary`, body),
  },
  /** 灰度推进 / 状态（真实端点 /canary/{id}/advance、GET /canary/{id}） */
  canaryAdvance: (canaryId: string) => apiPost<Canary>(`/canary/${canaryId}/advance`),
  canaryGet: (canaryId: string) => apiGet<Canary>(`/canary/${canaryId}`),
}