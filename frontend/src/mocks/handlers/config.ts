/** 配置中心 handlers：模板 / 版本 / 校验 / 发布 / 应用 / 回滚 / diff / effective / reconcile。
 * [CONTRACT] 镜像后端真实契约（DEF-017 后 83 paths）：
 *  - 模板 CRUD 全量（GET/PATCH/DELETE /config-templates/{id} 已补齐，不再是缺口）。
 *  - validate/publish 为斜杠路径；apply/rollback/diff/effective/reconcile/correct 为冒号路径（B-05）。
 *  - ConfigVersionOut lean（schema_version 为 string，无 template_name、scope_type、created_by_name）。
 *  - apply→ConfigApplyOut、rollback→ConfigRollbackOut、publish→PublishOut、validate→ValidationOut、
 *    diff→DiffOut{left,right,changes}、effective→EffectiveConfigOut{body,layers,runtime_id,sha256}。
 *  - PATCH 版本 If-Match 必填（etag=body_sha256）：缺失 428 / 不匹配 409。
 *  - body 校验与 shared/protocols/config_schema.py 同源（utils/configSchema.ts，golden 实证）。
 * 后端缺口（不假装实现，模块已降级）：GET /config-versions/{id}、:preview。
 * D10（2026-11-27）：DELETE /config-versions/{id} 已镜像（可删态 draft/validated/retired；
 * 受保护 → 409 VERSION_DELETE_PROTECTED，blockers/guidance 与后端 version_delete_blockers 同源）。
 * UI-12（2026-11-24）：/runner-policy 系列已由 ./runnerPolicy.ts 镜像真实契约（86 paths），
 * 本文件导出 latestPublished/buildEffective/versionOut/publishTargets/createConfigOperation 供其复用。
 * t_0977225d（2026-11-24）：body.profile 发布期内联镜像（utils/profileInline.ts）——
 * validate 预检（profile: 前缀错误）/ publish 内联写回 + sha256/etag 刷新 /
 * effective 三级继承 profile 整段替换（无则剔除），与 config_service 同源。
 */
import { http } from 'msw'
import type {
  ConfigApplyRequest,
  ConfigApplyResult,
  ConfigBody,
  ConfigLayer,
  ConfigReconcile,
  ConfigRollbackRequest,
  ConfigRollbackResult,
  ConfigTemplate,
  ConfigVersion,
  CreateConfigVersionRequest,
  EffectiveConfig,
  Operation,
  PatchConfigVersionRequest,
  PublishResult,
  RuntimeConfigDiff,
  ValidateResult,
} from '@/api/types'
import { classifyConfigChange } from '@/utils/configChange'
import { channelsSectionForRuntime } from '@/utils/channelContract'
import { canonicalJsonString, jsonStringifyExact, normalizeTokenUnits, validateConfigBody } from '@/utils/configSchema'
import { skillBindings, skills as mockSkills, skillVersions, configSkillSnapshots, configPrivilegedAcks } from '../skillDb'
import { privilegedAckDigest } from '@/utils/profileInline'
import { flatDiffChanges } from '@/utils/diff'
import { hasRuntimeScope } from '@/utils/permissions'
import { modeCeilingIssues, modeCeilingWarnings } from '@/utils/validation'
import { effectiveProfileFromLayers, inlineProfileForPublish, profilePromptPreview } from '@/utils/profileInline'
import { API, auditSuccess, fail, guarded, ok, okPage, paginate } from '../helpers'
import {
  artifacts,
  canaries,
  channels,
  configTemplates,
  configVersions,
  nextId,
  nowIso,
  operations,
  profiles,
  runtimes,
  secrets,
  sha256Hex,
  uuid,
} from '../db'
import { advanceOperation, scheduleOperationPushes } from '../jobs'

/** t_0d08403f MAJOR-1：写入路径 token 单位归一（镜像 config_service 五个写入点
 * create_template/update_template/create_version/update_version/publish 的
 * `body, _unit_errors = normalize_token_units(body)`）。
 *
 * 落库恒 int：可解析的 K/M 单位串先换算成整数 tokens 再存储/算 body_sha256，演示态与
 * 生产态存储口径与 sha 逐字节一致（"384K" → 393216，sha 90f444… 而非未归一的 049208…）。
 * 归一错误**忽略**（与真实后端写入路径一致：非法值由 validate 端点 / 保存前校验拦截，
 * 写入路径只把可解析单位串落 int，不可解析的原样保留——绝不在此抛错变 500）。
 * 复用 configSchema 归一内核（与后端 normalize_token_units 同源，golden 实证）。 */
function normalizeWriteBody(body: ConfigBody): ConfigBody {
  return normalizeTokenUnits(body).normalized as ConfigBody
}

export function latestPublished(templateId: string): ConfigVersion | undefined {
  return configVersions
    .filter((v) => v.template_id === templateId && v.status === 'published')
    .sort((a, b) => b.version_no - a.version_no)[0]
}

/** 深合并配置 body（三级继承 CFG-002） */
function deepMerge(target: Record<string, unknown>, src: unknown): Record<string, unknown> {
  if (typeof src !== 'object' || src === null || Array.isArray(src)) return target
  for (const [k, v] of Object.entries(src as Record<string, unknown>)) {
    if (typeof v === 'object' && v !== null && !Array.isArray(v)) {
      target[k] = deepMerge((target[k] as Record<string, unknown>) ?? {}, v)
    } else {
      target[k] = v
    }
  }
  return target
}

// --- MAJOR-2 策略层优先级镜像（后端单源，逐语义对齐 config_service.py） -----------------

/** POLICY_TEMPLATE_NAME（shared/protocols/runner_policy.py）：策略模板身份 = 常量名 + runtime 作用域 */
const POLICY_TEMPLATE_NAME = 'runner-policy'
/** POLICY_LAYER_PRECEDENCE（shared/protocols/config_merge.py）：策略层显式优先级，永远最后合并 */
const POLICY_LAYER_PRECEDENCE = 10

/** is_policy_template：判定依据是模板身份（常量名 + 唯一作用域），不猜名字字典序 */
function isPolicyTemplate(tpl: ConfigTemplate): boolean {
  return tpl.scope_type === 'runtime' && tpl.name === POLICY_TEMPLATE_NAME
}

/** template_layer_precedence：策略层 = 10，其它模板一律 0（保持既有顺序语义） */
function templateLayerPrecedence(tpl: ConfigTemplate): number {
  return isPolicyTemplate(tpl) ? POLICY_LAYER_PRECEDENCE : 0
}

/** _layer_body：策略模板只对 runner 段有权威；其余段继续继承 global/group。
 * 解析期再裁一次，覆盖「修复前已发布版本把整份生效配置固化成 runtime 层」的存量数据。 */
function layerBodyOf(tpl: ConfigTemplate, version: ConfigVersion): ConfigBody {
  if (!isPolicyTemplate(tpl)) return version.body
  const runner = (version.body as Record<string, unknown>).runner
  return (typeof runner === 'object' && runner !== null && !Array.isArray(runner)
    ? { runner }
    : {}) as ConfigBody
}

/** Python str 码点序比较（排序键 name/id 用；localeCompare 会引入 locale 差异） */
function cmpStr(a: string, b: string): number {
  return a < b ? -1 : a > b ? 1 : 0
}

/** 三级继承有效配置：global → group → runtime override，返回 body + layers（EffectiveConfigOut）。
 * channels 段不在此处理：由 effective handler 用 channelsSectionForRuntime 按归属覆盖/剔除
 * （镜像 effective_config_detail，与 DEF-008 同源）。
 *
 * MAJOR-2（t_00ba0de4）：镜像后端 runtime_scope_templates + template_layer_precedence +
 * _layer_body（console/services/config_service.py）——
 *  1. 同作用域收集**全部**模板（旧实现 find 只取第一份，第二份 runtime 模板静默丢失）；
 *  2. 每桶按 (precedence, name, id) 排序：策略模板 runner-policy 带显式优先级
 *     POLICY_LAYER_PRECEDENCE=10 永远最后合并 → 已发布策略必然生效（不再被字典序巧合覆盖）；
 *  3. 策略层只对 runner 段有权威（_layer_body 裁剪），provider/tools/mcp/profile 继续继承低层；
 *  4. 无已发布版本的模板不产生层（镜像 runtime_layers 的 continue）。 */
