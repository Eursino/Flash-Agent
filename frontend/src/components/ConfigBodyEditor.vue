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
import { validateConfigBody } from '@/utils/configSchema'
import VisionRouteEditor from '@/components/VisionRouteEditor.vue'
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
const SCHEMA_HELP = [
  {
    key: 'runner',
    title: 'runner —— 运行策略（必填段）',
    desc: 'mode: direct|fast_tool|complex；engine: flash|native；max_model_calls 1~64；max_tool_rounds 0~16；max_recovery_calls 0~8；timeout_seconds 1~600；finalize_on_exhaustion 布尔。',
    example: { runner: { mode: 'fast_tool', max_model_calls: 8, max_tool_rounds: 4, timeout_seconds: 120 } },
  },
  {
    key: 'provider',
    title: 'provider —— 模型服务',
    desc: 'base_url（必填，非空 URI）与 model（必填，1~200）成对出现；api_key_ref 引用密钥（≤128）；temperature 0~2；max_tokens 1~32768；reasoning_effort: none|low|medium|high；vendor: llama_cpp|vllm|strata|openai_compatible|generic；context_window 1024~1048576。',
    example: { provider: { base_url: 'http://mock-llm:8090/v1', model: 'mock-small', temperature: 0.2, max_tokens: 2048 } },
  },
  {
    key: 'profile',
    title: 'profile —— Profile 绑定（发布期内联生效）',
    desc: '可选。引用形态 { "profile_id": "prof-xxx" } 或 { "slug": "finance" }：发布时 Console 内联该 Profile 已发布的 SOUL/AGENTS/Skills 至 body.profile（manifest 记 kind/path/version/sha256），随配置下发生效于对话 system_prompt，可回滚。内联形态由发布自动生成，不接受手写；未发布制品/超 65536 字符会被拒绝。',
    example: { profile: { profile_id: 'prof-xxx' } },
  },
  {
    key: 'vision',
    title: 'provider.vision —— 视觉能力声明（图片输入）',
    desc: 'enabled bool（默认 false=不支持图片输入，附件仅落盘、回复如实说明未解析）；max_images 1~10（默认 4）；max_bytes 1024~20971520（默认 10MiB，单张上限）；provider 绑定下方 providers 具名视觉 provider，或 base_url+model 内联端点（二选一，运行期 fail-closed）；api_key_ref 密钥引用（非明文）。三模式：disabled/native（主模型多模态）/delegated（看图走视觉模型、对话走主模型）。可用下方结构化编辑器填写。',
    example: { provider: { base_url: 'http://mock-llm:8090/v1', model: 'mock-small', vision: { enabled: true, max_images: 4, max_bytes: 10485760, provider: 'vl' } } },
  },
  {
    key: 'providers',
    title: 'providers —— 具名 Provider 列表（双模型组合）',
    desc: '数组 ≤8 项，双 provider 组合的绑定目标。每项必填 name（1~128）/base_url/model（1~200）；可选 label/vendor/api_key_ref（密钥引用，明文永不进配置体）。provider.vision.provider 按 name 绑定这里的视觉 provider；绑定缺失运行期 fail-closed 按不支持图片处理。',
    example: { providers: [{ name: 'vl', label: '视觉模型', base_url: 'http://vl:8001/v1', model: 'qwen-vl-max', api_key_ref: 'sec-xxx' }] },
  },
  {
    key: 'tools',
    title: 'tools —— 工具白/黑名单',
    desc: 'allowed / denied 各 ≤64 项（工具名 1~128）；max_tools_per_request 0~32。',
    example: { tools: { allowed: ['query_ticket'], denied: [], max_tools_per_request: 16 } },
  },
] as const

function insertExample(example: Record<string, unknown>): void {
  // vision 示例：并入既有 provider 段（保留 api_key_ref/temperature 等），不整段覆盖
  const incomingProvider = example.provider as Record<string, unknown> | undefined
  if (incomingProvider?.vision && parsed.value.ok) {
    const existing = (parsed.value.body.provider ?? {}) as Record<string, unknown>
    if (mergeSection({ ...example, provider: { ...existing, ...incomingProvider } }))
      ElMessage.success('示例段已插入，可按需修改')
    return
  }
  if (mergeSection(example)) ElMessage.success('示例段已插入，可按需修改')
}

/** vision 结构化编辑器写回：provider 段合并 + providers 整段替换 */
function onVisionPatch(section: Record<string, unknown>): void {
  mergeSection(section)
}

// --- 从资源插入：Provider 预设 -------------------------------------------------
const presets = ref<ProviderPreset[]>([])
const presetId = ref('')
const presetsLoading = ref(false)
const VENDOR_ENUM = ['llama_cpp', 'vllm', 'strata', 'openai_compatible', 'generic']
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
  try {
    await navigator.clipboard.writeText(selectedProfile.value.id)
    ElMessage.success(`profile_id 已复制：${selectedProfile.value.id}（在测试运行/Profile 编辑器中引用）`)
  } catch {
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
      title="body 顶层仅允许 schema_version / runner / provider / providers / profile / tools / channels 七个键（additionalProperties:false）；schema_version 固定 「1.0」，runner 为必填段。preset_ref / profile_ref / context_budget / container 等旧键不是合法配置，后端会拒绝。providers 为双模型组合的具名 Provider 列表，provider.vision 声明视觉能力（见下方编辑器）。"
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
