/** 配置中心 API（§7.3）—— 路径修正：validate/publish 为斜杠（B-05）；
 * 2026-11-19 契约新增 PATCH /config-versions/{id}（If-Match 乐观锁，缺失 428/不匹配 409）。
 * DEF-017（2026-11-22）：模板 GET/PATCH/DELETE /config-templates/{id} 后端已补齐 → 解除降级。
 * 后端仍无 GET/DELETE /config-versions/{id}、无 :preview、无 /runner-policy（显式降级）。
 * 下发/回滚经 /runtimes/{id}/config:apply|:rollback（强制 Idempotency-Key）。 */
import { apiDelete, apiGet, apiList, apiListAll, apiPatch, apiPost, CapabilityUnavailableError } from '../client'
import type {
  ConfigApplyRequest,
  ConfigApplyResult,
  ConfigRollbackRequest,
  ConfigRollbackResult,
  ConfigTemplate,
  ConfigVersion,
  CreateConfigTemplateRequest,
  CreateConfigVersionRequest,
  PageQuery,
  PatchConfigTemplateRequest,
  PatchConfigVersionRequest,
  PublishResult,
  RuntimeConfigDiff,
  ValidateResult,
} from '../types'
import type { RequestOptions } from '../client'

export const configApi = {
  templates: {
    list: (query: PageQuery & { scope_type?: string } = {}) =>
      apiList<ConfigTemplate>('/config-templates', { ...query }),
    create: (body: CreateConfigTemplateRequest) => apiPost<ConfigTemplate>('/config-templates', body),
    /** DEF-017：模板详情（含 body/scope）；404 TEMPLATE_NOT_FOUND / 403 FORBIDDEN（scope 过滤） */
    get: (id: string) => apiGet<ConfigTemplate>(`/config-templates/${id}`),
    /** DEF-017：模板部分更新（只提交变更字段）。
     * 400 EMPTY_PATCH / INVALID_SCOPE；409 TEMPLATE_EXISTS / TEMPLATE_SCOPE_LOCKED（details 含已发布版本清单）；
     * 同值提交 → 200 空操作（不写 updated_at、不审计）。 */
    update: (id: string, body: PatchConfigTemplateRequest) =>
      apiPatch<ConfigTemplate>(`/config-templates/${id}`, body),
    /** DEF-017：删除模板。被任意 config_versions 引用 → 409 TEMPLATE_IN_USE
     * （details.versions 为引用清单；版本是审计链，不可删除）。成功 204。 */
    remove: (id: string) => apiDelete<void>(`/config-templates/${id}`),
  },
  versions: {
    list: (query: PageQuery & { template_id?: string } = {}) =>
      apiList<ConfigVersion>('/config-versions', { ...query }),
    /** 全量版本（B-12：按契约上限 100 逐页取完） */
    listAll: (query: PageQuery & { template_id?: string } = {}) =>
      apiListAll<ConfigVersion>('/config-versions', { ...query }),
    create: (body: CreateConfigVersionRequest) => apiPost<ConfigVersion>('/config-versions', body),
    /** 校验：POST /config-versions/{id}/validate（斜杠，B-05） */
    validate: (id: string) => apiPost<ValidateResult>(`/config-versions/${id}/validate`),
    /** 发布：POST /config-versions/{id}/publish（斜杠，无请求体，B-05）；
     * 前置条件：版本必须先 validate（status=validated），否则 409 */
    publish: (id: string, opts?: RequestOptions) =>
      apiPost<PublishResult>(`/config-versions/${id}/publish`, undefined, opts),
    /** 版本差异：GET /config-versions/diff?left=&right=（DiffOut） */
    diff: (left: string, right: string) =>
      apiGet<RuntimeConfigDiff>('/config-versions/diff', { left, right }),
    /** [NOT_IMPLEMENTED] 后端无 GET /config-versions/{id} —— 显式降级 */
    get: async (_id: string): Promise<never> => {
      throw new CapabilityUnavailableError('版本详情 GET /config-versions/{id}')
    },
    /** 草稿编辑（PATCH /config-versions/{id}，2026-11-19 契约新增）。
     * If-Match 必填（etag=版本 body_sha256）：缺失 428 PRECONDITION_REQUIRED /
     * 不匹配 409 ETAG_MISMATCH。仅 draft 可编辑。 */
    update: (id: string, body: PatchConfigVersionRequest, etag: string) =>
      apiPatch<ConfigVersion>(`/config-versions/${id}`, body, { ifMatch: etag }),
    /** [NOT_IMPLEMENTED] 后端无 DELETE /config-versions/{id} —— 显式降级 */
    remove: async (_id: string): Promise<never> => {
      throw new CapabilityUnavailableError('版本删除 DELETE /config-versions/{id}')
    },
    /** [NOT_IMPLEMENTED] 无独立 :preview；发布前差异请用 apply dry_run 或 config:diff */
    preview: async (_id: string, _body: unknown): Promise<never> => {
      throw new CapabilityUnavailableError('发布预览 :preview（改用 config:diff）')
    },
  },
  /** 下发配置：返回 ConfigApplyOut（202 受理 / dry_run 200 预览），非 Operation */
  apply: (runtimeId: string, body: ConfigApplyRequest, opts?: RequestOptions) =>
    apiPost<ConfigApplyResult>(`/runtimes/${runtimeId}/config:apply`, body, opts),
  rollback: (runtimeId: string, body: ConfigRollbackRequest, opts?: RequestOptions) =>
    apiPost<ConfigRollbackResult>(`/runtimes/${runtimeId}/config:rollback`, body, opts),
  /** 配置漂移 / 导出 / 导入（真实端点） */
  drift: (query: { include_in_sync?: boolean } = {}) =>
    apiGet<Record<string, unknown>>('/config-drift', { ...query }),
  export: () => apiGet<unknown>('/config-export'),
  import: (body: Record<string, unknown>) => apiPost<Record<string, unknown>>('/config-import', body),
  /** [NOT_IMPLEMENTED] /runner-policy 系列后端未实现（M-09）—— 显式降级 */
  runner: {
    getGlobal: async (): Promise<never> => {
      throw new CapabilityUnavailableError('Runner 全局策略 /runner-policy/global')
    },
    saveGlobal: async (_policy: unknown): Promise<never> => {
      throw new CapabilityUnavailableError('Runner 全局策略保存 /runner-policy/global')
    },
    getOverride: async (_runtimeId: string): Promise<never> => {
      throw new CapabilityUnavailableError('Runner 覆盖策略 /runtimes/{id}/runner-policy')
    },
    saveOverride: async (_runtimeId: string, _policy: unknown): Promise<never> => {
      throw new CapabilityUnavailableError('Runner 覆盖策略保存 /runtimes/{id}/runner-policy')
    },
    resetOverride: async (_runtimeId: string): Promise<never> => {
      throw new CapabilityUnavailableError('Runner 覆盖策略重置 /runtimes/{id}/runner-policy')
    },
  },
}