export function buildEffective(runtimeId: string): { body: Record<string, unknown>; layers: ConfigLayer[] } {
  const rt = runtimes.find((r) => r.id === runtimeId)
  if (!rt) return { body: {}, layers: [] }
  const layers: ConfigLayer[] = []
  const body: Record<string, unknown> = {}
  const layerBodies: Array<{ body?: ConfigBody | null }> = []
  const pushTemplate = (scopeType: ConfigLayer['scope_type'], scopeId: string, tpl: ConfigTemplate) => {
    const version = latestPublished(tpl.id)
    if (!version) return
    layers.push({ scope_type: scopeType, scope_id: scopeId, name: tpl.name, version_id: version.id, version_no: version.version_no })
    const layerBody = layerBodyOf(tpl, version)
    deepMerge(body, layerBody)
    layerBodies.push({ body: layerBody })
  }
  // 桶内排序镜像 buckets[key].sort(key=(template_layer_precedence, name, id))；
  // 字符串比较用码点序（Python str 比较），不用 localeCompare。
  const byLayerOrder = (list: ConfigTemplate[]): ConfigTemplate[] =>
    [...list].sort(
      (a, b) =>
        templateLayerPrecedence(a) - templateLayerPrecedence(b) ||
        cmpStr(a.name, b.name) ||
        cmpStr(a.id, b.id),
    )
  for (const tpl of byLayerOrder(configTemplates.filter((t) => t.scope_type === 'global'))) {
    pushTemplate('global', tpl.scope_id, tpl)
  }
  for (const gid of rt.group_ids ?? []) {
    for (const tpl of byLayerOrder(configTemplates.filter((t) => t.scope_type === 'runtime_group' && t.scope_id === gid))) {
      pushTemplate('runtime_group', gid, tpl)
    }
  }
  for (const tpl of byLayerOrder(configTemplates.filter((t) => t.scope_type === 'runtime' && t.scope_id === runtimeId))) {
    pushTemplate('runtime', runtimeId, tpl)
  }
  // t_e8b3677c：profile 整段生效（不做深合并，避免低层 id + 高层 documents 错位）；
  // 取最高含 profile 层的整段，没有则显式剔除（镜像 _highest_layer_profile）
  const profile = effectiveProfileFromLayers(layerBodies)
  if (profile !== undefined) body.profile = profile
  else delete body.profile
  return { body, layers }
}

/** 含 channels 归属覆盖/剔除的生效 body（diff 与 effective 共用；
 * 镜像后端 runtime_config_diff：changes = diff_bodies(applied_body, effective_config)）。 */
function runtimeEffective(runtimeId: string): { body: Record<string, unknown>; layers: ConfigLayer[] } {
  const { body, layers } = buildEffective(runtimeId)
  const secretNames = Object.fromEntries(secrets.map((s) => [s.id, s.name]))
  const section = channelsSectionForRuntime(runtimeId, channels, runtimes, secretNames)
  if (section.length > 0) body.channels = section
  else delete body.channels
  return { body, layers }
}

const configIdempotencyStore = new Map<string, string>()

// --- DEF-017 模板 CRUD 共用口径（逐字镜像 config_service + configs.py 路由） ---------------

/** pydantic RequestValidationError → 400 VALIDATION_ERROR（与 helpers.paginate 同形状） */
function pydanticFail(fields: Array<{ loc: string[]; type: string; msg: string }>) {
  return fail(400, 'VALIDATION_ERROR', '请求参数校验失败', { fields })
}

type ScopeType = 'global' | 'runtime_group' | 'runtime'
const SCOPE_TYPES: ScopeType[] = ['global', 'runtime_group', 'runtime']

/** require_scoped / require_global 镜像：grants 空=全量；global 覆盖一切；
 * runtime scope 链 = 自身 + 所属分组 + 全局（resolve_runtime_scope_chain）。 */
function scopeWriteAllowed(
  user: { grants?: Array<{ scope_type: string; scope_id: string }> },
  scopeType: ScopeType,
  scopeId: string,
): boolean {
  const grants = user.grants ?? []
  if (grants.length === 0) return true
  const chain: Array<[string, string]> =
    scopeType === 'global'
      ? [['global', '']]
      : scopeType === 'runtime_group'
        ? [['runtime_group', scopeId], ['global', '']]
        : [
            ['runtime', scopeId],
            ['global', ''],
            ...(runtimes.find((r) => r.id === scopeId)?.group_ids ?? []).map(
              (gid): [string, string] => ['runtime_group', gid],
            ),
          ]
  return grants.some((g) => chain.some(([t, id]) => g.scope_type === t && g.scope_id === id))
}

function scopeForbidden(scopeType: ScopeType, scopeId: string) {
  const chain: Array<[string, string]> =
    scopeType === 'global'
      ? [['global', '']]
      : scopeType === 'runtime_group'
        ? [['runtime_group', scopeId], ['global', '']]
        : [['runtime', scopeId], ['global', '']]
  const sorted = [...chain].sort((a, b) => (a[0] + a[1] < b[0] + b[1] ? -1 : 1))
  const repr = `[${sorted.map(([t, id]) => `('${t}', '${id}')`).join(', ')}]`
  return fail(403, 'FORBIDDEN', `缺少权限 configs:write 或超出资源范围 ${repr}`)
}

/** (name, scope_type, scope_id) 唯一（编辑排除自身）→ 409 TEMPLATE_EXISTS */
function assertNameScopeFree(name: string, scopeType: string, scopeId: string, excludeId?: string) {
  const dup = configTemplates.find(
    (t) => t.id !== excludeId && t.name === name && t.scope_type === scopeType && t.scope_id === scopeId,
  )
  return dup ? fail(409, 'TEMPLATE_EXISTS', '同名同范围的模板已存在') : null
}

/** 模板下全部版本（version_no 升序）——删除守卫与 scope 锁定共用同一来源 */
export function templateVersions(templateId: string): ConfigVersion[] {
  return configVersions
    .filter((v) => v.template_id === templateId)
    .sort((a, b) => a.version_no - b.version_no)
}

/** [WIRE] 镜像后端 version_lifecycle()：DB status=published 且 apply_status 非空 → 派生 apply_status
 * （BUG-R4-001：applied/applying/failed/rolled_back 都是 published 的派生展示态） */
function versionLifecycle(v: ConfigVersion): ConfigVersion['status'] {
  return (v.status === 'published' && v.apply_status ? v.apply_status : v.status) as ConfigVersion['status']
}

/** 版本 wire 序列化：status 取 lifecycle 派生值；内部逻辑仍用 DB status（published 判定不受影响） */
export function versionOut(v: ConfigVersion): ConfigVersion {
  return { ...v, status: versionLifecycle(v) }
}

/** D10：镜像后端 config_service.version_delete_blockers —— 删除端点「能不能删」的唯一权威。
 * 文案逐字同源；数据模型差异明示：
 *  - mock 无配置分配表（ConfigAssignment），Runtime 引用取 desired/applied/last_good（后端含分配记录并集）；
 *  - mock 灰度状态词表为 in_progress/succeeded/failed/stopped（后端 pending/pilot_applied/expanding + 终态），
 *    活跃判定 = 非终态（与 resources.ts 分组删除保护同口径）。 */
const MOCK_DELETEABLE_STATUSES: readonly string[] = ['draft', 'validated', 'retired']
const MOCK_CANARY_TERMINAL_STATUSES: readonly string[] = ['succeeded', 'failed', 'stopped']
/** v1.3：可退役态 = VERSION_LIFECYCLE_TRANSITIONS 含 retired 目标的五态（后端 config_service 同源） */
const MOCK_RETIRABLE_STATUSES: readonly string[] = ['published', 'applying', 'applied', 'failed', 'rolled_back']

/** 活跃灰度守卫（delete/retire 共用；文案逐字镜像后端 _version_active_canary_blocker） */
function versionActiveCanaryBlocker(v: ConfigVersion): Record<string, unknown> | null {
  const active = canaries.filter((c) => c.config_version_id === v.id && !MOCK_CANARY_TERMINAL_STATUSES.includes(c.status))
  if (!active.length) return null
  return {
    code: 'CANARY_ACTIVE',
    canary_ids: active.map((c) => c.id).slice(0, 20),
    canary_statuses: [...new Set(active.map((c) => c.status))].sort(),
    // MINOR-4：message 逐字镜像后端 _version_active_canary_blocker（旧文案自数
    // 「N 个进行中灰度」与后端不一致，409 首条 message 展示口径漂移）
    message: '该版本是活跃灰度的目标版本',
    guidance: '先在灰度页推进完成或取消该灰度，再继续',
  }
}

/** Runtime 引用守卫（delete/retire 共用；文案逐字镜像后端 _version_runtime_reference_blocker） */
function versionRuntimeReferenceBlocker(v: ConfigVersion): Record<string, unknown> | null {
  const runtimeIds = [...new Set(
    runtimes
      .filter((r) => r.desired_version_id === v.id || r.applied_version_id === v.id || r.last_good_version_id === v.id)
      .map((r) => r.id),
  )].sort()
  if (!runtimeIds.length) return null
  return {
    code: 'RUNTIME_REFERENCED',
    runtime_ids: runtimeIds.slice(0, 20),
    runtime_count: runtimeIds.length,
    message: '该版本仍被 Runtime 的 desired/applied/last_good 引用',
    guidance: '先把这些 Runtime 切到其他版本（发布/回滚）并确认应用完成，再继续',
  }
}

