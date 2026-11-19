<script setup lang="ts">
/** UI-08 / UI-13 配置版本管理：创建草稿 → JSON 编辑 → 校验 → Compare → 发布（预览：差异+影响范围+变更类型+灰度策略）→ Rollback
 *  发布生成 config_apply Job，JobProgressPanel 跟踪至终态（§6.3）。 */
import { onMounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import { configApi } from '@/api/modules/config'
import { runtimesApi } from '@/api/modules/runtimes'
import { ApiError } from '@/api/client'
import { useAsyncData, errorMessage } from '@/composables/useAsyncData'
import { useAuthStore } from '@/stores/auth'
import { formatDateTime } from '@/utils/format'
import { CONFIG_VERSION_DISPLAY } from '@/utils/stateMachine'
import { CHANGE_TYPE_LABELS } from '@/utils/configChange'
import PageState from '@/components/PageState.vue'
import StatusTag from '@/components/StatusTag.vue'
import DiffViewer from '@/components/DiffViewer.vue'
import JobProgressPanel from '@/components/JobProgressPanel.vue'
import type {
  ChangeType, ConfigPreview, ConfigTemplate, ConfigVersion, DeploymentStrategy,
  Page, PublishResult, RuntimeInfo, ValidateResult,
} from '@/api/types'

const auth = useAuthStore()
const route = useRoute()
const router = useRouter()
const canEdit = auth.hasPermission('config:edit')
const canValidate = auth.hasPermission('config:validate')
const canPublish = auth.hasPermission('config:publish')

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
    status: statusFilter.value || undefined,
    template_id: templateFilter.value || undefined,
    sort_by: 'created_at', sort_order: 'desc',
  }),
  (p) => p.items.length === 0,
)
watch([statusFilter, templateFilter], () => { page.value = 1; void list.reload() })

async function loadRefs(): Promise<void> {
  try {
    templates.value = (await configApi.templates.list({ page_size: 100 })).items
  } catch { templates.value = [] }
  try {
    runtimes.value = (await runtimesApi.list({ page_size: 200 })).items.filter((r) => r.status !== 'revoked')
  } catch { runtimes.value = [] }
  try {
    groups.value = (await runtimesApi.groups.list({ page_size: 100 })).items
  } catch { groups.value = [] }
}

// --- 创建草稿 ----------------------------------------------------------------
const createVisible = ref(false)
const creating = ref(false)
const createForm = reactive({ template_id: '', change_summary: '', base_version_id: '' })
const createJson = ref('')
const createJsonError = ref<string | null>(null)

async function openCreate(): Promise<void> {
  createForm.template_id = templates.value[0]?.id ?? ''
  createForm.change_summary = ''
  createForm.base_version_id = ''
  createJsonError.value = null
  await fillCreateJson()
  createVisible.value = true
}

async function fillCreateJson(): Promise<void> {
  if (createForm.base_version_id) {
    try {
      const base = await configApi.versions.get(createForm.base_version_id)
      createJson.value = JSON.stringify(base.body, null, 2)
      return
    } catch (e) { ElMessage.error(errorMessage(e)) }
  }
  const tpl = templates.value.find((t) => t.id === createForm.template_id)
  createJson.value = tpl ? JSON.stringify(tpl.body, null, 2) : ''
}

async function submitCreate(): Promise<void> {
  createJsonError.value = null
  let body: unknown
  try {
    body = JSON.parse(createJson.value)
  } catch (e) {
    createJsonError.value = `JSON 解析失败：${errorMessage(e)}`
    return
  }
  if (!createForm.template_id || !createForm.change_summary.trim()) {
    ElMessage.warning('请选择模板并填写变更说明')
    return
  }
  creating.value = true
  try {
    const created = await configApi.versions.create({
      template_id: createForm.template_id,
      // eslint-disable-next-line @typescript-eslint/no-explicit-any
      body: body as any,
      change_summary: createForm.change_summary.trim(),
      base_version_id: createForm.base_version_id || null,
    })
    ElMessage.success(`草稿 v${created.version_no} 已创建`)
    createVisible.value = false
    await list.reload()
  } catch (e) {
    ElMessage.error(errorMessage(e))
  } finally {
    creating.value = false
  }
}

