<script setup lang="ts">
/** UI-08 / UI-13 配置版本管理：创建草稿 → JSON 编辑（If-Match）→ 校验 → Compare → 发布 → 灰度（Canary）→ Rollback
 *
 * 契约对齐（B-05 / M-06 / M-04）：
 * - 列表 GET /config-versions 仅 page/page_size/template_id；status 过滤为当前页内存过滤。
 * - ConfigVersionOut lean：无 template_name/scope_name/created_by_name —— 由 template_id 关联模板推导展示。
 * - 创建 ConfigVersionCreate {template_id, body, change_summary}（无 base_version_id；「基于版本」仅本地预填 JSON）。
 * - 校验 ValidationOut {valid, errors:string[]}（无 ok/warnings/change_type；变更类型在 apply 时由后端 change_class 判定，
 *   预览中的分类为前端预估，明确标注）。
 * - 发布 POST /config-versions/{id}/publish 无请求体 → PublishOut {version, affected_runtime_ids}；
 *   目标由模板作用域推导（global/group/runtime），无 :preview 端点 —— 预览用真实 diff + 本地目标推导。
 * - 灰度 POST /runtime-groups/{id}/canary（CanaryCreate，要求版本已 published）→ CanaryOut；
 *   推进 POST /canary/{id}/advance；状态 GET /canary/{id}。
 * - 回滚 POST /runtimes/{id}/config:rollback → ConfigRollbackOut.operation_id → JobProgressPanel。
 * - 后端缺口显式降级：GET/DELETE /config-versions/{id}（单条详情/删除）、:preview。
 *   滚动/立即策略与 dry-run 属 per-runtime config:apply（Runtime 详情页执行）。
 */
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import { configApi } from '@/api/modules/config'
import { runtimesApi } from '@/api/modules/runtimes'
import { ApiError } from '@/api/client'
import { useAsyncData, errorMessage } from '@/composables/useAsyncData'
import { useAuthStore } from '@/stores/auth'
import { formatDateTime } from '@/utils/format'
import { copyText } from '@/utils/clipboard'
import { CONFIG_VERSION_DISPLAY, configVersionDisplay, isPublishedVersion, isDeletableVersion, isRetirableVersion, versionDeleteProtectedHint } from '@/utils/stateMachine'
import { CHANGE_TYPE_LABELS, CHANGE_TYPE_DESCRIPTIONS, classifyConfigChange } from '@/utils/configChange'
import { defaultRuntimeConfig } from '@/utils/configSchema'
import { modeCeilingIssues } from '@/utils/validation'
import PageState from '@/components/PageState.vue'
import StatusTag from '@/components/StatusTag.vue'
import DiffViewer from '@/components/DiffViewer.vue'
import JobProgressPanel from '@/components/JobProgressPanel.vue'
import ConfigBodyEditor from '@/components/ConfigBodyEditor.vue'
import type {
  Canary, ChangeType, ConfigBody, ConfigCeilingWarning, ConfigProfileBlock, ConfigTemplate, ConfigVersion,
  ConfigVersionDeleteBlocker, ConfigVersionDeleteProtectedDetails,
  CreateConfigTemplateRequest, PatchConfigTemplateRequest,
  Page, ProfileManifestEntry, PublishResult, RuntimeConfigDiff, RuntimeInfo, ValidateResult,
} from '@/api/types'

const auth = useAuthStore()
const route = useRoute()
const canEdit = auth.hasPermission('configs:write')
const canValidate = auth.hasPermission('configs:write')
const canPublish = auth.hasPermission('configs:publish')

// --- 列表 -------------------------------------------------------------------
const statusFilter = ref('')
const templateFilter = ref('')
const page = ref(1)
const pageSize = ref(20)
const templates = ref<ConfigTemplate[]>([])
const runtimes = ref<RuntimeInfo[]>([])
const groups = ref<Array<{ id: string; name: string }>>([])

const list = useAsyncData<Page<ConfigVersion>>(
  () => configApi.versions.list({
    page: page.value, page_size: pageSize.value,
    template_id: templateFilter.value || undefined,
  }),
  (p) => p.items.length === 0,
)
/** 后端列表无 status 参数 —— 当前页内存过滤（明示） */
const visibleVersions = computed(() =>
  (list.data.value?.items ?? []).filter((v) => !statusFilter.value || v.status === statusFilter.value),
)
watch([templateFilter], () => { page.value = 1; void list.reload() })

const templateById = computed(() => new Map(templates.value.map((t) => [t.id, t])))
function templateName(v: ConfigVersion): string {
  return templateById.value.get(v.template_id)?.name ?? v.template_id
}

/** D10 UX：版本生命周期态（应用中/已应用）≠ Runtime 实时生效态。
 * 只有被某 Runtime 的 applied_version_id 真正引用的版本才标「生效中」——
 * 让用户在多版本中一眼看出哪个真正在跑（数据源：loadRefs 的 Runtime 列表）。 */
const appliedRuntimeByVersion = computed(() => {
  const m = new Map<string, RuntimeInfo[]>()
  for (const r of runtimes.value) {
    if (!r.applied_version_id) continue
    const arr = m.get(r.applied_version_id) ?? []
    arr.push(r)
    m.set(r.applied_version_id, arr)
  }
  return m
})
const SCOPE_TYPE_LABEL: Record<string, string> = { global: '全局', runtime_group: '分组', runtime: 'Runtime' }
function scopeText(v: ConfigVersion): string {
  const tpl = templateById.value.get(v.template_id)
  if (!tpl) return '—'
  if (tpl.scope_type === 'global') return '全局'
  if (tpl.scope_type === 'runtime_group') {
    return `分组：${groups.value.find((g) => g.id === tpl.scope_id)?.name ?? tpl.scope_id}`
  }
  return `Runtime：${runtimes.value.find((r) => r.id === tpl.scope_id)?.name ?? tpl.scope_id}`
}

/** DEF-017 M-1：模板/参考数据加载中标记 —— 区分「加载中」与「真无模板」，空态引导仅在加载完成后展示 */
const refsLoading = ref(true)
async function loadRefs(): Promise<void> {
  refsLoading.value = true
  try {
    templates.value = (await configApi.templates.list({ page_size: 100 })).items
  } catch { templates.value = [] }
  try {
    runtimes.value = (await runtimesApi.listAll()).filter((r) => r.status !== 'revoked')
  } catch { runtimes.value = [] }
  try {
    groups.value = (await runtimesApi.groups.list()).items
  } catch { groups.value = [] }
  // v1.3 MAJOR-1：全量模板版本引用（模板删除置灰依据）随引用一并加载，
  // 与版本列表当前页/筛选解耦；失败 → null → fail-safe 置灰
  await loadTemplateVersionRefs()
  refsLoading.value = false
}

/** BUG-001：页内「刷新」必须同时重载 Runtime 引用（applied_version_id）——
 * 只 reload 版本列表会让灰度/回滚改变 applied 后的「生效中」徽标滞后（须 F5 才正确）。
 * 版本列表与引用两路并行重载，徽标/作用域文案/回滚与灰度候选即时随服务端收敛。 */
async function refreshAll(): Promise<void> {
  await Promise.all([loadRefs(), list.reload()])
}

// --- DEF-017：作用域预筛（Runtime 详情「去配置」跳转携带 query） ----------------
type TplScope = 'global' | 'runtime_group' | 'runtime'
const scopeFilter = ref<{ scope_type: TplScope; scope_id: string } | null>(null)
const scopeFilterLabel = computed(() => {
  if (!scopeFilter.value) return ''
  const { scope_type, scope_id } = scopeFilter.value
  if (scope_type === 'runtime') return `Runtime：${runtimes.value.find((r) => r.id === scope_id)?.name ?? scope_id}`
  if (scope_type === 'runtime_group') return `Runtime 组：${groups.value.find((g) => g.id === scope_id)?.name ?? scope_id}`
  return '全局'
})
const visibleTemplates = computed(() =>
  scopeFilter.value
    ? templates.value.filter(
        (t) => t.scope_type === scopeFilter.value!.scope_type && t.scope_id === scopeFilter.value!.scope_id,
      )
    : templates.value,
)
function clearScopeFilter(): void {
  scopeFilter.value = null
  templateFilter.value = templates.value[0]?.id ?? ''
}
function tplScopeText(t: ConfigTemplate): string {
  if (t.scope_type === 'global') return '全局'
  if (t.scope_type === 'runtime_group') return `分组：${groups.value.find((g) => g.id === t.scope_id)?.name ?? t.scope_id}`
  return `Runtime：${runtimes.value.find((r) => r.id === t.scope_id)?.name ?? t.scope_id}`
}

// --- DEF-017：模板管理（列表 + 创建/编辑/删除，409 引用保护如实展示） -----------
const tplDialogVisible = ref(false)
const tplEditing = ref<ConfigTemplate | null>(null)
const tplSubmitting = ref(false)
const tplForm = reactive({ name: '', scope_type: 'runtime' as TplScope, scope_id: '', bodyJson: '' })
const tplOriginal = ref({ name: '', scope_type: 'runtime' as TplScope, scope_id: '', bodyJson: '' })

function openTplCreate(): void {
  tplEditing.value = null
  const preset = scopeFilter.value
  tplForm.name = ''
  tplForm.scope_type = preset?.scope_type ?? 'runtime'
  tplForm.scope_id = preset?.scope_id ?? ''
  tplForm.bodyJson = JSON.stringify(defaultRuntimeConfig(), null, 2)
  tplDialogVisible.value = true
}

function openTplEdit(t: ConfigTemplate): void {
  tplEditing.value = t
  const bodyJson = JSON.stringify(t.body ?? {}, null, 2)
  tplForm.name = t.name
  tplForm.scope_type = t.scope_type as TplScope
  tplForm.scope_id = t.scope_id
  tplForm.bodyJson = bodyJson
  tplOriginal.value = { name: t.name, scope_type: t.scope_type as TplScope, scope_id: t.scope_id, bodyJson }
  tplDialogVisible.value = true
}