function versionDeleteBlockers(v: ConfigVersion): Array<Record<string, unknown>> {
  const blockers: Array<Record<string, unknown>> = []
  const lifecycle = versionLifecycle(v)
  if (!MOCK_DELETEABLE_STATUSES.includes(v.status)) {
    blockers.push({
      code: 'VERSION_STATUS_PROTECTED',
      status: lifecycle,
      message: `版本当前状态为 ${lifecycle}，已进入发布/下发链，不能直接删除（审计与回滚依赖该版本）`,
      guidance: '先退役（POST /config-versions/{id}/retire）停用该版本，再删除',
    })
  }
  const canary = versionActiveCanaryBlocker(v)
  if (canary) blockers.push(canary)
  // v1.3 方案甲：CANARY_HISTORY 守卫废除 —— 历史灰度经 FK ON DELETE SET NULL + config_version_no 快照留痕
  const runtime = versionRuntimeReferenceBlocker(v)
  if (runtime) blockers.push(runtime)
  return blockers
}

/** v1.3：退役守卫 = Runtime 引用 + 活跃灰度（状态门槛在路由层判 VERSION_STATE_INVALID）。
 * MINOR-4 同源修正：blocker 顺序逐字镜像后端 version_retire_blockers（Runtime 先、
 * 灰度后）—— 409 首条 message 展示与后端一致；delete 路径顺序（status→canary→runtime）
 * 本就与后端 version_delete_blockers 一致，不动。 */
function versionRetireBlockers(v: ConfigVersion): Array<Record<string, unknown>> {
  const blockers: Array<Record<string, unknown>> = []
  const runtime = versionRuntimeReferenceBlocker(v)
  if (runtime) blockers.push(runtime)
  const canary = versionActiveCanaryBlocker(v)
  if (canary) blockers.push(canary)
  return blockers
}

/** pydantic ConfigTemplateCreate 字段校验（name 1..128 / scope Literal / scope_id ≤64 / body dict） */
function templateCreateFields(body: Record<string, unknown>): Array<{ loc: string[]; type: string; msg: string }> {
  const fields: Array<{ loc: string[]; type: string; msg: string }> = []
  const name = body.name
  if (name === undefined || name === null) fields.push({ loc: ['body', 'name'], type: 'missing', msg: 'Field required' })
  else if (typeof name !== 'string') fields.push({ loc: ['body', 'name'], type: 'string_type', msg: 'Input should be a valid string' })
  else if (name.length < 1) fields.push({ loc: ['body', 'name'], type: 'string_too_short', msg: 'String should have at least 1 character' })
  else if (name.length > 128) fields.push({ loc: ['body', 'name'], type: 'string_too_long', msg: 'String should have at most 128 characters' })
  if (body.scope_type !== undefined && !SCOPE_TYPES.includes(body.scope_type as ScopeType))
    fields.push({ loc: ['body', 'scope_type'], type: 'literal_error', msg: "Input should be 'global', 'runtime_group' or 'runtime'" })
  if (body.scope_id !== undefined && body.scope_id !== null) {
    if (typeof body.scope_id !== 'string') fields.push({ loc: ['body', 'scope_id'], type: 'string_type', msg: 'Input should be a valid string' })
    else if (body.scope_id.length > 64) fields.push({ loc: ['body', 'scope_id'], type: 'string_too_long', msg: 'String should have at most 64 characters' })
  }
  if (body.body === undefined || body.body === null) fields.push({ loc: ['body', 'body'], type: 'missing', msg: 'Field required' })
  else if (typeof body.body !== 'object' || Array.isArray(body.body)) fields.push({ loc: ['body', 'body'], type: 'dict_type', msg: 'Input should be a valid dictionary' })
  return fields
}

/** 创建配置应用 Operation（发布/应用/回滚共用）；Operation 为 lean 契约形状（params/result/events） */
export function createConfigOperation(
  runtimeIds: string[],
  version: ConfigVersion,
  kind: 'config_apply' | 'config_rollback',
  userId: string,
  extra: Record<string, unknown>,
): Operation {
  const first = runtimes.find((r) => r.id === runtimeIds[0])
  const op: Operation = {
    id: nextId('op'),
    runtime_id: runtimeIds.length === 1 ? runtimeIds[0] : null,
    node_id: first?.node_id ?? null,
    operation_type: kind,
    status: 'queued',
    phase: '',
    requested_by: userId,
    params: { config_version_id: version.id, target_runtime_ids: runtimeIds, ...extra },
    result: null,
    error_code: null,
    error_message: null,
    created_at: nowIso(),
    started_at: null,
    finished_at: null,
    events: [],
  }
  operations.unshift(op)
  for (const rid of runtimeIds) {
    const rt = runtimes.find((r) => r.id === rid)
    if (rt) {
      rt.desired_version_id = version.id
      rt.updated_at = nowIso()
    }
  }
  scheduleOperationPushes(op)
  return op
}

/** Operation 完成后对 Runtime 的副作用（幂等）；params/result 为契约自由 dict，安全取值 */
export function applyOperationSideEffects(op: Operation): void {
  const params = (op.params ?? {}) as Record<string, unknown>
  if (op.status !== 'succeeded' || params._side_effects_done) return
  const type = op.operation_type
  if (type === 'config_apply' || type === 'config_rollback') {
    const version = configVersions.find((v) => v.id === params.config_version_id)
    const targets = (params.target_runtime_ids as string[] | undefined) ?? (op.runtime_id ? [op.runtime_id] : [])
    for (const rid of targets) {
      const rt = runtimes.find((r) => r.id === rid)
      if (!rt || !version) continue
      // [WIRE] M-06 同源：应用新版本绝不改写 last_good；仅从未应用过时以当前版本兜底
      if (!rt.last_good_version_id) rt.last_good_version_id = version.id
      rt.applied_version_id = version.id
      rt.effective_config_sha256 = version.body_sha256
      rt.updated_at = nowIso()
    }
    // [WIRE] 镜像 mark_applied/_refresh_version_status：应用成功回执写回版本 apply_status
    if (version) {
      version.apply_status = 'applied'
      if (!version.applied_at) version.applied_at = nowIso()
    }
    const perRuntime = (op.result?.per_runtime as Array<Record<string, unknown>> | undefined) ?? []
    for (const pr of perRuntime) {
      const rt = runtimes.find((r) => r.id === pr.runtime_id)
      pr.version_no = rt?.applied_version_id ? version?.version_no ?? null : null
    }
  } else if (['restart', 'start', 'upgrade', 'recreate', 'rollback'].includes(type)) {
    const rt = runtimes.find((r) => r.id === op.runtime_id)
    if (rt) {
      rt.status = 'online'
      rt.last_seen_at = nowIso()
      rt.in_flight_tasks = 0
      if (type === 'upgrade' && typeof params.image_version === 'string')
        rt.runtime_version = params.image_version
      rt.updated_at = nowIso()
    }
  } else if (type === 'stop') {
    const rt = runtimes.find((r) => r.id === op.runtime_id)
    if (rt) {
      rt.status = 'offline'
      rt.in_flight_tasks = 0
      rt.updated_at = nowIso()
    }
  }
  params._side_effects_done = true
}

/** 发布目标镜像 publish_version()：模板 scope 命中的 Runtime，且排除已有更高层级
 * 已发布模板的 Runtime（三级继承优先级：低层发布不覆盖高层 desired）。 */
export function publishTargets(v: ConfigVersion): string[] {
  const tpl = configTemplates.find((t) => t.id === v.template_id)
  if (!tpl) return []
  const rank: Record<string, number> = { global: 0, runtime_group: 1, runtime: 2 }
  const publishRank = rank[tpl.scope_type] ?? 0
  const applies = (r: (typeof runtimes)[number]) =>
    tpl.scope_type === 'runtime'
      ? r.id === tpl.scope_id
      : tpl.scope_type === 'runtime_group'
        ? (r.group_ids ?? []).includes(tpl.scope_id)
        : true
  const highestRank = (runtimeId: string): number => {
    const rt = runtimes.find((r) => r.id === runtimeId)
    let top = 0
    const hasPublished = (t: (typeof configTemplates)[number]) =>
      configVersions.some((x) => x.template_id === t.id && x.status === 'published')
    if (configTemplates.some((t) => t.scope_type === 'global' && hasPublished(t))) top = 0
    for (const gid of rt?.group_ids ?? []) {
      if (configTemplates.some((t) => t.scope_type === 'runtime_group' && t.scope_id === gid && hasPublished(t))) top = Math.max(top, 1)
    }
    if (configTemplates.some((t) => t.scope_type === 'runtime' && t.scope_id === runtimeId && hasPublished(t))) top = 2
    return top
  }
  return runtimes.filter((r) => applies(r) && highestRank(r.id) <= publishRank).map((r) => r.id)
}

/**
 * v1.3 B3：发布下发口径（镜像后端 config_service.publish_delivery @bd6bc94）。
 * 逐台判定（R1 MINOR-4）：目标 Runtime 被活跃灰度圈定（members ∩ targets）且不在
 * 「试点+已结算批次」已确认下发面 → 待灰度批次下发；绝不按版本级查活跃灰度
 * （别组灰度不得误标本组直发）。已确认面=试点+非 running 批次的 dispatched/runtime_ids
 * （mock advance 不落批次，已确认面即试点；终态集补集 ↔ 后端 ACTIVE_CANARY_STATUSES）。
 * 四分支文案与后端逐字同源：direct / canary 无直发 / canary 混合。
 */
