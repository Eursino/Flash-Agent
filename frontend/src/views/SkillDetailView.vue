<script setup lang="ts">
/**
 * [v1.1][W2-5] 技能详情（SKILL-005，路由 /skills/:id）。
 * 版本历史 + 内容查看（SKILL.md 渲染 / 脚本正文）、新建草稿版本（SKILL.md 编辑+按需预览、
 * 附属脚本增删改，白名单提示）、发布（draft→published，privileged 风险确认）、
 * 版本间 Diff（契约无 Diff 端点：取两版 include_body=true 正文本地 utils/diff 计算）、
 * 依赖声明（草稿可编辑，服务端复核环/自依赖/约束）、引用面 usage（只读）。
 * 版本不可变（契约无版本 PATCH/DELETE）：修改内容 = 基于现有版本新建草稿。
 * Profile 挂载操作属 W2-6，本页仅展示引用列表。
 */
import { computed, onBeforeUnmount, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import { skillsApi } from '@/api/modules/skills'
import { ApiError } from '@/api/client'
import { errorMessage, useAsyncData } from '@/composables/useAsyncData'
import { useAuthStore } from '@/stores/auth'
import { formatBytes, formatDateTime } from '@/utils/format'
import {
  SKILL_CONTENT_KIND_LABEL,
  SKILL_MAX_CHANGELOG_CHARS,
  SKILL_MAX_DESCRIPTION_CHARS,
  SKILL_MAX_DISPLAY_NAME_CHARS,
  SKILL_MAX_FILE_BYTES,
  SKILL_MAX_VERSION_BYTES,
  SKILL_RISK_HINT,
  SKILL_SCRIPT_SUFFIXES,
  formatSkillVersion,
  skillRiskDisplay,
  skillStatusDisplay,
  skillVersionStatusDisplay,
  utf8ByteLength,
} from '@/utils/skillDisplay'
import PageState from '@/components/PageState.vue'
import StatusTag from '@/components/StatusTag.vue'
import MarkdownView from '@/components/MarkdownView.vue'
import DiffViewer from '@/components/DiffViewer.vue'
import { pasteGuard as vPasteGuard } from '@/directives/pasteGuard'
import type {
  Skill,
  SkillDependencies,
  SkillFileWithBody,
  SkillPatch,
  SkillRiskLevel,
  SkillStatus,
  SkillVersionWithBody,
} from '@/api/types'

const auth = useAuthStore()
const route = useRoute()
const router = useRouter()
const canWrite = computed(() => auth.hasPermission('profiles:write'))
const skillId = computed(() => String(route.params.id ?? ''))

// --- 技能主体 / 引用面 --------------------------------------------------------
const skill = useAsyncData(() => skillsApi.get(skillId.value))
const usage = useAsyncData(() => skillsApi.usage(skillId.value))

function back(): void {
  void router.push('/skills')
}

// --- 版本列表 ----------------------------------------------------------------
const versions = ref<SkillVersionWithBody[]>([])
const versionsLoading = ref(false)
const versionsError = ref<string | null>(null)
const selectedVersionId = ref('')

const selectedVersion = computed(
  () => versions.value.find((v) => v.id === selectedVersionId.value) ?? null,
)

async function loadVersions(): Promise<void> {
  versionsLoading.value = true
  versionsError.value = null
  try {
    const page = await skillsApi.listVersions(skillId.value, { page_size: 100 })
    versions.value = page.items
    if (!page.items.some((v) => v.id === selectedVersionId.value)) {
      selectedVersionId.value = page.items[0]?.id ?? ''
    }
    // Diff 默认：最新已发布 → 最新（含草稿）
    if (!diffOldId.value || !page.items.some((v) => v.id === diffOldId.value)) {
      diffOldId.value = page.items.find((v) => v.status === 'published')?.id ?? page.items[0]?.id ?? ''
    }
    if (!diffNewId.value || !page.items.some((v) => v.id === diffNewId.value)) {
      diffNewId.value = page.items[0]?.id ?? ''
    }
  } catch (e) {
    versionsError.value = errorMessage(e)
  } finally {
    versionsLoading.value = false
  }
}

function selectVersion(row: SkillVersionWithBody): void {
  selectedVersionId.value = row.id
}

// --- 版本正文（include_body=true 按需拉取 + 缓存） ------------------------------
const bodyCache = new Map<string, SkillVersionWithBody>()

/**
 * [P2-1] 后端 SkillFileOut 未声明 body 字段时，response_model 会把 include_body=true
 * 产出的 files[].body 剥离（probe 实证：HTTP 200 但 body 键缺失）。前端检测到
 * 「有文件但全部 body 缺失」时显式报错并保留手动编辑兜底，避免静默空正文提交 400。
 * 后端契约修复（SkillFileOut 增加 body）后本检测自动失效，预填恢复正常。
 */
const BODY_MISSING_HINT =
  '服务端未返回文件内容（include_body 未生效，需升级 Console 契约）。可手动粘贴 SKILL.md 后继续；附属脚本需逐行「编辑」补全或「移除」，空内容提交会被服务端拒绝。也可联系管理员修复后重试。'

function bodiesMissing(v: SkillVersionWithBody): boolean {
  const files = v.files ?? []
  return files.length > 0 && files.every((f) => f.body == null)
}

async function ensureBody(versionId: string): Promise<SkillVersionWithBody> {
  const hit = bodyCache.get(versionId)
  if (hit) return hit
  const page = await skillsApi.listVersions(skillId.value, { include_body: true, page_size: 100 })
  for (const v of page.items) bodyCache.set(v.id, v)
  const found = bodyCache.get(versionId)
  if (!found) throw new Error('版本不存在或已被删除')
  return found
}

const contentVersion = ref<SkillVersionWithBody | null>(null)
const contentLoading = ref(false)
const contentError = ref<string | null>(null)
const contentFileIdx = ref(0)
let contentSeq = 0

const contentFiles = computed<SkillFileWithBody[]>(() => contentVersion.value?.files ?? [])
const currentFile = computed<SkillFileWithBody | null>(
  () => contentFiles.value[contentFileIdx.value] ?? null,
)

watch(selectedVersionId, async (id) => {
  const seq = ++contentSeq
  contentVersion.value = null
  contentError.value = null
  contentFileIdx.value = 0
  if (!id) return
  contentLoading.value = true
  try {
    const v = await ensureBody(id)
    if (seq !== contentSeq) return
    if (bodiesMissing(v)) {
      // [P2-1] body 被后端 response_model 剥离：显式错误态，不渲染误导性的空正文
      contentError.value = `无法读取 v${v.version} 的正文：${BODY_MISSING_HINT}`
    } else {
      contentVersion.value = v
    }
  } catch (e) {
    if (seq !== contentSeq) return
    contentError.value = errorMessage(e)
  } finally {
    if (seq === contentSeq) contentLoading.value = false
  }
  void loadDeps()
})

// --- 新建草稿版本（SKILL.md 编辑+预览 / 脚本文件管理） --------------------------
interface DraftFile {
  rel_path: string
  body: string
}

const cvVisible = ref(false)
const cvSubmitting = ref(false)
/** [P2-1] 预填失败（后端未返回 body）时的显式提示；非空时表单保留手动编辑兜底 */
const cvPrefillError = ref('')
const cvForm = reactive({
  based_on_version: null as number | null,
  changelog: '',
  skill_md: '',
})
const cvFiles = ref<DraftFile[]>([])

const cvFileError = computed(() => {
  const seen = new Set<string>()
  for (const f of cvFiles.value) {
    const rel = f.rel_path.trim()
    if (!rel) return '脚本文件路径不能为空'
    if (rel === 'SKILL.md') return 'SKILL.md 为保留入口，不能作为附属文件'
    if (rel.startsWith('/') || rel.split('/').includes('..')) return '路径禁止绝对路径与 ..'
    if (!SKILL_SCRIPT_SUFFIXES.some((s) => rel.endsWith(s))) {
      return `附属文件仅允许 ${SKILL_SCRIPT_SUFFIXES.join(' / ')} 后缀：${rel}`
    }
    if (seen.has(rel)) return `文件路径重复：${rel}`
    seen.add(rel)
  }
  return ''
})

/** [MINOR-2] 空 body 附属文件清单（服务端未返回 / 未手动补全）：空内容提交必被服务端 400 拒绝，
 * 提交前拦截并显式提示补全或移除 —— 避免剥离态下只粘贴 SKILL.md 就放行、脚本被静默丢弃。 */
const cvEmptyBodyFiles = computed(() => cvFiles.value.filter((f) => !f.body.trim()).map((f) => f.rel_path))

/**
 * [FIX-FE2] D5：体积守卫（与后端逐字同口径：单文件 ≤256KB、版本合计 ≤2MB，UTF-8 字节）。
 * skill_md 编辑器无 maxlength（粘贴不裁剪）；超限时提交前显式报错并禁用提交，
 * 不再「提交后才被服务端 400」，更不静默裁剪。
 *
 * [FIX-FE2-FOLLOWUP MINOR-3] 汇总缓存：字节重算改为 flush:'post' watch 一次性汇总，
 * 不再每次按键对全部文件同步重算 utf8ByteLength（大正文连续输入时加重主线程卡顿）。
 * 守卫口径与报错文案保持不变。
 */
const cvMdBytes = ref(0)
const cvFileBytes = ref<number[]>([])
const cvTotalBytes = ref(0)
watch(
  () => [cvForm.skill_md, cvFiles.value.map((f) => f.body)] as const,
  () => {
    cvMdBytes.value = utf8ByteLength(cvForm.skill_md)
    cvFileBytes.value = cvFiles.value.map((f) => utf8ByteLength(f.body))
    cvTotalBytes.value = cvMdBytes.value + cvFileBytes.value.reduce((sum, n) => sum + n, 0)
  },
  { flush: 'post', immediate: true },
)
const cvSizeError = computed(() => {
  if (cvMdBytes.value > SKILL_MAX_FILE_BYTES) {
    return `SKILL.md 超过单文件 ${formatBytes(SKILL_MAX_FILE_BYTES)} 上限（实测 ${formatBytes(cvMdBytes.value)}），请精简后再提交`
  }
  const overIdx = cvFileBytes.value.findIndex((n) => n > SKILL_MAX_FILE_BYTES)
  if (overIdx >= 0) {
    const over = cvFiles.value[overIdx]
    return `脚本文件 ${over.rel_path} 超过单文件 ${formatBytes(SKILL_MAX_FILE_BYTES)} 上限（实测 ${formatBytes(cvFileBytes.value[overIdx])}）`
  }
  if (cvTotalBytes.value > SKILL_MAX_VERSION_BYTES) {
    return `版本总体积 ${formatBytes(cvTotalBytes.value)} 超过 ${formatBytes(SKILL_MAX_VERSION_BYTES)} 上限，请精简后再提交`
  }
  return ''
})

const cvValid = computed(
  () =>
    cvForm.skill_md.trim().length > 0 &&
    !cvFileError.value &&
    cvEmptyBodyFiles.value.length === 0 &&
    !cvSizeError.value,
)

/**
 * [FIX-FE2-FOLLOWUP MINOR-3] 大正文实时预览卡顿治理（复审实测 80,000 字单次输入→绘制 8.4s）：
 * ① 预览默认关闭、按需开启（v-if 卸载 MarkdownView，关闭时零渲染开销）；
 * ② 开启期间 source 走 300ms 防抖，连续输入只在停顿后渲染一次；
 * ③ 开启瞬间立即同步当前正文（不等防抖），关闭/卸载清理定时器。
 * 体积守卫（cvSizeError）不依赖预览，断言口径不变。
 */
const cvPreviewOn = ref(false)
const cvPreviewSource = ref('')
let cvPreviewTimer: ReturnType<typeof setTimeout> | null = null
function clearCvPreviewTimer(): void {
  if (cvPreviewTimer !== null) {
    clearTimeout(cvPreviewTimer)
    cvPreviewTimer = null
  }
}
function onCvPreviewToggle(on: boolean | string | number): void {
  clearCvPreviewTimer()
  cvPreviewSource.value = on ? cvForm.skill_md : ''
}
watch(
  () => cvForm.skill_md,
  (md) => {
    if (!cvPreviewOn.value) return
    clearCvPreviewTimer()
    cvPreviewTimer = setTimeout(() => {
      cvPreviewTimer = null
      cvPreviewSource.value = md
    }, 300)
  },
)
watch(cvVisible, (visible) => {
  if (!visible) {
    clearCvPreviewTimer()
    cvPreviewOn.value = false
    cvPreviewSource.value = ''
  }
})
onBeforeUnmount(clearCvPreviewTimer)

function resetCvForm(): void {
  cvForm.based_on_version = null
  cvForm.changelog = ''
  cvForm.skill_md = ''
  cvFiles.value = []
  cvPrefillError.value = ''
  clearCvPreviewTimer()
  cvPreviewOn.value = false
  cvPreviewSource.value = ''
}

/**
 * [P2-1] 预填所选版本正文 + 附属脚本（路径/内容）。
 * 后端未返回 body（SkillFileOut 剥离）时置 cvPrefillError 显式提示，
 * 表单保持可编辑：用户可手动粘贴内容后创建草稿，不再静默空预填。
 */
async function prefillCvFrom(base: SkillVersionWithBody): Promise<void> {
  const withBody = await ensureBody(base.id)
  cvForm.based_on_version = base.version
  const md = withBody.files?.find((f) => f.rel_path === 'SKILL.md')
  cvForm.skill_md = md?.body ?? ''
  cvFiles.value = (withBody.files ?? [])
    .filter((f) => f.rel_path !== 'SKILL.md')
    .map((f) => ({ rel_path: f.rel_path, body: f.body ?? '' }))
  cvPrefillError.value = bodiesMissing(withBody)
    ? `无法预填 v${base.version} 的正文：${BODY_MISSING_HINT}`
    : ''
}

/** 打开新建草稿：basedOn 指定时预填该版本正文（版本不可变 → 另存新草稿） */
async function openCreateVersion(basedOn?: SkillVersionWithBody): Promise<void> {
  resetCvForm()
  const base = basedOn ?? selectedVersion.value
  if (base) {
    try {
      await prefillCvFrom(base)
    } catch (e) {
      ElMessage.error(errorMessage(e))
      return
    }
  }
  cvVisible.value = true
}

/**
 * [P2-1] 弹窗内切换「基于版本」立即重新预填（与提示文案「选择后预填该版本正文」一致；
 * 此前仅行内「另存草稿」入口预填，下拉切换不生效）。清空选择只去掉 based_on_version
 * 标记，不销毁已编辑内容。
 */
async function onCvBasedOnChange(version: number | null): Promise<void> {
  cvPrefillError.value = ''
  if (version == null) return
  const base = versions.value.find((v) => v.version === version)
  if (!base) return
  try {
    await prefillCvFrom(base)
  } catch (e) {
    cvPrefillError.value = errorMessage(e)
  }
}

// 脚本文件编辑子对话框
const feVisible = ref(false)
const feIndex = ref(-1) // -1 = 新增
const feForm = reactive({ rel_path: '', body: '' })

const fePathError = computed(() => {
  const rel = feForm.rel_path.trim()
  if (!rel) return ''
  if (rel === 'SKILL.md') return 'SKILL.md 为保留入口'
  if (rel.startsWith('/') || rel.split('/').includes('..')) return '路径禁止绝对路径与 ..'
  if (!SKILL_SCRIPT_SUFFIXES.some((s) => rel.endsWith(s))) {
    return `仅允许 ${SKILL_SCRIPT_SUFFIXES.join(' / ')} 后缀`
  }
  return ''
})

/** [FIX-FE2] D5：脚本正文体积守卫（单文件 ≤256KB，与后端同口径；超限显式报错不静默裁剪） */
const feBytes = computed(() => utf8ByteLength(feForm.body))
const feSizeError = computed(() =>
  feBytes.value > SKILL_MAX_FILE_BYTES
    ? `正文超过单文件 ${formatBytes(SKILL_MAX_FILE_BYTES)} 上限（实测 ${formatBytes(feBytes.value)}），请精简后再保存`
    : '',
)

function openFileEditor(index: number): void {
  feIndex.value = index
  if (index >= 0) {
    const f = cvFiles.value[index]
    feForm.rel_path = f.rel_path
    feForm.body = f.body
  } else {
    feForm.rel_path = 'scripts/'
    feForm.body = ''
  }
  feVisible.value = true
}

function saveFileEditor(): void {
  const rel = feForm.rel_path.trim()
  if (!rel || fePathError.value) {
    ElMessage.warning('请填写合法的脚本路径')
    return
  }
  if (feSizeError.value) {
    ElMessage.warning(feSizeError.value)
    return
  }
  const dup = cvFiles.value.some((f, i) => i !== feIndex.value && f.rel_path === rel)
  if (dup) {
    ElMessage.warning(`文件路径重复：${rel}`)
    return
  }
  const item: DraftFile = { rel_path: rel, body: feForm.body }
  if (feIndex.value >= 0) cvFiles.value.splice(feIndex.value, 1, item)
  else cvFiles.value.push(item)
  feVisible.value = false
}

async function removeDraftFile(index: number): Promise<void> {
  const f = cvFiles.value[index]
  try {
    await ElMessageBox.confirm(`移除脚本文件「${f.rel_path}」？（仅从本草稿移除）`, '移除文件', {
      type: 'warning',
      confirmButtonText: '移除',
      cancelButtonText: '取消',
    })
  } catch {
    return
  }
  cvFiles.value.splice(index, 1)
}

async function submitCreateVersion(): Promise<void> {
  if (!cvValid.value) return
  cvSubmitting.value = true
  try {
    const created = await skillsApi.createVersion(skillId.value, {
      skill_md: cvForm.skill_md,
      changelog: cvForm.changelog.trim(),
      based_on_version: cvForm.based_on_version,
      files: cvFiles.value.map((f) => ({ rel_path: f.rel_path, body: f.body })),
    })
    ElMessage.success(`草稿 v${created.version} 已创建`)
    cvVisible.value = false
    bodyCache.clear()
    selectedVersionId.value = created.id
    await Promise.all([loadVersions(), skill.reload()])
  } catch (e) {
    ElMessage.error(e instanceof ApiError ? e.userMessage : '创建版本失败')
  } finally {
    cvSubmitting.value = false
  }
}

// --- 发布（draft→published；privileged 风险确认） -------------------------------
const publishingId = ref<string | null>(null)

async function publishVersion(row: SkillVersionWithBody): Promise<void> {
  const privileged = skill.data.value?.risk_level === 'privileged'
  const message = privileged
    ? `该技能为特权（privileged）技能：发布后 Agent 可执行高权限操作，且版本内容不可再修改。` +
      `确认发布 v${row.version}？请已复核 SKILL.md 指令边界与脚本文件。`
    : `确认发布 v${row.version}？发布后版本内容不可变（不可编辑/删除），挂载方将可解析到该版本。`
  try {
    await ElMessageBox.confirm(message, privileged ? '特权技能发布确认' : '发布版本', {
      type: privileged ? 'error' : 'warning',
      confirmButtonText: '确认发布',
      cancelButtonText: '取消',
      distinguishCancelAndClose: true,
    })
  } catch {
    return // 用户取消
  }
  publishingId.value = row.id
  try {
    await skillsApi.publishVersion(skillId.value, row.version)
    ElMessage.success(`v${row.version} 已发布`)
    bodyCache.clear()
    await Promise.all([loadVersions(), skill.reload(), usage.reload()])
  } catch (e) {
    ElMessage.error(e instanceof ApiError ? e.userMessage : '发布失败')
  } finally {
    publishingId.value = null
  }
}

// --- 版本间 Diff（本地计算） ---------------------------------------------------
const diffOldId = ref('')
const diffNewId = ref('')
const diffOld = ref<SkillVersionWithBody | null>(null)
const diffNew = ref<SkillVersionWithBody | null>(null)
const diffLoading = ref(false)
const diffError = ref<string | null>(null)
const diffFileIdx = ref(0)
let diffSeq = 0

interface DiffFileEntry {
  rel_path: string
  oldBody: string
  newBody: string
  change: 'added' | 'removed' | 'changed' | 'same'
}

const diffFiles = computed<DiffFileEntry[]>(() => {
  const oldFiles = diffOld.value?.files ?? []
  const newFiles = diffNew.value?.files ?? []
  const paths = [...new Set([...oldFiles.map((f) => f.rel_path), ...newFiles.map((f) => f.rel_path)])]
  paths.sort((a, b) =>
    a === 'SKILL.md' ? -1 : b === 'SKILL.md' ? 1 : a.localeCompare(b),
  )
  return paths.map((p) => {
    const o = oldFiles.find((f) => f.rel_path === p)
    const n = newFiles.find((f) => f.rel_path === p)
    const oldBody = o?.body ?? ''
    const newBody = n?.body ?? ''
    const change: DiffFileEntry['change'] = !o
      ? 'added'
      : !n
        ? 'removed'
        : oldBody === newBody
          ? 'same'
          : 'changed'
    return { rel_path: p, oldBody, newBody, change }
  })
})

const currentDiffFile = computed<DiffFileEntry | null>(
  () => diffFiles.value[diffFileIdx.value] ?? null,
)

const DIFF_CHANGE_LABEL: Record<DiffFileEntry['change'], string> = {
  added: '新增',
  removed: '删除',
  changed: '变更',
  same: '未变',
}

async function loadDiff(): Promise<void> {
  const seq = ++diffSeq
  if (!diffOldId.value || !diffNewId.value) {
    diffOld.value = null
    diffNew.value = null
    return
  }
  diffLoading.value = true
  diffError.value = null
  try {
    const [a, b] = await Promise.all([ensureBody(diffOldId.value), ensureBody(diffNewId.value)])
    if (seq !== diffSeq) return
    diffOld.value = a
    diffNew.value = b
    diffFileIdx.value = 0
  } catch (e) {
    if (seq !== diffSeq) return
    diffError.value = errorMessage(e)
  } finally {
    if (seq === diffSeq) diffLoading.value = false
  }
}

watch([diffOldId, diffNewId], () => void loadDiff())

// --- 依赖声明 ----------------------------------------------------------------
const depsData = ref<SkillDependencies | null>(null)
const depsLoading = ref(false)
const depsError = ref<string | null>(null)

async function loadDeps(): Promise<void> {
  const v = selectedVersion.value
  if (!v) {
    depsData.value = null
    return
  }
  depsLoading.value = true
  depsError.value = null
  try {
    depsData.value = await skillsApi.listDependencies(skillId.value, v.version)
  } catch (e) {
    depsError.value = errorMessage(e)
  } finally {
    depsLoading.value = false
  }
}

// 依赖编辑（仅草稿；服务端复核环/自依赖/约束/存在性）
interface DepRow {
  depends_on_skill_id: string
  version_constraint: string
  optional: boolean
}

const deVisible = ref(false)
const deSubmitting = ref(false)
const deRows = ref<DepRow[]>([])
const allSkills = ref<Skill[]>([])

async function openDepsEdit(): Promise<void> {
  const v = selectedVersion.value
  if (!v || v.status !== 'draft') return
  deRows.value = (depsData.value?.dependencies ?? []).map((d) => ({
    depends_on_skill_id: d.depends_on_skill_id,
    version_constraint: d.version_constraint,
    optional: d.optional,
  }))
  try {
    const page = await skillsApi.list({ page_size: 100 })
    allSkills.value = page.items.filter((s) => s.id !== skillId.value)
  } catch (e) {
    ElMessage.error(errorMessage(e))
    return
  }
  deVisible.value = true
}

function addDepRow(): void {
  deRows.value.push({ depends_on_skill_id: '', version_constraint: '>=:1', optional: false })
}

function removeDepRow(index: number): void {
  deRows.value.splice(index, 1)
}

const deValid = computed(
  () =>
    deRows.value.every((r) => r.depends_on_skill_id && r.version_constraint.trim()) &&
    new Set(deRows.value.map((r) => r.depends_on_skill_id)).size === deRows.value.length,
)

async function submitDepsEdit(): Promise<void> {
  const v = selectedVersion.value
  if (!v || !deValid.value) return
  deSubmitting.value = true
  try {
    await skillsApi.setVersionDependencies(skillId.value, v.version, {
      dependencies: deRows.value.map((r) => ({
        depends_on_skill_id: r.depends_on_skill_id,
        version_constraint: r.version_constraint.trim(),
        optional: r.optional,
      })),
    })
    ElMessage.success('依赖声明已更新')
    deVisible.value = false
    await loadDeps()
  } catch (e) {
    ElMessage.error(e instanceof ApiError ? e.userMessage : '依赖更新失败')
  } finally {
    deSubmitting.value = false
  }
}

// --- 元数据编辑 ---------------------------------------------------------------
const editVisible = ref(false)
const editing = ref(false)
const editForm = reactive({
  display_name: '',
  description: '',
  risk_level: 'read_only' as SkillRiskLevel,
  status: 'active' as SkillStatus,
  labelsText: '',
})

function openEdit(): void {
  const s = skill.data.value
  if (!s) return
  editForm.display_name = s.display_name
  editForm.description = s.description
  editForm.risk_level = s.risk_level
  editForm.status = s.status
  editForm.labelsText = (s.labels ?? []).join(', ')
  editVisible.value = true
}

async function submitEdit(): Promise<void> {
  editing.value = true
  try {
    const patch: SkillPatch = {
      display_name: editForm.display_name.trim(),
      description: editForm.description.trim(),
      risk_level: editForm.risk_level,
      status: editForm.status,
      labels: [...new Set(editForm.labelsText.split(/[,，]/).map((s) => s.trim()).filter(Boolean))],
    }
    await skillsApi.update(skillId.value, patch)
    ElMessage.success('技能元数据已更新')
    editVisible.value = false
    await skill.reload()
  } catch (e) {
    ElMessage.error(e instanceof ApiError ? e.userMessage : '更新失败')
  } finally {
    editing.value = false
  }
}

// --- 初始化 / 路由切换 ---------------------------------------------------------
const activeTab = ref('versions')

async function loadAll(): Promise<void> {
  bodyCache.clear()
  selectedVersionId.value = ''
  diffOldId.value = ''
  diffNewId.value = ''
  diffOld.value = null
  diffNew.value = null
  depsData.value = null
  await Promise.all([skill.reload(), usage.reload(), loadVersions()])
}

watch(
  skillId,
  (id, old) => {
    if (id && id !== old) void loadAll()
  },
)

void loadAll()
</script>

<template>
  <div class="page">
    <div class="detail-header">
      <el-button data-test="skill-back-btn" @click="back">← 返回列表</el-button>
      <template v-if="skill.data.value">
        <h2 class="detail-title" data-test="skill-detail-title">
          {{ skill.data.value.display_name || skill.data.value.name }}
        </h2>
        <span class="mono detail-slug" data-test="skill-detail-name">{{ skill.data.value.name }}</span>
        <StatusTag :display="skillStatusDisplay(skill.data.value.status)" />
        <StatusTag :display="skillRiskDisplay(skill.data.value.risk_level)" />
        <div class="toolbar-spacer" />
        <el-button v-if="canWrite" type="primary" plain data-test="skill-edit-metadata-btn" @click="openEdit">
          编辑元数据
        </el-button>
      </template>
    </div>
    <p v-if="skill.data.value?.description" class="detail-desc">
      {{ skill.data.value.description }}
    </p>

    <PageState :loading="skill.loading.value" :error="skill.error.value" @retry="loadAll">
      <el-tabs v-model="activeTab">
        <!-- 版本与内容 -->
        <el-tab-pane label="版本与内容" name="versions">
          <div class="section-toolbar">
            <el-button
              v-if="canWrite"
              type="primary"
              data-test="create-version-btn"
              @click="openCreateVersion()"
            >
              新建草稿版本
            </el-button>
            <span class="field-hint">版本不可变：修改内容请基于现有版本新建草稿；发布后不可编辑/删除。</span>
          </div>
          <el-alert
            v-if="versionsError"
            type="error"
            :closable="false"
            show-icon
            class="section-error"
          >
            {{ versionsError }}
            <el-button link type="primary" @click="loadVersions">重试</el-button>
          </el-alert>
          <el-table
            v-loading="versionsLoading"
            :data="versions"
            size="small"
            stripe
            highlight-current-row
            data-test="version-table"
            @row-click="(row) => selectVersion(row as SkillVersionWithBody)"
          >
            <el-table-column label="版本" width="80">
              <template #default="{ row }">
                <span class="mono" :data-test="`version-no-${row.id}`">v{{ row.version }}</span>
              </template>
            </el-table-column>
            <el-table-column label="状态" width="90">
              <template #default="{ row }">
                <StatusTag :display="skillVersionStatusDisplay(row.status)" />
              </template>
            </el-table-column>
            <el-table-column prop="changelog" label="变更说明" min-width="180" show-overflow-tooltip />
            <el-table-column label="文件数" width="80" align="center">
              <template #default="{ row }">{{ row.file_count }}</template>
            </el-table-column>
            <el-table-column label="体积" width="90">
              <template #default="{ row }">{{ formatBytes(row.total_bytes) }}</template>
            </el-table-column>
            <el-table-column label="创建时间" width="160">
              <template #default="{ row }">{{ formatDateTime(row.created_at) }}</template>
            </el-table-column>
            <el-table-column label="发布时间" width="160">
              <template #default="{ row }">{{ formatDateTime(row.published_at) }}</template>
            </el-table-column>
            <el-table-column label="操作" width="200" fixed="right">
              <template #default="{ row }">
                <el-button link type="primary" :data-test="`version-view-${row.id}`" @click.stop="selectVersion(row as SkillVersionWithBody)">
                  查看
                </el-button>
                <template v-if="canWrite">
                  <el-button
                    v-if="row.status === 'draft'"
                    link
                    type="success"
                    :loading="publishingId === row.id"
                    :data-test="`version-publish-${row.id}`"
                    @click.stop="publishVersion(row as SkillVersionWithBody)"
                  >
                    发布
                  </el-button>
                  <el-button link type="primary" :data-test="`version-fork-${row.id}`" @click.stop="openCreateVersion(row as SkillVersionWithBody)">
                    另存草稿
                  </el-button>
                </template>
              </template>
            </el-table-column>
          </el-table>

          <!-- 选中版本内容 -->
          <div v-if="selectedVersion" class="content-panel" data-test="version-content-panel">
            <div class="content-head">
              <strong>v{{ selectedVersion.version }} 内容</strong>
              <StatusTag :display="skillVersionStatusDisplay(selectedVersion.status)" />
              <span class="field-hint mono">manifest {{ selectedVersion.manifest_sha256.slice(0, 16) }}…</span>
              <span v-if="selectedVersion.based_on_version" class="field-hint">
                基于 v{{ selectedVersion.based_on_version }}
              </span>
            </div>
            <el-alert v-if="contentError" type="error" :closable="false" show-icon data-test="content-body-error">
              {{ contentError }}
            </el-alert>
            <div v-loading="contentLoading">
              <div class="file-chips">
                <el-button
                  v-for="(f, i) in contentFiles"
                  :key="f.rel_path"
                  size="small"
                  :type="i === contentFileIdx ? 'primary' : 'default'"
                  :data-test="`file-chip-${i}`"
                  @click="contentFileIdx = i"
                >
                  {{ f.rel_path }}
                </el-button>
              </div>
              <template v-if="currentFile">
                <div class="file-meta field-hint">
                  {{ SKILL_CONTENT_KIND_LABEL[currentFile.content_kind] }} ·
                  {{ formatBytes(currentFile.size_bytes) }} · sha256 {{ currentFile.sha256.slice(0, 16) }}…
                </div>
                <MarkdownView
                  v-if="currentFile.rel_path === 'SKILL.md'"
                  :source="currentFile.body ?? ''"
                  data-test="skill-md-preview"
                />
                <pre v-else class="file-body" data-test="script-body">{{ currentFile.body ?? '' }}</pre>
              </template>
              <el-empty v-else-if="!contentLoading && !contentError" description="该版本无文件" />
            </div>
          </div>
        </el-tab-pane>

        <!-- 版本对比 -->
        <el-tab-pane label="版本对比" name="diff" lazy>
          <div class="section-toolbar">
            <el-select v-model="diffOldId" placeholder="旧版本" style="width: 200px" data-test="diff-old-select">
              <el-option
                v-for="v in versions"
                :key="v.id"
                :label="`v${v.version}（${skillVersionStatusDisplay(v.status).label}）`"
                :value="v.id"
              />
            </el-select>
            <span class="diff-arrow">→</span>
            <el-select v-model="diffNewId" placeholder="新版本" style="width: 200px" data-test="diff-new-select">
              <el-option
                v-for="v in versions"
                :key="v.id"
                :label="`v${v.version}（${skillVersionStatusDisplay(v.status).label}）`"
                :value="v.id"
              />
            </el-select>
            <span class="field-hint">Diff 由前端取两版正文本地计算（契约无版本间 Diff 端点）</span>
          </div>
          <PageState :loading="diffLoading" :error="diffError" @retry="loadDiff">
            <div class="file-chips">
              <el-button
                v-for="(f, i) in diffFiles"
                :key="f.rel_path"
                size="small"
                :type="i === diffFileIdx ? 'primary' : 'default'"
                :data-test="`diff-file-chip-${i}`"
                @click="diffFileIdx = i"
              >
                {{ f.rel_path }}（{{ DIFF_CHANGE_LABEL[f.change] }}）
              </el-button>
            </div>
            <DiffViewer
              v-if="currentDiffFile"
              mode="text"
              :old-text="currentDiffFile.oldBody"
              :new-text="currentDiffFile.newBody"
              data-test="version-diff-viewer"
            />
            <el-empty v-else-if="!diffLoading" description="请选择两个版本进行对比" />
          </PageState>
        </el-tab-pane>

        <!-- 依赖声明 -->
        <el-tab-pane label="依赖声明" name="deps" lazy>
          <div class="section-toolbar">
            <span v-if="selectedVersion">
              当前版本：<strong class="mono">v{{ selectedVersion.version }}</strong>
              <StatusTag :display="skillVersionStatusDisplay(selectedVersion.status)" />
            </span>
            <el-button
              v-if="canWrite && selectedVersion?.status === 'draft'"
              type="primary"
              plain
              data-test="deps-edit-btn"
              @click="openDepsEdit"
            >
              编辑依赖
            </el-button>
            <span v-else-if="selectedVersion" class="field-hint">仅草稿版本可编辑依赖（发布后不可变）</span>
          </div>
          <el-alert
            v-if="depsData?.effective_risk_level === 'privileged'"
            type="error"
            :closable="false"
            show-icon
            class="section-error"
            data-test="deps-privileged-alert"
          >
            依赖传递后有效风险等级为「特权」：挂载该版本需按高风险口径确认。
          </el-alert>
          <PageState
            :loading="depsLoading"
            :error="depsError"
            :empty="!!depsData && (depsData.dependencies?.length ?? 0) === 0"
            empty-text="该版本未声明依赖"
            @retry="loadDeps"
          >
            <el-table :data="depsData?.dependencies ?? []" size="small" stripe data-test="deps-table">
              <el-table-column prop="depends_on_skill_name" label="依赖技能" min-width="150" />
              <el-table-column prop="version_constraint" label="版本约束" width="120">
                <template #default="{ row }">
                  <span class="mono">{{ row.version_constraint }}</span>
                </template>
              </el-table-column>
              <el-table-column label="解析版本" width="100" align="center">
                <template #default="{ row }">{{ formatSkillVersion(row.resolved_version) }}</template>
              </el-table-column>
              <el-table-column label="满足" width="90" align="center">
                <template #default="{ row }">
                  <el-tag :type="row.satisfied ? 'success' : 'danger'" size="small">
                    {{ row.satisfied ? '满足' : '未满足' }}
                  </el-tag>
                </template>
              </el-table-column>
              <el-table-column label="可选" width="70" align="center">
                <template #default="{ row }">{{ row.optional ? '是' : '否' }}</template>
              </el-table-column>
              <el-table-column label="有效风险" width="100">
                <template #default="{ row }">
                  <StatusTag :display="skillRiskDisplay(row.effective_risk_level)" />
                </template>
              </el-table-column>
            </el-table>
          </PageState>
        </el-tab-pane>

        <!-- 引用面（只读；挂载操作在 Profile 编辑器 W2-6） -->
        <el-tab-pane label="引用面" name="usage" lazy>
          <PageState :loading="usage.loading.value" :error="usage.error.value" @retry="usage.reload">
            <div class="usage-counts">
              <div class="usage-count" data-test="usage-profile-count">
                <div class="usage-count-num">{{ usage.data.value?.profile_count ?? 0 }}</div>
                <div class="usage-count-label">Profile 挂载</div>
              </div>
              <div class="usage-count" data-test="usage-config-count">
                <div class="usage-count-num">{{ usage.data.value?.config_version_count ?? 0 }}</div>
                <div class="usage-count-label">配置版本引用</div>
              </div>
              <div class="usage-count" data-test="usage-runtime-count">
                <div class="usage-count-num">{{ usage.data.value?.runtime_count ?? 0 }}</div>
                <div class="usage-count-label">下发 Runtime</div>
              </div>
            </div>

            <h4 class="usage-section-title">挂载该技能的 Profile</h4>
            <el-table
              v-if="(usage.data.value?.profiles?.length ?? 0) > 0"
              :data="usage.data.value?.profiles ?? []"
              size="small"
              stripe
              data-test="usage-profiles-table"
            >
              <el-table-column prop="profile_name" label="Profile" min-width="140" />
              <el-table-column prop="profile_slug" label="slug" min-width="120" />
              <el-table-column label="版本模式" width="130">
                <template #default="{ row }">
                  {{ row.version_mode === 'pinned' ? '固定版本' : '跟随最新发布' }}
                </template>
              </el-table-column>
              <el-table-column label="固定/解析版本" width="130" align="center">
                <template #default="{ row }">
                  {{ formatSkillVersion(row.version_mode === 'pinned' ? row.pinned_version : row.resolved_version) }}
                </template>
              </el-table-column>
              <el-table-column label="启用" width="70" align="center">
                <template #default="{ row }">{{ row.enabled ? '是' : '否' }}</template>
              </el-table-column>
              <el-table-column prop="sort_order" label="优先级" width="80" align="center" />
            </el-table>
            <el-empty v-else description="暂无 Profile 挂载该技能" :image-size="60" />

            <h4 class="usage-section-title">引用该技能的配置版本</h4>
            <el-table
              v-if="(usage.data.value?.config_versions?.length ?? 0) > 0"
              :data="usage.data.value?.config_versions ?? []"
              size="small"
              stripe
              data-test="usage-config-table"
            >
              <el-table-column prop="template_id" label="模板" min-width="140" />
              <el-table-column label="版本号" width="90" align="center">
                <template #default="{ row }">v{{ row.version_no }}</template>
              </el-table-column>
              <el-table-column prop="status" label="状态" width="110" />
              <el-table-column label="解析时间" width="165">
                <template #default="{ row }">{{ formatDateTime(row.resolved_at) }}</template>
              </el-table-column>
            </el-table>
            <el-empty v-else description="暂无配置版本引用" :image-size="60" />

            <h4 class="usage-section-title">下发 Runtime</h4>
            <el-table
              v-if="(usage.data.value?.runtimes?.length ?? 0) > 0"
              :data="usage.data.value?.runtimes ?? []"
              size="small"
              stripe
              data-test="usage-runtimes-table"
            >
              <el-table-column prop="name" label="Runtime" min-width="150" />
              <el-table-column prop="status" label="状态" width="110" />
              <el-table-column label="期望配置版本" min-width="180">
                <template #default="{ row }">
                  <span class="mono">{{ row.desired_version_id ?? '—' }}</span>
                </template>
              </el-table-column>
              <el-table-column label="已应用配置版本" min-width="180">
                <template #default="{ row }">
                  <span class="mono">{{ row.applied_version_id ?? '—' }}</span>
                </template>
              </el-table-column>
            </el-table>
            <el-empty v-else description="暂无下发 Runtime" :image-size="60" />
          </PageState>
        </el-tab-pane>
      </el-tabs>
    </PageState>

    <!-- 新建草稿版本 -->
    <el-dialog
      v-model="cvVisible"
      title="新建草稿版本"
      width="920px"
      top="4vh"
      data-test="create-version-dialog"
    >
      <el-form label-width="96px">
        <el-form-item label="基于版本">
          <el-select
            v-model="cvForm.based_on_version"
            clearable
            placeholder="空白草稿"
            style="width: 260px"
            data-test="cv-based-on"
            @change="onCvBasedOnChange"
          >
            <el-option
              v-for="v in versions"
              :key="v.id"
              :label="`v${v.version}（${skillVersionStatusDisplay(v.status).label}）`"
              :value="v.version"
            />
          </el-select>
          <span class="field-hint" style="margin-left: 10px">选择后预填该版本正文</span>
        </el-form-item>
        <!-- [P2-1] 后端未返回文件内容时显式提示（保留手动编辑兜底，不静默空预填） -->
        <el-alert
          v-if="cvPrefillError"
          type="warning"
          :closable="false"
          show-icon
          class="cv-prefill-alert"
          data-test="cv-prefill-error"
        >
          {{ cvPrefillError }}
        </el-alert>
        <el-form-item label="变更说明">
          <el-input
            v-model="cvForm.changelog"
            v-paste-guard="SKILL_MAX_CHANGELOG_CHARS"
            :maxlength="SKILL_MAX_CHANGELOG_CHARS"
            show-word-limit
            placeholder="本版本改了什么（发布审计可见）"
            data-test="cv-changelog"
          />
        </el-form-item>
        <el-form-item label="SKILL.md" required>
          <div class="md-editor">
            <el-input
              v-model="cvForm.skill_md"
              type="textarea"
              :rows="16"
              placeholder="# 技能名&#10;&#10;## 步骤&#10;1. …"
              class="md-editor-input"
              data-test="cv-skill-md"
            />
            <div class="md-editor-preview">
              <!-- [FIX-FE2-FOLLOWUP MINOR-3] 预览按需开启（默认关闭）+ 开启时 300ms 防抖，
                   治理大正文（80KB+）连续输入时 MarkdownView 同步渲染导致的主线程卡顿 -->
              <div class="md-editor-preview-title">
                <span>实时预览</span>
                <el-switch
                  v-model="cvPreviewOn"
                  size="small"
                  data-test="cv-preview-toggle"
                  @change="onCvPreviewToggle"
                />
              </div>
              <MarkdownView v-if="cvPreviewOn" :source="cvPreviewSource" />
              <div v-else class="field-hint" data-test="cv-preview-off-hint">
                预览默认关闭：大正文实时渲染会卡顿，需要时打开（更新有 300ms 防抖）
              </div>
            </div>
          </div>
          <!-- [FIX-FE2] D5：实时体积计数 + 超限显式报错（不静默裁剪；与后端 256KB/2MB 同口径） -->
          <div class="field-hint" data-test="cv-skill-md-size">
            当前 {{ formatBytes(cvMdBytes) }} / 单文件上限 {{ formatBytes(SKILL_MAX_FILE_BYTES) }}；版本合计
            {{ formatBytes(cvTotalBytes) }} / {{ formatBytes(SKILL_MAX_VERSION_BYTES) }}（服务端复核）
          </div>
          <div v-if="cvSizeError" class="field-error" data-test="cv-size-error">{{ cvSizeError }}</div>
        </el-form-item>
        <el-form-item label="附属脚本">
          <div class="draft-files">
            <div class="field-hint">
              白名单 {{ SKILL_SCRIPT_SUFFIXES.join(' / ') }}；SKILL.md 为保留入口；路径禁止 .. 与绝对路径；
              单文件 ≤256KB、版本合计 ≤2MB、≤64 个文件（SKILL.md 计入）（服务端复核）。
            </div>
            <el-table v-if="cvFiles.length" :data="cvFiles" size="small" data-test="cv-files-table">
              <el-table-column prop="rel_path" label="路径" min-width="200">
                <template #default="{ row }">
                  <span class="mono">{{ row.rel_path }}</span>
                </template>
              </el-table-column>
              <el-table-column label="大小" width="90">
                <template #default="{ row }">
                  {{ !row.body ? (cvPrefillError ? '未返回' : '待补') : formatBytes(row.body.length) }}
                </template>
              </el-table-column>
              <el-table-column label="操作" width="130">
                <template #default="{ $index }">
                  <el-button link type="primary" :data-test="`cv-file-edit-${$index}`" @click="openFileEditor($index)">
                    编辑
                  </el-button>
                  <el-button link type="danger" :data-test="`cv-file-delete-${$index}`" @click="removeDraftFile($index)">
                    移除
                  </el-button>
                </template>
              </el-table-column>
            </el-table>
            <el-button size="small" data-test="cv-add-file" @click="openFileEditor(-1)">添加脚本文件</el-button>
            <div v-if="cvFileError" class="field-error">{{ cvFileError }}</div>
            <!-- [MINOR-2] 空 body 附属文件显式拦截提示（补全或移除后方可提交） -->
            <div v-if="cvEmptyBodyFiles.length" class="field-error" data-test="cv-files-body-error">
              附属文件内容为空：{{ cvEmptyBodyFiles.join('、') }} —— 请「编辑」补全内容或「移除」该行后再提交（服务端拒绝空内容文件，不会静默丢弃）
            </div>
          </div>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="cvVisible = false">取消</el-button>
        <el-button
          type="primary"
          :loading="cvSubmitting"
          :disabled="!cvValid"
          data-test="cv-submit"
          @click="submitCreateVersion"
        >
          创建草稿
        </el-button>
      </template>
    </el-dialog>

    <!-- 脚本文件编辑 -->
    <el-dialog v-model="feVisible" :title="feIndex >= 0 ? '编辑脚本文件' : '添加脚本文件'" width="700px" data-test="file-editor-dialog">
      <el-form label-width="96px">
        <el-form-item label="相对路径" required>
          <el-input v-model="feForm.rel_path" placeholder="scripts/triage.py" data-test="fe-rel-path" />
          <div v-if="fePathError" class="field-error">{{ fePathError }}</div>
        </el-form-item>
        <el-form-item label="正文">
          <el-input v-model="feForm.body" type="textarea" :rows="12" class="mono-input" data-test="fe-body" />
          <!-- [FIX-FE2] D5：实时体积计数 + 超限显式报错（单文件 ≤256KB，与后端同口径） -->
          <div class="field-hint" data-test="fe-body-size">
            当前 {{ formatBytes(feBytes) }} / 单文件上限 {{ formatBytes(SKILL_MAX_FILE_BYTES) }}（服务端复核）
          </div>
          <div v-if="feSizeError" class="field-error" data-test="fe-size-error">{{ feSizeError }}</div>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="feVisible = false">取消</el-button>
        <el-button type="primary" data-test="fe-submit" @click="saveFileEditor">保存</el-button>
      </template>
    </el-dialog>

    <!-- 依赖编辑（草稿） -->
    <el-dialog v-model="deVisible" title="编辑依赖声明" width="720px" data-test="deps-edit-dialog">
      <div class="field-hint" style="margin-bottom: 10px">
        全量替换：提交后以本列表为准。服务端复核自依赖/环/约束格式/目标存在性；可选依赖不传递风险。
      </div>
      <div v-for="(row, i) in deRows" :key="i" class="dep-row">
        <el-select
          v-model="row.depends_on_skill_id"
          placeholder="选择技能"
          filterable
          style="width: 220px"
          :data-test="`dep-skill-${i}`"
        >
          <el-option v-for="s in allSkills" :key="s.id" :label="s.name" :value="s.id" />
        </el-select>
        <el-input
          v-model="row.version_constraint"
          placeholder=">=:1 / =:2"
          style="width: 130px"
          :data-test="`dep-constraint-${i}`"
        />
        <el-switch v-model="row.optional" active-text="可选" :data-test="`dep-optional-${i}`" />
        <el-button link type="danger" :data-test="`dep-remove-${i}`" @click="removeDepRow(i)">移除</el-button>
      </div>
      <el-button size="small" data-test="dep-add-row" @click="addDepRow">添加依赖</el-button>
      <template #footer>
        <el-button @click="deVisible = false">取消</el-button>
        <el-button type="primary" :loading="deSubmitting" :disabled="!deValid" data-test="deps-submit" @click="submitDepsEdit">
          保存依赖
        </el-button>
      </template>
    </el-dialog>

    <!-- 元数据编辑 -->
    <el-dialog v-model="editVisible" title="编辑技能元数据" width="560px" data-test="skill-edit-dialog">
      <el-form label-width="96px">
        <el-form-item label="slug">
          <el-input :model-value="skill.data.value?.name" disabled />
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
  </div>
</template>

<style scoped lang="scss">
.detail-header {
  display: flex;
  align-items: center;
  gap: 12px;
  margin-bottom: 8px;
  flex-wrap: wrap;
}
.detail-title {
  margin: 0;
  font-size: 20px;
}
.detail-slug {
  color: var(--fa-text-secondary);
}
.detail-desc {
  color: var(--fa-text-secondary);
  margin: 0 0 12px;
}
.toolbar-spacer {
  flex: 1;
}
.section-toolbar {
  display: flex;
  align-items: center;
  gap: 12px;
  margin-bottom: 12px;
  flex-wrap: wrap;
}
.section-error {
  margin-bottom: 12px;
}
.field-hint {
  color: var(--fa-text-secondary);
  font-size: 12px;
  line-height: 1.5;
}
.field-error {
  color: var(--el-color-danger);
  font-size: 12px;
  line-height: 1.5;
}
.cv-prefill-alert {
  margin-bottom: 14px;
}
.mono {
  font-family: var(--fa-font-mono, monospace);
}
.content-panel {
  margin-top: 16px;
  border: 1px solid var(--fa-border);
  border-radius: 8px;
  padding: 14px;
}
.content-head {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-bottom: 10px;
  flex-wrap: wrap;
}
.file-chips {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
  margin-bottom: 10px;
}
.file-meta {
  margin-bottom: 8px;
}
.file-body {
  background: #f8fafc;
  border: 1px solid var(--fa-border);
  border-radius: 6px;
  padding: 12px;
  overflow: auto;
  max-height: 480px;
  font-size: 13px;
  line-height: 1.6;
  white-space: pre-wrap;
  word-break: break-word;
}
.diff-arrow {
  font-size: 16px;
  color: var(--fa-text-secondary);
}
.md-editor {
  display: flex;
  gap: 12px;
  width: 100%;
}
.md-editor-input {
  flex: 1;
  :deep(textarea) {
    font-family: var(--fa-font-mono, monospace);
    font-size: 13px;
  }
}
.md-editor-preview {
  flex: 1;
  border: 1px solid var(--fa-border);
  border-radius: 6px;
  padding: 10px;
  max-height: 420px;
  overflow: auto;
  background: #fff;
}
.md-editor-preview-title {
  font-size: 12px;
  color: var(--fa-text-secondary);
  margin-bottom: 6px;
  display: flex;
  align-items: center;
  justify-content: space-between;
}
.draft-files {
  width: 100%;
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.dep-row {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-bottom: 10px;
}
.usage-counts {
  display: flex;
  gap: 16px;
  margin-bottom: 16px;
}
.usage-count {
  border: 1px solid var(--fa-border);
  border-radius: 8px;
  padding: 12px 20px;
  text-align: center;
  min-width: 120px;
}
.usage-count-num {
  font-size: 24px;
  font-weight: 700;
}
.usage-count-label {
  font-size: 12px;
  color: var(--fa-text-secondary);
}
.usage-section-title {
  margin: 18px 0 10px;
}
.mono-input {
  :deep(textarea) {
    font-family: var(--fa-font-mono, monospace);
    font-size: 13px;
  }
}
</style>
