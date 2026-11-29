/** 配置中心 API（§7.3）—— 路径修正：validate/publish 为斜杠（B-05）；
 * 2026-11-19 契约新增 PATCH /config-versions/{id}（If-Match 乐观锁，缺失 428/不匹配 409）。
 * DEF-017（2026-11-22）：模板 GET/PATCH/DELETE /config-templates/{id} 后端已补齐 → 解除降级。
 * UI-12（2026-11-24）：/runner-policy API 族补齐（GET/PUT + publish + test）→ 解除 M-09 降级。
 * D10（2026-11-27）：DELETE /config-versions/{id} 后端已补齐 → 解除降级（仅 draft/validated/retired 可删，
 * 受保护版本 409 VERSION_DELETE_PROTECTED + blockers/guidance）。后端仍无 GET /config-versions/{id}、无 :preview（显式降级）。
 * 下发/回滚经 /runtimes/{id}/config:apply|:rollback（强制 Idempotency-Key）。 */
import { apiDelete, apiGet, apiList, apiListAll, apiPatch, apiPost, apiPut, CapabilityUnavailableError } from '../client'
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
  RunnerPolicy,
  RunnerPolicyDraft,
  RunnerPolicyPublishResult,
  RunnerPolicyTestRequest,
  RunnerPolicyTestResult,
  RunnerPolicyUpdate,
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
     * （details.versions 为引用清单 + guidance 处置指引；v1.3：先退役→删除→删尽后可删模板）。成功 204。 */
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
    /** 发布：POST /config-versions/{id}/publish（斜杠，B-05）；请求体 ConfigVersionPublish | null。
     * 前置条件：版本必须先 validate（status=validated），否则 409。
     * W2-6：挂载 privileged 技能（风险级别 privileged 或含脚本）且未确认 →
     * 409 SKILL_PRIVILEGED_ACK_REQUIRED（details.skills）；带 acknowledge_privileged_skills=true 重发。 */
    publish: (id: string, body?: { acknowledge_privileged_skills?: boolean } | null, opts?: RequestOptions) =>
      apiPost<PublishResult>(`/config-versions/${id}/publish`, body ?? undefined, opts),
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
    /** D10：删除可删态版本（draft/validated/retired）→ 204。
     * 受保护版本 → 409 VERSION_DELETE_PROTECTED，details.blockers/guidance 与后端
     * config_service.version_delete_blockers 同源（已发布/应用中/灰度目标/Runtime 引用）。 */
    remove: (id: string) => apiDelete<void>(`/config-versions/${id}`),
    /** v1.3 A（方案甲）：退役版本 POST /config-versions/{id}/retire → ConfigVersionOut（status=retired）。
     * 只有已进入发布链的版本（published/applying/applied/failed/rolled_back）可退役；
     * draft/validated 直接删除、retired 重复退役 → 409 VERSION_STATE_INVALID（草稿引导文案）。
     * 活跃灰度目标 / Runtime desired·applied·last_good 引用 → 409 VERSION_RETIRE_PROTECTED
     * （details.blockers/guidance 与 config_service.version_retire_blockers 同源）。
     * 不触碰 Runtime 三引用指针；退役后版本落入可删态（D10）。 */
    retire: (id: string) => apiPost<ConfigVersion>(`/config-versions/${id}/retire`),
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
  /**
   * UI-12 Runner 策略（M-09 缺口已补齐，2026-11-24 契约 86 paths）。
   * 策略 = 配置 body 的 runner 段（单一事实源）：GET 与 config:effective 同解析，
   * publish 复用 validate+publish 管线，test 复用测试中心隔离会话（L4 式）。
   */
  runner: {
    /** 生效策略 + 全局默认 + 逐字段来源 + §4.2 预设 + §6.4 边界/组织上限/模式硬上限 + 草稿/已发布版本。
     * 只读不写行：策略模板不存在时 policy_template_id=null，草稿由 PUT 产生。 */
    get: (runtimeId: string, opts?: RequestOptions) =>
      apiGet<RunnerPolicy>('/runner-policy', { runtime_id: runtimeId }, opts),
    /** 写 Runtime 作用域草稿（部分更新；基准=当前草稿，无则当前生效策略）。
     * 校验与运行期同源：400 RUNNER_POLICY_INVALID（details.issues）/ EMPTY_PATCH。 */
    saveDraft: (body: RunnerPolicyUpdate, opts?: RequestOptions) =>
      apiPut<RunnerPolicyDraft>('/runner-policy', body, opts),
    /** 发布草稿（复用 validate+publish 管线；configs:publish）。runtime_id 供作用域校验。 */
    publish: (versionId: string, runtimeId?: string, opts?: RequestOptions) =>
      apiPost<RunnerPolicyPublishResult>(
        '/runner-policy/publish',
        runtimeId ? { version_id: versionId, runtime_id: runtimeId } : { version_id: versionId },
        opts,
      ),
    /** 发布前用候选策略试跑（L4 agent_e2e 隔离会话；202，幂等重放 200）。
     * Idempotency-Key 头必填（缺失 400 IDEMPOTENCY_KEY_REQUIRED）。 */
    test: (body: RunnerPolicyTestRequest, idempotencyKey: string, opts?: RequestOptions) =>
      apiPost<RunnerPolicyTestResult>('/runner-policy/test', body, { ...opts, idempotencyKey }),
  },
}