function mockPublishDelivery(targets: string[]): {
  distribution_mode: 'direct' | 'canary'
  affected_summary: string
  confirmed_runtime_count: number
  pending_runtime_count: number
} {
  const written = [...new Set(targets)]
  const targetSet = new Set(written)
  const pending = new Set<string>()
  const canaryConfirmed = new Set<string>()
  for (const c of canaries) {
    if (MOCK_CANARY_TERMINAL_STATUSES.includes(c.status)) continue
    const members = new Set((c.members ?? []).filter((id) => targetSet.has(id)))
    if (members.size === 0) continue // 逐台判定：该灰度不圈定任何目标 → 不影响本次发布
    const allowed = new Set<string>()
    if (c.pilot_runtime_id) allowed.add(c.pilot_runtime_id)
    for (const raw of c.batches ?? []) {
      const b = raw as { status?: string; dispatched_runtime_ids?: string[]; runtime_ids?: string[] }
      if (b.status === 'running') continue // 在途批次尚未确认下发
      for (const rid of b.dispatched_runtime_ids ?? b.runtime_ids ?? []) allowed.add(rid)
    }
    for (const id of members) {
      if (allowed.has(id)) canaryConfirmed.add(id)
      else pending.add(id)
    }
  }
  const approved = written.filter((id) => !pending.has(id)).length
  if (pending.size === 0) {
    return {
      distribution_mode: 'direct',
      affected_summary: `发布成功，影响 ${approved} 个 Runtime`,
      confirmed_runtime_count: approved,
      pending_runtime_count: 0,
    }
  }
  const direct = written.filter((id) => !pending.has(id) && !canaryConfirmed.has(id)).length
  const tail = `其余 ${pending.size} 个待灰度批次下发（不是未生效，是等灰度推进）`
  const head = direct === 0
    ? `发布成功，该配置走灰度下发：已确认下发 ${canaryConfirmed.size} 个 Runtime，`
    : `发布成功，影响 ${approved} 个 Runtime（直发 ${direct} 个 / 灰度已确认 ${canaryConfirmed.size} 个）；`
  return {
    distribution_mode: 'canary',
    affected_summary: head + tail,
    confirmed_runtime_count: approved,
    pending_runtime_count: pending.size,
  }
}