/** 模板 API 错误统一展示（后端 message 逐字；SCOPE_LOCKED 附已发布清单） */
function showTplApiError(e: unknown, fallback: string): void {
  if (e instanceof ApiError && e.code === 'TEMPLATE_SCOPE_LOCKED') {
    const d = (e.details ?? {}) as { published_versions?: Array<{ version_no: number }> }
    const list = (d.published_versions ?? []).map((v) => `v${v.version_no}`).join('、')
    void ElMessageBox.alert(
      `${e.message}${list ? `\n已发布版本：${list}` : ''}\n如需调整作用域，请在目标作用域新建模板。`,
      '作用域已锁定（409）',
      { type: 'warning', confirmButtonText: '知道了' },
    )
    return
  }
  ElMessage.error(e instanceof ApiError ? e.message || fallback : errorMessage(e))
}

async function submitTpl(): Promise<void> {
  if (!tplForm.name.trim() || tplForm.name.trim().length > 128) {
    ElMessage.warning('请填写模板名称（1~128 字符）')
    return
  }
  if (tplForm.scope_type !== 'global' && !tplForm.scope_id) {
    ElMessage.warning('非全局模板必须选择作用域对象')
    return
  }
  let body: ConfigBody
  try {
    body = JSON.parse(tplForm.bodyJson || '{}') as ConfigBody
  } catch {
    ElMessage.error('模板 body 不是合法 JSON')
    return
  }
  tplSubmitting.value = true
  try {
    if (tplEditing.value) {
      // PATCH 只提交变更字段（镜像后端：全未提交 → 400 EMPTY_PATCH；同值 → 200 空操作）
      const patch: PatchConfigTemplateRequest = {}
      const o = tplOriginal.value
      if (tplForm.name.trim() !== o.name) patch.name = tplForm.name.trim()
      const scopeChanged = tplForm.scope_type !== o.scope_type
        || (tplForm.scope_type !== 'global' && tplForm.scope_id !== o.scope_id)
      if (scopeChanged) {
        patch.scope_type = tplForm.scope_type
        patch.scope_id = tplForm.scope_type === 'global' ? '' : tplForm.scope_id
      }
      if (tplForm.bodyJson !== o.bodyJson) patch.body = body
      if (!Object.keys(patch).length) {
        ElMessage.info('没有变更，未提交')
        tplSubmitting.value = false
        return
      }
      await configApi.templates.update(tplEditing.value.id, patch)
      ElMessage.success('模板已更新')
    } else {
      const req: CreateConfigTemplateRequest = {
        name: tplForm.name.trim(),
        scope_type: tplForm.scope_type,
        scope_id: tplForm.scope_type === 'global' ? '' : tplForm.scope_id,
        body,
      }
      const created = await configApi.templates.create(req)
      ElMessage.success(`模板「${created.name}」已创建，可基于它新建配置版本`)
      templateFilter.value = created.id
    }
    tplDialogVisible.value = false
    await loadRefs()
    await list.reload()
  } catch (e) {
    showTplApiError(e, '模板保存失败')
  } finally {
    tplSubmitting.value = false
  }
}

/** 从模板行直接发起「新建版本」（预填该模板 body） */
async function createFromTpl(t: ConfigTemplate): Promise<void> {
  await openCreate()
  createForm.template_id = t.id
  await loadBaseOptions()
  fillCreateJson()
}

// 删除引用保护（409 TEMPLATE_IN_USE）：如实展示后端 message/guidance + 引用版本清单
// R2 MINOR-1：message/guidance 与后端逐字同源（bd6bc94 delete_template），不再硬编码 v1.2 旧口径
const inUseVisible = ref(false)
const inUseInfo = ref<{ name: string; message: string; guidance: string; versions: Array<{ version_id: string; version_no: number; status: string }> } | null>(null)
/** 后端 details.guidance 缺失时的兜底 —— 逐字镜像 bd6bc94 delete_template details.guidance */
const TEMPLATE_INUSE_GUIDANCE_FALLBACK = '先退役可退役的版本（POST /config-versions/{id}/retire），再逐个删除（DELETE /config-versions/{id}），版本删尽后即可删除模板'