// --- JSON 编辑（仅草稿） -------------------------------------------------------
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
  let body: unknown
  try {
    body = JSON.parse(editJson.value)
  } catch (e) {
    editJsonError.value = `JSON 解析失败：${errorMessage(e)}`
    return
  }
  editSaving.value = true
  try {
    await configApi.versions.update(
      editVersion.value.id,
      // eslint-disable-next-line @typescript-eslint/no-explicit-any
      { body: body as any, change_summary: editSummary.value },
      { ifMatch: editVersion.value.etag },
    )
    ElMessage.success('草稿已保存')
    editVisible.value = false
    await list.reload()
  } catch (e) {
    if (e instanceof ApiError && e.code === 'ETAG_MISMATCH') {
      ElMessage.error('版本已被他人修改，请刷新后重试')
      await list.reload()
      editVisible.value = false
    } else {
      ElMessage.error(errorMessage(e))
    }
  } finally {
    editSaving.value = false
  }
}

// --- 校验 -------------------------------------------------------------------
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
    await list.reload()
  } catch (e) {
    ElMessage.error(errorMessage(e))
    validateVisible.value = false
  } finally {
    validating.value = false
  }
}

// --- Compare ----------------------------------------------------------------
const compareVisible = ref(false)
const compareLeftId = ref('')
const compareRightId = ref('')
const compareLeft = ref<ConfigVersion | null>(null)
const compareRight = ref<ConfigVersion | null>(null)
const compareLoading = ref(false)

async function openCompare(v: ConfigVersion): Promise<void> {
  const all = (await configApi.versions.list({ template_id: v.template_id, page_size: 100 })).items
  compareLeftId.value = all.find((x) => x.status === 'published' && x.id !== v.id)?.id ?? all[all.length - 1]?.id ?? ''
  compareRightId.value = v.id
  compareVisible.value = true
  await loadCompare()
}

async function loadCompare(): Promise<void> {
  if (!compareLeftId.value || !compareRightId.value) return
  compareLoading.value = true
  try {
    const [l, r] = await Promise.all([
      configApi.versions.get(compareLeftId.value),
      configApi.versions.get(compareRightId.value),
    ])
    compareLeft.value = l
    compareRight.value = r
  } catch (e) {
    ElMessage.error(errorMessage(e))
  } finally {
    compareLoading.value = false
  }
}

// --- 发布（UI-13 预览 + 灰度策略） ----------------------------------------------
const publishVisible = ref(false)
const publishVersion = ref<ConfigVersion | null>(null)
const publishForm = reactive({
  target_mode: 'runtime' as 'runtime' | 'group',
  group_id: '',
  target_runtime_ids: [] as string[],
  strategy: 'canary' as DeploymentStrategy,
  dry_run: false,
})
const preview = ref<ConfigPreview | null>(null)
const previewLoading = ref(false)
const publishing = ref(false)
const publishResult = ref<PublishResult | null>(null)
const publishJobId = ref<string | null>(null)

const STRATEGY_LABEL: Record<DeploymentStrategy, string> = {
  canary: '灰度（Canary）',
  rolling: '滚动（Rolling）',
  all_at_once: '全量一次',
}
const CHANGE_TYPE_TAG: Record<ChangeType, 'success' | 'warning' | 'danger'> = {
  hot_reload: 'success',
  component_restart: 'warning',
  container_recreate: 'danger',
}

function openPublish(v: ConfigVersion): void {
  publishVersion.value = v
  publishForm.target_mode = v.scope_type === 'runtime_group' ? 'group' : 'runtime'
  publishForm.group_id = v.scope_type === 'runtime_group' ? v.scope_id : ''
  publishForm.target_runtime_ids = v.scope_type === 'runtime' ? [v.scope_id] : []
  publishForm.strategy = 'canary'
  publishForm.dry_run = false
  preview.value = null
  publishResult.value = null
  publishJobId.value = null
  publishVisible.value = true
}