export const configHandlers = [
  // --- 模板 -----------------------------------------------------------------
  http.get(`${API}/config-templates`, guarded('configs:read', async ({ requestId }, { request }) => {
    const url = new URL(request.url)
    const scopeType = url.searchParams.get('scope_type')
    const page = paginate(configTemplates, url, {
      filter: (t) => !scopeType || t.scope_type === scopeType,
      sortFields: { name: (t) => t.name },
      defaultSort: 'name',
    })
    return okPage(page, requestId)
  })),
  // DEF-017：模板 CRUD 全量镜像（GET/PATCH/DELETE 后端已补齐，不再是缺口）
  http.post(`${API}/config-templates`, guarded('configs:write', async (ctx, { request }) => {
    const body = (await request.json()) as Record<string, unknown>
    const fields = templateCreateFields(body)
    if (fields.length) return pydanticFail(fields)
    const scopeType = (body.scope_type ?? 'global') as ScopeType
    const scopeId = (body.scope_id ?? '') as string
    if (!scopeWriteAllowed(ctx.user, scopeType, scopeId)) return scopeForbidden(scopeType, scopeId)
    if (scopeType !== 'global' && !scopeId) return fail(400, 'INVALID_SCOPE', '非全局模板必须指定 scope_id')
    const dup = assertNameScopeFree(body.name as string, scopeType, scopeId)
    if (dup) return dup
    const tpl = {
      id: nextId('tpl'),
      name: body.name as string,
      scope_type: scopeType,
      scope_id: scopeId,
      schema_version: '1.0',
      // MAJOR-1：落库前归一（镜像 config_service.create_template :355），落库恒 int
      body: normalizeWriteBody(body.body as ConfigBody),
      created_by: ctx.user.id,
      created_at: nowIso(),
      updated_at: nowIso(),
    }
    configTemplates.unshift(tpl)
    auditSuccess(ctx, 'config.template.create', 'config_template', tpl.id, {
      name: tpl.name, scope_type: tpl.scope_type, scope_id: tpl.scope_id,
    }, tpl.name)
    return ok(tpl, ctx.requestId, { status: 201 })
  })),
  http.get(`${API}/config-templates/:id`, guarded('configs:read', async (ctx, { params }) => {
    const tpl = configTemplates.find((t) => t.id === params.id)
    if (!tpl) return fail(404, 'TEMPLATE_NOT_FOUND', '配置模板不存在')
    if (!scopeWriteAllowed(ctx.user, tpl.scope_type as ScopeType, tpl.scope_id))
      return fail(403, 'FORBIDDEN', '权限不足：需要 configs:read')
    return ok(tpl, ctx.requestId)
  })),
  http.patch(`${API}/config-templates/:id`, guarded('configs:write', async (ctx, { params, request }) => {
    const tpl = configTemplates.find((t) => t.id === params.id)
    if (!tpl) return fail(404, 'TEMPLATE_NOT_FOUND', '配置模板不存在')
    if (!scopeWriteAllowed(ctx.user, tpl.scope_type as ScopeType, tpl.scope_id))
      return scopeForbidden(tpl.scope_type as ScopeType, tpl.scope_id)
    const body = (await request.json()) as Record<string, unknown>
    const fields: Array<{ loc: string[]; type: string; msg: string }> = []
    if (body.name !== undefined && body.name !== null) {
      if (typeof body.name !== 'string') fields.push({ loc: ['body', 'name'], type: 'string_type', msg: 'Input should be a valid string' })
      else if (body.name.length < 1) fields.push({ loc: ['body', 'name'], type: 'string_too_short', msg: 'String should have at least 1 character' })
      else if (body.name.length > 128) fields.push({ loc: ['body', 'name'], type: 'string_too_long', msg: 'String should have at most 128 characters' })
    }
    if (body.scope_type !== undefined && body.scope_type !== null && !SCOPE_TYPES.includes(body.scope_type as ScopeType))
      fields.push({ loc: ['body', 'scope_type'], type: 'literal_error', msg: "Input should be 'global', 'runtime_group' or 'runtime'" })
    if (body.scope_id !== undefined && body.scope_id !== null) {
      if (typeof body.scope_id !== 'string') fields.push({ loc: ['body', 'scope_id'], type: 'string_type', msg: 'Input should be a valid string' })
      else if (body.scope_id.length > 64) fields.push({ loc: ['body', 'scope_id'], type: 'string_too_long', msg: 'String should have at most 64 characters' })
    }
    if (body.body !== undefined && body.body !== null && (typeof body.body !== 'object' || Array.isArray(body.body)))
      fields.push({ loc: ['body', 'body'], type: 'dict_type', msg: 'Input should be a valid dictionary' })
    if (fields.length) return pydanticFail(fields)
    const name = body.name === undefined || body.name === null ? null : (body.name as string)
    const scopeType = body.scope_type === undefined || body.scope_type === null ? null : (body.scope_type as ScopeType)
    const scopeId = body.scope_id === undefined || body.scope_id === null ? null : (body.scope_id as string)
    const newBody = body.body === undefined || body.body === null ? null : (body.body as ConfigBody)
    if (name === null && scopeType === null && scopeId === null && newBody === null)
      return fail(400, 'EMPTY_PATCH', 'PATCH 至少要包含 name / scope_type / scope_id / body 之一')
    const targetType = scopeType ?? (tpl.scope_type as ScopeType)
    const targetId = scopeId ?? tpl.scope_id
    if (!scopeWriteAllowed(ctx.user, targetType, targetId)) return scopeForbidden(targetType, targetId)
    const newName = name ?? tpl.name
    const newScopeType = scopeType ?? (tpl.scope_type as ScopeType)
    let newScopeId = scopeId ?? tpl.scope_id
    if (newScopeType === 'global') {
      if (scopeId !== null && scopeId.trim()) return fail(400, 'INVALID_SCOPE', '全局模板的 scope_id 必须为空')
      newScopeId = ''
    } else if (!newScopeId.trim()) {
      return fail(400, 'INVALID_SCOPE', '非全局模板必须指定 scope_id')
    }
    const scopeChanged = newScopeType !== tpl.scope_type || newScopeId !== tpl.scope_id
    if (scopeChanged) {
      const published = templateVersions(tpl.id).filter((v) => v.status === 'published')
      if (published.length) {
        return fail(409, 'TEMPLATE_SCOPE_LOCKED', '模板已有已发布版本，不能改作用域；请新建目标作用域的模板并发布新版本', {
          template_id: tpl.id,
          current_scope: { scope_type: tpl.scope_type, scope_id: tpl.scope_id },
          requested_scope: { scope_type: newScopeType, scope_id: newScopeId },
          published_versions: published.map((v) => ({ version_id: v.id, version_no: v.version_no, status: v.status })),
          published_versions_count: published.length,
        })
      }
    }
    if (newName !== tpl.name || scopeChanged) {
      const dup = assertNameScopeFree(newName, newScopeType, newScopeId, tpl.id)
      if (dup) return dup
    }
    const before = { name: tpl.name, scope_type: tpl.scope_type, scope_id: tpl.scope_id }
    const changed: string[] = []
    if (newName !== tpl.name) { tpl.name = newName; changed.push('name') }
    if (scopeChanged) { tpl.scope_type = newScopeType; tpl.scope_id = newScopeId; changed.push('scope') }
    // MAJOR-1：归一后再比对/落库（镜像 config_service.update_template :421），落库恒 int
    const normalizedNewBody = newBody === null ? null : normalizeWriteBody(newBody)
    if (normalizedNewBody !== null && canonicalJsonString(normalizedNewBody) !== canonicalJsonString(tpl.body)) {
      tpl.body = normalizedNewBody
      tpl.schema_version = '1.0'
      changed.push('body')
    }
    if (changed.length) {
      tpl.updated_at = nowIso()
      auditSuccess(ctx, 'config.template.update', 'config_template', tpl.id, {
        before, after: { name: tpl.name, scope_type: tpl.scope_type, scope_id: tpl.scope_id }, changed_fields: changed,
      }, tpl.name)
    }
    return ok(tpl, ctx.requestId)
  })),
  http.delete(`${API}/config-templates/:id`, guarded('configs:write', async (ctx, { params }) => {
    const idx = configTemplates.findIndex((t) => t.id === params.id)
    if (idx < 0) return fail(404, 'TEMPLATE_NOT_FOUND', '配置模板不存在')
    const tpl = configTemplates[idx]
    if (!scopeWriteAllowed(ctx.user, tpl.scope_type as ScopeType, tpl.scope_id))
      return scopeForbidden(tpl.scope_type as ScopeType, tpl.scope_id)
    const versions = templateVersions(tpl.id)
    if (versions.length) {
      // R2 MINOR-1：message/guidance 逐字镜像后端 bd6bc94 delete_template（v1.3 退役→删除→删尽后删模板路径）
      return fail(409, 'TEMPLATE_IN_USE', '模板仍被配置版本引用，不能删除：先把可退役的版本退役（POST /config-versions/{id}/retire），再删除这些版本（DELETE /config-versions/{id}），版本删尽后即可删除本模板', {
        template_id: tpl.id,
        versions: versions.map((v) => ({ version_id: v.id, version_no: v.version_no, status: v.status })),
        versions_count: versions.length,
        guidance: '先退役可退役的版本（POST /config-versions/{id}/retire），再逐个删除（DELETE /config-versions/{id}），版本删尽后即可删除模板',
      })
    }
    configTemplates.splice(idx, 1)
    auditSuccess(ctx, 'config.template.delete', 'config_template', tpl.id, {
      before: { name: tpl.name, scope_type: tpl.scope_type, scope_id: tpl.scope_id },
    }, tpl.name)
    return new Response(null, { status: 204 })
  })),

  // --- 版本（GET 单条为后端缺口；列表/创建/PATCH/DELETE/validate/publish/diff 真实） ---
  http.get(`${API}/config-versions`, guarded('configs:read', async ({ requestId }, { request }) => {
    const url = new URL(request.url)
    const templateId = url.searchParams.get('template_id')
    const status = url.searchParams.get('status')
    const page = paginate(configVersions.map(versionOut), url, {
      filter: (v) => (!templateId || v.template_id === templateId) && (!status || v.status === status),
      sortFields: { version_no: (v) => v.version_no, created_at: (v) => v.created_at },
      defaultSort: 'created_at',
    })
    return okPage(page, requestId)
  })),
  http.post(`${API}/config-versions`, guarded('configs:write', async (ctx, { request }) => {
    const raw = (await request.json()) as Record<string, unknown>
    // pydantic ConfigVersionCreate：template_id 1..64 / body dict / change_summary ≤500 默认 ''
    const fields: Array<{ loc: string[]; type: string; msg: string }> = []
    if (raw.template_id === undefined || raw.template_id === null) fields.push({ loc: ['body', 'template_id'], type: 'missing', msg: 'Field required' })
    else if (typeof raw.template_id !== 'string') fields.push({ loc: ['body', 'template_id'], type: 'string_type', msg: 'Input should be a valid string' })
    else if (raw.template_id.length < 1) fields.push({ loc: ['body', 'template_id'], type: 'string_too_short', msg: 'String should have at least 1 character' })
    else if (raw.template_id.length > 64) fields.push({ loc: ['body', 'template_id'], type: 'string_too_long', msg: 'String should have at most 64 characters' })
    if (raw.body === undefined || raw.body === null) fields.push({ loc: ['body', 'body'], type: 'missing', msg: 'Field required' })
    else if (typeof raw.body !== 'object' || Array.isArray(raw.body)) fields.push({ loc: ['body', 'body'], type: 'dict_type', msg: 'Input should be a valid dictionary' })
    if (raw.change_summary !== undefined && raw.change_summary !== null) {
      if (typeof raw.change_summary !== 'string') fields.push({ loc: ['body', 'change_summary'], type: 'string_type', msg: 'Input should be a valid string' })
      else if (raw.change_summary.length > 500) fields.push({ loc: ['body', 'change_summary'], type: 'string_too_long', msg: 'String should have at most 500 characters' })
    }
    if (fields.length) return pydanticFail(fields)
    const body = raw as unknown as CreateConfigVersionRequest
    const tpl = configTemplates.find((t) => t.id === body.template_id)
    if (!tpl) return fail(404, 'TEMPLATE_NOT_FOUND', '配置模板不存在')
    // 真实 create_version 不做 body schema 校验（校验在 :validate 显式触发）
    const versionNo = configVersions.filter((v) => v.template_id === tpl.id).reduce((m, v) => Math.max(m, v.version_no), 0) + 1
    // MAJOR-1：落库前归一（镜像 config_service.create_version :571），sha 按归一后口径
    const writeBody = normalizeWriteBody(body.body)
    const bodySha = await sha256Hex(canonicalJsonString(writeBody))
    const version: ConfigVersion = {
      id: nextId('cv'),
      template_id: tpl.id,
      version_no: versionNo,
      status: 'draft',
      apply_status: '',
      schema_version: '1.0',
      body: writeBody,
      body_sha256: bodySha,
      change_summary: (body.change_summary ?? '').slice(0, 500),
      created_by: ctx.user.id,
      created_at: nowIso(),
      published_at: null,
      applied_at: null,
      rolled_back_at: null,
      etag: bodySha,
    }
    configVersions.unshift(version)
    auditSuccess(ctx, 'config.version.create', 'config_version', version.id, { version_no: versionNo }, tpl.name)
    return ok(versionOut(version), ctx.requestId, { status: 201 })
  })),
  http.patch(`${API}/config-versions/:id`, guarded('configs:write', async (ctx, { request, params }) => {
    const v = configVersions.find((x) => x.id === params.id)
    if (!v) return fail(404, 'VERSION_NOT_FOUND', '配置版本不存在')
    if (v.status !== 'draft') return fail(409, 'VERSION_STATE_INVALID', `当前状态 ${v.status} 不可编辑；请新建版本`)
    const ifMatchRaw = request.headers.get('If-Match')
    if (!ifMatchRaw || !ifMatchRaw.trim())
      return fail(428, 'PRECONDITION_REQUIRED', '编辑配置草稿必须携带 If-Match（上一版 etag）', { etag: v.body_sha256 })
    const expected = ifMatchRaw.trim().replace(/^"|"$/g, '')
    if (expected !== '*' && expected !== v.body_sha256)
      return fail(409, 'ETAG_MISMATCH', '配置草稿已被其他编辑者修改，请重新拉取后再提交', { current_etag: v.body_sha256, if_match: expected })
    const raw = (await request.json()) as Record<string, unknown>
    const body = raw as PatchConfigVersionRequest
    if ((body.body === undefined || body.body === null) && (body.change_summary === undefined || body.change_summary === null))
      return fail(400, 'EMPTY_PATCH', 'PATCH 至少要包含 body 或 change_summary 之一')
    if (body.body !== undefined && body.body !== null) {
      if (typeof body.body !== 'object' || Array.isArray(body.body)) return fail(400, 'INVALID_BODY', 'body 必须是对象')
      // MAJOR-1：落库前归一（镜像 config_service.update_version :701），sha/etag 按归一后口径
      const writeBody = normalizeWriteBody(body.body as ConfigBody)
      v.body = writeBody
      v.body_sha256 = await sha256Hex(canonicalJsonString(writeBody))
      v.schema_version = '1.0'
      v.etag = v.body_sha256
    }
    if (body.change_summary !== undefined && body.change_summary !== null) v.change_summary = body.change_summary.slice(0, 500)
    auditSuccess(ctx, 'config.version.update', 'config_version', v.id, { after_sha256: v.body_sha256 })
    return ok(versionOut(v), ctx.requestId)
  })),
  // 版本差异 GET /config-versions/diff?left=&right=（DiffOut）
  http.get(`${API}/config-versions/diff`, guarded('configs:read', async ({ requestId }, { request }) => {
    const url = new URL(request.url)
    const left = url.searchParams.get('left') ?? ''
    const right = url.searchParams.get('right') ?? ''
    const lv = configVersions.find((v) => v.id === left)
    const rv = configVersions.find((v) => v.id === right)
    const diff: RuntimeConfigDiff = {
      left,
      right,
      changes: flatDiffChanges(lv?.body ?? {}, rv?.body ?? {}),
    }
    return ok(diff, requestId)
  })),
  // D10：删除可删态版本（draft/validated/retired）→ 204；受保护 → 409 VERSION_DELETE_PROTECTED + 逐条指引。
  // 权限/scope 口径同模板删除（configs:write + 模板所在 scope）；审计 before=版本摘要、after=显式「已不存在」（SEC-005）。
  http.delete(`${API}/config-versions/:id`, guarded('configs:write', async (ctx, { params }) => {
    const idx = configVersions.findIndex((v) => v.id === params.id)
    if (idx < 0) return fail(404, 'VERSION_NOT_FOUND', '配置版本不存在')
    const v = configVersions[idx]
    const tpl = configTemplates.find((t) => t.id === v.template_id)
    if (!tpl) return fail(404, 'TEMPLATE_NOT_FOUND', '配置模板不存在')
    if (!scopeWriteAllowed(ctx.user, tpl.scope_type as ScopeType, tpl.scope_id))
      return scopeForbidden(tpl.scope_type as ScopeType, tpl.scope_id)
    const blockers = versionDeleteBlockers(v)
    if (blockers.length) {
      return fail(409, 'VERSION_DELETE_PROTECTED', `配置版本 v${v.version_no} 不能删除：${blockers[0].message}`, {
        version_id: v.id,
        template_id: v.template_id,
        version_no: v.version_no,
        status: versionLifecycle(v),
        blockers,
        guidance: blockers.map((b) => b.guidance),
      })
    }
    // v1.3 方案甲：历史灰度 FK ON DELETE SET NULL —— config_version_id 置 null，config_version_no 快照保留（审计可追溯）
    for (const c of canaries) {
      if (c.config_version_id === v.id) c.config_version_id = null
    }
    const before = {
      version_id: v.id, template_id: v.template_id, version_no: v.version_no,
      status: versionLifecycle(v), apply_status: v.apply_status ?? '', body_sha256: v.body_sha256,
    }
    configVersions.splice(idx, 1)
    auditSuccess(ctx, 'config.version.delete', 'config_version', v.id, {
      before,
      after: { exists: false, note: '版本已删除，不再存在（SEC-005 显式快照）' },
    }, `v${v.version_no}`)
    return new Response(null, { status: 204 })
  })),
  // v1.3：退役版本（published/applying/applied/failed/rolled_back → retired）；守卫/文案镜像后端 retire_version
  http.post(`${API}/config-versions/:id/retire`, guarded('configs:write', async (ctx, { params }) => {
    const v = configVersions.find((x) => x.id === params.id)
    if (!v) return fail(404, 'VERSION_NOT_FOUND', '配置版本不存在')
    const tpl = configTemplates.find((t) => t.id === v.template_id)
    if (!tpl) return fail(404, 'TEMPLATE_NOT_FOUND', '配置模板不存在')
    if (!scopeWriteAllowed(ctx.user, tpl.scope_type as ScopeType, tpl.scope_id))
      return scopeForbidden(tpl.scope_type as ScopeType, tpl.scope_id)
    if (!MOCK_RETIRABLE_STATUSES.includes(v.status)) {
      const extra = v.status === 'draft' || v.status === 'validated' ? '（只有已进入发布链的版本需要退役；草稿请直接删除）' : ''
      return fail(409, 'VERSION_STATE_INVALID', `配置版本状态不允许 ${v.status} → retired${extra}`, {
        version_id: v.id, status: v.status, target: 'retired',
      })
    }
    const blockers = versionRetireBlockers(v)
    if (blockers.length) {
      return fail(409, 'VERSION_RETIRE_PROTECTED', `配置版本 v${v.version_no} 不能退役：${blockers[0].message}`, {
        version_id: v.id, template_id: v.template_id, version_no: v.version_no,
        status: versionLifecycle(v), blockers, guidance: blockers.map((b) => b.guidance),
      })
    }
    const beforeStatus = v.status
    v.status = 'retired'
    v.apply_status = 'pending'
    auditSuccess(ctx, 'config.version.retire', 'config_version', v.id, {
      before: { status: beforeStatus }, after: { status: 'retired' },
    }, `v${v.version_no}`)
    return ok(versionOut(v), ctx.requestId)
  })),
  http.post(`${API}/config-versions/:id/validate`, guarded('configs:write', async (ctx, { params }) => {
    const v = configVersions.find((x) => x.id === params.id)
    if (!v) return fail(404, 'VERSION_NOT_FOUND', '配置版本不存在')
    if (v.status !== 'draft' && v.status !== 'validated')
      return fail(409, 'VERSION_STATE_INVALID', `当前状态 ${v.status} 不可校验`)
    const outcome = validateConfigBody(v.body, true)
    const errors = [...outcome.errors]
    // t_e8b3677c：schema 无错时做 profile 内联同源预检（镜像 validate_version →
    // profile_prompt_preview），把「profile 不存在 / 无已发布制品 / 超 65536」
    // 在发布前暴露成 `profile: …` 校验错误
    const issues: NonNullable<ValidateResult['issues']> = []
    // R6-P3-3：镜像 validate_version —— runner 预算越界 errors + issues 双写
    // （先于 profile 预检；与发布门禁同码 MODE_CEILING_EXCEEDED，事实源 MODE_LIMITS）
    for (const i of modeCeilingIssues(v.body)) {
      errors.push(i.message)
      issues.push({ code: i.code, message: i.message, details: { mode: i.mode, field: i.field, value: i.value, limit: i.limit } })
    }
    if (errors.length === 0) {
      const preview = await profilePromptPreview(v.body, { profiles, artifacts, sha256: sha256Hex, skillBindings, skills: mockSkills, skillVersions })
      if (preview.error) {
        errors.push(`profile: ${preview.error}`)
        // MINOR-2：保留与发布期同一 code，errors + issues 双写
        if (preview.issue) issues.push(preview.issue)
      }
    }
    const valid = errors.length === 0
    if (valid) v.status = 'validated'
    auditSuccess(ctx, 'config.version.validate', 'config_version', v.id, { valid })
    const result: ValidateResult = { valid, errors, issues }
    return ok(result, ctx.requestId)
  })),
  http.post(`${API}/config-versions/:id/publish`, guarded('configs:publish', async (ctx, { request, params }) => {
    const v = configVersions.find((x) => x.id === params.id)
    if (!v) return fail(404, 'VERSION_NOT_FOUND', '配置版本不存在')
    const tpl = configTemplates.find((t) => t.id === v.template_id)
    if (!tpl) return fail(404, 'TEMPLATE_NOT_FOUND', '配置模板不存在')
    // 发布授权必须覆盖模板 scope（global → 全局；否则精确 scope 匹配，global grant 兜底）
    const grants = ctx.user.grants ?? []
    const scopeOk = grants.length === 0
      || grants.some((g) => g.scope_type === 'global')
      || grants.some((g) => g.scope_type === tpl.scope_type && g.scope_id === tpl.scope_id)
    if (!scopeOk)
      return fail(403, 'FORBIDDEN', `缺少权限 configs:publish 或超出资源范围 [('${tpl.scope_type}', '${tpl.scope_id}')]`)
    if (v.status !== 'validated') return fail(409, 'VERSION_NOT_VALIDATED', '只有已验证版本可以发布')
    // R6-P3-3 第二道门：镜像 publish_version —— 存量 validated 版本可能带越界预算通过旧校验，
    // 发布前再判一次，且在任何写操作之前拒绝（details.issues 与后端同形）
    const ceilingIssues = modeCeilingIssues(v.body)
    if (ceilingIssues.length > 0) {
      return fail(409, 'MODE_CEILING_EXCEEDED', ceilingIssues[0].message, {
        version_id: v.id,
        issues: ceilingIssues.map((i) => ({
          code: i.code,
          message: i.message,
          details: { mode: i.mode, field: i.field, value: i.value, limit: i.limit },
        })),
      })
    }
    // W2-6：发布请求体 ConfigVersionPublish | null（acknowledge_privileged_skills 默认 false）
    let acknowledge = false
    const rawPublishBody = await request.text()
    if (rawPublishBody.trim()) {
      try {
        const parsed = JSON.parse(rawPublishBody) as { acknowledge_privileged_skills?: unknown } | null
        acknowledge = parsed?.acknowledge_privileged_skills === true
      } catch {
        return fail(400, 'VALIDATION_ERROR', '请求体不是合法 JSON')
      }
    }
    // t_e8b3677c：发布期把 body.profile 引用内联成已发布 SOUL/AGENTS/Skills（manifest 记
    // kind/path/version/sha256）写回版本 body；内联落在版本快照里 → 回滚配置即回滚 Profile。
    // 镜像 publish_version：错误码/文案逐字（404 PROFILE_NOT_FOUND / 400 手写/无制品/超长 /
    // 409 sha 不符）；内联后 body 重新过 schema，sha256/etag 同步刷新
    // W2-6（D3）：技能段只从绑定解析；legacy SKILL 残留 → 409 SKILL_LEGACY_BACKFILL_REQUIRED
    const inlineRes = await inlineProfileForPublish(v.body, { profiles, artifacts, sha256: sha256Hex, skillBindings, skills: mockSkills, skillVersions })
    if (inlineRes.error)
      return fail(inlineRes.error.status, inlineRes.error.code, inlineRes.error.message, inlineRes.error.details)
    // privileged ack 门禁：任何写操作之前拒绝（与灰度门禁同策略）；ack=true 安全重发
    const privilegedSkills = (inlineRes.skills ?? []).filter((s) => s.privileged)
    if (privilegedSkills.length > 0 && !acknowledge) {
      return fail(409, 'SKILL_PRIVILEGED_ACK_REQUIRED',
        '本配置挂载了 privileged 技能（风险级别 privileged 或含脚本），发布前必须显式确认；请带 acknowledge_privileged_skills=true 重新发布',
        {
          version_id: v.id,
          skills: privilegedSkills.map((s) => ({ skill_id: s.skill_id, slug: s.slug, version: s.version, version_id: s.version_id, risk_level: s.risk_level })),
        })
    }
    // MINOR-1（t_5743161e）：归一前置、与 create/update 同源（normalizeWriteBody），
    // **不被 inlined 门控** —— 镜像 config_service.publish :833-834
    // `inlined, _unit_errors = normalize_token_units(inlined)` 无条件执行（存量版本/边缘
    // 写入的字符串单位也不会进线上配置）。仅当「相对落库原 body 值发生变化」（镜像 :836
    // `if inlined != body:`，body=版本落库原值；内联改写 profile 段或归一改写单位都算变化）
    // 才重新过 schema + 写回 + 刷新 sha256/etag；值未变保留原 sha（后端同源）。
    const normalizedInline = normalizeWriteBody(inlineRes.body as ConfigBody)
    if (canonicalJsonString(normalizedInline) !== canonicalJsonString(v.body)) {
      const recheck = validateConfigBody(normalizedInline, true)
      if (!recheck.valid)
        return fail(400, 'CONFIG_INVALID', 'Profile 内联后配置 body 校验失败', { errors: recheck.errors.slice(0, 20) })
      v.body = normalizedInline
      v.body_sha256 = await sha256Hex(canonicalJsonString(v.body))
      v.etag = v.body_sha256
    }
    const targets = publishTargets(v)
    const idem = request.headers.get('Idempotency-Key') ?? uuid()
    const cachedId = configIdempotencyStore.get(idem)
    if (!cachedId) {
      v.status = 'published'
      v.published_at = nowIso()
      // W2-6：技能版本快照冻结（(config_version_id, skill_id) 幂等）+ privileged ack 三列（Console 内部，不上 wire）
      for (const s of inlineRes.skills ?? []) {
        if (!configSkillSnapshots.some((x) => x.config_version_id === v.id && x.skill_id === s.skill_id)) {
          configSkillSnapshots.push({ config_version_id: v.id, skill_id: s.skill_id, skill_version_id: s.version_id })
        }
      }
      if (privilegedSkills.length > 0) {
        configPrivilegedAcks.set(v.id, {
          by: ctx.user.id,
          at: nowIso(),
          sha256: await privilegedAckDigest(privilegedSkills, sha256Hex),
        })
      }
      const op = createConfigOperation(targets, v, 'config_apply', ctx.user.id, { publish: true })
      configIdempotencyStore.set(idem, op.id)
      auditSuccess(ctx, 'config.version.publish', 'config_version', v.id, {
        before: { status: 'validated' }, after: { status: 'published', affected_runtime_ids: targets },
      })
    }
    const result: PublishResult = {
      affected_runtime_ids: targets,
      version: versionOut(v),
      // v1.3 B3：下发口径四字段镜像后端 publish_delivery（逐台判定，非版本级）
      ...mockPublishDelivery(targets),
    }
    return ok(result, ctx.requestId)
  })),

  // --- Runtime 级应用 / 回滚（冒号路径；返回 ConfigApplyOut/ConfigRollbackOut，非 Operation） ---
  http.post(`${API}/runtimes/:id/config\\:apply`, guarded('configs:publish', async (ctx, { request, params }) => {
    const rt = runtimes.find((r) => r.id === params.id)
    if (!rt) return fail(404, 'NOT_FOUND', 'Runtime 不存在')
    if (!hasRuntimeScope(ctx.user, rt)) return fail(403, 'FORBIDDEN', '超出角色资源范围')
    const body = (await request.json()) as ConfigApplyRequest
    // [WIRE] FIX-J-FE P3-3：错误码/文案逐字镜像 apply_config（config_m2.py）——
    // 404 VERSION_NOT_FOUND / 409 VERSION_NOT_APPLICABLE（作用域不符）/
    // 409 VERSION_NOT_PUBLISHED（仅 published 可应用，validated 不行）/ 409 CONFIG_CONFLICT。
    const v = configVersions.find((x) => x.id === body.config_version_id)
    if (!v) return fail(404, 'VERSION_NOT_FOUND', '配置版本不存在')
    const tpl = configTemplates.find((t) => t.id === v.template_id)
    const applies = !!tpl && (
      tpl.scope_type === 'global'
      || (tpl.scope_type === 'runtime' && tpl.scope_id === rt.id)
      || (tpl.scope_type === 'runtime_group' && (rt.group_ids ?? []).includes(tpl.scope_id))
    )
    if (!applies) return fail(409, 'VERSION_NOT_APPLICABLE', '该版本不属于此 Runtime 的配置范围')
    if (v.status !== 'published') return fail(409, 'VERSION_NOT_PUBLISHED', '只能应用已发布版本')
    // R6-BE-fix MINOR-3 镜像：存量越界版本仍可下发，运行期被 clamp() 夹取 ——
    // 不回溯改 body，随响应 warnings + 审计 detail 当场告警（一键纠正走 clamp 脚本）
    const warnings = modeCeilingWarnings(v.body)
    const appliedVersion = configVersions.find((x) => x.id === rt.applied_version_id)
    if (body.if_applied_version != null && (appliedVersion?.version_no ?? null) !== body.if_applied_version)
      return fail(409, 'CONFIG_CONFLICT', `条件不满足：当前 applied version_no=${appliedVersion?.version_no ?? null}，请求 if_applied_version=${body.if_applied_version}`)
    const base = latestPublished(v.template_id)
    const change = base ? classifyConfigChange(base.body, v.body) : { change_type: 'hot_reload' as const, changed_paths: [] }
    const idem = request.headers.get('Idempotency-Key') ?? uuid()
    const cachedId = configIdempotencyStore.get(idem)
    const previous = rt.applied_version_id ?? null
    if (body.dry_run) {
      // [WIRE] dry_run → 200 且 accepted=false（无副作用）；preview 形状镜像 classify_preview：
      // {change_class, changed_paths, reasons, current_sha256, target_sha256, dry_run:true}。
      // 首次下发（无 applied）后端恒判 container_recreate + reasons=['首次下发配置']。
      const firstApply = !appliedVersion
      const changeClass = firstApply ? 'container_recreate' : change.change_type
      const result: ConfigApplyResult = {
        accepted: false, change_class: changeClass, desired_version_id: v.id, desired_version_no: v.version_no,
        dry_run: {
          change_class: changeClass,
          changed_paths: change.changed_paths,
          reasons: firstApply ? ['首次下发配置'] : (change.changed_paths.length ? [`变更 ${change.changed_paths.length} 个字段`] : ['配置无变化']),
          current_sha256: await sha256Hex(canonicalJsonString(buildEffective(rt.id).body)),
          target_sha256: await sha256Hex(canonicalJsonString(v.body)),
          dry_run: true,
        },
        operation_id: null, previous_applied_version_id: previous, replayed: false, runtime_id: rt.id,
        warnings,
      }
      return ok(result, ctx.requestId)
    }
    let opId = cachedId ?? null
    if (!cachedId) {
      const op = createConfigOperation([rt.id], v, 'config_apply', ctx.user.id, { deployment_strategy: body.deployment_strategy })
      configIdempotencyStore.set(idem, op.id)
      opId = op.id
      auditSuccess(ctx, 'config.apply', 'runtime', rt.id, { config_version_id: v.id, operation_id: op.id, mode_ceiling_warnings: warnings }, rt.name)
    }
    const result: ConfigApplyResult = {
      accepted: true, change_class: change.change_type, desired_version_id: v.id, desired_version_no: v.version_no,
      operation_id: opId, previous_applied_version_id: previous, replayed: !!cachedId, runtime_id: rt.id,
      warnings,
    }
    return ok(result, ctx.requestId, { status: 202 })
  })),
  http.post(`${API}/runtimes/:id/config\\:rollback`, guarded('configs:publish', async (ctx, { request, params }) => {
    const rt = runtimes.find((r) => r.id === params.id)
    if (!rt) return fail(404, 'NOT_FOUND', 'Runtime 不存在')
    if (!hasRuntimeScope(ctx.user, rt)) return fail(403, 'FORBIDDEN', '超出角色资源范围')
    const body = (await request.json()) as ConfigRollbackRequest
    if (!body.reason?.trim()) return fail(400, 'VALIDATION_ERROR', '回滚必须填写原因')
    const targetId = body.target_version_id ?? rt.last_good_version_id ?? null
    // [WIRE] 错误码/文案逐字镜像 rollback_runtime（NO_LAST_GOOD/VERSION_NOT_FOUND/VERSION_NOT_PUBLISHED）
    if (!targetId) return fail(409, 'NO_LAST_GOOD', '没有可回滚的 last_good 版本')
    const v = configVersions.find((x) => x.id === targetId)
    if (!v) return fail(404, 'VERSION_NOT_FOUND', '目标版本不存在')
    if (v.status !== 'published') return fail(409, 'VERSION_NOT_PUBLISHED', '回滚目标必须是已发布版本')
    // R6-BE-fix MINOR-3 镜像：回滚目标同样可能是存量越界版本 —— 与 apply 同口径告警
    const warnings = modeCeilingWarnings(v.body)
    const base = latestPublished(v.template_id)
    const change = base ? classifyConfigChange(base.body, v.body) : { change_type: 'hot_reload' as const, changed_paths: [] }
    const idem = request.headers.get('Idempotency-Key') ?? uuid()
    const cachedId = configIdempotencyStore.get(idem)
    let opId = cachedId ?? null
    if (!cachedId) {
      // [WIRE] 镜像 rollback_runtime：当前 desired 版本若无其他 Runtime 仍指向它 → mark_rolled_back
      const currentId = rt.desired_version_id
      if (currentId && currentId !== v.id) {
        const current = configVersions.find((x) => x.id === currentId)
        const remaining = runtimes.some((r) => r.id !== rt.id && r.desired_version_id === currentId)
        if (current && !remaining) {
          current.apply_status = 'rolled_back'
          current.rolled_back_at = nowIso()
        }
      }
      const op = createConfigOperation([rt.id], v, 'config_rollback', ctx.user.id, { reason: body.reason })
      configIdempotencyStore.set(idem, op.id)
      opId = op.id
      auditSuccess(ctx, 'config.rollback', 'runtime', rt.id, { target_version_id: v.id, reason: body.reason, operation_id: op.id, mode_ceiling_warnings: warnings }, rt.name)
    }
    const result: ConfigRollbackResult = {
      accepted: true, change_class: change.change_type, from_version_id: rt.applied_version_id ?? null,
      operation_id: opId, replayed: !!cachedId, runtime_id: rt.id, target_version_id: v.id, target_version_no: v.version_no,
      warnings,
    }
    return ok(result, ctx.requestId, { status: 202 })
  })),

  // --- desired/applied diff（DiffOut）与 effective（EffectiveConfigOut） ----------------
  http.get(`${API}/runtimes/:id/config\\:diff`, guarded('configs:read', async ({ requestId }, { params }) => {
    const rt = runtimes.find((r) => r.id === params.id)
    if (!rt) return fail(404, 'NOT_FOUND', 'Runtime 不存在')
    const applied = configVersions.find((v) => v.id === rt.applied_version_id) ?? null
    // 镜像 config_m2.runtime_config_diff：left/right 无则 'none'；
    // changes = diff_bodies(applied_body, effective_config)（生效 body 含 channels 归属覆盖/剔除）
    const diff: RuntimeConfigDiff = {
      left: applied?.id ?? 'none',
      right: rt.desired_version_id ?? 'none',
      changes: flatDiffChanges(applied?.body ?? {}, runtimeEffective(rt.id).body),
    }
    return ok(diff, requestId)
  })),
  http.get(`${API}/runtimes/:id/config\\:effective`, guarded('configs:read', async ({ requestId }, { params }) => {
    const rt = runtimes.find((r) => r.id === params.id)
    if (!rt) return fail(404, 'NOT_FOUND', 'Runtime 不存在')
    const { body, layers } = runtimeEffective(rt.id)
    // DEF-008 / MAJOR-02：Channel 是资源表里的运行态配置，不是模板字段——
    // 按 Runtime 归属下发（只下发命中项 + 兜底承接者的历史未归属项）；
    // 有登记就覆盖模板残留，没有登记则显式剔除 channels 键（镜像 effective_config_detail）
    const desiredSha = await sha256Hex(canonicalJsonString(body))
    // 镜像后端 effective_config_detail（DEF-001/002）：显式标注解析锚点与 applied 内容
    const appliedVersion = configVersions.find((v) => v.id === rt.applied_version_id) ?? null
    const appliedSha = appliedVersion ? await sha256Hex(canonicalJsonString(appliedVersion.body)) : null
    const effective: EffectiveConfig = {
      runtime_id: rt.id,
      body,
      layers,
      sha256: desiredSha,
      source: 'desired',
      desired_version_id: rt.desired_version_id ?? null,
      applied_version_id: rt.applied_version_id ?? null,
      applied_sha256: appliedSha,
      in_sync: !!rt.applied_version_id
        && rt.applied_version_id === rt.desired_version_id
        && (appliedSha === null || appliedSha === desiredSha),
    }
    return ok(effective, requestId)
  })),
  http.get(`${API}/runtimes/:id/config\\:reconcile`, guarded('configs:read', async ({ requestId }, { params }) => {
    const rt = runtimes.find((r) => r.id === params.id)
    if (!rt) return fail(404, 'NOT_FOUND', 'Runtime 不存在')
    const relatedOps = operations.filter((o) => o.runtime_id === rt.id && (o.operation_type === 'config_apply' || o.operation_type === 'config_rollback'))
    for (const o of relatedOps) advanceOperation(o)
    const active = relatedOps.find((o) => ['queued', 'accepted', 'running'].includes(o.status))
    const failedOp = relatedOps.find((o) => o.status === 'failed')
    const desired = rt.desired_version_id ?? null
    const applied = rt.applied_version_id ?? null
    const hasDrift = !!desired && !!applied && desired !== applied
    const reconcileStatus = active ? 'applying' : hasDrift ? (failedOp ? 'failed' : 'pending') : 'in_sync'
    const reconcile: ConfigReconcile = {
      runtime_id: rt.id,
      desired_version_id: desired,
      applied_version_id: applied,
      last_good_version_id: rt.last_good_version_id ?? null,
      effective_config_sha256: rt.effective_config_sha256 ?? null,
      evaluated_sha256: rt.effective_config_sha256 ?? '',
      desired_manifest: null,
      has_drift: hasDrift,
      reconcile_status: reconcileStatus,
      last_error_code: failedOp?.error_code ?? null,
      last_reconciled_at: rt.last_seen_at ?? null,
    }
    return ok(reconcile, requestId)
  })),
  http.post(`${API}/runtimes/:id/config\\:correct`, guarded('configs:publish', async (ctx, { params }) => {
    const rt = runtimes.find((r) => r.id === params.id)
    if (!rt) return fail(404, 'NOT_FOUND', 'Runtime 不存在')
    auditSuccess(ctx, 'config.correct', 'runtime', rt.id, {}, rt.name)
    return ok({ accepted: true, runtime_id: rt.id }, ctx.requestId, { status: 202 })
  })),

  // --- 配置漂移 / 导出 / 导入（真实端点） ------------------------------------------
  http.get(`${API}/config-drift`, guarded('configs:read', async ({ requestId }, { request }) => {
    const url = new URL(request.url)
    const includeInSync = url.searchParams.get('include_in_sync') === 'true'
    const items = runtimes
      .filter((r) => includeInSync || (r.desired_version_id && r.desired_version_id !== r.applied_version_id))
      .map((r) => ({ runtime_id: r.id, name: r.name, desired_version_id: r.desired_version_id ?? null, applied_version_id: r.applied_version_id ?? null, config_status: r.config_status }))
    return ok({ items, total: items.length }, requestId)
  })),
  http.get(`${API}/config-export`, guarded('configs:read', async ({ requestId }) => {
    // MINOR-2（t_5743161e）：jsonStringifyExact —— 版本 body 可能含 >2^53 精确 BigInt
    // 整数（归一内核中间态），导出 JSON 须为精确整数字面量（镜像后端 json.dumps）。
    return ok({ format: 'json', content: jsonStringifyExact(configVersions, 2) }, requestId)
  })),
  http.post(`${API}/config-import`, guarded('configs:write', async (ctx) => {
    auditSuccess(ctx, 'config.import', 'config_version', 'bulk', {})
    return ok({ imported: true }, ctx.requestId)
  })),
]
