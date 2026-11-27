<script setup lang="ts">
/**
 * [v1.1][W2-5] 技能库列表（SKILL-005，路由 /skills）。
 * 搜索 / 状态与风险筛选 / 新建 / 元数据编辑 / 删除守卫友好提示。
 * 删除 409（SKILL_IN_USE / SKILL_PUBLISHED_IMMUTABLE）逐字展示后端 message，
 * 并列出 details 中的引用方（与 GET /skills/{id}/usage 同源），绝不静默失败。
 * Profile 挂载面板属 W2-6，本页不做挂载操作。
 */
import { computed, reactive, ref } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import { skillsApi } from '@/api/modules/skills'
import { ApiError } from '@/api/client'
import { useAsyncData } from '@/composables/useAsyncData'
import { useAuthStore } from '@/stores/auth'
import { formatDateTime } from '@/utils/format'
import {
  SKILL_MAX_DESCRIPTION_CHARS,
  SKILL_MAX_DISPLAY_NAME_CHARS,
  SKILL_NAME_PATTERN,
  SKILL_RISK_HINT,
  formatSkillVersion,
  skillRiskDisplay,
  skillStatusDisplay,
} from '@/utils/skillDisplay'
import PageState from '@/components/PageState.vue'
import StatusTag from '@/components/StatusTag.vue'
import { pasteGuard as vPasteGuard } from '@/directives/pasteGuard'
import type { Skill, SkillPatch, SkillReference, SkillRiskLevel, SkillStatus } from '@/api/types'

const auth = useAuthStore()
const router = useRouter()
const canWrite = computed(() => auth.hasPermission('profiles:write'))

// --- 列表：搜索 / 筛选 / 分页（apiList 平铺信封） ------------------------------
const keyword = ref('')
const statusFilter = ref<SkillStatus | ''>('')
const riskFilter = ref<SkillRiskLevel | ''>('')
const page = ref(1)
const pageSize = ref(20)

const list = useAsyncData(
  () =>
    skillsApi.list({
      page: page.value,
      page_size: pageSize.value,
      q: keyword.value.trim() || undefined,
      status: statusFilter.value || undefined,
      risk_level: riskFilter.value || undefined,
    }),
  (p) => p.items.length === 0,
)

function search(): void {
  page.value = 1
  void list.reload()
}

function applyFilter(): void {
  page.value = 1
  void list.reload()
}

function onPageChange(p: number): void {
  page.value = p
  void list.reload()
}

function openDetail(row: Skill): void {
  void router.push(`/skills/${row.id}`)
}

// --- 新建技能 ----------------------------------------------------------------
const createVisible = ref(false)
const creating = ref(false)
const createForm = reactive({
  name: '',
  display_name: '',
  description: '',
  risk_level: 'read_only' as SkillRiskLevel,
  labelsText: '',
})

const createNameError = computed(() => {
  const name = createForm.name.trim()
  if (!name) return ''
  if (!SKILL_NAME_PATTERN.test(name)) return 'slug 需小写字母/数字/下划线/连字符，2-63 位，首字符为字母或数字'
  return ''
})

function parseLabels(text: string): string[] {
  return [...new Set(text.split(/[,，]/).map((s) => s.trim()).filter(Boolean))]
}

function openCreate(): void {
  createForm.name = ''
  createForm.display_name = ''
  createForm.description = ''
  createForm.risk_level = 'read_only'
  createForm.labelsText = ''
  createVisible.value = true
}

async function submitCreate(): Promise<void> {
  const name = createForm.name.trim()
  if (!name || createNameError.value) {
    ElMessage.warning('请填写合法的技能 slug')
    return
  }
  creating.value = true
  try {
    const created = await skillsApi.create({
      name,
      display_name: createForm.display_name.trim(),
      description: createForm.description.trim(),
      risk_level: createForm.risk_level,
      labels: parseLabels(createForm.labelsText),
    })
    ElMessage.success(`技能「${created.name}」已创建，请新建首个草稿版本`)
    createVisible.value = false
    void router.push(`/skills/${created.id}`)
  } catch (e) {
    ElMessage.error(e instanceof ApiError ? e.userMessage : '创建失败')
  } finally {
    creating.value = false
  }
}

