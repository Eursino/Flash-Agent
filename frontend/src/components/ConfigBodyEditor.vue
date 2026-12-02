<script setup lang="ts">
/** DEF-017：配置 body 引导编辑器（模板创建/编辑 + 版本创建/编辑共用）。
 *
 * - schema 说明面板：键含义 + 示例片段 + 一键插入示例（与 shared/protocols/config_schema.py 同源）。
 * - 从资源插入：Provider 预设 → provider 段（base_url/model/vendor/api_key_ref/options）；
 *   Profile → 插入 body.profile 引用（t_e8b3677c 契约放开）：发布时 Console 内联已发布
 *   SOUL/AGENTS/Skills 至 body.profile（manifest 记 kind/path/version/sha256），随配置
 *   下发生效于对话 system_prompt，可随配置版本回滚；内联内容发布期自动生成，不手写。
 * - channels 规则明示：按 Runtime 归属自动下发（effective_config_detail），手填不生效。
 * - t_70312917：内嵌 VisionRouteEditor —— provider.vision 能力声明 + body.providers 双模型组合
 *   结构化编辑，实时路由预览与运行期 resolve_vision_route 同源（纯文本模型明示不支持图片输入）。
 * - 校验错误内联展示：utils/configSchema.validateConfigBody（golden 实证逐字镜像后端）。
 */
