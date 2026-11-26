<script setup lang="ts">
/** UI-08（D-05）Agent Profile / SOUL / AGENTS / Skill 编辑器：
 *  Markdown 编辑 + 预览 + 版本 Diff + 草稿不影响线上（CFG-003/007）。
 *  契约：每个 artifact 行即一个版本（kind + path + version），发布仅 draft → published。 */
import { computed, onMounted, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import { profilesApi } from '@/api/modules/profiles'
import { errorMessage } from '@/composables/useAsyncData'
import { useAuthStore } from '@/stores/auth'
import { formatDateTime, shortSha } from '@/utils/format'
import PageState from '@/components/PageState.vue'
import MarkdownView from '@/components/MarkdownView.vue'
import DiffViewer from '@/components/DiffViewer.vue'
import type { ArtifactKind, Page, Profile, ProfileArtifact, ProfileSkillMount, ProfileSkillMountIn, Skill, SkillVersion } from '@/api/types'
import { profileSkillsApi, skillsApi } from '@/api/modules/skills'

const auth = useAuthStore()
// W2-fe-fix MAJOR-1（SKILL-006）：挂载行技能名一键跳转 Skill 详情页
const router = useRouter()
// B-11：镜像后端权限档 —— profile/artifact 读写均为 PROFILES_READ/PROFILES_WRITE
//（后端 resources.py；仅 system_admin 拥有 profiles:write），不再误用 configs:*。
const canEdit = auth.hasPermission('profiles:write')
const canPublish = auth.hasPermission('profiles:write')

const KIND_TABS: Array<{ kind: ArtifactKind; label: string; defaultPath: string }> = [
  { kind: 'SOUL', label: 'SOUL（人格）', defaultPath: 'SOUL.md' },
  { kind: 'AGENTS', label: 'AGENTS（行为约定）', defaultPath: 'AGENTS.md' },
  // W2-6（SKILL-006 / 设计 §11）：SKILL 页签改为「绑定技能」挂载面板；legacy 制品行只读提示回填
  { kind: 'SKILL', label: 'Skill（绑定技能）', defaultPath: 'skills/new-skill/SKILL.md' },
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

/** [P3-2] 正在发布中的制品 id；非空期间禁用全部发布入口并在函数入口忽略重入。
 * 此前连点「发布」会并发第二个请求（后端对已发布制品返回 404「文件版本不存在」）。 */
const publishingArtifactId = ref<string | null>(null)

async function publishArtifact(a: ProfileArtifact): Promise<void> {
  if (!selectedProfileId.value) return
  if (publishingArtifactId.value) return // [P3-2] 防重入：发布请求在途时忽略后续点击
  // [MINOR-5] 守卫先于确认置位：确认框悬停窗口内的重入同样被忽略
  // （此前置位在 confirm 之后，确认前双击会堆叠两个确认框 → 两次发布请求）。
  publishingArtifactId.value = a.id
  try {
    await ElMessageBox.confirm(
      `确认发布 ${a.kind} v${a.version}（${a.path}）？发布后引用该 Profile 的 Runtime 将应用新文档。`,
      '发布文档版本',
      { type: 'warning', confirmButtonText: '发布', cancelButtonText: '取消' },
    )
  } catch {
    publishingArtifactId.value = null // 取消即复位，不泄漏发布态
    return
  }
  try {
    const published = await profilesApi.publishArtifact(selectedProfileId.value, a.id)
    ElMessage.success(`v${a.version} 已发布`)
    // [P3-2] 发布响应即时回填（status→published）：草稿发布按钮立刻消失，
    // 不依赖整表 GET 刷新；后台再刷新保持与服务端一致。
    const idx = allArtifacts.value.findIndex((x) => x.id === a.id)
    if (idx >= 0) allArtifacts.value.splice(idx, 1, { ...allArtifacts.value[idx], ...published })
    void loadArtifacts()
  } catch (e) {
    ElMessage.error(errorMessage(e))
  } finally {
    publishingArtifactId.value = null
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

// --- W2-6（SKILL-006）：技能挂载面板（SKILL 页签） ------------------------------
// 数据层：GET/PUT /profiles/{id}/skills（PUT 全量替换：挂载/卸载/排序/版本模式一次提交）。
// 版本策略：默认 latest 跟随最新已发布版；可 pinned 锁定某已发布版；草稿绝不进入线上配置。
const mounts = ref<ProfileSkillMount[]>([])
const mountsLoading = ref(false)
const mountsError = ref<string | null>(null)
const mountSaving = ref(false)
const mountDialogVisible = ref(false)
const mountCandidates = ref<Skill[]>([])
const mountCandidatesLoading = ref(false)
const mountSelectedIds = ref<string[]>([])
const pinnedOptions = ref<SkillVersion[]>([])
const pinnedOptionsFor = ref<string | null>(null)

/** D3：legacy kind='SKILL' 制品行已废弃 —— 只读提示回填，不再提供编辑/发布入口 */
const legacySkillRows = computed(() => allArtifacts.value.filter((a) => a.kind === 'SKILL'))
const sortedMounts = computed(() =>
  [...mounts.value].sort((a, b) => a.sort_order - b.sort_order || a.name.localeCompare(b.name)),
)

/** W2-fe-fix INFO-1：行级测试钩子（效果级测试按 mount-row-<skill_id> 定位挂载行） */
function mountRowClass({ row }: { row: ProfileSkillMount }): string {
  return `mount-row-${row.skill_id}`
}

/** [P3-1] 单调序列号：丢弃过期 GET 响应（切换 Profile / 写回填之前的在途请求），
 * 防止旧列表覆盖新状态。 */
let mountsSeq = 0
/** [MINOR-1] 在途前台 GET 计数：loading 仅在全部前台请求落地后清零（含被序列守卫丢弃的
 * 过期响应）。此前 finally 以 `seq === mountsSeq` 为清零条件：写后后台刷新接管 seq 时，
 * 被丢弃的前台 GET 永不清零 loading → 挂载表被 PageState 永久遮罩（数据已回填仍转圈）。 */
let mountsForegroundPending = 0

/** background=true：写成功后的后台一致性刷新 —— 不触发 loading 闪烁、失败不覆盖已有权威数据 */
async function loadMounts(background = false): Promise<void> {
  const seq = ++mountsSeq
  if (!selectedProfileId.value) {
    mounts.value = []
    return
  }
  if (!background) {
    mountsForegroundPending += 1
    mountsLoading.value = true
  }
  mountsError.value = null
  try {
    const res = await profileSkillsApi.list(selectedProfileId.value)
    if (seq !== mountsSeq) return
    mounts.value = res.skills ?? []
  } catch (e) {
    if (seq !== mountsSeq) return
    if (!background) mountsError.value = errorMessage(e)
  } finally {
    if (!background) {
      mountsForegroundPending -= 1
      if (mountsForegroundPending === 0) mountsLoading.value = false
    }
  }
}

/** 全量替换提交（镜像后端 replace_profile_skills；409 SKILL_DUPLICATE_MOUNT 等如实展示） */
async function replaceMounts(next: ProfileSkillMountIn[], successMsg: string): Promise<boolean> {
  if (!selectedProfileId.value) return false
  mountSaving.value = true
  try {
    const res = await profileSkillsApi.replace(selectedProfileId.value, { skills: next })
    // [P3-1] PUT 响应（ProfileSkillsWriteOut）含提交后的全量挂载列表 —— 以它为权威
    // 立即回填，UI 不再依赖随后的 GET（线上曾出现挂载第 2 条后 GET 读到旧快照/缓存，
    // 列表停留在 1 行、切换 Profile 再回才恢复）。loadMounts 的序列号同时作废在途旧 GET。
    mounts.value = res.skills ?? []
    ElMessage.success(successMsg)
    void loadMounts(true)
    return true
  } catch (e) {
    ElMessage.error(errorMessage(e))
    return false
  } finally {
    mountSaving.value = false
  }
}

function mountsToIn(list: ProfileSkillMount[]): ProfileSkillMountIn[] {
  return list.map((m, idx) => ({
    skill_id: m.skill_id,
    version_mode: m.version_mode,
    pinned_version: m.version_mode === 'pinned' ? (m.pinned_version ?? null) : null,
    sort_order: (idx + 1) * 10,
    enabled: m.enabled,
  }))
}

async function openMountDialog(): Promise<void> {
  mountSelectedIds.value = []
  mountDialogVisible.value = true
  mountCandidatesLoading.value = true
  try {
    mountCandidates.value = (await skillsApi.list({ page_size: 100, status: 'active' })).items
  } catch (e) {
    ElMessage.error(errorMessage(e))
    mountCandidates.value = []
  } finally {
    mountCandidatesLoading.value = false
  }
}

const mountCandidateOptions = computed(() => {
  const mounted = new Set(mounts.value.map((m) => m.skill_id))
  return mountCandidates.value.filter((s) => !mounted.has(s.id))
})

async function addMounts(): Promise<void> {
  if (mountSelectedIds.value.length === 0) {
    ElMessage.warning('请至少选择一个技能')
    return
  }
  const base = mountsToIn(sortedMounts.value)
  const added: ProfileSkillMountIn[] = mountSelectedIds.value.map((id, i) => ({
    skill_id: id,
    version_mode: 'latest',
    pinned_version: null,
    sort_order: (base.length + i + 1) * 10,
    enabled: true,
  }))
  if (await replaceMounts([...base, ...added], `已挂载 ${added.length} 个技能（当前共 ${base.length + added.length} 个，默认跟随最新已发布版）`)) {
    mountDialogVisible.value = false
  }
}

async function unmount(m: ProfileSkillMount): Promise<void> {
  try {
    await ElMessageBox.confirm(
      `确认卸载技能「${m.display_name || m.name}」？卸载后不再随该 Profile 的配置下发（下次配置发布生效）。`,
      '卸载技能',
      { type: 'warning', confirmButtonText: '卸载', cancelButtonText: '取消' },
    )
  } catch { return }
  await replaceMounts(
    mountsToIn(sortedMounts.value.filter((x) => x.binding_id !== m.binding_id)),
    '已卸载',
  )
}

async function moveMount(m: ProfileSkillMount, dir: -1 | 1): Promise<void> {
  const list = [...sortedMounts.value]
  const i = list.findIndex((x) => x.binding_id === m.binding_id)
  const j = i + dir
  if (i < 0 || j < 0 || j >= list.length) return
  ;[list[i], list[j]] = [list[j], list[i]]
  await replaceMounts(mountsToIn(list), '挂载顺序已更新')
}

async function onToggleEnabled(m: ProfileSkillMount, enabled: boolean): Promise<void> {
  const next = mountsToIn(sortedMounts.value).map((x) =>
    x.skill_id === m.skill_id ? { ...x, enabled } : x,
  )
  await replaceMounts(next, enabled ? '已启用' : '已停用（不参与下发）')
}

/** 版本模式下拉聚焦时懒加载该技能的已发布版本（草稿不可锁定） */
async function loadPinnedOptions(skillId: string): Promise<void> {
  pinnedOptionsFor.value = skillId
  pinnedOptions.value = []
  try {
    pinnedOptions.value = (await skillsApi.listVersions(skillId, { page_size: 100 })).items
      .filter((v) => v.status === 'published')
  } catch (e) {
    ElMessage.error(errorMessage(e))
  }
}

async function onVersionChange(m: ProfileSkillMount, value: string): Promise<void> {
  const next = mountsToIn(sortedMounts.value).map((x) => {
    if (x.skill_id !== m.skill_id) return x
    if (value === 'latest') return { ...x, version_mode: 'latest' as const, pinned_version: null }
    return { ...x, version_mode: 'pinned' as const, pinned_version: Number(value.slice('pinned:'.length)) }
  })
  await replaceMounts(
    next,
    value === 'latest' ? '已切换为跟随最新已发布版' : `已锁定已发布版 v${value.slice('pinned:'.length)}`,
  )
}

watch(selectedProfileId, () => void loadMounts())

onMounted(async () => {
  await loadProfiles()
  await loadArtifacts()
  await loadMounts()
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
            <template v-else-if="activeKind === 'SKILL'">
        <!-- W2-6（SKILL-006 / 设计 §11）：绑定技能面板 —— 有序多挂载 / 版本模式 / 卸载，PUT 全量替换 -->
        <el-alert
          v-if="legacySkillRows.length > 0"
          type="warning"
          :closable="false"
          style="margin-bottom: 8px"
          :title="`检测到 ${legacySkillRows.length} 条 legacy Skill 制品行（v1.1 已废弃）：技能改由全局技能库挂载、发布时统一下发；请管理员运行 scripts/backfill_skill_model.py 完成回填（migrate + delete）。`"
        />
        <div class="fa-toolbar">
          <el-button v-if="canEdit" type="primary" :disabled="!selectedProfileId" @click="openMountDialog">挂载技能</el-button>
          <span class="fa-muted">顺序即下发顺序（sort_order 小者在前）；默认跟随最新已发布版，可锁定已发布版；草稿版绝不进入线上配置</span>
        </div>
        <PageState :loading="mountsLoading" :error="mountsError" :empty="sortedMounts.length === 0" empty-text="尚未挂载技能" @retry="loadMounts">
          <el-table :data="sortedMounts" size="small" max-height="420" :row-class-name="mountRowClass">
            <el-table-column label="序" width="50">
              <template #default="{ $index }">{{ $index + 1 }}</template>
            </el-table-column>
            <el-table-column label="技能" min-width="180">
              <template #default="{ row }">
                <!-- W2-fe-fix MAJOR-1（SKILL-006）：技能名可点 → /skills/<skill_id>；
                     href 保留真实链接语义（可中键新开），@click.prevent 走 SPA 路由不整页刷新 -->
                <el-link
                  type="primary"
                  :underline="false"
                  :href="`/skills/${row.skill_id}`"
                  :data-test="`mount-detail-${row.skill_id}`"
                  @click.prevent="router.push(`/skills/${row.skill_id}`)"
                >
{{ row.display_name || row.name }}
</el-link>
                <div class="fa-muted">{{ row.slug }}</div>
              </template>
            </el-table-column>
            <el-table-column label="风险" width="110">
              <template #default="{ row }">
                <el-tag :type="row.risk_level === 'privileged' ? 'danger' : row.risk_level === 'business_write' ? 'warning' : 'info'" size="small">{{ row.risk_level }}</el-tag>
              </template>
            </el-table-column>
            <el-table-column label="版本模式" width="220">
              <template #default="{ row }">
                <el-select
                  :model-value="row.version_mode === 'pinned' && row.pinned_version != null ? `pinned:${row.pinned_version}` : 'latest'"
                  :disabled="!canEdit || mountSaving"
                  :data-test="`mount-version-mode-${row.skill_id}`"
                  size="small"
                  style="width: 200px"
                  @focus="loadPinnedOptions(row.skill_id)"
                  @change="(v: string) => onVersionChange(row as ProfileSkillMount, v)"
                >
                  <el-option label="跟随最新已发布版" value="latest" />
                  <el-option
                    v-if="row.version_mode === 'pinned' && row.pinned_version != null && !pinnedOptions.some((v) => v.version === row.pinned_version)"
                    :label="`锁定 v${row.pinned_version}（已发布）`"
                    :value="`pinned:${row.pinned_version}`"
                  />
                  <el-option
                    v-for="v in pinnedOptionsFor === row.skill_id ? pinnedOptions : []"
                    :key="v.id"
                    :label="`锁定 v${v.version}（已发布）`"
                    :value="`pinned:${v.version}`"
                  />
                </el-select>
              </template>
            </el-table-column>
            <el-table-column label="解析版本" width="100">
              <template #default="{ row }">
                <el-tag v-if="row.resolvable && row.resolved_version != null" type="success" size="small">v{{ row.resolved_version }}</el-tag>
                <el-tooltip v-else-if="row.resolution_error" :content="(row.resolution_error as { message?: string }).message ?? '解析失败'" placement="top">
                  <el-tag type="danger" size="small">不可解析</el-tag>
                </el-tooltip>
                <el-tag v-else type="info" size="small">—</el-tag>
              </template>
            </el-table-column>
            <el-table-column label="启用" width="80">
              <template #default="{ row }">
                <el-switch
                  :model-value="row.enabled"
                  :disabled="!canEdit || mountSaving"
                  @change="(v: string | number | boolean) => onToggleEnabled(row as ProfileSkillMount, v === true)"
                />
              </template>
            </el-table-column>
            <el-table-column label="操作" width="170">
              <template #default="{ row, $index }">
                <el-button link type="primary" :disabled="!canEdit || mountSaving || $index === 0" @click="moveMount(row as ProfileSkillMount, -1)">上移</el-button>
                <el-button link type="primary" :disabled="!canEdit || mountSaving || $index === sortedMounts.length - 1" @click="moveMount(row as ProfileSkillMount, 1)">下移</el-button>
                <el-button v-if="canEdit" link type="danger" :disabled="mountSaving" @click="unmount(row as ProfileSkillMount)">卸载</el-button>
              </template>
            </el-table-column>
          </el-table>
        </PageState>
      </template>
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
                  :loading="publishingArtifactId === currentArtifact.id"
                  :disabled="publishingArtifactId !== null"
                  data-test="publish-current-artifact"
                  @click="publishArtifact(currentArtifact)"
                >发布此版本</el-button>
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
                    <el-button
                      v-if="canPublish && row.status === 'draft'"
                      link
                      type="success"
                      :loading="publishingArtifactId === row.id"
                      :disabled="publishingArtifactId !== null"
                      :data-test="`publish-artifact-${row.id}`"
                      @click="publishArtifact((row as ProfileArtifact))"
                    >发布</el-button>
                  </template>
                </el-table-column>
              </el-table>
            </template>
          </PageState>
        </el-card>
      </el-col>
    </el-row>

    <!-- W2-6：挂载技能（多选；PUT 全量替换提交，默认 latest 跟随最新已发布版） -->
    <el-dialog v-model="mountDialogVisible" title="挂载技能（可多选）" width="640px" destroy-on-close data-test="mount-dialog">
      <PageState :loading="mountCandidatesLoading" :error="null" :empty="mountCandidateOptions.length === 0" empty-text="没有可挂载的 active 技能（已挂载的不再显示）">
        <el-checkbox-group v-model="mountSelectedIds">
          <div v-for="s in mountCandidateOptions" :key="s.id" style="padding: 6px 0">
            <el-checkbox :value="s.id">
              <strong>{{ s.display_name || s.name }}</strong>
              <span class="fa-muted">（{{ s.name }} · {{ s.risk_level }}）</span>
            </el-checkbox>
          </div>
        </el-checkbox-group>
      </PageState>
      <template #footer>
        <el-button @click="mountDialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="mountSaving" :disabled="mountSelectedIds.length === 0" @click="addMounts">挂载（{{ mountSelectedIds.length }}）</el-button>
      </template>
    </el-dialog>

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