async function runPreview(): Promise<void> {
  if (!publishVersion.value) return
  previewLoading.value = true
  try {
    preview.value = await configApi.versions.preview(publishVersion.value.id, {
      group_id: publishForm.target_mode === 'group' ? publishForm.group_id || undefined : undefined,
      target_runtime_ids: publishForm.target_mode === 'runtime' ? publishForm.target_runtime_ids : undefined,
    })
  } catch (e) {
    ElMessage.error(errorMessage(e))
  } finally {
    previewLoading.value = false
  }
}

async function submitPublish(): Promise<void> {
  if (!publishVersion.value) return
  if (!preview.value) {
    ElMessage.warning('请先点击「预览影响范围」确认差异后再发布')
    return
  }
  if (publishForm.target_mode === 'group' && !publishForm.group_id) {
    ElMessage.warning('请选择目标分组')
    return
  }
  if (publishForm.target_mode === 'runtime' && publishForm.target_runtime_ids.length === 0) {
    ElMessage.warning('请选择至少一个目标 Runtime')
    return
  }
  if (preview.value.change_type === 'container_recreate' && !publishForm.dry_run) {
    try {
      await ElMessageBox.confirm(
        '该变更为「容器重建」级别：在途任务将被排空，Runtime 会短暂离线。确认继续发布？',
        '高风险变更确认',
        { type: 'warning', confirmButtonText: '确认发布', cancelButtonText: '取消' },
      )
    } catch { return }
  }
  publishing.value = true
  try {
    const res = await configApi.versions.publish(publishVersion.value.id, {
      target_runtime_ids: publishForm.target_mode === 'runtime' ? publishForm.target_runtime_ids : [],
      group_id: publishForm.target_mode === 'group' ? publishForm.group_id : null,
      strategy: publishForm.strategy,
      dry_run: publishForm.dry_run,
    })
    publishResult.value = res
    if (publishForm.dry_run) {
      ElMessage.success(`Dry-run 完成：将影响 ${res.target_count} 个 Runtime（${CHANGE_TYPE_LABELS[res.change_type]}），未实际发布`)
    } else {
      ElMessage.success('发布已接受，Job 已创建')
      publishJobId.value = res.operation_id
      await list.reload()
    }
  } catch (e) {
    ElMessage.error(errorMessage(e))
  } finally {
    publishing.value = false
  }
}

// --- 回滚（Runtime 级） --------------------------------------------------------
const rollbackVisible = ref(false)
const rollbackForm = reactive({ runtime_id: '', target_version_id: '', reason: '' })
const rollbackVersions = ref<ConfigVersion[]>([])
const rollbackSubmitting = ref(false)
const rollbackJobId = ref<string | null>(null)

async function openRollback(v?: ConfigVersion): Promise<void> {
  rollbackForm.runtime_id = ''
  rollbackForm.target_version_id = v?.status === 'published' ? v.id : ''
  rollbackForm.reason = ''
  rollbackJobId.value = null
  rollbackVersions.value = (await configApi.versions.list({ status: 'published', page_size: 100 })).items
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
    rollbackJobId.value = op.id
    await list.reload()
  } catch (e) {
    ElMessage.error(errorMessage(e))
  } finally {
    rollbackSubmitting.value = false
  }
}

// --- 删除草稿 ----------------------------------------------------------------
async function removeDraft(v: ConfigVersion): Promise<void> {
  try {
    await ElMessageBox.confirm(`确认删除草稿 v${v.version_no}？`, '删除草稿', {
      type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消',
    })
  } catch { return }
  try {
    await configApi.versions.remove(v.id)
    ElMessage.success('已删除')
    await list.reload()
  } catch (e) {
    ElMessage.error(errorMessage(e))
  }
}

function changeTypeTag(t: ChangeType): 'success' | 'warning' | 'danger' {
  return CHANGE_TYPE_TAG[t]
}

onMounted(async () => {
  await loadRefs()
  await list.reload()
  const qv = route.query.version
  if (typeof qv === 'string' && qv) {
    try {
      const v = await configApi.versions.get(qv)
      if (v.status === 'validated') openPublish(v)
      else if (v.status === 'draft') void runValidate(v)
      else ElMessage.info('该版本已发布，如需变更请创建新草稿')
    } catch (e) {
      ElMessage.error(errorMessage(e))
    }
  }
})
</script>