// --- 元数据编辑（name/slug 不可改，镜像后端 400） ------------------------------
const editVisible = ref(false)
const editing = ref(false)
const editTarget = ref<Skill | null>(null)
const editForm = reactive({
  display_name: '',
  description: '',
  risk_level: 'read_only' as SkillRiskLevel,
  status: 'active' as SkillStatus,
  labelsText: '',
})

function openEdit(row: Skill): void {
  editTarget.value = row
  editForm.display_name = row.display_name
  editForm.description = row.description
  editForm.risk_level = row.risk_level
  editForm.status = row.status
  editForm.labelsText = (row.labels ?? []).join(', ')
  editVisible.value = true
}

async function submitEdit(): Promise<void> {
  if (!editTarget.value) return
  editing.value = true
  try {
    const patch: SkillPatch = {
      display_name: editForm.display_name.trim(),
      description: editForm.description.trim(),
      risk_level: editForm.risk_level,
      status: editForm.status,
      labels: parseLabels(editForm.labelsText),
    }
    await skillsApi.update(editTarget.value.id, patch)
    ElMessage.success('技能元数据已更新')
    editVisible.value = false
    await list.reload()
  } catch (e) {
    ElMessage.error(e instanceof ApiError ? e.userMessage : '更新失败')
  } finally {
    editing.value = false
  }
}

// --- 删除（409 守卫友好提示含引用方） -----------------------------------------
/** 依赖该技能的其他技能（后端 dependency_references 同构） */
interface SkillDependencyRef {
  skill_id: string
  skill_name: string
  skill_version_id: string
  version: number
  version_constraint: string
  optional: boolean
}
/** 已发布版本引用（后端 published_references.published_versions 同构） */
interface PublishedVersionRef {
  version_id: string
  version: number
  published_at: string | null
}
/** 配置快照引用（后端 published_references.config_versions 同构） */
interface ConfigVersionRef {
  config_version_id: string
  template_id: string
  version_no: number
  status: string
  skill_version_id: string
}

const deletingId = ref<string | null>(null)
const refBlockVisible = ref(false)
const refBlock = reactive({
  skillName: '',
  code: '',
  message: '',
  references: [] as SkillReference[],
  dependencies: [] as SkillDependencyRef[],
  publishedVersions: [] as PublishedVersionRef[],
  configVersions: [] as ConfigVersionRef[],
})

