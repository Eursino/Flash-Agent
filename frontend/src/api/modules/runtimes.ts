/** Runtime / 分组 / 注册 API（§7.3）—— 路径与负载镜像后端真实路由 */
import { apiDelete, apiGet, apiList, apiListAll, apiPost, type RequestOptions } from '../client'
import type {
  Canary,
  ConfigReconcile,
  CreateRuntimeGroupRequest,
  CreateRuntimeRequest,
  DriftCorrectionRequest,
  EffectiveConfig,
  EnrollmentCreated,
  GroupCanaryRequest,
  MetricSample,
  RuntimeConfigDiff,
  RuntimeGroup,
  RuntimeInfo,
  RuntimePurgeResult,
  RuntimeQuery,
} from '../types'

export const runtimesApi = {
  /** GET /runtimes：page/page_size 分页；status/node_id/keyword 常规为前端内存过滤（M-04）。
   *  P2-1（t_9307e9af）：status / include_revoked 必须真正上送 —— fleet.py 以
   *  ?status=revoked 或 ?include_revoked=true 作为查看 revoked 的两条独立通道
   *  （两者互不依赖，total 同口径）；默认（不带参数）后端隐藏 revoked（FIX-BE-D1b）。 */
  list: (query: RuntimeQuery = {}) => {
    const { page, page_size, status, include_revoked } = query
    return apiList<RuntimeInfo>('/runtimes', {
      page,
      page_size,
      ...(status ? { status } : {}),
      ...(include_revoked !== undefined ? { include_revoked } : {}),
    })
  },
  /** 全量 Runtime（B-12：下拉/引用数据，按契约上限 100 逐页取完） */
  listAll: () => apiListAll<RuntimeInfo>('/runtimes'),
  get: (id: string) => apiGet<RuntimeInfo>(`/runtimes/${id}`),
  create: (body: CreateRuntimeRequest) => apiPost<RuntimeInfo>('/runtimes', body),
  /** 软注销（语义=后端 revoke_runtime）：status→revoked + 撤销凭证/注册令牌，返回 RuntimeOut
   *  （D1 v1.1.1 纠偏：旧声明 {ok:boolean} 与契约不符）。列表主删除入口即此端点：
   *  成功后刷新列表，revoked 行由后端默认排除（FIX-BE-D1b）+ 前端兜底过滤，不再展示。 */
  remove: (id: string) => apiDelete<RuntimeInfo>(`/runtimes/${id}`),
  /** D1（v1.1.1）：物理删除（仅 pending/revoked；在途 409 RUNTIME_BUSY；
   *  状态不符 409 RUNTIME_NOT_PURGEABLE）。
   *  v1.2 F1（D8-2）：操作账本显示容器可能仍在 → 409 RUNTIME_CONTAINER_PRESENT
   *  （details 含 container_presence/container_name/manual_command），要求先
   *  :deprovision 或人工清理；force=true 为超管出口（system_admin + 二次确认
   *  runtime.purge_force，单独审计）。opts.confirmation 仅 force 时需要。 */
  purge: (id: string, opts?: RequestOptions & { force?: boolean }) =>
    apiPost<RuntimePurgeResult>(`/runtimes/${id}:purge${opts?.force ? '?force=true' : ''}`, undefined, opts),
  /** 一次性注册 Token（POST /runtimes/{id}/enrollment，CM-001） */
  createEnrollment: (id: string) => apiPost<EnrollmentCreated>(`/runtimes/${id}/enrollment`),
  // R3-m2：原 state（GET /runtimes/{id}/state）与 upgradeReadiness
  // （GET /runtimes/{id}/upgrade-readiness）为契约内端点，但全视图 0 调用且 Mock 无
  // handler（演示时必 404）——按审查建议删除（同 N-m4 先例）；需要时按
  // docs/contracts/openapi.json 重建并同步补 Mock handler。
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
    // R3-m2：原 get（GET /runtime-groups/{id}）视图 0 调用且 Mock 无 handler，已删除
    create: (body: CreateRuntimeGroupRequest) => apiPost<RuntimeGroup>('/runtime-groups', body),
    remove: (id: string) => apiDelete<{ ok: boolean }>(`/runtime-groups/${id}`),
    addMembers: (id: string, runtimeIds: string[]) =>
      apiPost<Record<string, unknown>>(`/runtime-groups/${id}/members`, { runtime_ids: runtimeIds }),
    removeMembers: (id: string, runtimeIds: string[]) =>
      // 后端 DELETE /runtime-groups/{id}/members 接收 JSON body（RuntimeGroupMembers）
      apiDelete<Record<string, unknown>>(`/runtime-groups/${id}/members`, undefined, {
        runtime_ids: runtimeIds,
      }),
    // R3-m2：原 publish（POST /runtime-groups/{id}/publish）视图 0 调用且 Mock 无
    // handler，已删除；需要时按 openapi.json 重建并同步补 Mock handler。
    canary: (id: string, body: GroupCanaryRequest) =>
      apiPost<Canary>(`/runtime-groups/${id}/canary`, body),
  },
  /** 灰度推进 / 状态（真实端点 /canary/{id}/advance、GET /canary/{id}） */
  canaryAdvance: (canaryId: string) => apiPost<Canary>(`/canary/${canaryId}/advance`),
  canaryGet: (canaryId: string) => apiGet<Canary>(`/canary/${canaryId}`),
}