<script setup lang="ts">
/** UI-04 Runtime 详情：概览 / 配置（diff + 三级继承有效配置）/ 最近操作 / 重启
 * 契约对齐（M-04/B-04/M-06）：
 * - RuntimeOut lean：无 node_name/components/版本号；node 展示 node_id，
 *   版本展示 ID 短码（完整 ID tooltip），组件健康后端未上报 → 显式「未上报」。
 *   tags/model 已含（CM-006/CM-003）：标签面板见概览页（R6-P3-1）。
 * - diff → DiffOut{left,right,changes}：left/right 为 applied/desired 版本 ID（无则 'none'），
 *   changes 为后端 _flat_diff 扁平 dict {path:{before,after}}（DEF-017 旅程实证，entriesFromFlatChanges 窄化）。
 * - effective → EffectiveConfigOut{body,layers,runtime_id,sha256}：
 *   layers 为三级继承层（scope_type/name/version_no），body 为生效配置 dict。
 * - 重启负载 → OperationCreate{operation_type,params}（B-04）。
 * - status/config_status 为自由 string：经 stateMachine 安全查表展示。
 */
import { computed, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import { runtimesApi } from '@/api/modules/runtimes'
import { configApi } from '@/api/modules/config'
import {
  MAX_TAGS_PER_RUNTIME,
  normalizeTags,
  runtimeTagsApi,
  validateTag,
} from '@/api/modules/runtime-tags'
import { operationsApi } from '@/api/modules/operations'
import { provisioningApi } from '@/api/modules/provisioning'
import { ApiError } from '@/api/client'
import {
  DEPROVISIONABLE_RUNTIME_STATUSES,
  deprovisionIntent,
  manualCommandFromDetails,
  runtimeVolumeNames,
} from '@/utils/provisioning'
import { useAuthStore } from '@/stores/auth'
import { errorMessage } from '@/composables/useAsyncData'
import { useHighRiskConfirmation } from '@/composables/useHighRiskConfirmation'
import { isConfirmationCancelled } from '@/utils/confirmation'
import { formatDateTime, shortSha } from '@/utils/format'
import { entriesFromFlatChanges, formatDiffValue, type JsonDiffEntry } from '@/utils/diff'
import {
  OPERATION_TYPE_LABELS,
  deviceStatusDisplay,
  isPublishedVersion,
  operationDisplay,
  reconcileDisplay,
} from '@/utils/stateMachine'
import PageState from '@/components/PageState.vue'
import StatusTag from '@/components/StatusTag.vue'
import ManualCommandPanel from '@/components/ManualCommandPanel.vue'
import OperationConfirmDialog from '@/components/OperationConfirmDialog.vue'
import HighRiskConfirmDialog from '@/components/HighRiskConfirmDialog.vue'
import {
  TEXT_ONLY_IMAGE_NOTE,
  TEXT_ONLY_IMAGE_WARNING,
  formatBytesMiB,
  visionModeLabel,
  visionRouteFromBody,
  visionRouteSummary,
} from '@/utils/visionContract'
import type { ConfigApplyResult, ConfigSource, ConfigTemplate, ConfigVersion, EffectiveConfig, Operation, ProfileManifestEntry, RuntimeConfigDiff, RuntimeInfo } from '@/api/types'

const route = useRoute()
const router = useRouter()
const auth = useAuthStore()
const runtimeId = computed(() => String(route.params.id ?? ''))
const canOperate = auth.hasPermission('runtimes:operate')
/** CM-006 / R6-P3-1：标签写入口（runtimes:write；只读角色仅查看） */
const canEditTags = auth.hasPermission('runtimes:write')

const runtime = ref<RuntimeInfo | null>(null)
const loading = ref(true)
const loadError = ref('')
const loadErrorCode = ref<string | null>(null)
const operations = ref<Operation[]>([])

const activeTab = ref('overview')
const diff = ref<RuntimeConfigDiff | null>(null)
const diffLoading = ref(false)
const effective = ref<EffectiveConfig | null>(null)
const effectiveLoading = ref(false)

/** DiffOut.changes 为后端 _flat_diff 扁平 dict {path:{before,after}}（DEF-017 旅程实证）；非法形状 → 空列表，不虚构 */
const diffEntries = computed<JsonDiffEntry[]>(() => entriesFromFlatChanges(diff.value?.changes))

/** 生效配置 body 扁平化为 path → 值（三级继承结果展示）；
 * body.profile 子树由专门面板呈现（manifest 表格），不混入扁平化行 */
const effectiveRows = computed(() => {
  const body = effective.value?.body ?? {}
  const rows: { path: string; value: string }[] = []
  const walk = (v: unknown, base: string): void => {
    if (base === 'profile') return
    if (typeof v === 'object' && v !== null && !Array.isArray(v)) {
      for (const [k, val] of Object.entries(v)) walk(val, base ? `${base}.${k}` : k)
      return
    }
    rows.push({ path: base, value: formatDiffValue(v) })
  }
  walk(body, '')
  return rows
})

/** D10 UX：当前 applied_version 所在继承层高亮（生效配置面板一眼看出哪个版本真正在跑） */
function effectiveRowClass({ row }: { row: { version_id?: string | null } }): string {
  return row.version_id && row.version_id === runtime.value?.applied_version_id ? 'effective-applied-row' : ''
}

/** t_e8b3677c：body.profile 内联结果（发布期 Console 生成）——如实呈现，缺失不虚构 */
const effectiveProfile = computed<Record<string, unknown> | null>(() => {
  const p = (effective.value?.body as Record<string, unknown> | undefined)?.profile
  return p && typeof p === 'object' && !Array.isArray(p) ? (p as Record<string, unknown>) : null
})
const profileManifest = computed<ProfileManifestEntry[]>(() => {
  const m = effectiveProfile.value?.manifest
  if (!Array.isArray(m)) return []
  return m.filter(
    (e): e is ProfileManifestEntry =>
      !!e &&
      typeof e === 'object' &&
      typeof (e as ProfileManifestEntry).kind === 'string' &&
      typeof (e as ProfileManifestEntry).path === 'string' &&
      typeof (e as ProfileManifestEntry).version === 'number' &&
      typeof (e as ProfileManifestEntry).sha256 === 'string',
  )
})
/** t_70312917：生效配置的视觉路由（与运行期 resolve_vision_route 同源；纯文本模型如实提示） */
const visionRoute = computed(() => (effective.value ? visionRouteFromBody(effective.value.body) : null))
/** 主模型名（对话端点），用于双模型组合的如实表达 */
const mainModelName = computed(() => {
  const provider = (effective.value?.body as Record<string, unknown> | undefined)?.provider
  const model = (provider as Record<string, unknown> | undefined)?.model
  return typeof model === 'string' ? model : ''
})

async function load(): Promise<void> {
  loading.value = true
  loadError.value = ''
  try {
    runtime.value = await runtimesApi.get(runtimeId.value)
    const ops = await operationsApi.list({ runtime_id: runtimeId.value, page_size: 10 })
    operations.value = ops.items
  } catch (e) {
    loadError.value = errorMessage(e)
    loadErrorCode.value = (e as { code?: string }).code ?? null
  } finally {
    loading.value = false
  }
}

async function loadDiff(): Promise<void> {
  diffLoading.value = true
  try {
    diff.value = await runtimesApi.configDiff(runtimeId.value)
  } catch (e) {
    ElMessage.error(errorMessage(e))
  } finally {
    diffLoading.value = false
  }
}

async function loadEffective(): Promise<void> {
  effectiveLoading.value = true
  try {
    effective.value = await runtimesApi.effectiveConfig(runtimeId.value)
  } catch (e) {
    ElMessage.error(errorMessage(e))
  } finally {
    effectiveLoading.value = false
  }
}

function onTabChange(tab: string | number): void {
  if (tab === 'config') {
    if (!diff.value && !diffLoading.value) {
      void loadDiff()
      void loadEffective()
    }
    if (canApplyConfig && !applyLoaded.value && !applyLoading.value) {
      void loadApplyVersions()
    }
  }
}

// --- [P3-3] 配置应用（DryRun 预览 + 下发） -------------------------------------
// 发布对话框文案指向「Runtime 详情 → 配置 → 配置应用」，本面板即该入口（此前缺失）。
// 镜像后端 config_apply.py：仅 published 版本可应用（draft/validated → 404 VERSION_NOT_FOUND）；
// 作用域不符 403 / 并发冲突 409 CONFIG_CONFLICT 经 ApiError.userMessage 如实展示；
// dry_run=true → 200 预览（accepted=false、无副作用）；正式下发 202 受理，
// Idempotency-Key 由 client 自动附带（幂等重放 replayed=true）。
const canApplyConfig = auth.hasPermission('configs:publish')
const applyTemplates = ref<ConfigTemplate[]>([])
const applyVersions = ref<ConfigVersion[]>([])
const applyLoading = ref(false)
const applyLoaded = ref(false)
const applyLoadError = ref('')
const applyVersionId = ref('')
const applyPreview = ref<ConfigApplyResult | null>(null)
const applyPreviewing = ref(false)
const applying = ref(false)
/** [MINOR-3] 部署策略选择：后端 ConfigApplyRequest 支持 rolling|immediate（schemas.py），
 * 此前面板硬编码 rolling，immediate 无 UI 入口。 */
const applyStrategy = ref<'rolling' | 'immediate'>('rolling')

/** 可应用版本 = global + 所属分组（runtime_group）+ 本 Runtime 作用域模板下的 published 版本。
 * [MAJOR-1] 镜像后端 config_service._template_applies 的 runtime_group 分支（同 commit 的 MSW
 * apply handler 已实现该分支）：此前仅取 global/runtime，分组作用域的已发布版本在面板不可见，
 * 而本面板是 config:apply 的唯一 UI 入口 → 组模板发布后无法经 UI 应用。 */
const applicableVersions = computed(() => {
  const groupIds = runtime.value?.group_ids ?? []
  const tplIds = new Set(
    applyTemplates.value
      .filter(
        (t) =>
          t.scope_type === 'global' ||
          (t.scope_type === 'runtime' && t.scope_id === runtimeId.value) ||
          (t.scope_type === 'runtime_group' && groupIds.includes(t.scope_id)),
      )
      .map((t) => t.id),
  )
  return applyVersions.value.filter((v) => tplIds.has(v.template_id) && isPublishedVersion(v.status))
})

async function loadApplyVersions(): Promise<void> {
  applyLoading.value = true
  applyLoadError.value = ''
  try {
    const [tplPage, versions] = await Promise.all([
      configApi.templates.list({ page_size: 100 }),
      configApi.versions.listAll(),
    ])
    applyTemplates.value = tplPage.items
    applyVersions.value = versions
    applyLoaded.value = true
    if (!applyVersionId.value || !applicableVersions.value.some((v) => v.id === applyVersionId.value)) {
      applyVersionId.value = applicableVersions.value[0]?.id ?? ''
    }
  } catch (e) {
    applyLoadError.value = errorMessage(e)
  } finally {
    applyLoading.value = false
  }
}

// [MAJOR-1] runtime 详情（group_ids）可能晚于版本列表到达：分组作用域筛选生效后补一次默认选中
watch(applicableVersions, (list) => {
  if (applyLoaded.value && (!applyVersionId.value || !list.some((v) => v.id === applyVersionId.value))) {
    applyVersionId.value = list[0]?.id ?? ''
  }
})
// [MINOR-4] 切换版本即清空上一版本的 DryRun 预览（不得残留旧版本结论误导下发决策）
watch(applyVersionId, () => {
  applyPreview.value = null
})

/** DryRun：dry_run=true 预览（200，accepted=false，不改 Runtime） */
async function previewApply(): Promise<void> {
  if (!applyVersionId.value || applyPreviewing.value || applying.value) return
  applyPreviewing.value = true
  applyPreview.value = null
  try {
    applyPreview.value = await configApi.apply(runtimeId.value, {
      config_version_id: applyVersionId.value,
      deployment_strategy: applyStrategy.value,
      dry_run: true,
    })
  } catch (e) {
    ElMessage.error(errorMessage(e))
  } finally {
    applyPreviewing.value = false
  }
}

/** 正式下发：二次确认后 dry_run=false（202 受理）；防重入 applying */
async function confirmApply(): Promise<void> {
  if (!applyVersionId.value || applying.value || applyPreviewing.value) return
  const v = applicableVersions.value.find((x) => x.id === applyVersionId.value)
  try {
    await ElMessageBox.confirm(
      `确认将配置版本 v${v?.version_no ?? '?'} 应用到 ${runtime.value?.name ?? runtimeId.value}？应用后 Runtime 将按新配置对账生效。`,
      '应用配置',
      { type: 'warning', confirmButtonText: '应用', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  applying.value = true
  try {
    const res = await configApi.apply(runtimeId.value, {
      config_version_id: applyVersionId.value,
      deployment_strategy: applyStrategy.value,
      dry_run: false,
    })
    ElMessage.success(res.replayed ? '应用请求已幂等重放' : `配置应用已受理（操作 ${res.operation_id ?? '—'}）`)
    applyPreview.value = null
    void loadDiff()
    void loadEffective()
    void load()
  } catch (e) {
    ElMessage.error(errorMessage(e))
  } finally {
    applying.value = false
  }
}

// --- 标签（CM-006 / R6-P3-1）：查看 / 编辑 / 删除 ------------------------------
// 权威来源 GET /runtimes/{id}/tags（服务端排序去重）；写走 PUT 整体覆盖（幂等，空数组=清空）。
// 写前预检镜像后端 _normalize_tags（空白压缩/≤32 字符/字符集/大小写去重/≤20 个），
// 服务端仍会再校验一次（400 INVALID_TAG / TOO_MANY_TAGS 经 ApiError.userMessage 原样透传）。
const tags = ref<string[]>([])
const tagsLoading = ref(false)
const tagsError = ref('')
const tagsEditing = ref(false)
const draftTags = ref<string[]>([])
const tagInput = ref('')
const tagInputError = ref('')
const tagsSaving = ref(false)

async function loadTags(): Promise<void> {
  tagsLoading.value = true
  tagsError.value = ''
  try {
    tags.value = (await runtimeTagsApi.get(runtimeId.value)).tags
  } catch (e) {
    tagsError.value = errorMessage(e)
  } finally {
    tagsLoading.value = false
  }
}

function startEditTags(): void {
  draftTags.value = [...tags.value]
  tagInput.value = ''
  tagInputError.value = ''
  tagsEditing.value = true
}

/** 添加草稿标签：单标签预检 + 大小写不敏感查重 + 上限（与后端同口径） */
function addDraftTag(): void {
  const err = validateTag(tagInput.value)
  if (err) {
    tagInputError.value = err.message
    return
  }
  const norm = normalizeTags([tagInput.value])
  if (!norm.ok) {
    tagInputError.value = norm.error.message
    return
  }
  const tag = norm.tags[0]
  if (draftTags.value.some((t) => t.toLowerCase() === tag.toLowerCase())) {
    tagInputError.value = '标签已存在（大小写不敏感）'
    return
  }
  if (draftTags.value.length >= MAX_TAGS_PER_RUNTIME) {
    tagInputError.value = `单台 Runtime 最多 ${MAX_TAGS_PER_RUNTIME} 个标签`
    return
  }
  draftTags.value.push(tag)
  tagInput.value = ''
  tagInputError.value = ''
}

function removeDraftTag(tag: string): void {
  draftTags.value = draftTags.value.filter((t) => t !== tag)
}

async function saveTags(): Promise<void> {
  const norm = normalizeTags(draftTags.value)
  if (!norm.ok) {
    tagInputError.value = norm.error.message
    return
  }
  tagsSaving.value = true
  try {
    const res = await runtimeTagsApi.replace(runtimeId.value, norm.tags)
    tags.value = res.tags
    tagsEditing.value = false
    ElMessage.success('标签已保存')
    // R6-FE-2 MINOR-3：面板已由 PUT 响应回填；详情页不渲染 RuntimeOut.tags，
    // 不再整页 load()（省 GET /runtimes/{id} + /operations 两请求与 loading 闪烁）
  } catch (e) {
    ElMessage.error(errorMessage(e))
  } finally {
    tagsSaving.value = false
  }
}

async function askRemoveTag(tag: string): Promise<void> {
  try {
    await ElMessageBox.confirm(`确认删除标签「${tag}」？`, '删除标签', {
      type: 'warning',
      confirmButtonText: '删除',
    })
  } catch {
    return
  }
  try {
    const res = await runtimeTagsApi.remove(runtimeId.value, tag)
    tags.value = res.tags
    ElMessage.success('已删除标签')
    // R6-FE-2 MINOR-3：同 saveTags —— DELETE 响应已回填，无需整页 load()
  } catch (e) {
    ElMessage.error(errorMessage(e))
  }
}

/** 点击标签 → 列表页服务端 AND 过滤（?tag= 重复键，跨页交集） */
function filterByTag(tag: string): void {
  void router.push({ path: '/runtimes', query: { tag } })
}

// --- 重启 / 重建（§6.3：确认框展示在途任务数，原因必填，二次确认） -------------
const confirmVisible = ref(false)
/** BUG-R4-004：确认对话框承载的操作类型（restart / recreate），复用同一高风险确认模式 */
const confirmOperation = ref<'restart' | 'recreate'>('restart')
/** SEC-007：recreate 统一二次确认（执行者优先；restart 不受影响） */
const hr = useHighRiskConfirmation()
const opDialogRef = ref<{ finish: () => void } | null>(null)

function askOperation(op: 'restart' | 'recreate'): void {
  confirmOperation.value = op
  confirmVisible.value = true
}

async function onOperationConfirmed(payload: { reason: string; grace_period_seconds: number }): Promise<void> {
  const opType = confirmOperation.value
  const params = { ...payload, require_healthy_after: true }
  try {
    // OperationCreate{operation_type, params}（B-04：扁平字段后端不识别）
    // SEC-007：recreate 需凭据（intent={params}，与规范化后参数同形）；restart 保持原路径
    const op =
      opType === 'recreate'
        ? await hr.run(
            {
              action: 'runtime.recreate', targetType: 'runtime',
              targetId: runtimeId.value, targetName: runtime.value?.name,
              intent: { params },
            },
            (cred) =>
              operationsApi.createForRuntime(
                runtimeId.value,
                { operation_type: opType, params },
                { confirmation: cred },
              ),
          )
        : await operationsApi.createForRuntime(runtimeId.value, {
            operation_type: opType,
            params,
          })
    confirmVisible.value = false
    ElMessage.success(opType === 'recreate' ? '重建任务已创建' : '重启任务已创建')
    void router.push({ name: 'job-progress', params: { id: op.id } })
  } catch (e) {
    opDialogRef.value?.finish()
    if (!isConfirmationCancelled(e)) ElMessage.error(errorMessage(e))
  }
}

// --- v1.2 F1（D5/D8）：provision 入口 / deprovision 删卷显式 / purge force 超管 ---
const canWrite = auth.hasPermission('runtimes:write')
const deprovisionVisible = ref(false)
const removeVolumes = ref(false)
const deprovisionBusy = ref(false)
const volumeNames = computed(() => runtimeVolumeNames(runtimeId.value))
/** MAJOR-4：deprovision 被拒（details.manual_command）→ 真实人工清理命令出口 */
const deprovManualVisible = ref(false)
const deprovManualCommand = ref('')
const deprovManualMessage = ref('')

function askDeprovision(): void {
  removeVolumes.value = false
  deprovisionVisible.value = true
}

/** D8：卷默认保留（{} 无需确认）；显式删卷 → runtime.deprovision 二次确认（intent 绑定卷名） */
async function submitDeprovision(): Promise<void> {
  const body = removeVolumes.value
    ? { remove_volumes: true, volume_names: volumeNames.value }
    : {}
  const key = `deprov-${runtimeId.value}-${Date.now()}`
  deprovisionBusy.value = true
  try {
    const op = removeVolumes.value
      ? await hr.run(
          {
            action: 'runtime.deprovision',
            targetType: 'runtime',
            targetId: runtimeId.value,
            targetName: runtime.value?.name,
            intent: deprovisionIntent({ remove_volumes: true, volume_names: volumeNames.value }),
          },
          (cred) => provisioningApi.deprovision(runtimeId.value, body, { idempotencyKey: key, confirmation: cred }),
        )
      : await provisioningApi.deprovision(runtimeId.value, body, { idempotencyKey: key })
    deprovisionVisible.value = false
    ElMessage.success(removeVolumes.value ? '容器清理任务已创建（含删卷，已二次确认）' : '容器清理任务已创建（数据卷保留）')
    void router.push({ name: 'job-progress', params: { id: op.id } })
  } catch (e) {
    // MAJOR-4：NODE_PROVISION_UNSUPPORTED 等拒绝携带 details.manual_command →
    // 弹真实人工清理命令对话框（ManualCommandPanel，一处实现）；无命令退回 toast。
    if (!isConfirmationCancelled(e)) {
      const manual = e instanceof ApiError ? manualCommandFromDetails(e.details) : ''
      if (manual) {
        deprovManualCommand.value = manual
        deprovManualMessage.value = errorMessage(e)
        deprovManualVisible.value = true
      } else {
        ElMessage.error(errorMessage(e))
      }
    }
  } finally {
    deprovisionBusy.value = false
  }
}

/** D8-2：purge 遇容器 409 → 引导先 deprovision；force 仅超管 + runtime.purge_force 二次确认 */
async function askPurge(): Promise<void> {
  try {
    await runtimesApi.purge(runtimeId.value)
    ElMessage.success('已物理删除')
    void router.push({ name: 'runtimes' })
    return
  } catch (e) {
    if (!(e instanceof ApiError) || e.code !== 'RUNTIME_CONTAINER_PRESENT') {
      ElMessage.error(errorMessage(e))
      return
    }
    const d = (e.details ?? {}) as Record<string, unknown>
    try {
      await ElMessageBox.confirm(
        '该 Runtime 的容器可能仍在目标 Node 上：请先「清理容器（deprovision）」或人工清理。强制物理删除仅限系统管理员，且容器需人工清理（孤儿容器后果自负）。',
        '容器可能未清理',
        { type: 'warning', confirmButtonText: '强制删除（超管）', cancelButtonText: '返回', confirmButtonClass: 'el-button--danger' },
      )
    } catch {
      return
    }
    try {
      await hr.run(
        {
          action: 'runtime.purge_force',
          targetType: 'runtime',
          targetId: runtimeId.value,
          targetName: runtime.value?.name,
          intent: { force: true, container_presence: d.container_presence ?? 'unknown', container_name: d.container_name ?? null },
        },
        (cred) => runtimesApi.purge(runtimeId.value, { force: true, confirmation: cred }),
      )
      ElMessage.success('已强制物理删除（容器需人工清理，审计已留痕）')
      void router.push({ name: 'runtimes' })
    } catch (e2) {
      if (!isConfirmationCancelled(e2)) ElMessage.error(errorMessage(e2))
    }
  }
}

const SOURCE_LABEL: Record<ConfigSource, string> = {
  global: '公司默认',
  runtime_group: '组模板',
  runtime: 'Runtime 覆盖',
  effective: '生效',
}
const DIFF_TYPE_LABEL: Record<string, { label: string; tag: 'success' | 'danger' | 'warning' | 'info' }> = {
  added: { label: '新增', tag: 'success' },
  removed: { label: '移除', tag: 'danger' },
  changed: { label: '变更', tag: 'warning' },
  unchanged: { label: '未变', tag: 'info' },
}

onMounted(async () => {
  await Promise.all([load(), loadTags()])
})
</script>

<template>
  <div class="fa-page">
    <div class="fa-page-header">
      <div>
        <h2 class="fa-page-title">
          <el-button link @click="router.push({ name: 'runtimes' })">←</el-button>
          {{ runtime?.name ?? 'Runtime 详情' }}
          <StatusTag v-if="runtime" :display="deviceStatusDisplay(runtime.status)" />
        </h2>
        <p class="fa-page-desc fa-mono">{{ runtimeId }}</p>
      </div>
      <div class="fa-toolbar">
        <el-button @click="router.push({ name: 'runtime-metrics', params: { id: runtimeId } })">指标与日志</el-button>
        <el-button
          v-if="canOperate"
          type="danger"
          :disabled="!runtime || runtime.status === 'revoked'"
          @click="askOperation('restart')"
        >
          重启 Runtime
        </el-button>
        <!-- BUG-R4-004：重建入口（recreate），与重启同权限/同高风险确认模式 -->
        <el-button
          v-if="canOperate"
          type="warning"
          :disabled="!runtime || runtime.status === 'revoked'"
          @click="askOperation('recreate')"
        >
          重建 Runtime
        </el-button>
        <!-- v1.2 F1（D5）：pending → provisioning 向导 -->
        <el-button
          v-if="canWrite && runtime?.status === 'pending'"
          type="primary"
          data-test="provision-entry-btn"
          @click="router.push({ name: 'runtime-provision', params: { id: runtimeId } })"
        >
          供给容器
        </el-button>
        <!-- v1.2 F1（D8）：deprovision（卷默认保留；显式删卷需二次确认） -->
        <el-button
          v-if="canWrite && runtime && (DEPROVISIONABLE_RUNTIME_STATUSES as readonly string[]).includes(runtime.status)"
          type="warning"
          plain
          data-test="deprovision-btn"
          @click="askDeprovision"
        >
          清理容器
        </el-button>
        <!-- v1.2 F1（D8-2）：revoked 物理删除；容器在场 → force 超管二次确认 -->
        <!-- MINOR：物理删除仅系统管理员前置可见（后端 PURGE_FORCE_FORBIDDEN 兜底） -->
        <el-button
          v-if="canWrite && auth.hasRole('system_admin') && runtime?.status === 'revoked'"
          type="danger"
          plain
          data-test="purge-force-btn"
          @click="askPurge"
        >
          物理删除
        </el-button>
      </div>
    </div>

    <PageState :loading="loading" :error="loadError" :error-code="loadErrorCode" @retry="load">
      <el-tabs v-model="activeTab" @tab-change="onTabChange">
        <!-- 概览 -->
        <el-tab-pane label="概览" name="overview">
          <el-descriptions v-if="runtime" :column="2" border>
            <el-descriptions-item label="所属 Node">
              <span class="fa-mono">{{ runtime.node_id ?? '—（未绑定）' }}</span>
            </el-descriptions-item>
            <el-descriptions-item label="Runtime 版本">
              {{ runtime.runtime_version || '—' }}
              <span v-if="runtime.protocol_version" class="fa-muted">（协议 {{ runtime.protocol_version }}）</span>
            </el-descriptions-item>
            <el-descriptions-item label="期望版本">
              <el-tooltip v-if="runtime.desired_version_id" :content="runtime.desired_version_id" placement="top">
                <span class="fa-mono">{{ shortSha(runtime.desired_version_id) }}</span>
              </el-tooltip>
              <span v-else>—</span>
            </el-descriptions-item>
            <!-- D10 UX：applied_version = Runtime 实时生效版本（区别于版本生命周期态「应用中/已应用」） -->
            <el-descriptions-item label="已应用版本">
              <template v-if="runtime.applied_version_id">
                <el-tag type="success" size="small" effect="dark" data-test="applied-version-badge">生效中</el-tag>
                <el-tooltip :content="runtime.applied_version_id" placement="top">
                  <span class="fa-mono" style="margin-left: 6px">{{ shortSha(runtime.applied_version_id) }}</span>
                </el-tooltip>
              </template>
              <span v-else class="fa-muted">—</span>
            </el-descriptions-item>
            <el-descriptions-item label="配置状态">
              <StatusTag :display="reconcileDisplay(runtime.config_status)" />
            </el-descriptions-item>
            <el-descriptions-item label="在途任务数">{{ runtime.in_flight_tasks }}</el-descriptions-item>
            <el-descriptions-item label="有效配置 SHA-256">
              <span class="fa-mono">{{ shortSha(runtime.effective_config_sha256) }}</span>
            </el-descriptions-item>
            <el-descriptions-item label="最近心跳">{{ formatDateTime(runtime.last_seen_at) }}</el-descriptions-item>
            <el-descriptions-item label="能力">
              <template v-if="(runtime.capabilities ?? []).length > 0">
                <el-tag v-for="c in runtime.capabilities ?? []" :key="c" size="small" class="rt-tag">{{ c }}</el-tag>
              </template>
              <span v-else class="fa-muted">未上报</span>
            </el-descriptions-item>
            <el-descriptions-item label="所属分组">
              <template v-if="(runtime.group_ids ?? []).length > 0">
                <el-tag v-for="g in runtime.group_ids ?? []" :key="g" size="small" type="info" class="rt-tag">{{ g }}</el-tag>
              </template>
              <span v-else class="fa-muted">—</span>
            </el-descriptions-item>
            <el-descriptions-item label="创建时间">{{ formatDateTime(runtime.created_at) }}</el-descriptions-item>
            <el-descriptions-item label="更新时间">{{ formatDateTime(runtime.updated_at) }}</el-descriptions-item>
          </el-descriptions>

          <!-- CM-006 / R6-P3-1：标签查看/编辑入口（服务端规范化 + 字符集校验） -->
          <div class="rt-tags-header">
            <h3 class="rt-section-title">标签</h3>
            <el-button
              v-if="canEditTags && !tagsEditing"
              size="small"
              data-test="tags-edit-btn"
              @click="startEditTags"
            >
              编辑
            </el-button>
          </div>
          <div v-loading="tagsLoading" data-test="tags-panel">
            <el-alert v-if="tagsError" type="error" :closable="false" show-icon style="margin-bottom: 8px">
              {{ tagsError }}
              <el-button link type="primary" @click="loadTags">重试</el-button>
            </el-alert>
            <!-- 查看态：点击标签 → 列表页 ?tag= 服务端过滤；× 删除（写权限） -->
            <template v-else-if="!tagsEditing">
              <template v-if="tags.length > 0">
                <el-tag
                  v-for="t in tags"
                  :key="t"
                  :closable="canEditTags"
                  disable-transitions
                  role="button"
                  tabindex="0"
                  class="rt-tag rt-tag-click"
                  :data-test="`tag-item-${t}`"
                  :aria-label="`按标签 ${t} 筛选 Runtime 列表`"
                  @click="filterByTag(t)"
                  @keydown.enter="filterByTag(t)"
                  @keydown.space.prevent="filterByTag(t)"
                  @close="askRemoveTag(t)"
                >
                  {{ t }}
                </el-tag>
                <p class="fa-muted rt-tags-hint">
                  点击标签可按标签筛选 Runtime 列表（服务端交集）{{ canEditTags ? '；点击 × 删除单个标签' : '' }}
                </p>
              </template>
              <el-empty v-else description="暂无标签" :image-size="60" />
            </template>
            <!-- 编辑态：草稿增删 → PUT 整体覆盖（空数组 = 清空） -->
            <div v-else class="rt-tags-edit" data-test="tags-edit">
              <div class="rt-tags-draft">
                <el-tag
                  v-for="t in draftTags"
                  :key="t"
                  closable
                  disable-transitions
                  class="rt-tag"
                  :data-test="`draft-tag-${t}`"
                  @close="removeDraftTag(t)"
                >
                  {{ t }}
                </el-tag>
                <span v-if="draftTags.length === 0" class="fa-muted">暂无标签（保存将清空）</span>
              </div>
              <div class="rt-tags-input-row">
                <el-input
                  v-model="tagInput"
                  placeholder="新标签：字母/数字/下划线/空格与 . : + -，≤32 字符"
                  style="width: 340px"
                  data-test="tag-input"
                  @keyup.enter="addDraftTag"
                />
                <el-button data-test="tag-add-btn" @click="addDraftTag">添加</el-button>
                <span class="fa-muted">{{ draftTags.length }} / {{ MAX_TAGS_PER_RUNTIME }}</span>
              </div>
              <p v-if="tagInputError" class="rt-tag-error" data-test="tag-input-error">{{ tagInputError }}</p>
              <div class="rt-tags-actions">
                <el-button type="primary" :loading="tagsSaving" data-test="tags-save-btn" @click="saveTags">保存</el-button>
                <el-button :disabled="tagsSaving" data-test="tags-cancel-btn" @click="tagsEditing = false">取消</el-button>
              </div>
            </div>
          </div>

          <h3 class="rt-section-title">组件健康（模型 / Channel / MCP）</h3>
          <!-- M-04：RuntimeOut/RuntimeStateOut 均无 components 字段，后端未上报 → 显式提示，禁止虚构 -->
          <el-alert type="info" :closable="false" show-icon>
            组件健康明细后端未上报（RuntimeOut 不含 components 字段）；待后端补充后自动展示，当前仅整体状态与配置对账状态可用。
          </el-alert>
        </el-tab-pane>

        <!-- 配置：desired/applied diff + 三级继承有效配置 -->
        <el-tab-pane label="配置" name="config">
          <!-- DEF-017/UI-04：跳转配置发布中心，预筛本 Runtime 作用域模板 -->
          <div class="fa-toolbar" style="margin-bottom: 8px">
            <el-button type="primary" @click="router.push({ name: 'config-publish', query: { scope_type: 'runtime', scope_id: runtimeId } })">去配置</el-button>
            <span class="fa-muted">前往配置发布中心：为 {{ runtime?.name ?? runtimeId }} 建模板 → 建版本 → 校验 → 发布（已按本 Runtime 作用域预筛）</span>
          </div>

          <!-- [P3-3] 配置应用：发布对话框文案指向的 DryRun / 下发入口（configs:publish 门禁） -->
          <h3 class="rt-section-title">配置应用</h3>
          <div v-loading="applyLoading" style="margin-bottom: 12px">
            <el-alert v-if="applyLoadError" type="error" :closable="false" style="margin-bottom: 8px" data-test="apply-load-error">
              <template #title>
                可应用版本加载失败：{{ applyLoadError }}
                <el-button link type="primary" @click="loadApplyVersions">重试</el-button>
              </template>
            </el-alert>
            <template v-if="canApplyConfig">
              <div class="fa-toolbar" style="margin-bottom: 8px">
                <el-select
                  v-model="applyVersionId"
                  placeholder="选择已发布配置版本"
                  style="width: 340px"
                  :disabled="applying || applyPreviewing"
                  data-test="apply-version-select"
                >
                  <el-option
                    v-for="v in applicableVersions"
                    :key="v.id"
                    :label="`v${v.version_no} · ${v.change_summary || v.id.slice(0, 8)}${v.id === runtime?.applied_version_id ? ' · 生效中' : ''}`"
                    :value="v.id"
                  />
                </el-select>
                <!-- [MINOR-3] 部署策略选择（镜像后端 rolling|immediate），随 DryRun/Apply 请求透传 -->
                <el-radio-group
                  v-model="applyStrategy"
                  :disabled="applying || applyPreviewing"
                  data-test="apply-strategy"
                  size="small"
                >
                  <el-radio-button value="rolling">滚动（rolling）</el-radio-button>
                  <el-radio-button value="immediate">立即（immediate）</el-radio-button>
                </el-radio-group>
                <el-button
                  :loading="applyPreviewing"
                  :disabled="!applyVersionId || applying"
                  data-test="apply-dry-run"
                  @click="previewApply"
                >DryRun 预览</el-button>
                <el-button
                  type="primary"
                  :loading="applying"
                  :disabled="!applyVersionId || applyPreviewing"
                  data-test="apply-confirm"
                  @click="confirmApply"
                >应用配置</el-button>
                <span class="fa-muted">仅已发布版本可应用（global / 所属分组 / 本 Runtime 作用域）；DryRun 不改动 Runtime</span>
              </div>
              <el-empty
                v-if="applyLoaded && applicableVersions.length === 0"
                description="暂无可应用的已发布配置版本（global / 所属分组 / 本 Runtime 作用域）；请先在配置发布中心发布"
                :image-size="60"
              />
              <template v-if="applyPreview">
                <el-alert
                  :type="applyPreview.accepted ? 'success' : 'info'"
                  :closable="false"
                  style="margin-bottom: 8px"
                  data-test="apply-preview-result"
                >
                  <template #title>
                    DryRun 结果：变更分类 {{ applyPreview.change_class }} · 目标 v{{ applyPreview.desired_version_no }}
                    <template v-if="applyPreview.previous_applied_version_id"> · 当前已应用 {{ shortSha(applyPreview.previous_applied_version_id) }}</template>
                  </template>
                  <div v-if="applyPreview.warnings && applyPreview.warnings.length">
                    警告：{{ applyPreview.warnings.map((w) => JSON.stringify(w)).join('；') }}
                  </div>
                </el-alert>
                <pre
                  v-if="applyPreview.dry_run"
                  class="fa-mono"
                  style="max-height: 260px; overflow: auto; background: var(--el-fill-color-light); padding: 8px; border-radius: 4px; font-size: 12px"
                  data-test="apply-preview-payload"
                >{{ JSON.stringify(applyPreview.dry_run, null, 2) }}</pre>
              </template>
            </template>
            <el-alert v-else type="info" :closable="false">
              当前角色无 configs:publish 权限，不可应用配置（可查看上方差异与生效配置）。
            </el-alert>
          </div>

          <h3 class="rt-section-title">desired / applied 差异</h3>
          <div v-loading="diffLoading">
            <template v-if="diff">
              <p class="fa-muted">
                左（已应用）：<span class="fa-mono">{{ diff.left ? shortSha(diff.left) : '—' }}</span>
                → 右（期望）：<span class="fa-mono">{{ diff.right ? shortSha(diff.right) : '—' }}</span>
              </p>
              <el-alert v-if="diffEntries.length === 0" type="success" :closable="false">
                期望配置与已应用配置一致，无差异。
              </el-alert>
              <el-table v-else :data="diffEntries" stripe>
                <el-table-column prop="path" label="字段路径" min-width="220">
                  <template #default="{ row }"><span class="fa-mono">{{ row.path }}</span></template>
                </el-table-column>
                <el-table-column label="变更" width="90">
                  <template #default="{ row }">
                    <el-tag :type="(DIFF_TYPE_LABEL[row.type]?.tag ?? 'info')" size="small">
                      {{ DIFF_TYPE_LABEL[row.type]?.label ?? row.type }}
                    </el-tag>
                  </template>
                </el-table-column>
                <el-table-column label="已应用值" min-width="180">
                  <template #default="{ row }"><span class="fa-mono">{{ formatDiffValue(row.oldValue) }}</span></template>
                </el-table-column>
                <el-table-column label="期望值" min-width="180">
                  <template #default="{ row }"><span class="fa-mono">{{ formatDiffValue(row.newValue) }}</span></template>
                </el-table-column>
              </el-table>
            </template>
            <el-empty v-else-if="!diffLoading" description="差异加载失败或暂无数据" />
          </div>

          <!-- t_70312917：视觉能力（图片输入）如实展示，与运行期 resolve_vision_route 同源 -->
          <h3 class="rt-section-title">视觉能力（图片输入）</h3>
          <div v-loading="effectiveLoading">
            <template v-if="visionRoute">
              <el-alert
                v-if="visionRoute.error"
                type="error"
                :closable="false"
                data-test="runtime-vision-error"
                title="视觉配置无效（运行期 fail-closed，按不支持图片输入处理）"
                :description="visionRoute.error"
              />
              <el-alert
                v-else-if="!visionRoute.enabled"
                type="warning"
                :closable="false"
                data-test="runtime-vision-disabled"
                :title="`${TEXT_ONLY_IMAGE_WARNING}（${mainModelName || '主模型未填写'}）`"
                :description="TEXT_ONLY_IMAGE_NOTE"
              />
              <el-alert
                v-else
                type="success"
                :closable="false"
                data-test="runtime-vision-enabled"
              >
                <template #title>
                  <el-tag size="small" style="margin-right: 6px">{{ visionModeLabel(visionRoute.mode) }}</el-tag>
                  {{ visionRouteSummary(visionRoute) }}
                </template>
                <div v-if="visionRoute.mode === 'delegated'">
                  视觉端点：{{ visionRoute.name }} → {{ visionRoute.base_url }}（{{ visionRoute.model }}）；
                  对话端点：主模型 {{ mainModelName || '未填写' }}。
                </div>
                <div>上限：{{ visionRoute.max_images }} 张 / 单张 {{ formatBytesMiB(visionRoute.max_bytes) }}。</div>
              </el-alert>
            </template>
            <el-empty v-else-if="!effectiveLoading" description="生效配置未就绪，视觉能力未知" :image-size="60" />
          </div>

          <h3 class="rt-section-title">三级继承有效配置</h3>
          <div v-loading="effectiveLoading">
            <template v-if="effective">
              <p class="fa-muted">
                生效配置 SHA-256：<span class="fa-mono">{{ shortSha(effective.sha256) }}</span>
              </p>
              <el-table :data="effective.layers" stripe size="small" style="margin-bottom: 12px" :row-class-name="effectiveRowClass">
                <el-table-column label="继承层" width="140">
                  <template #default="{ row }">{{ SOURCE_LABEL[(row.scope_type as ConfigSource)] ?? row.scope_type }}</template>
                </el-table-column>
                <el-table-column prop="name" label="配置名称" min-width="160" />
                <el-table-column label="版本" width="150">
                  <template #default="{ row }">
                    {{ row.version_no !== null ? `v${row.version_no}` : '—' }}
                    <!-- D10 UX：标注当前 applied_version —— 多版本中真正在跑的那一个（Runtime 实时生效态） -->
                    <el-tag
                      v-if="row.version_id && row.version_id === runtime?.applied_version_id"
                      type="success" size="small" effect="dark" style="margin-left: 6px"
                      data-test="effective-applied-badge"
                    >
                      生效中
                    </el-tag>
                  </template>
                </el-table-column>
                <el-table-column label="作用域 ID" min-width="160">
                  <template #default="{ row }"><span class="fa-mono">{{ row.scope_id }}</span></template>
                </el-table-column>
              </el-table>
              <p class="fa-muted" style="font-size: 12px; margin: -6px 0 12px">
                「生效中」= 本 Runtime 实时应用的版本（applied_version）；配置发布中心版本列表的「应用中/已应用」是版本生命周期态，不代表该版本正在本 Runtime 上运行。
              </p>
              <!-- t_e8b3677c：Profile 内联 manifest（发布期生成，随配置下发生效于对话） -->
              <template v-if="effectiveProfile">
                <h4 class="rt-profile-title">Profile 内联（body.profile，发布期生成）</h4>
                <p class="fa-muted">
                  {{ effectiveProfile.profile_name ?? effectiveProfile.profile_slug ?? effectiveProfile.profile_id ?? '—' }}
                  <template v-if="effectiveProfile.profile_slug">（{{ effectiveProfile.profile_slug }}）</template>
                  · 拼装提示词 {{ effectiveProfile.prompt_chars ?? '—' }} / {{ effectiveProfile.prompt_limit ?? '—' }} 字符
                  · 按 SOUL→AGENTS→SKILL 注入对话 system_prompt，回滚配置版本即回滚 Profile
                </p>
                <el-table v-if="profileManifest.length" :data="profileManifest" stripe size="small" style="margin-bottom: 12px">
                  <el-table-column prop="kind" label="类型" width="90" />
                  <el-table-column prop="path" label="制品路径" min-width="220">
                    <template #default="{ row }"><span class="fa-mono">{{ row.path }}</span></template>
                  </el-table-column>
                  <el-table-column label="版本" width="80">
                    <template #default="{ row }">v{{ row.version }}</template>
                  </el-table-column>
                  <el-table-column label="SHA-256" min-width="140">
                    <template #default="{ row }">
                      <el-tooltip :content="row.sha256" placement="top">
                        <span class="fa-mono">{{ shortSha(row.sha256) }}</span>
                      </el-tooltip>
                    </template>
                  </el-table-column>
                </el-table>
                <el-alert v-else type="info" :closable="false" style="margin-bottom: 12px">
                  body.profile 未返回 manifest 字段，无法展示制品清单。
                </el-alert>
              </template>
              <el-table :data="effectiveRows" stripe size="small">
                <el-table-column prop="path" label="字段路径" min-width="240">
                  <template #default="{ row }"><span class="fa-mono">{{ row.path }}</span></template>
                </el-table-column>
                <el-table-column prop="value" label="生效值" min-width="240">
                  <template #default="{ row }"><span class="fa-mono">{{ row.value }}</span></template>
                </el-table-column>
              </el-table>
            </template>
            <el-empty v-else-if="!effectiveLoading" description="有效配置加载失败或暂无数据" />
          </div>
        </el-tab-pane>

        <!-- 最近操作 -->
        <el-tab-pane label="最近操作" name="operations">
          <el-table :data="operations" stripe>
            <el-table-column label="类型" width="120">
              <template #default="{ row }">{{ OPERATION_TYPE_LABELS[row.operation_type] ?? row.operation_type }}</template>
            </el-table-column>
            <el-table-column label="状态" width="110">
              <template #default="{ row }"><StatusTag :display="operationDisplay(row.status)" /></template>
            </el-table-column>
            <el-table-column label="发起人" width="140">
              <template #default="{ row }">{{ row.requested_by ?? '—' }}</template>
            </el-table-column>
            <el-table-column label="创建时间" width="170">
              <template #default="{ row }">{{ formatDateTime(row.created_at) }}</template>
            </el-table-column>
            <el-table-column label="错误" min-width="200">
              <template #default="{ row }">
                <!-- W4-FIX P3-2：error_code 与 error_message 独立可空——仅有 message 的
                     失败行（如镜像拉取超时）也必须展示，不得因 code 空而落「—」 -->
                <span
                  v-if="row.error_code || row.error_message"
                  class="fa-mono"
                  data-test="recent-op-error"
                >{{ [row.error_code, row.error_message].filter(Boolean).join(' ') }}</span>
                <span v-else>—</span>
              </template>
            </el-table-column>
            <el-table-column label="" width="90">
              <template #default="{ row }">
                <el-button link type="primary" @click="router.push({ name: 'job-progress', params: { id: row.id } })">
                  详情
                </el-button>
              </template>
            </el-table-column>
          </el-table>
        </el-tab-pane>
      </el-tabs>
    </PageState>

    <OperationConfirmDialog
      ref="opDialogRef"
      v-model="confirmVisible"
      :operation-type="confirmOperation"
      :runtime="runtime"
      :node="null"
      @confirm="onOperationConfirmed"
    />

    <!-- MAJOR-4：deprovision 被拒 → 真实人工清理命令出口（details.manual_command，ManualCommandPanel 一处实现） -->
    <el-dialog v-model="deprovManualVisible" title="人工清理命令（deprovision 被拒）" width="640px" data-test="deprovision-manual-dialog">
      <el-alert type="warning" :closable="false" :title="deprovManualMessage" style="margin-bottom: 12px" />
      <ManualCommandPanel :command="deprovManualCommand" :message="deprovManualMessage" test-id="deprovision-manual" />
      <template #footer>
        <el-button type="primary" data-test="deprovision-manual-close" @click="deprovManualVisible = false">关闭</el-button>
      </template>
    </el-dialog>

    <!-- v1.2 F1（D8）：deprovision 对话框——卷默认保留，显式删卷不可恢复 -->
    <el-dialog v-model="deprovisionVisible" title="清理容器（deprovision）" width="540px">
      <el-alert
        type="warning"
        :closable="false"
        title="数据卷默认保留（D8）"
        description="停止并删除容器；数据卷保留以便重新 provision。显式删除数据卷不可恢复，需二次确认。"
        style="margin-bottom: 12px"
      />
      <el-checkbox v-model="removeVolumes" data-test="deprovision-remove-volumes">
        同时删除数据卷（{{ volumeNames.join('、') }}）——不可恢复
      </el-checkbox>
      <template #footer>
        <el-button data-test="deprovision-cancel" @click="deprovisionVisible = false">取消</el-button>
        <el-button type="danger" :loading="deprovisionBusy" data-test="deprovision-submit" @click="submitDeprovision">
          确认清理
        </el-button>
      </template>
    </el-dialog>

    <!-- SEC-007 高风险操作统一二次确认（容器重建） -->
    <HighRiskConfirmDialog
      v-bind="hr.dialogProps.value"
      @confirm="hr.confirmAndExecute"
      @cancel="hr.cancel"
    />
  </div>
</template>

<style scoped lang="scss">
.rt-section-title {
  margin: 20px 0 12px;
  font-size: 15px;
}
.rt-tag {
  margin-right: 6px;
}
.rt-profile-title {
  margin: 16px 0 8px;
  font-size: 14px;
}
.rt-tags-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  .rt-section-title {
    margin-bottom: 0;
  }
}
.rt-tag-click {
  cursor: pointer;
}
.rt-tags-hint {
  margin-top: 8px;
  font-size: 12px;
}
.rt-tags-edit {
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.rt-tags-draft {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  align-items: center;
}
.rt-tags-input-row {
  display: flex;
  gap: 8px;
  align-items: center;
}
.rt-tag-error {
  margin: 0;
  color: var(--el-color-danger);
  font-size: 12px;
}
.rt-tags-actions {
  display: flex;
  gap: 8px;
}
/* D10 UX：当前 applied_version 所在继承层高亮（生效配置面板） */
:deep(.effective-applied-row) {
  background-color: var(--el-color-success-light-9);
}
:deep(.effective-applied-row td.el-table__cell) {
  background-color: var(--el-color-success-light-9);
}
</style>