async function removeTpl(t: ConfigTemplate): Promise<void> {
  try {
    await ElMessageBox.confirm(
      `确定删除模板「${t.name}」？被配置版本引用的模板不可删除：先退役可退役的版本，再删除这些版本，版本删尽后即可删除本模板。`,
      '删除模板',
      { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' },
    )
  } catch { return }
  try {
    await configApi.templates.remove(t.id)
    ElMessage.success('模板已删除')
    if (templateFilter.value === t.id) templateFilter.value = ''
    await loadRefs()
    await list.reload()
  } catch (e) {
    if (e instanceof ApiError && e.code === 'TEMPLATE_IN_USE') {
      const d = (e.details ?? {}) as { versions?: Array<{ version_id: string; version_no: number; status: string }>; guidance?: string }
      // R2 MINOR-1：渲染后端返回的 message/guidance（逐字同源），缺失 guidance 才回退内置文案
      inUseInfo.value = { name: t.name, message: e.message, guidance: d.guidance ?? '', versions: d.versions ?? [] }
      inUseVisible.value = true
      return
    }
    showTplApiError(e, '删除失败')
  }
}

// --- D10：版本删除（可删态 draft/validated/retired；受保护态置灰+提示；409 如实展示 blockers/guidance） ---
// 「能不能删」的权威判定在后端 version_delete_blockers：可删态版本仍可能因灰度目标/Runtime 引用被拒删，
// 前端 isDeletableVersion 仅预判按钮可用性，真实拒删原因以后端 409 details 为准。
const versionDeleting = ref(false)
const deleteProtectedVisible = ref(false)
const deleteProtectedInfo = ref<{ version: ConfigVersion; message: string; details: ConfigVersionDeleteProtectedDetails } | null>(null)
/** v1.3 A：退役受保护 409 → blockers/guidance 对话框（与删除保护同源展示口径） */
const retireProtectedVisible = ref(false)
const retireProtectedInfo = ref<{ message: string; details: ConfigVersionDeleteProtectedDetails } | null>(null)
const DELETE_BLOCKER_LABEL: Record<string, string> = {
  VERSION_STATUS_PROTECTED: '版本状态受保护',
  CANARY_ACTIVE: '活跃灰度目标',
  RUNTIME_REFERENCED: 'Runtime 引用',
}

async function removeVersion(v: ConfigVersion): Promise<void> {
  if (versionDeleting.value) return
  try {
    await ElMessageBox.confirm(
      `确定删除配置版本 v${v.version_no}（${templateName(v)}）？仅草稿/已校验/已停用态可删除，删除后不可恢复。`,
      '删除配置版本',
      { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' },
    )
  } catch { return }
  versionDeleting.value = true
  try {
    await configApi.versions.remove(v.id)
    ElMessage.success(`版本 v${v.version_no} 已删除`)
    await reloadVersionData()
  } catch (e) {
    // D10：受保护版本 409 → 结构化展示 blockers + guidance（不吞错、不伪造成功）
    if (e instanceof ApiError && e.code === 'VERSION_DELETE_PROTECTED') {
      deleteProtectedInfo.value = {
        version: v,
        message: e.message,
        details: (e.details ?? {}) as ConfigVersionDeleteProtectedDetails,
      }
      deleteProtectedVisible.value = true
      return
    }
    ElMessage.error(errorMessage(e))
  } finally {
    versionDeleting.value = false
  }
}

// MINOR-3 修复：可退役态判定统一引用 stateMachine.isRetirableVersion（单一事实源，
// 逐字镜像后端 VERSION_LIFECYCLE_TRANSITIONS），不再在视图内维护第二份状态清单。
const retiring = ref(false)

/** v1.3 A：退役版本（published/applying/applied/failed/rolled_back → retired）；退役后可删（D10） */
async function retireVersion(v: ConfigVersion): Promise<void> {
  if (retiring.value) return
  try {
    await ElMessageBox.confirm(
      `确定退役配置版本 v${v.version_no}（${templateName(v)}）？退役后该版本停用、不可再发布，但仍可删除（审计保留）。`,
      '退役配置版本',
      { type: 'warning', confirmButtonText: '退役', cancelButtonText: '取消' },
    )
  } catch { return }
  retiring.value = true
  try {
    await configApi.versions.retire(v.id)
    ElMessage.success(`版本 v${v.version_no} 已退役，现在可以删除`)
    await reloadVersionData()
  } catch (e) {
    // 退役受保护 409 → 逐条 blockers + guidance 对话框（与删除保护同源展示口径）
    if (e instanceof ApiError && e.code === 'VERSION_RETIRE_PROTECTED') {
      retireProtectedInfo.value = {
        message: e.message,
        details: (e.details ?? {}) as ConfigVersionDeleteProtectedDetails,
      }
      retireProtectedVisible.value = true
    } else {
      ElMessage.error(errorMessage(e))
    }
  } finally {
    retiring.value = false
  }
}

/** v1.3 MAJOR-1 修复：模板删除置灰基于「该模板的全量版本引用」，与版本列表的
 * 当前页（page_size=20）/模板筛选/状态筛选完全解耦。列表 API 仅支持
 * page/page_size/template_id —— 分页全量拉取 GET /config-versions（page_size=100，
 * 循环至 total）后按 template_id 本地聚合。null = 未知（加载中/加载失败）→ fail-safe
 * 置灰（宁可误置灰不可误放行；权威判定仍为后端 409 TEMPLATE_IN_USE 兜底）。
 * R2 MINOR-3：loading/error/ready 三态区分 —— 加载中不得误报「加载失败」。 */
const fullVersionRefs = ref<ConfigVersion[] | null>(null)
const templateRefsState = ref<'loading' | 'error' | 'ready'>('loading')
async function loadTemplateVersionRefs(): Promise<void> {
  templateRefsState.value = 'loading'
  try {
    const out: ConfigVersion[] = []
    let pageNo = 1
    for (;;) {
      const res = await configApi.versions.list({ page: pageNo, page_size: 100 })
      out.push(...res.items)
      // pageNo 上限：防御服务端 total 异常增长导致死循环（1000 页 × 100 = 10 万版本）
      if (res.items.length === 0 || out.length >= res.total || pageNo >= 1000) break
      pageNo += 1
    }
    fullVersionRefs.value = out
    templateRefsState.value = 'ready'
  } catch {
    fullVersionRefs.value = null
    templateRefsState.value = 'error'
  }
}
/** 版本写操作后统一刷新：当前页列表 + 全量模板版本引用（模板删除置灰口径不得滞后） */
async function reloadVersionData(): Promise<void> {
  await Promise.all([list.reload(), loadTemplateVersionRefs()])
}
/** 该模板的全量版本引用（不受当前页/筛选限制） */
function templateVersionRefs(templateId: string): ConfigVersion[] {
  return (fullVersionRefs.value ?? []).filter((v) => v.template_id === templateId)
}
/** 全量引用是否已知（加载失败 → 未知 → fail-safe 置灰） */
function templateRefsKnown(): boolean {
  return fullVersionRefs.value !== null
}
/** v1.3 A / MAJOR-1：模板删除保护 tooltip —— 全量版本清单（需求 §A.4「被引用置灰+
 * 版本清单」；镜像后端 409 TEMPLATE_IN_USE 口径）；清单过长展示前 8 条 + 总数；
 * R2 MINOR-1：结论句改 v1.3「退役→删除→删尽后删模板」路径（后端 bd6bc94 同源）；
 * R2 MINOR-3：加载中 → 加载中文案（不误报失败）；加载失败 → fail-safe 文案 */
function templateDeleteProtectedHint(t: ConfigTemplate): string {
  if (!templateRefsKnown()) {
    return templateRefsState.value === 'error'
      ? '版本引用加载失败，为安全起见禁止删除（请刷新重试；权威判定仍为后端 409 TEMPLATE_IN_USE）'
      : '版本引用加载中，为安全起见暂时禁止删除（加载完成后自动更新）'
  }
  const refs = templateVersionRefs(t.id)
  const shown = refs.slice(0, 8).map((v) => `v${v.version_no}（${configVersionDisplay(v.status).label}）`).join('、')
  const more = refs.length > 8 ? ` 等共 ${refs.length} 个版本` : ''
  return `模板「${t.name}」仍被 ${refs.length} 个配置版本引用（${shown}${more}）；先退役可退役的版本，再逐个删除，版本删尽后即可删除本模板`
}

/** v1.3 MINOR-2 修复：退役的已知保护前置置灰 —— Runtime desired/applied/last_good
 * 引用（与后端 _version_runtime_reference_blocker 同源；前端 loadRefs 已持有全量
 * runtimes）。活跃灰度无批量查询端点（仅逐条 GET /canary/{id}）→ 不做前置置灰，
 * 权威判定仍为后端 409 VERSION_RETIRE_PROTECTED 对话框（与 D10 删除保护同一模式）。 */
function retireRuntimeRefs(v: ConfigVersion): RuntimeInfo[] {
  return runtimes.value.filter((r) =>
    r.desired_version_id === v.id || r.applied_version_id === v.id || r.last_good_version_id === v.id)
}
function retireProtectedHint(v: ConfigVersion): string {
  const ids = retireRuntimeRefs(v).map((r) => r.id).join('、')
  return `该版本仍被 Runtime 的 desired/applied/last_good 引用（${ids}）。先把这些 Runtime 切到其他版本（发布/回滚）并确认应用完成，再继续`
}

/** v1.3 B3：发布结果文案消费后端 affected_summary（direct/canary 两分支同源），不再前端自数。
 * INFO-1：兜底改中性「发布成功」—— 旧分支自数 ids 在 canary 场景会误报「影响 N 个 Runtime」
 * （canary 发布仅确认试点，其余待灰度批次下发）；affected_summary 缺失时不做影响面断言。 */
function publishSuccessText(r: PublishResult): string {
  return r.affected_summary || '发布成功'
}

// --- 创建草稿 ----------------------------------------------------------------
const createVisible = ref(false)
const creating = ref(false)
const createForm = reactive({ template_id: '', change_summary: '' })
/** 「基于版本」仅本地预填 JSON（ConfigVersionCreate 无 base_version_id 字段） */
const baseVersionId = ref('')
const baseOptions = ref<ConfigVersion[]>([])
const createJson = ref('')
const createJsonError = ref<string | null>(null)

/** O-3：当前选中的基线版本（options 与模型值同源）——点选后给出「已载入 vN」可见提示 */
const loadedBaseVersion = computed(() =>
  baseOptions.value.find((v) => v.id === baseVersionId.value) ?? null,
)

async function loadBaseOptions(): Promise<void> {
  if (!createForm.template_id) { baseOptions.value = []; return }
  try {
    baseOptions.value = (await configApi.versions.list({ template_id: createForm.template_id, page_size: 100 })).items
  } catch { baseOptions.value = [] }
}

/** O-3：切换模板时清空旧基线选择——旧模板的版本 id 不在新 options 中，
 * 残留会让下拉显示裸 id/空白且预填来源不明（「点选后偶尔不生效」的根因）。 */
async function onCreateTemplateChange(): Promise<void> {
  baseVersionId.value = ''
  await loadBaseOptions()
  fillCreateJson()
}

async function openCreate(): Promise<void> {
  // DEF-017 M-1（MAJOR 修复）：预筛作用域 0 模板时禁止静默回退绑定作用域外模板（如全局 company-default）——
  // 明示提示 + 引导打开模板创建对话框（openTplCreate 已按预筛预选作用域），不打开版本创建对话框。
  if (visibleTemplates.value.length === 0) {
    ElMessage.warning(scopeFilter.value
      ? '该作用域暂无模板，请先创建该作用域的模板，再新建配置版本（已为你打开模板创建，作用域已预选）'
      : '暂无配置模板，请先创建模板，再新建配置版本（已为你打开模板创建）')
    openTplCreate()
    return
  }
  // 仅从当前可见（预筛后）模板集合取值，绝不回退 templates[0]
  createForm.template_id = visibleTemplates.value[0]?.id ?? ''
  createForm.change_summary = ''
  baseVersionId.value = ''
  createJsonError.value = null
  await loadBaseOptions()
  fillCreateJson()
  createVisible.value = true
}

/** DEF-017 M-1：创建对话框模板下拉 options 与模型值同源 —— 始终如实显示当前绑定，
 * 禁止「模型值不在 options 中 → 下拉空白误导」。正常路径绑定必在可见集合内；
 * 若绑定模板不在可见集合（如列表刷新后被移出预筛），补充如实展示并明示作用域外。 */
const createTemplateOptions = computed<ConfigTemplate[]>(() => {
  const visible = visibleTemplates.value
  const bound = createForm.template_id ? templateById.value.get(createForm.template_id) : undefined
  if (bound && !visible.some((t) => t.id === bound.id)) return [...visible, bound]
  return visible
})
function createTplLabel(t: ConfigTemplate): string {
  const scope = SCOPE_TYPE_LABEL[t.scope_type] ?? t.scope_type
  const inVisible = visibleTemplates.value.some((x) => x.id === t.id)
  return `${t.name}（${scope}）${inVisible ? '' : '· 当前预筛作用域外'}`
}

function fillCreateJson(): void {
  const base = baseOptions.value.find((v) => v.id === baseVersionId.value)
  if (base) { createJson.value = JSON.stringify(base.body, null, 2); return }
  const tpl = templateById.value.get(createForm.template_id)
  createJson.value = tpl ? JSON.stringify(tpl.body, null, 2) : ''
}

async function submitCreate(): Promise<void> {
  createJsonError.value = null
  let body: ConfigBody
  try {
    body = JSON.parse(createJson.value) as ConfigBody
  } catch (e) {
    createJsonError.value = `JSON 解析失败：${errorMessage(e)}`
    return
  }
  if (!createForm.template_id || !createForm.change_summary.trim()) {
    ElMessage.warning('请选择模板并填写变更说明')
    return
  }
  // DEF-017 M-1：fail-closed 兜底 —— 预筛生效时禁止提交作用域外模板（防误改全局/他作用域配置）
  const boundTpl = templateById.value.get(createForm.template_id)
  if (scopeFilter.value && boundTpl
    && (boundTpl.scope_type !== scopeFilter.value.scope_type || boundTpl.scope_id !== scopeFilter.value.scope_id)) {
    ElMessage.error('所选模板不属于当前预筛作用域，已阻止创建版本（避免误改其他作用域的配置）；请改选该作用域的模板或清除预筛')
    return
  }
  creating.value = true
  try {
    const created = await configApi.versions.create({
      template_id: createForm.template_id,
      body,
      change_summary: createForm.change_summary.trim(),
    })
    ElMessage.success(`草稿 v${created.version_no} 已创建`)
    createVisible.value = false
    await reloadVersionData()
  } catch (e) {
    ElMessage.error(errorMessage(e))
  } finally {
    creating.value = false
  }
}

// --- JSON 编辑（仅草稿，If-Match=etag/body_sha256） ----------------------------
const editVisible = ref(false)
const editVersion = ref<ConfigVersion | null>(null)
const editJson = ref('')
const editSummary = ref('')
const editJsonError = ref<string | null>(null)
const editSaving = ref(false)

function openEdit(v: ConfigVersion): void {
  editVersion.value = v
  editJson.value = JSON.stringify(v.body, null, 2)
  editSummary.value = v.change_summary
  editJsonError.value = null
  editVisible.value = true
}

async function submitEdit(): Promise<void> {
  if (!editVersion.value) return
  editJsonError.value = null
  let body: ConfigBody
  try {
    body = JSON.parse(editJson.value) as ConfigBody
  } catch (e) {
    editJsonError.value = `JSON 解析失败：${errorMessage(e)}`
    return
  }
  editSaving.value = true
  try {
    await configApi.versions.update(
      editVersion.value.id,
      { body, change_summary: editSummary.value },
      editVersion.value.etag,
    )
    ElMessage.success('草稿已保存')
    editVisible.value = false
    await reloadVersionData()
  } catch (e) {
    if (e instanceof ApiError && (e.code === 'ETAG_MISMATCH' || e.status === 409 || e.status === 428)) {
      ElMessage.error('版本已被他人修改或缺少 If-Match，请刷新后重试')
      await reloadVersionData()
      editVisible.value = false
    } else {
      ElMessage.error(errorMessage(e))
    }
  } finally {
    editSaving.value = false
  }
}

// --- 校验（ValidationOut {valid, errors:string[]}） ----------------------------
const validateVisible = ref(false)
const validateTarget = ref<ConfigVersion | null>(null)
const validateResult = ref<ValidateResult | null>(null)
const validating = ref(false)

async function runValidate(v: ConfigVersion): Promise<void> {
  validateTarget.value = v
  validateResult.value = null
  validateVisible.value = true
  validating.value = true
  try {
    validateResult.value = await configApi.versions.validate(v.id)
    await reloadVersionData()
  } catch (e) {
    ElMessage.error(errorMessage(e))
    validateVisible.value = false
  } finally {
    validating.value = false
  }
}

/** W2-fe-fix M6：校验结果行 —— errors[] 与 issues[] 按同源 message 匹配（含 profile: 前缀形态）；
 * 无结构化 issue 的行不虚构错误码（占位 —）。issues[].code 与发布期 ApiError.code 同源（契约 ValidationIssueOut）。 */
interface ValidateRow { idx: number; message: string; code: string | null; backfill: boolean }
const validateRows = computed<ValidateRow[]>(() => {
  const result = validateResult.value
  if (!result) return []
  const issues = result.issues ?? []
  return result.errors.map((message, i) => {
    const issue = issues.find((x) => x.message === message || message === `profile: ${x.message}`)
    return {
      idx: i + 1,
      message,
      code: issue?.code ?? null,
      backfill: issue?.code === 'SKILL_LEGACY_BACKFILL_REQUIRED',
    }
  })
})

/** W2-fe-fix M6：legacy 回填命令（与 profileInline D3 引导文案同源；脚本 backend scripts/backfill_skill_model.py） */
const BACKFILL_COMMAND = 'python scripts/backfill_skill_model.py'
async function copyBackfillCommand(): Promise<void> {
  // [FIX-FE2] D6：非安全上下文回退 execCommand（HTTP IP 部署可复制）
  if (await copyText(BACKFILL_COMMAND)) {
    ElMessage.success('已复制到剪贴板')
  } else {
    ElMessage.warning('自动复制失败，请手动选择复制')
  }
}

// --- Compare（单条 GET 为后端缺口：从列表数据取 body；diff 走真实端点） ----------
const compareVisible = ref(false)
const compareLeftId = ref('')
const compareRightId = ref('')
const compareDiff = ref<RuntimeConfigDiff | null>(null)
const compareLoading = ref(false)
const compareLeft = computed(() => (list.data.value?.items ?? []).find((v) => v.id === compareLeftId.value) ?? null)
const compareRight = computed(() => (list.data.value?.items ?? []).find((v) => v.id === compareRightId.value) ?? null)

function openCompare(v: ConfigVersion): void {
  const all = list.data.value?.items ?? []
  // BUG-R4-001：基线优先取「已发布版本」（含 applied 等 published 派生生命周期态）
  compareLeftId.value = all.find((x) => isPublishedVersion(x.status) && x.id !== v.id)?.id ?? all.find((x) => x.id !== v.id)?.id ?? ''
  compareRightId.value = v.id
  compareDiff.value = null
  compareVisible.value = true
  void loadCompare()
}

async function loadCompare(): Promise<void> {
  if (!compareLeftId.value || !compareRightId.value || compareLeftId.value === compareRightId.value) return
  compareLoading.value = true
  try {
    compareDiff.value = await configApi.versions.diff(compareLeftId.value, compareRightId.value)
  } catch (e) {
    ElMessage.error(errorMessage(e))
  } finally {
    compareLoading.value = false
  }
}

// --- 发布（UI-13：目标由模板作用域推导 + 真实 diff 预览 + 前端变更分类预估） ------
const publishVisible = ref(false)
const publishVersion = ref<ConfigVersion | null>(null)
/** R6-P3-3：发布前拦截 runner 预算越界（与后端 MODE_CEILING_EXCEEDED 同口径，
 * 镜像 config_service.py::mode_ceiling_issues；后端 validate/publish 越界即拒绝，不静默夹取） */
const publishCeilingIssues = computed(() => modeCeilingIssues(publishVersion.value?.body))
const publishing = ref(false)
const publishResult = ref<PublishResult | null>(null)
const templateVersions = ref<ConfigVersion[]>([])
const realDiff = ref<RuntimeConfigDiff | null>(null)
const diffLoading = ref(false)

const publishTpl = computed(() =>
  publishVersion.value ? templateById.value.get(publishVersion.value.template_id) ?? null : null,
)
/** 发布目标：按模板作用域从真实 Runtime 列表推导（与后端 publish_version 同逻辑） */
const publishTargets = computed<RuntimeInfo[]>(() => {
  const tpl = publishTpl.value
  if (!tpl) return []
  if (tpl.scope_type === 'runtime') return runtimes.value.filter((r) => r.id === tpl.scope_id)
  if (tpl.scope_type === 'runtime_group') return runtimes.value.filter((r) => (r.group_ids ?? []).includes(tpl.scope_id))
  return runtimes.value
})
/** 同模板最新已发布版本（对比基线）——BUG-R4-001：含 applied 等 published 派生生命周期态 */
const baselineVersion = computed(() =>
  templateVersions.value
    .filter((v) => isPublishedVersion(v.status) && v.id !== publishVersion.value?.id)
    .sort((a, b) => b.version_no - a.version_no)[0] ?? null,
)
/** 变更分类为前端预估（后端在 apply 时返回 change_class） */
const changeEstimate = computed(() => {
  if (!publishVersion.value || !baselineVersion.value) return null
  return classifyConfigChange(baselineVersion.value.body as ConfigBody, publishVersion.value.body as ConfigBody)
})
const CHANGE_TYPE_TAG: Record<ChangeType, 'success' | 'warning' | 'danger'> = {
  hot_reload: 'success',
  component_restart: 'warning',
  container_recreate: 'danger',
}

/** t_e8b3677c：发布期内联的 body.profile（PublishOut.version.body 如实返回）——
 * 展示 manifest（kind/path/version/sha256），不虚构字段；后端未返回则不展示 */
const publishedProfile = computed<ConfigProfileBlock | null>(() => {
  const p = publishResult.value?.version.body?.profile
  return p && typeof p === 'object' && !Array.isArray(p) ? p : null
})
const publishedManifest = computed<ProfileManifestEntry[]>(() =>
  (publishedProfile.value?.manifest ?? []).filter(
    (m): m is ProfileManifestEntry =>
      !!m && typeof m === 'object' && typeof m.kind === 'string' && typeof m.path === 'string'
      && typeof m.version === 'number' && typeof m.sha256 === 'string',
  ),
)

async function openPublish(v: ConfigVersion): Promise<void> {
  publishVersion.value = v
  publishResult.value = null
  realDiff.value = null
  publishVisible.value = true
  try {
    templateVersions.value = (await configApi.versions.list({ template_id: v.template_id, page_size: 100 })).items
  } catch { templateVersions.value = [] }
  const baseline = baselineVersion.value
  if (baseline) {
    diffLoading.value = true
    try {
      realDiff.value = await configApi.versions.diff(baseline.id, v.id)
    } catch (e) {
      ElMessage.error(errorMessage(e))
    } finally {
      diffLoading.value = false
    }
  }
}

async function submitPublish(): Promise<void> {
  if (!publishVersion.value) return
  if (publishTargets.value.length === 0) {
    ElMessage.warning('模板作用域内没有可用 Runtime，无法发布')
    return
  }
  // R6-P3-3：越界预算发布前拦截（后端同码 409 MODE_CEILING_EXCEEDED，前端先行给出字段级文案）
  if (publishCeilingIssues.value.length > 0) {
    ElMessage.error(publishCeilingIssues.value[0].message)
    return
  }
  if (changeEstimate.value?.change_type === 'container_recreate') {
    try {
      await ElMessageBox.confirm(
        '前端预估该变更为「容器重建」级别（最终以后端 apply 判定为准）：在途任务将被排空，Runtime 会短暂离线。确认继续发布？',
        '高风险变更确认',
        { type: 'warning', confirmButtonText: '确认发布', cancelButtonText: '取消' },
      )
    } catch { return }
  }
  publishing.value = true
  try {
    publishResult.value = await configApi.versions.publish(publishVersion.value.id)
    // v1.3 B3：成功文案消费后端 publish_delivery 口径（affected_summary 优先），不再自己数 ids
    ElMessage.success(publishSuccessText(publishResult.value))
    await reloadVersionData()
  } catch (e) {
    // W2-6：privileged 技能二次确认（409 SKILL_PRIVILEGED_ACK_REQUIRED）——
    // 后端在任何写操作之前拒绝，确认后带 acknowledge_privileged_skills=true 安全重发
    if (e instanceof ApiError && e.code === 'SKILL_PRIVILEGED_ACK_REQUIRED') {
      // v1.3 B1：进入二次确认等待前先复位 publishing —— MessageBox promise 悬挂
      // （用户长时间未操作 / 单例被后续弹窗替换永不 settle）期间主按钮必须可用；
      // 确认后再置位，ack 重发结束由 finally 统一复位。
      publishing.value = false
      const d = (e.details ?? {}) as { skills?: Array<{ slug: string; version: number; risk_level: string }> }
      const lines = (d.skills ?? []).map((s) => `${s.slug} v${s.version}（${s.risk_level}）`).join('、')
      try {
        await ElMessageBox.confirm(
          `本配置挂载了 privileged 技能（风险级别 privileged 或含脚本），发布后将在 Runtime 落盘并可能执行：${lines || '（清单见后端详情）'}。确认知悉风险并继续发布？`,
          'privileged 技能发布确认',
          { type: 'warning', confirmButtonText: '确认发布', cancelButtonText: '取消' },
        )
      } catch { return }
      publishing.value = true
      try {
        publishResult.value = await configApi.versions.publish(publishVersion.value.id, { acknowledge_privileged_skills: true })
        ElMessage.success(publishSuccessText(publishResult.value))
        await reloadVersionData()
      } catch (e2) {
        ElMessage.error(errorMessage(e2))
      }
      return
    }
    // W2-6（D3）：legacy SKILL 残留 → 引导回填（migrate + delete），不做双读过渡
    if (e instanceof ApiError && e.code === 'SKILL_LEGACY_BACKFILL_REQUIRED') {
      void ElMessageBox.alert(errorMessage(e), '需要先完成技能模型回填（409）', { type: 'warning', confirmButtonText: '知道了' })
      return
    }
    ElMessage.error(errorMessage(e))
  } finally {
    publishing.value = false
  }
}

// --- 灰度 Canary（仅分组作用域 + 已发布版本；真实端点） --------------------------
const canaryVisible = ref(false)
const canaryVersion = ref<ConfigVersion | null>(null)
const canaryPilotId = ref('')
const canaryBatchSize = ref(1)
const canary = ref<Canary | null>(null)
const canaryBusy = ref(false)
const canaryGroupId = computed(() => {
  const v = canaryVersion.value
  if (!v) return ''
  const tpl = templateById.value.get(v.template_id)
  return tpl?.scope_type === 'runtime_group' ? tpl.scope_id : ''
})
const canaryMembers = computed(() =>
  runtimes.value.filter((r) => (r.group_ids ?? []).includes(canaryGroupId.value)),
)
const CANARY_TERMINAL = new Set(['succeeded', 'failed', 'stopped'])
const canaryTerminal = computed(() => !!canary.value && CANARY_TERMINAL.has(canary.value.status))
/** v1.3 B2：pilot 阶段且已应用数==成员数（单成员组试点即整组）→ 显式提示可推进；推进仍由人工点击 */
const canaryPilotDone = computed(() => {
  const c = canary.value
  return !!c && c.phase === 'pilot' && c.member_count > 0 && c.applied_count >= c.member_count
})

function openCanary(v: ConfigVersion): void {
  canaryVersion.value = v
  canaryPilotId.value = ''
  canaryBatchSize.value = 1
  canary.value = null
  canaryVisible.value = true
}

async function startCanary(): Promise<void> {
  if (!canaryVersion.value || !canaryGroupId.value) return
  canaryBusy.value = true
  try {
    canary.value = await runtimesApi.groups.canary(canaryGroupId.value, {
      config_version_id: canaryVersion.value.id,
      pilot_runtime_id: canaryPilotId.value || undefined,
      batch_size: canaryBatchSize.value,
    })
    ElMessage.success('灰度已创建（pilot 阶段）')
  } catch (e) {
    ElMessage.error(errorMessage(e))
  } finally {
    canaryBusy.value = false
  }
}

async function advanceCanary(): Promise<void> {
  if (!canary.value) return
  canaryBusy.value = true
  try {
    canary.value = await runtimesApi.canaryAdvance(canary.value.id)
  } catch (e) {
    ElMessage.error(errorMessage(e))
  } finally {
    canaryBusy.value = false
  }
}

async function refreshCanary(): Promise<void> {
  if (!canary.value) return
  canaryBusy.value = true
  try {
    canary.value = await runtimesApi.canaryGet(canary.value.id)
  } catch (e) {
    ElMessage.error(errorMessage(e))
  } finally {
    canaryBusy.value = false
  }
}

// --- 回滚（Runtime 级，ConfigRollbackOut.operation_id） -------------------------
const rollbackVisible = ref(false)
const rollbackForm = reactive({ runtime_id: '', target_version_id: '', reason: '' })
const rollbackVersions = ref<ConfigVersion[]>([])
const rollbackSubmitting = ref(false)
const rollbackJobId = ref<string | null>(null)
/** R6-P3-3：存量已发布版本越界预算 → 后端不回溯改 body，rollback 响应携带 warnings[]
 * （mode_ceiling_warnings，含纠正命令）；此处如实展示，不静默吞掉 */
const rollbackWarnings = ref<ConfigCeilingWarning[]>([])

async function openRollback(v?: ConfigVersion): Promise<void> {
  rollbackForm.runtime_id = ''
  // BUG-R4-001：applied 等 published 派生生命周期态也是合法回滚目标（后端判 DB status='published'）
  rollbackForm.target_version_id = v && isPublishedVersion(v.status) ? v.id : ''
  rollbackForm.reason = ''
  rollbackJobId.value = null
  rollbackWarnings.value = []
  try {
    // 后端列表无 status 参数 —— 内存过滤已发布版本（含 applied 等 published 派生生命周期态）
    rollbackVersions.value = (await configApi.versions.list({ page_size: 100 })).items
      .filter((x) => isPublishedVersion(x.status))
  } catch { rollbackVersions.value = [] }
  rollbackVisible.value = true
}

async function submitRollback(): Promise<void> {
  if (!rollbackForm.runtime_id || !rollbackForm.target_version_id || !rollbackForm.reason.trim()) {
    ElMessage.warning('请选择 Runtime、目标已发布版本并填写回滚原因')
    return
  }
  rollbackSubmitting.value = true
  try {
    const op = await configApi.rollback(rollbackForm.runtime_id, {
      target_version_id: rollbackForm.target_version_id,
      reason: rollbackForm.reason.trim(),
    })
    ElMessage.success('回滚 Job 已创建')
    rollbackJobId.value = op.operation_id
    rollbackWarnings.value = op.warnings ?? []
    await reloadVersionData()
  } catch (e) {
    ElMessage.error(errorMessage(e))
  } finally {
    rollbackSubmitting.value = false
  }
}

onMounted(async () => {
  // DEF-017/UI-04：Runtime 详情「去配置」→ ?scope_type=runtime&scope_id=xxx 预筛该作用域模板
  const st = route.query.scope_type
  const sid = route.query.scope_id
  if ((st === 'runtime' || st === 'runtime_group') && typeof sid === 'string' && sid) {
    scopeFilter.value = { scope_type: st, scope_id: sid }
  }
  await loadRefs()
  if (scopeFilter.value) templateFilter.value = visibleTemplates.value[0]?.id ?? ''
  await list.reload()
  const qv = route.query.version
  if (typeof qv === 'string' && qv) {
    // 单条 GET 为后端缺口：从列表数据定位
    let v = (list.data.value?.items ?? []).find((x) => x.id === qv) ?? null
    if (!v) {
      try {
        v = (await configApi.versions.list({ page_size: 100 })).items.find((x) => x.id === qv) ?? null
      } catch { v = null }
    }
    if (!v) { ElMessage.error('未找到指定配置版本'); return }
    if (v.status === 'validated') void openPublish(v)
    else if (v.status === 'draft') void runValidate(v)
    else ElMessage.info('该版本已发布，如需变更请创建新草稿')
  }
})
</script>

<template>
  <div class="fa-page">
    <div class="fa-page-header">
      <div>
        <h2 class="fa-page-title">配置版本与发布</h2>
        <p class="fa-page-desc">草稿 → 校验 → 发布（作用域目标 + 差异预览 + 变更分类预估）→ 灰度 / 回滚（CFG-005/006，UI-08/13）</p>
      </div>
      <el-space>
        <el-button v-if="canPublish" @click="openRollback()">配置回滚</el-button>
        <el-button v-if="canEdit" type="primary" @click="openCreate">新建配置版本</el-button>
      </el-space>
    </div>

    <div class="fa-toolbar">
      <el-select v-model="templateFilter" data-test="template-filter" clearable placeholder="按模板筛选" style="width: 240px">
        <el-option v-for="t in visibleTemplates" :key="t.id" :label="t.name" :value="t.id" />
      </el-select>
      <el-select v-model="statusFilter" clearable placeholder="按状态筛选（当前页）" style="width: 200px">
        <el-option v-for="(d, s) in CONFIG_VERSION_DISPLAY" :key="s" :label="d.label" :value="s" />
      </el-select>
      <el-button data-test="refresh-all" @click="refreshAll">刷新</el-button>
      <span class="fa-muted">状态筛选为当前页内存过滤（后端列表仅支持模板 / 分页）</span>
    </div>

    <!-- DEF-017：作用域预筛横幅（来自 Runtime 详情「去配置」） -->
    <el-alert v-if="scopeFilter" type="success" :closable="false" style="margin-bottom: 12px">
      <template #title>
        已预筛 {{ scopeFilterLabel }} 作用域的模板（来自 Runtime 详情「去配置」）。
        <el-button link type="primary" @click="clearScopeFilter">清除预筛</el-button>
      </template>
    </el-alert>

    <!-- DEF-017：模板管理（配置版本必须基于模板；先在此建模板） -->
    <el-card shadow="never" style="margin-bottom: 16px">
      <template #header>
        <div style="display: flex; justify-content: space-between; align-items: center">
          <span>配置模板（{{ visibleTemplates.length }}）—— 配置版本必须基于模板创建</span>
          <el-button v-if="canEdit" type="primary" size="small" @click="openTplCreate">新建模板</el-button>
        </div>
      </template>
      <el-table :data="visibleTemplates" size="small" border stripe>
        <el-table-column prop="name" label="名称" min-width="160" />
        <el-table-column label="作用域" min-width="180">
          <template #default="{ row }">{{ tplScopeText(row as ConfigTemplate) }}</template>
        </el-table-column>
        <el-table-column label="schema_version" width="120">
          <template #default="{ row }">{{ row.schema_version }}</template>
        </el-table-column>
        <el-table-column label="更新时间" width="170">
          <template #default="{ row }">{{ formatDateTime(row.updated_at) }}</template>
        </el-table-column>
        <el-table-column label="操作" width="220" fixed="right">
          <template #default="{ row }">
            <el-button v-if="canEdit" link type="primary" @click="openTplEdit(row as ConfigTemplate)">编辑</el-button>
            <el-button v-if="canEdit" link type="primary" @click="createFromTpl(row as ConfigTemplate)">新建版本</el-button>
            <!-- v1.3 A / MAJOR-1：模板有全量版本引用 → 删除置灰+tooltip 版本清单（后端 409 TEMPLATE_IN_USE 同源）；
                 引用加载失败（templateRefsKnown=false）→ fail-safe 置灰；删尽版本才可删 -->
            <el-tooltip v-if="canEdit && (!templateRefsKnown() || templateVersionRefs((row as ConfigTemplate).id).length > 0)" :content="templateDeleteProtectedHint(row as ConfigTemplate)" placement="top">
              <span><el-button link type="danger" disabled data-test="template-delete-protected">删除</el-button></span>
            </el-tooltip>
            <el-button v-else-if="canEdit" link type="danger" data-test="template-delete" @click="removeTpl(row as ConfigTemplate)">删除</el-button>
          </template>
        </el-table-column>
      </el-table>
      <!-- DEF-017 M-1：空态明示 + 引导「先创建模板」（预筛时作用域对象已预选；禁止静默绑定作用域外模板） -->
      <div v-if="!refsLoading && visibleTemplates.length === 0" style="margin: 8px 0 0">
        <p class="fa-muted" style="margin: 0 0 8px">
          {{ scopeFilter
            ? '该作用域暂无模板 —— 配置版本必须基于该作用域的模板创建，不会绑定其他作用域（如全局默认）的模板。'
            : '暂无配置模板 —— 配置版本必须基于模板创建，请先创建模板。' }}
        </p>
        <el-button v-if="canEdit" type="primary" size="small" @click="openTplCreate">先创建模板</el-button>
      </div>
    </el-card>

    <PageState :loading="list.loading.value" :error="list.error.value" :empty="list.isEmpty.value" empty-text="暂无配置版本" @retry="list.reload()">
      <el-table :data="visibleVersions" border stripe>
        <el-table-column label="版本" width="80">
          <template #default="{ row }">v{{ row.version_no }}</template>
        </el-table-column>
        <el-table-column label="模板" min-width="150">
          <template #default="{ row }">{{ templateName(row as ConfigVersion) }}</template>
        </el-table-column>
        <el-table-column label="作用域" min-width="150">
          <template #default="{ row }">{{ scopeText(row as ConfigVersion) }}</template>
        </el-table-column>
        <el-table-column label="状态" width="150">
          <template #default="{ row }">
            <StatusTag :display="configVersionDisplay(row.status)" />
            <!-- D10 UX：生命周期态之外的「Runtime 实时生效」标识——仅 applied_version_id 真正引用时展示 -->
            <el-tooltip
              v-if="appliedRuntimeByVersion.get(row.id)?.length"
              :content="`当前生效于 Runtime：${appliedRuntimeByVersion.get(row.id)!.map((r) => r.name).join('、')}`"
              placement="top"
            >
              <el-tag type="success" size="small" effect="dark" style="margin-top: 4px" data-test="version-applied-badge">生效中</el-tag>
            </el-tooltip>
          </template>
        </el-table-column>
        <el-table-column prop="change_summary" label="变更说明" min-width="180" show-overflow-tooltip />
        <el-table-column label="创建人" width="130">
          <template #default="{ row }">{{ row.created_by ?? '—' }}</template>
        </el-table-column>
        <el-table-column label="创建时间" width="170">
          <template #default="{ row }">{{ formatDateTime(row.created_at) }}</template>
        </el-table-column>
        <el-table-column label="操作" width="380" fixed="right">
          <template #default="{ row }">
            <el-button v-if="canEdit && row.status === 'draft'" link type="primary" @click="openEdit((row as ConfigVersion))">编辑</el-button>
            <!-- BUG-R4-001：后端 validate 仅受理 draft/validated（DB status），其余生命周期态不可再校验 -->
            <el-button v-if="canValidate && (row.status === 'draft' || row.status === 'validated')" link type="primary" @click="runValidate((row as ConfigVersion))">校验</el-button>
            <el-button link type="primary" @click="openCompare((row as ConfigVersion))">对比</el-button>
            <el-button v-if="canPublish && row.status === 'validated'" link type="success" @click="openPublish((row as ConfigVersion))">发布</el-button>
            <!-- BUG-R4-001：回滚/灰度目标合法性以后端 DB status='published' 为准（rollback_runtime/canary），
                 即全部 published 派生生命周期态（published/applying/applied/failed/rolled_back）均可 -->
            <el-button
              v-if="canPublish && isPublishedVersion(row.status) && templateById.get(row.template_id)?.scope_type === 'runtime_group'"
              link type="warning" @click="openCanary((row as ConfigVersion))"
            >
灰度
</el-button>
            <el-button v-if="canPublish && isPublishedVersion(row.status)" link type="warning" @click="openRollback((row as ConfigVersion))">回滚</el-button>
            <!-- v1.3 A（方案甲）：published 派生五态可退役（MINOR-3：判定统一引用 isRetirableVersion）；
                 draft/validated 直接删除、retired 已退役隐藏。
                 MINOR-2：已知 Runtime 引用（desired/applied/last_good）→ 前置置灰+tooltip（后端 blocker 同源）；
                 活跃灰度无批量查询端点 → 不前置置灰，权威判定以后端 409 VERSION_RETIRE_PROTECTED → blockers/guidance 对话框 -->
            <el-tooltip
              v-if="canEdit && isRetirableVersion(row.status) && retireRuntimeRefs(row as ConfigVersion).length > 0"
              :content="retireProtectedHint(row as ConfigVersion)" placement="top"
            >
              <span><el-button link type="warning" disabled data-test="version-retire-protected">退役</el-button></span>
            </el-tooltip>
            <el-button
              v-else-if="canEdit && isRetirableVersion(row.status)"
              link type="warning" :loading="retiring"
              data-test="version-retire"
              @click="retireVersion((row as ConfigVersion))"
            >
              退役
            </el-button>
            <!-- D10：可删态（draft/validated/retired）显示删除 → 二次确认 → DELETE /config-versions/{id}；
                 受保护态置灰+提示（published 系审计链；灰度/Runtime 引用拒删以后端 409 为准） -->
            <el-button
              v-if="canEdit && isDeletableVersion(row.status)"
              link type="danger" :loading="versionDeleting"
              data-test="version-delete"
              @click="removeVersion((row as ConfigVersion))"
            >
              删除
            </el-button>
            <el-tooltip v-else-if="canEdit" :content="versionDeleteProtectedHint(row.status)" placement="top">
              <span><el-button link type="danger" disabled data-test="version-delete-protected">删除</el-button></span>
            </el-tooltip>
          </template>
        </el-table-column>
      </el-table>
      <el-pagination
        v-model:current-page="page"
        v-model:page-size="pageSize"
        :total="list.data.value?.total ?? 0"
        layout="total, sizes, prev, pager, next"
        style="margin-top: 12px; justify-content: flex-end"
        @current-change="list.reload()"
        @size-change="page = 1; list.reload()"
      />
    </PageState>

    <!-- 新建草稿 -->
    <el-dialog v-model="createVisible" title="新建配置版本（草稿）" width="860px" destroy-on-close>
      <!-- DEF-017 M-1：预筛生效时明示可选范围，杜绝「以为在配本 Runtime、实际绑全局」的误导 -->
      <el-alert
        v-if="scopeFilter"
        type="info"
        :closable="false"
        :title="`已预筛 ${scopeFilterLabel}：新建版本仅可选择该作用域的模板，不会绑定其他作用域（如全局默认）的模板。`"
        style="margin-bottom: 12px"
      />
      <el-form label-width="110px">
        <el-form-item label="配置模板" required>
          <el-select v-model="createForm.template_id" placeholder="请选择配置模板" style="width: 100%" @change="onCreateTemplateChange">
            <el-option v-for="t in createTemplateOptions" :key="t.id" :label="createTplLabel(t)" :value="t.id" />
          </el-select>
        </el-form-item>
        <el-form-item label="基于版本">
          <el-select v-model="baseVersionId" clearable placeholder="可选：以已有版本 JSON 为起点（仅本地预填）" style="width: 100%" @change="fillCreateJson">
            <el-option v-for="v in baseOptions" :key="v.id" :label="`v${v.version_no} ${v.change_summary}`" :value="v.id" />
          </el-select>
          <!-- O-3：点选基线后的可见确认（仅本地预填，提交仍创建新草稿） -->
          <el-alert
            v-if="loadedBaseVersion"
            type="success"
            :closable="false"
            style="margin-top: 6px"
            :title="`已载入 v${loadedBaseVersion.version_no} 的配置 body（仅本地预填，可继续编辑；提交将创建新草稿）`"
          />
        </el-form-item>
        <el-form-item label="变更说明" required>
          <el-input v-model="createForm.change_summary" maxlength="500" show-word-limit placeholder="本次变更内容与原因（审计必填），≤500 字" />
        </el-form-item>
        <el-form-item label="配置 body">
          <ConfigBodyEditor v-model="createJson" :rows="12" style="width: 100%" />
          <el-alert v-if="createJsonError" type="error" :title="createJsonError" :closable="false" style="margin-top: 8px" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="createVisible = false">取消</el-button>
        <el-button type="primary" :loading="creating" :disabled="!createForm.template_id" @click="submitCreate">创建草稿</el-button>
      </template>
    </el-dialog>

    <!-- 编辑草稿 -->
    <el-dialog v-model="editVisible" :title="`编辑草稿 v${editVersion?.version_no ?? ''}`" width="860px" destroy-on-close>
      <el-form label-width="110px">
        <el-form-item label="变更说明">
          <el-input v-model="editSummary" maxlength="500" show-word-limit />
        </el-form-item>
        <el-form-item label="配置 body">
          <ConfigBodyEditor v-model="editJson" :rows="12" style="width: 100%" />
          <el-alert v-if="editJsonError" type="error" :title="editJsonError" :closable="false" style="margin-top: 8px" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="editVisible = false">取消</el-button>
        <el-button type="primary" :loading="editSaving" @click="submitEdit">保存（If-Match）</el-button>
      </template>
    </el-dialog>

    <!-- 校验结果（ValidationOut） -->
    <el-dialog v-model="validateVisible" :title="`校验结果 v${validateTarget?.version_no ?? ''}`" width="680px" destroy-on-close>
      <div v-if="validating" v-loading="true" style="min-height: 120px" />
      <template v-else-if="validateResult">
        <el-alert
          :type="validateResult.valid ? 'success' : 'error'"
          :title="validateResult.valid ? '校验通过，版本已标记为 validated，可以发布' : `校验失败：${validateResult.errors.length} 个错误`"
          :closable="false"
        />
        <el-table v-if="validateRows.length" :data="validateRows" size="small" style="margin-top: 8px">
          <el-table-column prop="idx" label="#" width="50" />
          <el-table-column label="错误码" width="250">
            <template #default="{ row }">
              <!-- W2-fe-fix M6：issues[].code 前缀展示；无 issue 不虚构 -->
              <el-tag v-if="row.code" type="danger" size="small" data-test="validate-issue-code">{{ row.code }}</el-tag>
              <span v-else class="fa-muted">—</span>
            </template>
          </el-table-column>
          <el-table-column prop="message" label="错误" min-width="220" />
          <el-table-column label="操作" width="140">
            <template #default="{ row }">
              <el-button
                v-if="row.backfill"
                link
                type="primary"
                size="small"
                data-test="copy-backfill-cmd"
                @click="copyBackfillCommand"
              >
复制回填命令
</el-button>
            </template>
          </el-table-column>
        </el-table>
        <el-alert
          type="info"
          title="变更类型（热加载 / 组件重启 / 容器重建）由后端在实际应用时判定（apply 响应 change_class）；发布预览中提供前端预估。"
          :closable="false"
          style="margin-top: 8px"
        />
      </template>
    </el-dialog>

    <!-- Compare（真实 diff 端点） -->
    <el-dialog v-model="compareVisible" title="配置版本对比（JSON Diff）" width="960px" destroy-on-close>
      <div class="fa-toolbar">
        <el-select v-model="compareLeftId" style="width: 320px" @change="loadCompare">
          <el-option
            v-for="v in (list.data.value?.items ?? [])"
            :key="v.id"
            :label="`旧：v${v.version_no}（${configVersionDisplay(v.status).label}）`"
            :value="v.id"
          />
        </el-select>
        <el-select v-model="compareRightId" style="width: 320px" @change="loadCompare">
          <el-option
            v-for="v in (list.data.value?.items ?? [])"
            :key="v.id"
            :label="`新：v${v.version_no}（${configVersionDisplay(v.status).label}）`"
            :value="v.id"
          />
        </el-select>
      </div>
      <div v-if="compareLoading" v-loading="true" style="min-height: 200px" />
      <template v-else-if="compareLeft && compareRight">
        <p v-if="compareDiff" class="fa-muted">服务端 diff：{{ Object.keys(compareDiff.changes ?? {}).length }} 处变更（left={{ compareDiff.left }} / right={{ compareDiff.right }}）</p>
        <DiffViewer mode="json" :old-json="compareLeft.body" :new-json="compareRight.body" />
      </template>
    </el-dialog>

    <!-- 发布（UI-13） -->
    <el-dialog v-model="publishVisible" :title="`发布配置 v${publishVersion?.version_no ?? ''}`" width="900px" destroy-on-close>
      <el-alert
        type="info"
        :closable="false"
        title="发布按模板作用域推导目标（后端 publish 无请求体）；滚动 / 立即策略与 dry-run 请在 Runtime 详情「配置应用」中执行（config:apply）。"
        style="margin-bottom: 12px"
      />
      <el-descriptions :column="2" border size="small" style="margin-bottom: 12px">
        <el-descriptions-item label="模板">{{ publishVersion ? templateName(publishVersion) : '—' }}</el-descriptions-item>
        <el-descriptions-item label="作用域">{{ publishVersion ? scopeText(publishVersion) : '—' }}</el-descriptions-item>
        <el-descriptions-item label="目标 Runtime">{{ publishTargets.length }} 个</el-descriptions-item>
        <el-descriptions-item label="对比基线">
          {{ baselineVersion ? `v${baselineVersion.version_no}（已发布）` : '无已发布基线（首次发布）' }}
        </el-descriptions-item>
      </el-descriptions>

      <template v-if="changeEstimate">
        <div style="margin-bottom: 8px">
          <span class="fa-muted">变更类型（前端预估，以后端 apply 判定为准）：</span>
          <el-tag :type="CHANGE_TYPE_TAG[changeEstimate.change_type]">{{ CHANGE_TYPE_LABELS[changeEstimate.change_type] }}</el-tag>
          <span class="fa-muted" style="margin-left: 8px">{{ CHANGE_TYPE_DESCRIPTIONS[changeEstimate.change_type] }}</span>
        </div>
      </template>

      <el-table :data="publishTargets" size="small" max-height="160" style="margin-bottom: 12px">
        <el-table-column prop="name" label="Runtime" />
        <el-table-column label="当前状态" width="140">
          <template #default="{ row }">{{ row.status }}</template>
        </el-table-column>
        <el-table-column label="在途任务" width="100">
          <template #default="{ row }">{{ row.in_flight_tasks ?? '未知' }}</template>
        </el-table-column>
      </el-table>

      <div v-if="diffLoading" v-loading="true" style="min-height: 120px" />
      <template v-else-if="realDiff && baselineVersion">
        <el-divider content-position="left">与基线 v{{ baselineVersion.version_no }} 的差异（服务端 diff）</el-divider>
        <DiffViewer mode="json" :old-json="baselineVersion.body" :new-json="publishVersion?.body" />
      </template>

      <template v-if="publishResult">
        <el-divider content-position="left">发布结果（PublishOut）</el-divider>
        <el-alert
          type="success"
          :closable="false"
          :title="`版本 v${publishResult.version.version_no} 已发布。${publishSuccessText(publishResult)}。实际下发经 reconcile 通道收敛，可在 Runtime 详情查看配置状态。`"
        />
        <template v-if="publishedProfile">
          <p style="margin: 12px 0 4px; font-weight: 600">Profile 内联（body.profile，发布期生成）</p>
          <p class="fa-muted" style="margin: 0 0 8px">
            {{ publishedProfile.profile_name ?? publishedProfile.profile_slug ?? publishedProfile.profile_id ?? '—' }}
            <template v-if="publishedProfile.prompt_chars != null">
              · 拼装 {{ publishedProfile.prompt_chars }} / {{ publishedProfile.prompt_limit ?? 65536 }} 字符
            </template>
            —— 已发布 SOUL/AGENTS/Skills 内联进版本快照，随配置下发生效于对话 system_prompt；回滚配置版本即回滚 Profile。
          </p>
          <el-table v-if="publishedManifest.length" :data="publishedManifest" size="small" max-height="200">
            <el-table-column prop="kind" label="类型" width="90" />
            <el-table-column prop="path" label="制品路径" min-width="200" />
            <el-table-column label="版本" width="80">
              <template #default="{ row }">v{{ row.version }}</template>
            </el-table-column>
            <el-table-column label="SHA-256" width="160">
              <template #default="{ row }">
                <el-tooltip :content="row.sha256" placement="top"><code>{{ row.sha256.slice(0, 12) }}…</code></el-tooltip>
              </template>
            </el-table-column>
          </el-table>
        </template>
      </template>

      <!-- R6-P3-3：runner 预算超运行期硬上限 → 禁止发布（与后端 MODE_CEILING_EXCEEDED 一致） -->
      <el-alert
        v-if="publishCeilingIssues.length > 0"
        type="error"
        :closable="false"
        show-icon
        title="runner 预算超出运行期硬上限，无法发布（MODE_CEILING_EXCEEDED）"
        style="margin-bottom: 12px"
        data-test="publish-ceiling-issues"
      >
        <ul style="margin: 4px 0 0; padding-left: 18px">
          <li v-for="issue in publishCeilingIssues" :key="issue.field" data-test="publish-ceiling-issue">
            {{ issue.message }}
          </li>
        </ul>
      </el-alert>

      <template #footer>
        <el-button @click="publishVisible = false">关闭</el-button>
        <el-button
          type="primary"
          :loading="publishing"
          :disabled="!!publishResult || publishTargets.length === 0 || publishCeilingIssues.length > 0"
          data-test="publish-confirm"
          @click="submitPublish"
        >
确认发布
</el-button>
      </template>
    </el-dialog>

    <!-- 灰度 Canary（分组作用域 + 已发布版本） -->
    <el-dialog v-model="canaryVisible" :title="`灰度发布 v${canaryVersion?.version_no ?? ''}`" width="720px" destroy-on-close>
      <template v-if="!canary">
        <el-alert type="info" :closable="false" title="灰度使用已发布版本：先试点（pilot）单个 Runtime，确认后逐步扩大（advance）至全组。" style="margin-bottom: 12px" />
        <el-form label-width="110px">
          <el-form-item label="试点 Runtime">
            <el-select v-model="canaryPilotId" clearable placeholder="缺省自动选择组内首个可用 Runtime" style="width: 100%">
              <el-option v-for="r in canaryMembers" :key="r.id" :label="r.name" :value="r.id" />
            </el-select>
          </el-form-item>
          <el-form-item label="每批台数">
            <el-input-number v-model="canaryBatchSize" :min="1" :max="100" :step="1" />
            <span style="margin-left: 8px; color: var(--el-text-color-secondary); font-size: 12px">pilot 确认后每批下发的 Runtime 数（1~100）</span>
          </el-form-item>
        </el-form>
      </template>
      <template v-else>
        <el-descriptions :column="2" border size="small">
          <el-descriptions-item label="阶段">{{ canary.phase }}</el-descriptions-item>
          <el-descriptions-item label="状态">{{ canary.status }}</el-descriptions-item>
          <el-descriptions-item label="已应用">{{ canary.applied_count }} / {{ canary.member_count }}</el-descriptions-item>
          <el-descriptions-item label="试点">{{ canary.pilot_runtime_id ?? '自动' }}</el-descriptions-item>
          <el-descriptions-item v-if="canary.stop_reason" label="停止原因" :span="2">{{ canary.stop_reason }}</el-descriptions-item>
        </el-descriptions>
        <!-- v1.3 B2：试点全员 applied（单成员组=整组）显式提示；推进仍由人工点击「推进下一阶段」 -->
        <el-alert
          v-if="canaryPilotDone"
          type="success" :closable="false"
          title="试点已完成，可推进"
          data-test="canary-pilot-done"
          style="margin-top: 12px"
        />
        <el-table
          v-if="canary.results && Object.keys(canary.results).length"
          :data="Object.entries(canary.results).map(([rid, r]) => ({ rid, ...(r as Record<string, unknown>) }))"
          size="small" max-height="200" style="margin-top: 12px"
        >
          <el-table-column prop="rid" label="Runtime" min-width="160" />
          <el-table-column prop="status" label="结果" width="140" />
          <el-table-column prop="reason" label="原因" min-width="160" />
        </el-table>
      </template>
      <template #footer>
        <el-button @click="canaryVisible = false">关闭</el-button>
        <template v-if="!canary">
          <el-button type="primary" :loading="canaryBusy" @click="startCanary">创建灰度</el-button>
        </template>
        <template v-else>
          <el-button :loading="canaryBusy" @click="refreshCanary">刷新状态</el-button>
          <el-button type="primary" :loading="canaryBusy" :disabled="canaryTerminal" @click="advanceCanary">推进下一阶段</el-button>
        </template>
      </template>
    </el-dialog>

    <!-- 回滚 -->
    <el-dialog v-model="rollbackVisible" title="配置回滚（Runtime 级）" width="640px" destroy-on-close>
      <el-form label-width="120px">
        <el-form-item label="目标 Runtime" required>
          <el-select v-model="rollbackForm.runtime_id" filterable style="width: 100%">
            <el-option v-for="r in runtimes" :key="r.id" :label="r.name" :value="r.id" />
          </el-select>
        </el-form-item>
        <el-form-item label="目标版本" required>
          <el-select v-model="rollbackForm.target_version_id" filterable style="width: 100%">
            <el-option
              v-for="v in rollbackVersions"
              :key="v.id"
              :label="`v${v.version_no} ${templateName(v)}（${v.change_summary}）`"
              :value="v.id"
            />
          </el-select>
        </el-form-item>
        <el-form-item label="回滚原因" required>
          <el-input v-model="rollbackForm.reason" type="textarea" :rows="2" placeholder="审计必填" />
        </el-form-item>
      </el-form>
      <!-- R6-P3-3：目标版本预算越运行期硬上限（存量数据）→ 展示后端 warnings 与纠正命令 -->
      <el-alert
        v-if="rollbackWarnings.length > 0"
        type="warning"
        :closable="false"
        show-icon
        title="目标版本存在超出运行期硬上限的 runner 预算（运行期将被夹取）"
        style="margin-bottom: 12px"
        data-test="rollback-ceiling-warnings"
      >
        <ul style="margin: 4px 0 0; padding-left: 18px">
          <li v-for="w in rollbackWarnings" :key="w.field" data-test="rollback-ceiling-warning">
            {{ w.message }}
            <div class="fa-muted">纠正：{{ w.fix }}</div>
          </li>
        </ul>
      </el-alert>
      <template v-if="rollbackJobId">
        <el-divider content-position="left">回滚 Job 进度</el-divider>
        <JobProgressPanel :operation-id="rollbackJobId" />
      </template>
      <template #footer>
        <el-button @click="rollbackVisible = false">关闭</el-button>
        <el-button type="warning" :loading="rollbackSubmitting" :disabled="!!rollbackJobId" @click="submitRollback">确认回滚</el-button>
      </template>
    </el-dialog>

    <!-- DEF-017：模板创建/编辑 -->
    <el-dialog v-model="tplDialogVisible" :title="tplEditing ? `编辑模板：${tplEditing.name}` : '新建配置模板'" width="860px" destroy-on-close>
      <el-form label-width="110px">
        <el-form-item label="模板名称" required>
          <el-input v-model="tplForm.name" maxlength="128" show-word-limit placeholder="1~128 字符；同名称+同作用域唯一" />
        </el-form-item>
        <el-form-item label="作用域" required>
          <el-select v-model="tplForm.scope_type" style="width: 220px" @change="tplForm.scope_id = ''">
            <el-option label="全局（global）" value="global" />
            <el-option label="Runtime 组（runtime_group）" value="runtime_group" />
            <el-option label="Runtime（runtime）" value="runtime" />
          </el-select>
          <el-select v-if="tplForm.scope_type === 'runtime_group'" v-model="tplForm.scope_id" filterable placeholder="选择 Runtime 组" style="width: 260px; margin-left: 8px">
            <el-option v-for="g in groups" :key="g.id" :label="g.name" :value="g.id" />
          </el-select>
          <el-select v-if="tplForm.scope_type === 'runtime'" v-model="tplForm.scope_id" filterable placeholder="选择 Runtime" style="width: 260px; margin-left: 8px">
            <el-option v-for="r in runtimes" :key="r.id" :label="r.name" :value="r.id" />
          </el-select>
        </el-form-item>
        <el-form-item v-if="tplEditing" label=" ">
          <el-alert type="warning" :closable="false" title="作用域变更策略：模板已有 published 版本时改作用域会被拒绝（409 TEMPLATE_SCOPE_LOCKED）；仅 draft/validated 时允许。已发布模板如需换作用域，请在目标作用域新建模板。" />
        </el-form-item>
        <el-form-item label="模板 body">
          <ConfigBodyEditor v-model="tplForm.bodyJson" :rows="12" style="width: 100%" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="tplDialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="tplSubmitting" @click="submitTpl">{{ tplEditing ? '保存变更' : '创建模板' }}</el-button>
      </template>
    </el-dialog>

    <!-- DEF-017 / R2 MINOR-1：409 TEMPLATE_IN_USE —— 后端 message/guidance 逐字展示 + 引用清单（退役→删除→删尽后删模板） -->
    <el-dialog v-model="inUseVisible" title="模板不可删除（409 TEMPLATE_IN_USE）" width="680px">
      <el-alert
        type="warning"
        :closable="false"
        :title="inUseInfo?.message ?? ''"
        style="margin-bottom: 12px"
        data-test="template-inuse-message"
      />
      <p class="fa-muted" style="margin: 0 0 12px" data-test="template-inuse-guidance">
        {{ inUseInfo?.guidance || TEMPLATE_INUSE_GUIDANCE_FALLBACK }}
      </p>
      <el-table :data="inUseInfo?.versions ?? []" size="small" border>
        <el-table-column prop="version_id" label="版本 ID" min-width="220" />
        <el-table-column label="版本号" width="90">
          <template #default="{ row }">v{{ row.version_no }}</template>
        </el-table-column>
        <el-table-column label="状态" width="110">
          <template #default="{ row }">{{ configVersionDisplay(row.status).label }}</template>
        </el-table-column>
      </el-table>
      <template #footer>
        <el-button type="primary" @click="inUseVisible = false">知道了</el-button>
      </template>
    </el-dialog>

    <!-- D10：409 VERSION_DELETE_PROTECTED —— 后端 blockers/guidance 如实展示（为何不可删 + 怎么处理） -->
    <el-dialog v-model="deleteProtectedVisible" title="版本不可删除（409 VERSION_DELETE_PROTECTED）" width="760px" destroy-on-close>
      <template v-if="deleteProtectedInfo">
        <el-alert
          type="warning"
          :closable="false"
          style="margin-bottom: 12px"
          data-test="version-delete-protected-message"
        >
          <template #title>{{ deleteProtectedInfo.message }}</template>
        </el-alert>
        <el-table :data="deleteProtectedInfo.details.blockers ?? []" size="small" border style="margin-bottom: 12px">
          <el-table-column label="保护原因" width="150">
            <template #default="{ row }">
              <el-tag type="danger" size="small">{{ DELETE_BLOCKER_LABEL[(row as ConfigVersionDeleteBlocker).code] ?? (row as ConfigVersionDeleteBlocker).code }}</el-tag>
            </template>
          </el-table-column>
          <el-table-column label="说明" min-width="240">
            <template #default="{ row }">
              {{ (row as ConfigVersionDeleteBlocker).message }}
              <div v-if="(row as ConfigVersionDeleteBlocker).runtime_ids?.length" class="fa-muted fa-mono" style="font-size: 12px">
                Runtime：{{ (row as ConfigVersionDeleteBlocker).runtime_ids!.join('、') }}
              </div>
              <div v-if="(row as ConfigVersionDeleteBlocker).canary_ids?.length" class="fa-muted fa-mono" style="font-size: 12px">
                灰度：{{ (row as ConfigVersionDeleteBlocker).canary_ids!.join('、') }}
              </div>
            </template>
          </el-table-column>
          <el-table-column label="处理指引" min-width="240">
            <template #default="{ row }">{{ (row as ConfigVersionDeleteBlocker).guidance }}</template>
          </el-table-column>
        </el-table>
      </template>
      <template #footer>
        <el-button type="primary" @click="deleteProtectedVisible = false">知道了</el-button>
      </template>
    </el-dialog>

    <!-- v1.3 A：409 VERSION_RETIRE_PROTECTED —— blockers/guidance 如实展示（与删除保护同源口径） -->
    <el-dialog v-model="retireProtectedVisible" title="版本不可退役（409 VERSION_RETIRE_PROTECTED）" width="760px" destroy-on-close>
      <template v-if="retireProtectedInfo">
        <el-alert
          type="warning"
          :closable="false"
          style="margin-bottom: 12px"
          data-test="version-retire-protected-message"
        >
          <template #title>{{ retireProtectedInfo.message }}</template>
        </el-alert>
        <el-table :data="retireProtectedInfo.details.blockers ?? []" size="small" border style="margin-bottom: 12px">
          <el-table-column label="保护原因" width="150">
            <template #default="{ row }">
              <el-tag type="danger" size="small">{{ DELETE_BLOCKER_LABEL[(row as ConfigVersionDeleteBlocker).code] ?? (row as ConfigVersionDeleteBlocker).code }}</el-tag>
            </template>
          </el-table-column>
          <el-table-column label="说明" min-width="240">
            <template #default="{ row }">
              {{ (row as ConfigVersionDeleteBlocker).message }}
              <div v-if="(row as ConfigVersionDeleteBlocker).runtime_ids?.length" class="fa-muted fa-mono" style="font-size: 12px">
                Runtime：{{ (row as ConfigVersionDeleteBlocker).runtime_ids!.join('、') }}
              </div>
              <div v-if="(row as ConfigVersionDeleteBlocker).canary_ids?.length" class="fa-muted fa-mono" style="font-size: 12px">
                灰度：{{ (row as ConfigVersionDeleteBlocker).canary_ids!.join('、') }}
              </div>
            </template>
          </el-table-column>
          <el-table-column label="处理指引" min-width="240">
            <template #default="{ row }">{{ (row as ConfigVersionDeleteBlocker).guidance }}</template>
          </el-table-column>
        </el-table>
      </template>
      <template #footer>
        <el-button type="primary" @click="retireProtectedVisible = false">知道了</el-button>
      </template>
    </el-dialog>
  </div>
</template>