import { computed, onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { providersApi } from '@/api/modules/providers'
import { profilesApi } from '@/api/modules/profiles'
import { validateConfigBody, CONFIG_BODY_GUIDE } from '@/utils/configSchema'
import { copyText } from '@/utils/clipboard'
import VisionRouteEditor from '@/components/VisionRouteEditor.vue'
import HttpToolEditor from '@/components/HttpToolEditor.vue'
import LocalExecEditor from '@/components/LocalExecEditor.vue'
import type { Profile, ProviderPreset } from '@/api/types'

const props = withDefaults(defineProps<{ modelValue: string; rows?: number }>(), { rows: 14 })
const emit = defineEmits<{ (e: 'update:modelValue', value: string): void }>()

const json = computed({
  get: () => props.modelValue,
  set: (v: string) => emit('update:modelValue', v),
})

// --- 解析 + 内联校验 ----------------------------------------------------------
const parsed = computed<{ ok: boolean; body: Record<string, unknown>; error: string | null }>(() => {
  if (!props.modelValue.trim()) return { ok: true, body: {}, error: null }
  try {
    const v = JSON.parse(props.modelValue) as unknown
    if (typeof v !== 'object' || v === null || Array.isArray(v))
      return { ok: false, body: {}, error: 'body 必须是 JSON 对象' }
    return { ok: true, body: v as Record<string, unknown>, error: null }
  } catch (e) {
    return { ok: false, body: {}, error: `JSON 解析失败：${e instanceof Error ? e.message : String(e)}` }
  }
})
const schemaErrors = computed<string[]>(() =>
  parsed.value.ok ? validateConfigBody(parsed.value.body, true).errors : [],
)

/** 合并顶层段到当前 JSON（解析失败时拒绝插入并提示） */
function mergeSection(section: Record<string, unknown>): boolean {
  if (!parsed.value.ok) {
    ElMessage.warning('当前 JSON 无法解析，请先修正后再插入')
    return false
  }
  json.value = JSON.stringify({ ...parsed.value.body, ...section }, null, 2)
  return true
}

// --- schema 说明 + 示例 -------------------------------------------------------
/** R6-FE-2 MINOR-1：SCHEMA_HELP 由 CONFIG_BODY_GUIDE 派生（单一数据源，消除双份文案漂移）。
 * 引导 example 是 JSON 片段字符串（'"runner": {…}'），包 {} 解析为可插入段；
 * vision 片段挂到 provider 段下并附端点占位示例（insertExample 会与既有 provider 合并）。 */
const GUIDE_EDITOR_KEYS = ['runner', 'provider', 'profile', 'provider.vision', 'providers', 'tools', 'tools.http_request']

function guideExampleToSection(fragment: string): Record<string, unknown> {
  return JSON.parse(`{${fragment}}`) as Record<string, unknown>
}

const SCHEMA_HELP = GUIDE_EDITOR_KEYS.flatMap((key) => {
  const doc = CONFIG_BODY_GUIDE.find((g) => g.key === key)
  if (!doc) return []
  let example = guideExampleToSection(doc.example)
  if (key === 'provider.vision') {
    example = { provider: { base_url: 'http://mock-llm:8090/v1', model: 'mock-small', ...example } }
  }
  if (key === 'tools.http_request') {
    // 片段是 '"http_request": {…}'，包 {} 后为 { http_request }；挂到 tools 段下
    example = { tools: example }
  }
  return [{ key, title: `${key} —— ${doc.label}`, desc: doc.desc, example }]
})

function insertExample(example: Record<string, unknown>): void {
  // vision 示例：并入既有 provider 段（保留 api_key_ref/temperature 等），不整段覆盖
  const incomingProvider = example.provider as Record<string, unknown> | undefined
  if (incomingProvider?.vision && parsed.value.ok) {
    const existing = (parsed.value.body.provider ?? {}) as Record<string, unknown>
    if (mergeSection({ ...example, provider: { ...existing, ...incomingProvider } }))
      ElMessage.success('示例段已插入，可按需修改')
    return
  }
  // t_59fa6533（v1.2 F2）：http_request 示例并入既有 tools 段（保留 allowed/denied/local_exec 等）
  const incomingTools = example.tools as Record<string, unknown> | undefined
  if (incomingTools?.http_request && parsed.value.ok) {
    const existing = (parsed.value.body.tools ?? {}) as Record<string, unknown>
    if (mergeSection({ ...example, tools: { ...existing, ...incomingTools } }))
      ElMessage.success('示例段已插入，可按需修改')
    return
  }
  if (mergeSection(example)) ElMessage.success('示例段已插入，可按需修改')
}

/** vision 结构化编辑器写回：provider 段合并 + providers 整段替换 */
function onVisionPatch(section: Record<string, unknown>): void {
  mergeSection(section)
}

/** t_59fa6533（v1.2 F2）：HTTP 工具编辑器写回：tools 段合并 http_request（保留其余键） */
function onHttpToolPatch(section: Record<string, unknown>): void {
  mergeSection(section)
}

/** t_8f643fc8（v1.3.5）：local_exec 免审批开关写回：tools 段合并 local_exec（保留其余键） */
function onLocalExecPatch(section: Record<string, unknown>): void {
  mergeSection(section)
}

// --- 从资源插入：Provider 预设 -------------------------------------------------
const presets = ref<ProviderPreset[]>([])
const presetId = ref('')
const presetsLoading = ref(false)
const VENDOR_ENUM = ['llama_cpp', 'vllm', 'strata', 'deepseek', 'openai_compatible', 'generic']
const OPTION_KEYS = ['temperature', 'max_tokens', 'reasoning_effort', 'context_window', 'stream', 'extra_params'] as const

async function loadResources(): Promise<void> {
  presetsLoading.value = true
  try {
    presets.value = (await providersApi.list({ page_size: 100 })).items
  } catch { presets.value = [] }
  try {
    profiles.value = (await profilesApi.list({ page_size: 100 })).items
  } catch { profiles.value = [] }
  presetsLoading.value = false
}

function insertProvider(): void {
  const p = presets.value.find((x) => x.id === presetId.value)
  if (!p) { ElMessage.warning('请先选择 Provider 预设'); return }
  const section: Record<string, unknown> = { base_url: p.base_url, model: p.model_id }
  if (VENDOR_ENUM.includes(p.vendor)) section.vendor = p.vendor
  if (p.secret_ref_id) section.api_key_ref = p.secret_ref_id
  const opts = (p.options ?? {}) as Record<string, unknown>
  for (const k of OPTION_KEYS) if (opts[k] !== undefined) section[k] = opts[k]
  if (mergeSection({ provider: section }))
    ElMessage.success(`已插入 Provider「${p.name}」的 provider 段${p.secret_ref_id ? '（含密钥引用）' : '（未配置密钥引用）'}`)
}

// --- 从资源插入：Profile 引用（发布期内联生效，t_e8b3677c） ---------------------
const profiles = ref<Profile[]>([])
const profileId = ref('')
const selectedProfile = computed(() => profiles.value.find((p) => p.id === profileId.value) ?? null)

function insertProfileRef(): void {
  const p = selectedProfile.value
  if (!p) { ElMessage.warning('请先选择 Profile'); return }
  if (mergeSection({ profile: { profile_id: p.id } }))
    ElMessage.success(`已插入 Profile「${p.name}」引用（body.profile.profile_id）；发布时内联已发布 SOUL/AGENTS/Skills，生效于对话`)
}

async function copyProfileRef(): Promise<void> {
  if (!selectedProfile.value) return
  // [FIX-FE2] D6：非安全上下文回退 execCommand（HTTP IP 部署可复制）
  if (await copyText(selectedProfile.value.id)) {
    ElMessage.success(`profile_id 已复制：${selectedProfile.value.id}（在测试运行/Profile 编辑器中引用）`)
  } else {
    ElMessage.info(`profile_id：${selectedProfile.value.id}（请手动复制）`)
  }
}

onMounted(() => { void loadResources() })
</script>

<template>
  <div class="config-body-editor">
    <el-alert
      type="info"
      :closable="false"
      title="body 顶层仅允许 schema_version / runner / provider / providers / profile / tools / channels 七个键（additionalProperties:false）；schema_version 固定 「1.0」，runner 为必填段。preset_ref / profile_ref / context_budget / container 等旧键不是合法配置，后端会拒绝。providers 为双模型组合的具名 Provider 列表，provider.vision 声明视觉能力（见下方编辑器）；tools.http_request 为 v1.2 F2 Agent HTTP 工具（默认关闭，见下方编辑器）。"
      style="margin-bottom: 8px"
    />
    <el-alert
      type="warning"
      :closable="false"
      title="channels 无需手填：生效配置按 Runtime 归属自动下发已登记渠道（effective_config_detail）；未登记渠道时 channels 键会被剔除，手填内容不生效。请到「渠道管理」登记渠道并绑定 Runtime。"
      style="margin-bottom: 8px"
    />

    <el-collapse style="margin-bottom: 8px">
      <el-collapse-item title="body schema 说明与示例片段（点击展开，可一键插入）" name="help">
        <div v-for="h in SCHEMA_HELP" :key="h.key" class="schema-help-item">
          <div class="schema-help-title">{{ h.title }}</div>
          <p class="fa-muted schema-help-desc">{{ h.desc }}</p>
          <pre class="fa-mono schema-help-example">{{ JSON.stringify(h.example, null, 2) }}</pre>
          <el-button size="small" @click="insertExample(h.example as Record<string, unknown>)">插入此示例段</el-button>
        </div>
      </el-collapse-item>
      <el-collapse-item title="从资源插入（Provider 预设 / Profile 引用）" name="resources">
        <div v-loading="presetsLoading">
          <el-form label-width="110px">
            <el-form-item label="Provider 预设">
              <el-select v-model="presetId" filterable clearable placeholder="选择预设 → 插入 provider 段" style="width: 320px">
                <el-option v-for="p in presets" :key="p.id" :label="`${p.name}（${p.model_id}）`" :value="p.id" />
              </el-select>
              <el-button type="primary" plain style="margin-left: 8px" :disabled="!presetId" @click="insertProvider">插入 provider 段</el-button>
            </el-form-item>
            <el-form-item label="Profile 引用">
              <el-select v-model="profileId" filterable clearable placeholder="选择 Profile（SOUL/AGENTS/Skills）" style="width: 320px">
                <el-option v-for="p in profiles" :key="p.id" :label="`${p.name}（${p.slug}）`" :value="p.id" />
              </el-select>
              <el-button type="primary" plain style="margin-left: 8px" :disabled="!profileId" @click="insertProfileRef">插入 profile 引用</el-button>
            </el-form-item>
          </el-form>
          <el-alert
            v-if="selectedProfile"
            type="info"
            :closable="false"
            style="margin-top: 4px"
          >
            <template #title>
              Profile「{{ selectedProfile.name }}」发布时由 Console 内联已发布 SOUL/AGENTS/Skills 至配置 body.profile（manifest 记 kind/path/version/sha256），随配置下发生效于对话 system_prompt；回滚配置版本即回滚 Profile。
              点「插入 profile 引用」写入 { profile: { profile_id } }；内联内容发布时自动生成，无需手写。
            </template>
            <div style="margin-top: 6px">
              <el-tag class="fa-mono">{{ selectedProfile.id }}</el-tag>
              <el-button size="small" style="margin-left: 8px" @click="copyProfileRef">复制 profile_id</el-button>
              <router-link to="/profiles" style="margin-left: 8px">
                <el-button size="small" type="primary" link>去 Profile 编辑器</el-button>
              </router-link>
            </div>
          </el-alert>
        </div>
      </el-collapse-item>
    </el-collapse>

    <el-input v-model="json" type="textarea" :rows="rows" class="fa-mono" spellcheck="false" />
    <VisionRouteEditor :body="parsed.ok ? parsed.body : null" @patch="onVisionPatch" />
    <HttpToolEditor :body="parsed.ok ? parsed.body : null" @patch="onHttpToolPatch" />
    <LocalExecEditor :body="parsed.ok ? parsed.body : null" @patch="onLocalExecPatch" />
    <el-alert
      v-if="parsed.error"
      type="error"
      :title="parsed.error"
      :closable="false"
      style="margin-top: 8px"
    />
    <template v-else-if="schemaErrors.length">
      <el-alert
        type="error"
        :title="`schema 校验：${schemaErrors.length} 个错误（与后端 validate 同源，发布前必须修正）`"
        :closable="false"
        style="margin-top: 8px"
      />
      <ul class="schema-error-list">
        <li v-for="(e, i) in schemaErrors" :key="i" class="fa-mono">{{ e }}</li>
      </ul>
    </template>
    <el-alert
      v-else
      type="success"
      title="schema 校验通过（partial 模式；后端 :validate 为最终裁定）"
      :closable="false"
      style="margin-top: 8px"
    />
  </div>
</template>

<style scoped lang="scss">
.schema-help-item {
  padding: 8px 0;
  border-bottom: 1px dashed var(--el-border-color-lighter);

  &:last-child { border-bottom: none; }
}
.schema-help-title { font-weight: 600; margin-bottom: 4px; }
.schema-help-desc { margin: 0 0 6px; font-size: 12px; line-height: 1.6; }
.schema-help-example {
  background: var(--el-fill-color-light);
  border-radius: 4px;
  padding: 8px;
  font-size: 12px;
  margin: 0 0 6px;
  overflow-x: auto;
}
.schema-error-list {
  margin: 6px 0 0;
  padding-left: 20px;
  color: var(--el-color-danger);
  font-size: 12px;
  line-height: 1.8;
}
</style>
