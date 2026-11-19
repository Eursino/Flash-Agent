<script setup lang="ts">
/** UI-08（D-05）Agent Profile / SOUL / AGENTS / Skill 编辑器：
 *  Markdown 编辑 + 预览 + 版本 Diff + 草稿不影响线上（CFG-003/007）。
 *  契约：每个 artifact 行即一个版本（kind + path + version），发布仅 draft → published。 */
import { computed, onMounted, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { profilesApi } from '@/api/modules/profiles'
import { errorMessage } from '@/composables/useAsyncData'
import { useAuthStore } from '@/stores/auth'
import { formatDateTime, shortSha } from '@/utils/format'
import PageState from '@/components/PageState.vue'
import MarkdownView from '@/components/MarkdownView.vue'
import DiffViewer from '@/components/DiffViewer.vue'
import type { ArtifactKind, Page, Profile, ProfileArtifact } from '@/api/types'

const auth = useAuthStore()
// B-11：镜像后端权限档 —— profile/artifact 读写均为 PROFILES_READ/PROFILES_WRITE
//（后端 resources.py；仅 system_admin 拥有 profiles:write），不再误用 configs:*。
const canEdit = auth.hasPermission('profiles:write')
const canPublish = auth.hasPermission('profiles:write')

const KIND_TABS: Array<{ kind: ArtifactKind; label: string; defaultPath: string }> = [
  { kind: 'SOUL', label: 'SOUL（人格）', defaultPath: 'SOUL.md' },
  { kind: 'AGENTS', label: 'AGENTS（行为约定）', defaultPath: 'AGENTS.md' },
  { kind: 'SKILL', label: 'Skill（技能文档）', defaultPath: 'skills/new-skill/SKILL.md' },
]

// --- Profile 列表 -------------------------------------------------------------
const profiles = ref<Profile[]>([])
const profilesLoading = ref(false)
const profilesError = ref<string | null>(null)
const selectedProfileId = ref<string | null>(null)

async function loadProfiles(): Promise<void> {
  profilesLoading.value = true
  profilesError.value = null
  try {
    profiles.value = (await profilesApi.list({ page_size: 100 })).items
    if (!selectedProfileId.value && profiles.value.length > 0) {
      selectedProfileId.value = profiles.value[0].id
    }
  } catch (e) {
    profilesError.value = errorMessage(e)
  } finally {
    profilesLoading.value = false
  }
}

const selectedProfile = computed(() => profiles.value.find((p) => p.id === selectedProfileId.value) ?? null)

const createVisible = ref(false)
const creating = ref(false)
const createForm = ref({ name: '', slug: '', description: '' })

async function createProfile(): Promise<void> {
  if (!createForm.value.name.trim() || !createForm.value.slug.trim()) {
    ElMessage.warning('请输入名称与 slug')
    return
  }
  creating.value = true
  try {
    const p = await profilesApi.create({
      name: createForm.value.name.trim(),
      slug: createForm.value.slug.trim(),
      description: createForm.value.description,
    })
    ElMessage.success('Profile 已创建')
    createVisible.value = false
    createForm.value = { name: '', slug: '', description: '' }
    await loadProfiles()
    selectedProfileId.value = p.id
  } catch (e) {
    ElMessage.error(errorMessage(e))
  } finally {
    creating.value = false
  }
}

// --- 制品（artifact = 版本行） --------------------------------------------------
const activeKind = ref<ArtifactKind>('SOUL')
const allArtifacts = ref<ProfileArtifact[]>([])
const artifactsLoading = ref(false)
const artifactsError = ref<string | null>(null)

const kindArtifacts = computed(() =>
  allArtifacts.value
    .filter((a) => a.kind === activeKind.value)
    .sort((a, b) => b.version - a.version),
)
const publishedArtifact = computed(() => kindArtifacts.value.find((a) => a.status === 'published') ?? null)

const selectedArtifactId = ref<string | null>(null)
const currentArtifact = computed(
  () => kindArtifacts.value.find((a) => a.id === selectedArtifactId.value) ?? null,
)

const editorContent = ref('')
const editorPath = ref('SOUL.md')
const previewMode = ref(false)
const dirty = ref(false)

async function loadArtifacts(): Promise<void> {
  if (!selectedProfileId.value) {
    allArtifacts.value = []
    return
  }
  artifactsLoading.value = true
  artifactsError.value = null
  try {
    // body 列表默认不返回（ArtifactOut.body 可选）：显式 include_body=true 供编辑器使用；
    // latest_only=false：编辑器需要全部版本（版本历史/Diff/草稿行），后端默认 true 只给各 path 最新版。
    const page: Page<ProfileArtifact> = await profilesApi.artifacts(selectedProfileId.value, { include_body: true, latest_only: false })
    allArtifacts.value = page.items
    selectDefaultArtifact()
  } catch (e) {
    artifactsError.value = errorMessage(e)
  } finally {
    artifactsLoading.value = false
  }
}

function selectDefaultArtifact(): void {
  const list = kindArtifacts.value
  const target = list.find((a) => a.status === 'draft') ?? list[0] ?? null
  selectedArtifactId.value = target?.id ?? null
  if (target) {
    editorContent.value = target.body ?? ''
    editorPath.value = target.path
  } else {
    editorContent.value = ''
    editorPath.value = KIND_TABS.find((t) => t.kind === activeKind.value)?.defaultPath ?? ''
  }
  dirty.value = false
}

watch(selectedProfileId, () => void loadArtifacts())
watch(activeKind, () => selectDefaultArtifact())

function selectArtifact(a: ProfileArtifact): void {
  selectedArtifactId.value = a.id
  editorContent.value = a.body ?? ''
  editorPath.value = a.path
  dirty.value = false
  previewMode.value = false
}

// --- 保存草稿（新建版本行，不影响线上） ------------------------------------------
const saving = ref(false)

async function saveDraft(): Promise<void> {
  if (!selectedProfileId.value) return
  if (!editorContent.value.trim()) {
    ElMessage.warning('内容不能为空')
    return
  }
  if (!editorPath.value.trim()) {
    ElMessage.warning('文档路径不能为空')
    return
  }
  saving.value = true
  try {
    // ArtifactCreate 仅 {kind, path, body}（无 base_version：版本号由后端递增）
    const created = await profilesApi.createArtifact(selectedProfileId.value, {
      kind: activeKind.value,
      path: editorPath.value.trim(),
      body: editorContent.value,
    })
    ElMessage.success(`已创建草稿 v${created.version}（不影响线上）`)
    await loadArtifacts()
    selectedArtifactId.value = created.id
    dirty.value = false
  } catch (e) {
    ElMessage.error(errorMessage(e))
  } finally {
    saving.value = false
  }
}

async function publishArtifact(a: ProfileArtifact): Promise<void> {
  if (!selectedProfileId.value) return
  try {
    await ElMessageBox.confirm(
      `确认发布 ${a.kind} v${a.version}（${a.path}）？发布后引用该 Profile 的 Runtime 将应用新文档。`,
      '发布文档版本',
      { type: 'warning', confirmButtonText: '发布', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  try {
    await profilesApi.publishArtifact(selectedProfileId.value, a.id)
    ElMessage.success(`v${a.version} 已发布`)
    await loadArtifacts()
  } catch (e) {
    ElMessage.error(errorMessage(e))
  }
}

// --- 版本 Diff ----------------------------------------------------------------
const diffVisible = ref(false)
const diffLeftId = ref<string | null>(null)
const diffRightId = ref<string | null>(null)
const diffLeft = computed(() => kindArtifacts.value.find((a) => a.id === diffLeftId.value)?.body ?? '')
const diffRight = computed(() => kindArtifacts.value.find((a) => a.id === diffRightId.value)?.body ?? '')

function openDiff(): void {
  const list = kindArtifacts.value
  if (list.length < 2) {
    ElMessage.info('至少需要两个版本才能对比')
    return
  }
  diffLeftId.value = publishedArtifact.value?.id ?? list[list.length - 1].id
  diffRightId.value = currentArtifact.value?.id ?? list[0].id
  diffVisible.value = true
}

onMounted(async () => {
  await loadProfiles()
  await loadArtifacts()
})
</script>

<template>
  <div class="fa-page">
    <div class="fa-page-header">
      <div>
        <h2 class="fa-page-title">Agent Profile 编辑器</h2>
        <p class="fa-page-desc">SOUL / AGENTS / Skill 文档：Markdown 编辑、预览、版本 Diff；草稿不影响线上（CFG-003/007）</p>
      </div>
      <el-button v-if="canEdit" type="primary" @click="createVisible = true">新建 Profile</el-button>
    </div>

    <el-row :gutter="16">
      <el-col :span="6">
        <el-card class="fa-card">
          <template #header>Profile 列表</template>
          <PageState :loading="profilesLoading" :error="profilesError" :empty="profiles.length === 0" empty-text="暂无 Profile" @retry="loadProfiles">
            <div
              v-for="p in profiles"
              :key="p.id"
              style="padding: 8px; border-radius: 6px; cursor: pointer; margin-bottom: 4px"
              :style="{ background: p.id === selectedProfileId ? 'var(--el-color-primary-light-9)' : undefined }"
              @click="selectedProfileId = p.id"
            >
              <strong>{{ p.name }}</strong>
              <div class="fa-muted">{{ p.slug }}</div>
            </div>
          </PageState>
        </el-card>
      </el-col>

      <el-col :span="18">
        <el-card class="fa-card">
          <template #header>
            <div style="display: flex; justify-content: space-between; align-items: center">
              <el-radio-group v-model="activeKind" size="small">
                <el-radio-button v-for="t in KIND_TABS" :key="t.kind" :value="t.kind">{{ t.label }}</el-radio-button>
              </el-radio-group>
              <div v-if="selectedProfile">
                <span class="fa-muted">线上版本：</span>
                <el-tag v-if="publishedArtifact" type="success" size="small">v{{ publishedArtifact.version }}</el-tag>
                <el-tag v-else type="info" size="small">未发布</el-tag>
              </div>
            </div>
          </template>

          <PageState :loading="artifactsLoading" :error="artifactsError" @retry="loadArtifacts">
            <el-empty v-if="!selectedProfileId" description="请先选择或创建 Profile" />
            <template v-else>
              <div class="fa-toolbar">
                <el-select v-model="selectedArtifactId" placeholder="选择版本" style="width: 300px" @change="(id: string) => { const a = kindArtifacts.find((x) => x.id === id); if (a) selectArtifact(a) }">
                  <el-option
                    v-for="a in kindArtifacts"
                    :key="a.id"
                    :label="`v${a.version}（${a.status === 'published' ? '已发布' : '草稿'}）· ${a.path}`"
                    :value="a.id"
                  />
                </el-select>
                <el-tag v-if="currentArtifact" :type="currentArtifact.status === 'published' ? 'success' : 'info'" size="small">
                  {{ currentArtifact.status === 'published' ? '已发布' : '草稿' }}
                </el-tag>
                <el-button :type="previewMode ? 'default' : 'primary'" @click="previewMode = false">编辑</el-button>
                <el-button :type="previewMode ? 'primary' : 'default'" @click="previewMode = true">预览</el-button>
                <el-button @click="openDiff">版本 Diff</el-button>
                <el-button v-if="canEdit" type="primary" :loading="saving" @click="saveDraft">保存为新草稿</el-button>
                <el-button
                  v-if="canPublish && currentArtifact && currentArtifact.status === 'draft'"
                  type="success"
                  @click="publishArtifact(currentArtifact)"
                >
发布此版本
</el-button>
              </div>

              <el-form v-if="!previewMode" label-width="90px" style="margin-bottom: 8px">
                <el-form-item label="文档路径">
                  <el-input v-model="editorPath" :disabled="!canEdit" placeholder="如 SOUL.md / skills/xxx/SKILL.md" />
                </el-form-item>
              </el-form>
              <el-input
                v-if="!previewMode"
                v-model="editorContent"
                type="textarea"
                :rows="16"
                class="fa-mono"
                placeholder="# Markdown 内容…"
                :disabled="!canEdit"
                @input="dirty = true"
              />
              <div v-else class="fa-markdown" style="border: 1px solid var(--el-border-color-lighter); border-radius: 6px; padding: 16px; min-height: 360px">
                <MarkdownView :source="editorContent" />
              </div>
              <p v-if="currentArtifact" class="fa-muted">
                当前查看 v{{ currentArtifact.version }} · sha256 {{ shortSha(currentArtifact.sha256) }} ·
                {{ formatDateTime(currentArtifact.created_at) }}
                <template v-if="currentArtifact.status === 'published'">（已发布版本只读，编辑请保存为新草稿）</template>
              </p>

              <el-table :data="kindArtifacts" size="small" style="margin-top: 12px" max-height="220">
                <el-table-column label="版本" width="70">
                  <template #default="{ row }">v{{ row.version }}</template>
                </el-table-column>
                <el-table-column label="状态" width="90">
                  <template #default="{ row }">
                    <el-tag :type="row.status === 'published' ? 'success' : 'info'" size="small">
                      {{ row.status === 'published' ? '已发布' : '草稿' }}
                    </el-tag>
                  </template>
                </el-table-column>
                <el-table-column prop="path" label="路径" min-width="180" />
                <el-table-column label="sha256" width="120">
                  <template #default="{ row }">{{ shortSha(row.sha256) }}</template>
                </el-table-column>
                <el-table-column label="创建时间" width="170">
                  <template #default="{ row }">{{ formatDateTime(row.created_at) }}</template>
                </el-table-column>
                <el-table-column label="操作" width="130">
                  <template #default="{ row }">
                    <el-button link type="primary" @click="selectArtifact((row as ProfileArtifact))">查看</el-button>
                    <el-button v-if="canPublish && row.status === 'draft'" link type="success" @click="publishArtifact((row as ProfileArtifact))">发布</el-button>
                  </template>
                </el-table-column>
              </el-table>
            </template>
          </PageState>
        </el-card>
      </el-col>
    </el-row>

    <!-- 新建 Profile -->
    <el-dialog v-model="createVisible" title="新建 Profile" width="520px" destroy-on-close>
      <el-form label-width="110px">
        <el-form-item label="名称" required>
          <el-input v-model="createForm.name" maxlength="100" />
        </el-form-item>
        <el-form-item label="slug" required>
          <el-input v-model="createForm.slug" placeholder="小写字母/数字/连字符，如 finance-agent" />
        </el-form-item>
        <el-form-item label="描述">
          <el-input v-model="createForm.description" type="textarea" :rows="2" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="createVisible = false">取消</el-button>
        <el-button type="primary" :loading="creating" @click="createProfile">创建</el-button>
      </template>
    </el-dialog>

    <!-- 版本 Diff -->
    <el-dialog v-model="diffVisible" title="文档版本 Diff（Markdown 文本）" width="900px" destroy-on-close>
      <div class="fa-toolbar">
        <el-select v-model="diffLeftId" style="width: 320px">
          <el-option v-for="a in kindArtifacts" :key="a.id" :label="`旧：v${a.version}（${a.status === 'published' ? '已发布' : '草稿'}）`" :value="a.id" />
        </el-select>
        <el-select v-model="diffRightId" style="width: 320px">
          <el-option v-for="a in kindArtifacts" :key="a.id" :label="`新：v${a.version}（${a.status === 'published' ? '已发布' : '草稿'}）`" :value="a.id" />
        </el-select>
      </div>
      <DiffViewer mode="text" :old-text="diffLeft" :new-text="diffRight" />
    </el-dialog>
  </div>
</template>