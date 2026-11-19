/** 配置中心 API（§7.3：模板/版本/校验/发布/应用/回滚；UI-12 Runner 策略；UI-13 发布预览） */
import { apiDelete, apiGet, apiPatch, apiPost, apiPut } from '../client'
import type {
  ConfigApplyRequest,
  ConfigPreview,
  ConfigRollbackRequest,
  ConfigTemplate,
  ConfigVersion,
  CreateConfigVersionRequest,
  Operation,
  Page,
  PageQuery,
  PatchConfigVersionRequest,
  PublishRequest,
  PublishResult,
  RunnerPolicy,
  ValidateResult,
} from '../types'
import type { RequestOptions } from '../client'

export const configApi = {
  templates: {
    list: (query: PageQuery & { scope_type?: string } = {}) =>
      apiGet<Page<ConfigTemplate>>('/config-templates', { ...query }),
    get: (id: string) => apiGet<ConfigTemplate>(`/config-templates/${id}`),
  },
  versions: {
    list: (query: PageQuery & { template_id?: string; status?: string } = {}) =>
      apiGet<Page<ConfigVersion>>('/config-versions', { ...query }),
    get: (id: string) => apiGet<ConfigVersion>(`/config-versions/${id}`),
    create: (body: CreateConfigVersionRequest) => apiPost<ConfigVersion>('/config-versions', body),
    update: (id: string, body: PatchConfigVersionRequest, opts?: RequestOptions) =>
      apiPatch<ConfigVersion>(`/config-versions/${id}`, body, opts),
    remove: (id: string) => apiDelete<{ deleted: boolean }>(`/config-versions/${id}`),
    validate: (id: string) => apiPost<ValidateResult>(`/config-versions/${id}:validate`),
    /** 发布前预览：差异 + 影响范围 + 变更类型（UI-13，[EXT]） */
    preview: (id: string, body: { runtime_id?: string; group_id?: string; target_runtime_ids?: string[] }) =>
      apiPost<ConfigPreview>(`/config-versions/${id}:preview`, body),
    publish: (id: string, body: PublishRequest, opts?: RequestOptions) =>
      apiPost<PublishResult>(`/config-versions/${id}:publish`, body, opts),
  },
  apply: (runtimeId: string, body: ConfigApplyRequest, opts?: RequestOptions) =>
    apiPost<Operation>(`/runtimes/${runtimeId}/config:apply`, body, opts),
  rollback: (runtimeId: string, body: ConfigRollbackRequest, opts?: RequestOptions) =>
    apiPost<Operation>(`/runtimes/${runtimeId}/config:rollback`, body, opts),
  /** Runner 策略（UI-12）：全局默认 + Runtime 级覆盖（与 Mock 契约一致） */
  runner: {
    getGlobal: () => apiGet<RunnerPolicy>('/runner-policy/global'),
    saveGlobal: (policy: RunnerPolicy) => apiPut<RunnerPolicy>('/runner-policy/global', policy),
    getOverride: (runtimeId: string) =>
      apiGet<RunnerPolicy | null>(`/runtimes/${runtimeId}/runner-policy`),
    saveOverride: (runtimeId: string, policy: RunnerPolicy) =>
      apiPut<RunnerPolicy>(`/runtimes/${runtimeId}/runner-policy`, policy),
    resetOverride: (runtimeId: string) =>
      apiDelete<{ deleted: boolean }>(`/runtimes/${runtimeId}/runner-policy`),
  },
}