async function removeSkill(row: Skill): Promise<void> {
  try {
    await ElMessageBox.confirm(
      `确认删除技能「${row.name}」？删除后不可恢复；被 Profile 挂载或配置版本引用时将被服务端拒绝。`,
      '删除技能',
      { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' },
    )
  } catch {
    return // 用户取消
  }
  deletingId.value = row.id
  try {
    await skillsApi.remove(row.id)
    ElMessage.success(`技能「${row.name}」已删除`)
    await list.reload()
  } catch (e) {
    if (
      e instanceof ApiError &&
      (e.code === 'SKILL_IN_USE' || e.code === 'SKILL_PUBLISHED_IMMUTABLE')
    ) {
      // 守卫拦截：逐字展示后端 message + 引用方明细（与 usage 同源）
      refBlock.skillName = row.name
      refBlock.code = e.code
      refBlock.message = e.message
      refBlock.references = (e.details.references as SkillReference[] | undefined) ?? []
      refBlock.dependencies = (e.details.dependencies as SkillDependencyRef[] | undefined) ?? []
      refBlock.publishedVersions = (e.details.published_versions as PublishedVersionRef[] | undefined) ?? []
      refBlock.configVersions = (e.details.config_versions as ConfigVersionRef[] | undefined) ?? []
      refBlockVisible.value = true
    } else {
      ElMessage.error(e instanceof ApiError ? e.userMessage : '删除失败')
    }
  } finally {
    deletingId.value = null
  }
}

void list.reload()
</script>

<template>
  <div class="page">
    <div class="page-toolbar">
      <el-input
        v-model="keyword"
        placeholder="搜索名称 / 显示名 / 描述"
        clearable
        style="width: 240px"
        data-test="skill-search-input"
        @keyup.enter="search"
        @clear="search"
      />
      <el-select
        v-model="statusFilter"
        placeholder="状态"
        clearable
        style="width: 130px"
        data-test="skill-status-filter"
        @change="applyFilter"
      >
        <el-option label="启用" value="active" />
        <el-option label="已弃用" value="deprecated" />
        <el-option label="已归档" value="archived" />
      </el-select>
      <el-select
        v-model="riskFilter"
        placeholder="风险等级"
        clearable
        style="width: 130px"
        data-test="skill-risk-filter"
        @change="applyFilter"
      >
        <el-option label="只读" value="read_only" />
        <el-option label="业务写" value="business_write" />
        <el-option label="特权" value="privileged" />
      </el-select>
      <el-button type="primary" plain data-test="skill-search-btn" @click="search">查询</el-button>
      <div class="toolbar-spacer" />
      <el-button v-if="canWrite" type="primary" data-test="skill-create-btn" @click="openCreate">
        新建技能
      </el-button>
    </div>

    <PageState
      :loading="list.loading.value"
      :error="list.error.value"
      :empty="list.isEmpty.value"
      empty-text="暂无技能，点击右上角「新建技能」创建"
      @retry="list.reload"
    >
      <el-table :data="list.data.value?.items ?? []" stripe>
        <el-table-column prop="name" label="slug" min-width="150">
          <template #default="{ row }">
            <span class="mono" :data-test="`skill-name-${row.id}`">{{ row.name }}</span>
          </template>
        </el-table-column>
        <el-table-column prop="display_name" label="显示名" min-width="130" show-overflow-tooltip />
        <el-table-column prop="description" label="描述" min-width="200" show-overflow-tooltip />
        <el-table-column label="风险等级" width="100">
          <template #default="{ row }">
            <StatusTag :display="skillRiskDisplay(row.risk_level)" />
          </template>
        </el-table-column>
        <el-table-column label="状态" width="90">
          <template #default="{ row }">
            <StatusTag :display="skillStatusDisplay(row.status)" />
          </template>
        </el-table-column>
        <el-table-column label="最新版本" width="95" align="center">
          <template #default="{ row }">
            <span :data-test="`skill-latest-${row.id}`">{{ formatSkillVersion(row.latest_version) }}</span>
          </template>
        </el-table-column>
        <el-table-column label="最新已发布" width="105" align="center">
          <template #default="{ row }">
            <span :data-test="`skill-published-${row.id}`">
              {{ formatSkillVersion(row.latest_published_version) }}
            </span>
          </template>
        </el-table-column>
        <el-table-column label="被引用" width="85" align="center">
          <template #default="{ row }">
            <span :data-test="`skill-binding-count-${row.id}`">{{ row.binding_count }}</span>
          </template>
        </el-table-column>
        <el-table-column label="更新时间" width="165">
          <template #default="{ row }">{{ formatDateTime(row.updated_at) }}</template>
        </el-table-column>
        <el-table-column label="操作" width="170" fixed="right">
          <template #default="{ row }">
            <el-button link type="primary" :data-test="`skill-detail-${row.id}`" @click="openDetail(row as Skill)">
              详情
            </el-button>
            <template v-if="canWrite">
              <el-button link type="primary" :data-test="`skill-edit-${row.id}`" @click="openEdit(row as Skill)">
                编辑
              </el-button>
              <el-button
                link
                type="danger"
                :loading="deletingId === row.id"
                :data-test="`skill-delete-${row.id}`"
                @click="removeSkill(row as Skill)"
              >
                删除
              </el-button>
            </template>
          </template>
        </el-table-column>
      </el-table>

      <div class="pagination-bar">
        <el-pagination
          v-model:current-page="page"
          :page-size="pageSize"
          :total="list.data.value?.total ?? 0"
          layout="total, prev, pager, next"
          @current-change="onPageChange"
        />
      </div>
    </PageState>

    <!-- 新建技能 -->
    <el-dialog v-model="createVisible" title="新建技能" width="560px" data-test="skill-create-dialog">
      <el-form label-width="96px">
        <el-form-item label="slug" required>
          <el-input
            v-model="createForm.name"
            v-paste-guard="64"
            placeholder="如 invoice-lookup（小写字母/数字/连字符）"
            maxlength="64"
            show-word-limit
            data-test="skill-create-name"
          />
          <div v-if="createNameError" class="field-error">{{ createNameError }}</div>
        </el-form-item>
        <el-form-item label="显示名">
          <el-input
            v-model="createForm.display_name"
            v-paste-guard="SKILL_MAX_DISPLAY_NAME_CHARS"
            :maxlength="SKILL_MAX_DISPLAY_NAME_CHARS"
            show-word-limit
            data-test="skill-create-display-name"
          />
        </el-form-item>
        <el-form-item label="描述">
          <el-input
            v-model="createForm.description"
            v-paste-guard="SKILL_MAX_DESCRIPTION_CHARS"
            type="textarea"
            :rows="2"
            :maxlength="SKILL_MAX_DESCRIPTION_CHARS"
            show-word-limit
            data-test="skill-create-description"
          />
        </el-form-item>
        <el-form-item label="风险等级">
          <el-select v-model="createForm.risk_level" style="width: 100%" data-test="skill-create-risk">
            <el-option label="只读（read_only）" value="read_only" />
            <el-option label="业务写（business_write）" value="business_write" />
            <el-option label="特权（privileged）" value="privileged" />
          </el-select>
          <div class="field-hint">{{ SKILL_RISK_HINT[createForm.risk_level] }}</div>
        </el-form-item>
        <el-form-item label="标签">
          <el-input v-model="createForm.labelsText" placeholder="逗号分隔，如 finance, invoice" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="createVisible = false">取消</el-button>
        <el-button
          type="primary"
          :loading="creating"
          :disabled="!createForm.name.trim() || !!createNameError"
          data-test="skill-create-submit"
          @click="submitCreate"
        >
          创建
        </el-button>
      </template>
    </el-dialog>

    <!-- 元数据编辑（slug 不可改） -->
    <el-dialog v-model="editVisible" title="编辑技能元数据" width="560px" data-test="skill-edit-dialog">
      <el-form label-width="96px">
        <el-form-item label="slug">
          <el-input :model-value="editTarget?.name" disabled />
          <div class="field-hint">slug 创建后不可修改（后端约束）</div>
        </el-form-item>
        <el-form-item label="显示名">
          <el-input
            v-model="editForm.display_name"
            v-paste-guard="SKILL_MAX_DISPLAY_NAME_CHARS"
            :maxlength="SKILL_MAX_DISPLAY_NAME_CHARS"
            show-word-limit
            data-test="skill-edit-display-name"
          />
        </el-form-item>
        <el-form-item label="描述">
          <el-input
            v-model="editForm.description"
            v-paste-guard="SKILL_MAX_DESCRIPTION_CHARS"
            type="textarea"
            :rows="2"
            :maxlength="SKILL_MAX_DESCRIPTION_CHARS"
            show-word-limit
            data-test="skill-edit-description"
          />
        </el-form-item>
        <el-form-item label="风险等级">
          <el-select v-model="editForm.risk_level" style="width: 100%" data-test="skill-edit-risk">
            <el-option label="只读（read_only）" value="read_only" />
            <el-option label="业务写（business_write）" value="business_write" />
            <el-option label="特权（privileged）" value="privileged" />
          </el-select>
          <div class="field-hint">{{ SKILL_RISK_HINT[editForm.risk_level] }}</div>
        </el-form-item>
        <el-form-item label="状态">
          <el-select v-model="editForm.status" style="width: 100%" data-test="skill-edit-status">
            <el-option label="启用" value="active" />
            <el-option label="已弃用" value="deprecated" />
            <el-option label="已归档" value="archived" />
          </el-select>
        </el-form-item>
        <el-form-item label="标签">
          <el-input v-model="editForm.labelsText" placeholder="逗号分隔" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="editVisible = false">取消</el-button>
        <el-button type="primary" :loading="editing" data-test="skill-edit-submit" @click="submitEdit">
          保存
        </el-button>
      </template>
    </el-dialog>

    <!-- 删除守卫拦截（409）：后端 message 逐字 + 引用方明细 -->
    <el-dialog
      v-model="refBlockVisible"
      title="删除被拒绝"
      width="620px"
      data-test="skill-ref-block-dialog"
    >
      <el-alert type="error" :closable="false" show-icon>
        <template #title>技能「{{ refBlock.skillName }}」无法删除（{{ refBlock.code }}）</template>
        <div data-test="ref-block-message">{{ refBlock.message }}</div>
      </el-alert>
      <div v-if="refBlock.publishedVersions.length" class="ref-block-section">
        <div class="ref-block-title">已发布版本（发布后不可删除）</div>
        <el-tag v-for="v in refBlock.publishedVersions" :key="v.version_id" size="small" class="mono">
          v{{ v.version }}
        </el-tag>
      </div>
      <div v-if="refBlock.references.length" class="ref-block-section">
        <div class="ref-block-title">挂载该技能的 Profile（{{ refBlock.references.length }}）</div>
        <el-table :data="refBlock.references" size="small" data-test="ref-block-profiles">
          <el-table-column prop="profile_name" label="Profile" min-width="140" />
          <el-table-column prop="profile_slug" label="slug" min-width="120" />
          <el-table-column label="版本策略" width="130">
            <template #default="{ row }">
              {{ row.version_policy === 'pinned' ? '固定版本' : '跟随最新发布' }}
            </template>
          </el-table-column>
          <el-table-column label="启用" width="70">
            <template #default="{ row }">{{ row.enabled ? '是' : '否' }}</template>
          </el-table-column>
        </el-table>
        <div class="field-hint">请先在 Profile 编辑器解除挂载（W2-6），再删除技能。</div>
      </div>
      <div v-if="refBlock.dependencies.length" class="ref-block-section">
        <div class="ref-block-title">依赖该技能的其他技能（{{ refBlock.dependencies.length }}）</div>
        <el-table :data="refBlock.dependencies" size="small" data-test="ref-block-dependencies">
          <el-table-column prop="skill_name" label="技能" min-width="140" />
          <el-table-column label="版本" width="80" align="center">
            <template #default="{ row }">v{{ row.version }}</template>
          </el-table-column>
          <el-table-column prop="version_constraint" label="约束" width="110" />
          <el-table-column label="可选" width="70" align="center">
            <template #default="{ row }">{{ row.optional ? '是' : '否' }}</template>
          </el-table-column>
        </el-table>
        <div class="field-hint">请先在对应技能的草稿版本中移除该依赖，再删除技能。</div>
      </div>
      <div v-if="refBlock.configVersions.length" class="ref-block-section">
        <div class="ref-block-title">引用该技能的配置版本（{{ refBlock.configVersions.length }}）</div>
        <el-table :data="refBlock.configVersions" size="small" data-test="ref-block-configs">
          <el-table-column label="配置版本" min-width="180">
            <template #default="{ row }">
              <span class="mono">{{ row.config_version_id }}</span>
            </template>
          </el-table-column>
          <el-table-column label="模板 / 版本" min-width="140">
            <template #default="{ row }">
              {{ row.template_id || '—' }}<template v-if="row.version_no"> · v{{ row.version_no }}</template>
            </template>
          </el-table-column>
          <el-table-column label="状态" width="100">
            <template #default="{ row }">{{ row.status || '—' }}</template>
          </el-table-column>
        </el-table>
      </div>
      <template #footer>
        <el-button type="primary" @click="refBlockVisible = false">知道了</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped lang="scss">
.page-toolbar {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-bottom: 14px;
  flex-wrap: wrap;
}
.toolbar-spacer {
  flex: 1;
}
.pagination-bar {
  display: flex;
  justify-content: flex-end;
  margin-top: 14px;
}
.mono {
  font-family: var(--fa-font-mono, monospace);
}
.field-error {
  color: var(--el-color-danger);
  font-size: 12px;
  line-height: 1.5;
}
.field-hint {
  color: var(--fa-text-secondary);
  font-size: 12px;
  line-height: 1.5;
}
.ref-block-section {
  margin-top: 14px;
}
.ref-block-title {
  font-weight: 600;
  margin-bottom: 8px;
}
.ref-block-cv {
  font-size: 12px;
  color: var(--fa-text-secondary);
}
</style>