<template>
  <div class="fa-page">
    <div class="fa-page-header">
      <div>
        <h2 class="fa-page-title">配置版本与发布</h2>
        <p class="fa-page-desc">草稿 → 校验 → 发布（预览差异 / 影响范围 / 变更类型 / 灰度策略）→ 回滚（CFG-005/006，UI-08/13）</p>
      </div>
      <el-space>
        <el-button v-if="canPublish" @click="openRollback()">配置回滚</el-button>
        <el-button v-if="canEdit" type="primary" @click="openCreate">新建配置版本</el-button>
      </el-space>
    </div>

    <div class="fa-toolbar">
      <el-select v-model="templateFilter" clearable placeholder="按模板筛选" style="width: 240px">
        <el-option v-for="t in templates" :key="t.id" :label="t.name" :value="t.id" />
      </el-select>
      <el-select v-model="statusFilter" clearable placeholder="按状态筛选" style="width: 160px">
        <el-option v-for="(d, s) in CONFIG_VERSION_DISPLAY" :key="s" :label="d.label" :value="s" />
      </el-select>
      <el-button @click="list.reload()">刷新</el-button>
    </div>

    <PageState :loading="list.loading.value" :error="list.error.value" :empty="list.isEmpty.value" empty-text="暂无配置版本" @retry="list.reload()">
      <el-table :data="list.data.value?.items ?? []" border stripe>
        <el-table-column label="版本" width="80">
          <template #default="{ row }">v{{ row.version_no }}</template>
        </el-table-column>
        <el-table-column prop="template_name" label="模板" min-width="150" />
        <el-table-column prop="scope_name" label="作用域" min-width="130" />
        <el-table-column label="状态" width="100">
          <template #default="{ row }"><StatusTag :display="CONFIG_VERSION_DISPLAY[(row.status as ConfigVersionStatus)]" /></template>
        </el-table-column>
        <el-table-column prop="change_summary" label="变更说明" min-width="180" show-overflow-tooltip />
        <el-table-column prop="created_by_name" label="创建人" width="110" />
        <el-table-column label="创建时间" width="170">
          <template #default="{ row }">{{ formatDateTime(row.created_at) }}</template>
        </el-table-column>
        <el-table-column label="操作" width="300" fixed="right">
          <template #default="{ row }">
            <el-button v-if="canEdit && row.status === 'draft'" link type="primary" @click="openEdit((row as ConfigVersion))">编辑</el-button>
            <el-button v-if="canValidate && row.status !== 'published'" link type="primary" @click="runValidate((row as ConfigVersion))">校验</el-button>
            <el-button link type="primary" @click="openCompare((row as ConfigVersion))">对比</el-button>
            <el-button v-if="canPublish && row.status === 'validated'" link type="success" @click="openPublish((row as ConfigVersion))">发布</el-button>
            <el-button v-if="canPublish && row.status === 'published'" link type="warning" @click="openRollback((row as ConfigVersion))">回滚</el-button>
            <el-button v-if="canEdit && row.status === 'draft'" link type="danger" @click="removeDraft((row as ConfigVersion))">删除</el-button>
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
      <el-form label-width="110px">
        <el-form-item label="配置模板" required>
          <el-select v-model="createForm.template_id" style="width: 100%" @change="fillCreateJson">
            <el-option v-for="t in templates" :key="t.id" :label="`${t.name}（${t.scope_name}）`" :value="t.id" />
          </el-select>
        </el-form-item>
        <el-form-item label="基于版本">
          <el-select v-model="createForm.base_version_id" clearable placeholder="可选：基于已有版本创建" style="width: 100%" @change="fillCreateJson">
            <el-option
              v-for="v in (list.data.value?.items ?? []).filter((x) => x.template_id === createForm.template_id)"
              :key="v.id"
              :label="`v${v.version_no} ${v.change_summary}`"
              :value="v.id"
            />
          </el-select>
        </el-form-item>
        <el-form-item label="变更说明" required>
          <el-input v-model="createForm.change_summary" maxlength="200" placeholder="本次变更内容与原因（审计必填）" />
        </el-form-item>
        <el-form-item label="配置 JSON">
          <el-input v-model="createJson" type="textarea" :rows="16" class="fa-mono" />
          <el-alert v-if="createJsonError" type="error" :title="createJsonError" :closable="false" style="margin-top: 8px" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="createVisible = false">取消</el-button>
        <el-button type="primary" :loading="creating" @click="submitCreate">创建草稿</el-button>
      </template>
    </el-dialog>

    <!-- 编辑草稿 -->
    <el-dialog v-model="editVisible" :title="`编辑草稿 v${editVersion?.version_no ?? ''}`" width="860px" destroy-on-close>
      <el-form label-width="110px">
        <el-form-item label="变更说明">
          <el-input v-model="editSummary" maxlength="200" />
        </el-form-item>
        <el-form-item label="配置 JSON">
          <el-input v-model="editJson" type="textarea" :rows="18" class="fa-mono" />
          <el-alert v-if="editJsonError" type="error" :title="editJsonError" :closable="false" style="margin-top: 8px" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="editVisible = false">取消</el-button>
        <el-button type="primary" :loading="editSaving" @click="submitEdit">保存（If-Match）</el-button>
      </template>
    </el-dialog>

    <!-- 校验结果 -->
    <el-dialog v-model="validateVisible" :title="`校验结果 v${validateTarget?.version_no ?? ''}`" width="680px" destroy-on-close>
      <div v-if="validating" v-loading="true" style="min-height: 120px" />
      <template v-else-if="validateResult">
        <el-alert
          :type="validateResult.ok ? 'success' : 'error'"
          :title="validateResult.ok ? '校验通过，版本已标记为 validated，可以发布' : `校验失败：${validateResult.errors.length} 个错误`"
          :closable="false"
        />
        <div style="margin-top: 12px">
          <span class="fa-muted">变更类型：</span>
          <el-tag :type="changeTypeTag(validateResult.change_type)">{{ CHANGE_TYPE_LABELS[validateResult.change_type] }}</el-tag>
        </div>
        <el-table v-if="validateResult.errors.length" :data="validateResult.errors" size="small" style="margin-top: 8px">
          <el-table-column prop="path" label="字段" width="220" />
          <el-table-column prop="message" label="错误" />
        </el-table>
        <el-alert
          v-for="(w, i) in validateResult.warnings"
          :key="i"
          type="warning"
          :title="`${w.path}：${w.message}`"
          :closable="false"
          style="margin-top: 8px"
        />
      </template>
    </el-dialog>

    <!-- Compare -->
    <el-dialog v-model="compareVisible" title="配置版本对比（JSON Diff）" width="960px" destroy-on-close>
      <div class="fa-toolbar">
        <el-select v-model="compareLeftId" style="width: 320px" @change="loadCompare">
          <el-option
            v-for="v in (list.data.value?.items ?? [])"
            :key="v.id"
            :label="`旧：v${v.version_no}（${CONFIG_VERSION_DISPLAY[v.status].label}）`"
            :value="v.id"
          />
        </el-select>
        <el-select v-model="compareRightId" style="width: 320px" @change="loadCompare">
          <el-option
            v-for="v in (list.data.value?.items ?? [])"
            :key="v.id"
            :label="`新：v${v.version_no}（${CONFIG_VERSION_DISPLAY[v.status].label}）`"
            :value="v.id"
          />
        </el-select>
      </div>
      <div v-if="compareLoading" v-loading="true" style="min-height: 200px" />
      <DiffViewer
        v-else-if="compareLeft && compareRight"
        mode="json"
        :old-json="compareLeft.body"
        :new-json="compareRight.body"
      />
    </el-dialog>

    <!-- 发布（UI-13） -->
    <el-dialog v-model="publishVisible" :title="`发布配置 v${publishVersion?.version_no ?? ''}`" width="900px" destroy-on-close>
      <el-form label-width="110px">
        <el-form-item label="目标方式">
          <el-radio-group v-model="publishForm.target_mode">
            <el-radio value="runtime">指定 Runtime</el-radio>
            <el-radio value="group">按分组</el-radio>
          </el-radio-group>
        </el-form-item>
        <el-form-item v-if="publishForm.target_mode === 'group'" label="目标分组">
          <el-select v-model="publishForm.group_id" style="width: 100%">
            <el-option v-for="g in groups" :key="g.id" :label="g.name" :value="g.id" />
          </el-select>
        </el-form-item>
        <el-form-item v-else label="目标 Runtime">
          <el-select v-model="publishForm.target_runtime_ids" multiple filterable style="width: 100%">
            <el-option v-for="r in runtimes" :key="r.id" :label="r.name" :value="r.id" />
          </el-select>
        </el-form-item>
        <el-form-item label="发布策略">
          <el-radio-group v-model="publishForm.strategy">
            <el-radio v-for="(label, s) in STRATEGY_LABEL" :key="s" :value="s">{{ label }}</el-radio>
          </el-radio-group>
        </el-form-item>
        <el-form-item label="Dry-run">
          <el-switch v-model="publishForm.dry_run" />
          <span class="fa-muted" style="margin-left: 8px">仅预演，不实际发布</span>
        </el-form-item>
        <el-form-item>
          <el-button :loading="previewLoading" @click="runPreview">预览影响范围</el-button>
        </el-form-item>
      </el-form>

      <template v-if="preview">
        <el-divider content-position="left">发布预览（UI-13）</el-divider>
        <div style="margin-bottom: 8px">
          <span class="fa-muted">变更类型：</span>
          <el-tag :type="changeTypeTag(preview.change_type)">{{ CHANGE_TYPE_LABELS[preview.change_type] }}</el-tag>
          <span class="fa-muted" style="margin-left: 16px">影响 Runtime：{{ preview.affected_runtimes.length }} 个</span>
        </div>
        <el-alert
          v-for="(w, i) in preview.warnings"
          :key="i"
          type="warning"
          :title="w"
          :closable="false"
          style="margin-bottom: 8px"
        />
        <el-table :data="preview.affected_runtimes" size="small" max-height="160" style="margin-bottom: 12px">
          <el-table-column prop="name" label="Runtime" />
          <el-table-column label="当前状态" width="140">
            <template #default="{ row }">{{ row.status }}</template>
          </el-table-column>
        </el-table>
        <DiffViewer
          v-if="preview.field_diffs.length"
          mode="json"
          :old-json="Object.fromEntries(preview.field_diffs.map((d) => [d.path, d.applied]))"
          :new-json="Object.fromEntries(preview.field_diffs.map((d) => [d.path, d.desired]))"
        />
        <el-empty v-else description="与当前已发布版本无字段差异" :image-size="60" />
      </template>

      <template v-if="publishJobId">
        <el-divider content-position="left">发布 Job 进度</el-divider>
        <JobProgressPanel :operation-id="publishJobId" />
      </template>

      <template #footer>
        <el-button @click="publishVisible = false">关闭</el-button>
        <el-button
          type="primary"
          :loading="publishing"
          :disabled="!preview || !!publishJobId"
          @click="submitPublish"
        >
          {{ publishForm.dry_run ? '执行 Dry-run' : '确认发布' }}
        </el-button>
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
              :label="`v${v.version_no} ${v.template_name}（${v.change_summary}）`"
              :value="v.id"
            />
          </el-select>
        </el-form-item>
        <el-form-item label="回滚原因" required>
          <el-input v-model="rollbackForm.reason" type="textarea" :rows="2" placeholder="审计必填" />
        </el-form-item>
      </el-form>
      <template v-if="rollbackJobId">
        <el-divider content-position="left">回滚 Job 进度</el-divider>
        <JobProgressPanel :operation-id="rollbackJobId" />
      </template>
      <template #footer>
        <el-button @click="rollbackVisible = false">关闭</el-button>
        <el-button type="warning" :loading="rollbackSubmitting" :disabled="!!rollbackJobId" @click="submitRollback">确认回滚</el-button>
      </template>
    </el-dialog>
  </div>
</template>