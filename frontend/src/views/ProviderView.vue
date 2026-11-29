<script setup lang="ts">
/** UI-07 Provider 管理：列表 / 新建 / 编辑（CFG-003，§6.4 校验）
 * 契约对齐（B-05/M-04/M-10）：
 * - ProviderPresetOut 无 etag/health/secret_name：PATCH 不带 If-Match；
 *   鉴权态由 secret_configured 推导；健康状态依赖 :test-connection（后端缺口 M-10），列移除。
 * - options/capabilities 为自由 dict：读取经 num/str 安全取值 + 默认值兜底。
 * - CR-003（PV-005）：模型发现走 discover-models —— 表单「连接并加载模型列表」+
 *   model_id 下拉选择（allow-create 手输兜底）+ 加载中/失败/空列表状态明示；
 *   列表「测试」按钮以 preset_id 模式做连接验证（承接原 M-10 缺口）。
 * - URL placeholder 含 `//`：vue-tsc 3.3.14 模板静态属性 codegen 缺陷
 *   （vuejs/language-tools#6322），移入 script 常量经 :placeholder 绑定规避。
 */
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { ApiError } from '@/api/client'
import { providersApi } from '@/api/modules/providers'
import { secretsApi } from '@/api/modules/secrets'
import { useAsyncData, errorMessage } from '@/composables/useAsyncData'
import { useAuthStore } from '@/stores/auth'
import { formatDateTime } from '@/utils/format'
import { LIMITS, num, str, validateProviderForm, validateContextWindow, validateMaxTokens } from '@/utils/validation'
import {
  parseTokenLimit,
  coerceTokenLimit,
  contextWindowTokensRange,
  maxTokensRange,
} from '@/utils/configSchema'
import PageState from '@/components/PageState.vue'
import type {
  DiscoveredModel,
  Page,
  ProviderDiscoverModelsInput,
  ProviderKind,
  ProviderPreset,
  ProviderPresetInput,
  ReasoningEffort,
  SecretMeta,
} from '@/api/types'

const auth = useAuthStore()
const canEdit = auth.hasPermission('configs:write')

const list = useAsyncData<Page<ProviderPreset>>(
  () => providersApi.list({ page: page.value, page_size: pageSize.value }),
  (p) => p.items.length === 0,
)
const page = ref(1)
const pageSize = ref(20)
const keyword = ref('')
/** PageQuery 无 keyword 参数：当前页内按名称/模型/Base URL 过滤 */
const filteredItems = computed(() => {
  const items = list.data.value?.items ?? []
  const kw = keyword.value.trim().toLowerCase()
  if (!kw) return items
  return items.filter((p) => [p.name, p.model_id, p.base_url].some((s) => s.toLowerCase().includes(kw)))
})
const secrets = ref<SecretMeta[]>([])

onMounted(async () => {
  await list.reload()
  try {
    secrets.value = await secretsApi.listAll()
  } catch {
    secrets.value = []
  }
})

async function search(): Promise<void> {
  page.value = 1
  await list.reload()
}

/** 自由 dict 安全取值：非法/缺失回退默认值（0 为合法数值，不能用 || 兜底） */
function optNum(v: unknown, d: number): number {
  const n = num(v)
  return Number.isNaN(n) ? d : n
}
/** v1.2.1：token 字段回显 —— int → 十进制文本；历史行的单位字符串原样保留（保存时归一） */
function optTokenText(v: unknown, d: number): string {
  if (typeof v === 'number' && Number.isFinite(v)) return String(v)
  if (typeof v === 'string' && v.trim()) return v
  return String(d)
}
function optBool(v: unknown, d: boolean): boolean {
  return typeof v === 'boolean' ? v : d
}
function optEffort(v: unknown): 'none' | ReasoningEffort {
  const s = str(v)
  return s === 'low' || s === 'medium' || s === 'high' ? s : 'none'
}

// --- 表单 -------------------------------------------------------------------
const dialogVisible = ref(false)
const editing = ref<ProviderPreset | null>(null)
const saving = ref(false)
const formErrors = ref<Record<string, string>>({})
const form = reactive({
  name: '',
  base_url: '',
  model_id: '',
  provider_kind: 'openai_compatible' as ProviderKind,
  secret_ref_id: '',
  // v1.2.1：token 字段为文本输入（接受整数或 K/M 单位字符串），提交前客户端归一为 int
  context_window_tokens: '32768',
  timeout_ms: 120000,
  max_tokens: '4096',
  temperature: 0.7,
  stream: true,
  enable_thinking: false,
  reasoning_effort: 'none' as 'none' | ReasoningEffort,
  extra_params: '',
})
/** vuejs/language-tools#6322 规避：URL 不入模板静态属性 */
const PROVIDER_BASE_URL_PLACEHOLDER = 'https://…/v1（开发期使用 Mock 端点）'

// v1.2.1：上限提示读契约 maximum（默认 393216/1048576，与后端 env 口径同源，每次现取）
const contextWindowHint = computed(() => {
  const [min, max] = contextWindowTokensRange()
  return `${min.toLocaleString()} ~ ${max.toLocaleString()} tokens`
})
const maxTokensHint = computed(() => {
  const [min, max] = maxTokensRange()
  return `${min.toLocaleString()} ~ ${max.toLocaleString()}`
})

// v1.2.1 即时校验：非法单位/超上限在输入时即给中文提示（文案与后端同源），不必等保存
// t_0d08403f MINOR-4：空值也给提示（「不能为空」，由 validateContextWindow/validateMaxTokens
// 调用侧区分）——不再 `v.trim() ? … : null` 静默放过空输入。
watch(() => form.context_window_tokens, (v) => {
  if (!dialogVisible.value) return
  const err = validateContextWindow(v)
  formErrors.value = { ...formErrors.value, context_window_tokens: err ?? '' }
})
watch(() => form.max_tokens, (v) => {
  if (!dialogVisible.value) return
  const err = validateMaxTokens(v)
  formErrors.value = { ...formErrors.value, max_tokens: err ?? '' }
})

function openCreate(): void {
  editing.value = null
  Object.assign(form, {
    name: '', base_url: '', model_id: '', provider_kind: 'openai_compatible', secret_ref_id: '',
    context_window_tokens: '32768', timeout_ms: 120000, max_tokens: '4096', temperature: 0.7,
    stream: true, enable_thinking: false, reasoning_effort: 'none', extra_params: '',
  })
  formErrors.value = {}
  resetDiscovery()
  dialogVisible.value = true
}

function openEdit(row: ProviderPreset): void {
  editing.value = row
  const o = row.options
  const ep = o.extra_params
  Object.assign(form, {
    name: row.name,
    base_url: row.base_url,
    model_id: row.model_id,
    provider_kind: row.provider_kind === 'custom_adapter' ? 'custom_adapter' : 'openai_compatible',
    secret_ref_id: row.secret_ref_id ?? '',
    context_window_tokens: optTokenText(o.context_window_tokens, 32768),
    timeout_ms: optNum(o.timeout_ms, 120000),
    max_tokens: optTokenText(o.max_tokens, 4096),
    temperature: optNum(o.temperature, 0.7),
    stream: optBool(o.stream, true),
    enable_thinking: optBool(o.enable_thinking, false),
    reasoning_effort: optEffort(o.reasoning_effort),
    extra_params: ep !== null && typeof ep === 'object' && !Array.isArray(ep) && Object.keys(ep).length > 0
      ? JSON.stringify(ep, null, 2)
      : '',
  })
  formErrors.value = {}
  resetDiscovery()
  dialogVisible.value = true
}

// --- CR-003 模型发现（PV-005） -------------------------------------------------
/** idle=未连接 loading=连接中 success=已加载 empty=上游空列表 error=失败（原因明示） */
type DiscoverStatus = 'idle' | 'loading' | 'success' | 'empty' | 'error'
const discovering = ref(false)
const discoverStatus = ref<DiscoverStatus>('idle')
const discoveredModels = ref<DiscoveredModel[]>([])
const discoverError = ref('')
const discoverInfo = ref('')
let discoverSeq = 0

const AUTH_MODE_LABEL: Record<string, string> = {
  none: '无密钥', inline: '内联密钥', secret_ref: 'Secret 引用', preset_secret_ref: '预设 Secret 引用',
}

function resetDiscovery(): void {
  discoverSeq += 1 // 作废在途响应：目标变化/关闭弹窗后旧结果不得覆盖
  discovering.value = false
  discoverStatus.value = 'idle'
  discoveredModels.value = []
  discoverError.value = ''
  discoverInfo.value = ''
}

// BaseURL / Secret 变化即重置发现状态，避免展示旧目标的模型列表
watch(() => [form.base_url, form.secret_ref_id], resetDiscovery)
watch(dialogVisible, (visible) => { if (!visible) resetDiscovery() })

/** 错误原因明示：错误码 + 后端分类文案（禁止「连接失败」一句糊过去） */
function discoverErrorText(e: unknown): string {
  if (e instanceof ApiError) return `[${e.code}] ${e.message}`
  return errorMessage(e)
}

async function loadModels(): Promise<void> {
  const baseUrl = form.base_url.trim()
  if (!baseUrl || discovering.value) return
  const seq = ++discoverSeq
  discovering.value = true
  discoverStatus.value = 'loading'
  discoverError.value = ''
  discoverInfo.value = ''
  discoveredModels.value = []
  // 模式选择：编辑已存预设且 BaseURL/Secret 未变 → preset_id（复用已存密文，
  // 规避「Secret 只写不读回」限制）；否则 base_url + secret_ref_id（留空=无密钥本地模型）
  const preset = editing.value
  const unchanged = preset !== null && baseUrl === preset.base_url && form.secret_ref_id === (preset.secret_ref_id ?? '')
  const body: ProviderDiscoverModelsInput = unchanged && preset
    ? { preset_id: preset.id }
    : { base_url: baseUrl, secret_ref_id: form.secret_ref_id || null }
  if (form.timeout_ms >= LIMITS.TIMEOUT_MS_MIN && form.timeout_ms <= LIMITS.TIMEOUT_MS_MAX)
    body.timeout_ms = form.timeout_ms
  try {
    const result = await providersApi.discoverModels(body)
    if (seq !== discoverSeq) return
    discoveredModels.value = result.models ?? []
    if (discoveredModels.value.length === 0) {
      discoverStatus.value = 'empty'
    } else {
      discoverStatus.value = 'success'
      const mode = AUTH_MODE_LABEL[result.auth_mode] ?? result.auth_mode
      discoverInfo.value = `已加载 ${result.count ?? discoveredModels.value.length} 个模型（鉴权方式：${mode}）`
    }
  } catch (e) {
    if (seq !== discoverSeq) return
    discoverStatus.value = 'error'
    discoverError.value = discoverErrorText(e)
  } finally {
    if (seq === discoverSeq) discovering.value = false
  }
}

/** 列表「测试」：preset_id 模式连接验证（承接原 M-10 禁用按钮） */
const testingId = ref<string | null>(null)
async function testConnection(row: ProviderPreset): Promise<void> {
  if (testingId.value) return
  testingId.value = row.id
  try {
    const result = await providersApi.discoverModels({ preset_id: row.id })
    ElMessage.success(`连接成功：发现 ${result.count ?? result.models?.length ?? 0} 个模型（${row.name}）`)
  } catch (e) {
    ElMessage.error(`连接失败：${discoverErrorText(e)}`)
  } finally {
    testingId.value = null
  }
}

function buildInput(): ProviderPresetInput | null {
  let extraParams: Record<string, string | number | boolean> = {}
  if (form.extra_params.trim()) {
    try {
      const parsed: unknown = JSON.parse(form.extra_params)
      if (typeof parsed !== 'object' || parsed === null || Array.isArray(parsed)) {
        formErrors.value = { ...formErrors.value, extra_params: 'extra_params 必须是 JSON 对象' }
        return null
      }
      for (const [k, v] of Object.entries(parsed)) {
        if (typeof v !== 'string' && typeof v !== 'number' && typeof v !== 'boolean') {
          formErrors.value = { ...formErrors.value, extra_params: `参数 ${k} 的值只能是字符串/数字/布尔（PV-004 白名单映射）` }
          return null
        }
      }
      extraParams = parsed as Record<string, string | number | boolean>
    } catch {
      formErrors.value = { ...formErrors.value, extra_params: 'extra_params 不是合法 JSON' }
      return null
    }
  }
  const input: ProviderPresetInput = {
    name: form.name.trim(),
    base_url: form.base_url.trim(),
    model_id: form.model_id.trim(),
    provider_kind: form.provider_kind,
    secret_ref_id: form.secret_ref_id || null,
    options: {
      context_window_tokens: form.context_window_tokens,
      timeout_ms: form.timeout_ms,
      max_tokens: form.max_tokens,
      temperature: form.temperature,
      stream: form.stream,
      enable_thinking: form.enable_thinking,
      reasoning_effort: form.reasoning_effort,
      // extra_params 契约为裸 object（PV-004 白名单自由 dict）：openapi-typescript 生成
      // Record<string, never> 过严，此处断言回实际值域（值仅限标量，上方已逐键校验）
      extra_params: extraParams as Record<string, never>,
    },
  }
  const errors = validateProviderForm(input)
  formErrors.value = errors
  if (Object.keys(errors).length > 0) return null
  // v1.2.1 客户端归一：K/M 单位字符串 → int 后再提交（与后端 normalize_token_units 同口径，
  // K=1024/M=1048576；校验已通过，此处 parse 不会抛错），落库恒为 int
  if (input.options) {
    input.options.context_window_tokens = parseTokenLimit(input.options.context_window_tokens)
    input.options.max_tokens = parseTokenLimit(input.options.max_tokens)
  }
  return input
}

async function save(): Promise<void> {
  const input = buildInput()
  if (!input) return
  saving.value = true
  try {
    if (editing.value) {
      // ProviderPresetOut 无 etag：契约 PATCH 无 If-Match 头，直接提交
      await providersApi.update(editing.value.id, input)
      ElMessage.success('Provider 已更新')
    } else {
      await providersApi.create(input)
      ElMessage.success('Provider 已创建')
    }
    dialogVisible.value = false
    await list.reload()
  } catch (e) {
    ElMessage.error(errorMessage(e))
  } finally {
    saving.value = false
  }
}

async function remove(row: ProviderPreset): Promise<void> {
  try {
    await ElMessageBox.confirm(
      `确认删除 Provider「${row.name}」？引用它的配置版本将无法通过校验。`,
      '删除 Provider',
      { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  try {
    await providersApi.remove(row.id)
    ElMessage.success('已删除')
    await list.reload()
  } catch (e) {
    ElMessage.error(errorMessage(e))
  }
}
</script>

<template>
  <div class="fa-page">
    <div class="fa-page-header">
      <div>
        <h2 class="fa-page-title">Provider 管理</h2>
        <p class="fa-page-desc">OpenAI 兼容模型端点预设；API Key 通过 Secret 引用，只写不读回（CFG-003 / SEC-004）</p>
      </div>
      <el-button v-if="canEdit" type="primary" @click="openCreate">新建 Provider</el-button>
    </div>

    <div class="fa-toolbar">
      <el-input
        v-model="keyword"
        placeholder="按名称 / 模型 / 地址搜索"
        clearable
        style="width: 280px"
        @keyup.enter="search"
        @clear="search"
      />
      <el-button @click="search">搜索</el-button>
    </div>

    <el-alert
      type="info"
      :closable="false"
      style="margin-bottom: 12px"
      data-test="provider-vision-note"
    >
      <template #title>
        视觉能力（图片输入）不是预设字段：在 Runtime 生效配置的 provider.vision 声明（是否支持图片 / 单条消息最大图片数 / 单张大小上限），
        并可用顶层 providers 组合「主模型 + 视觉模型」（看图走视觉模型，对话走主模型）。
      </template>
      <div>
        纯文本模型（如 deepseek）未声明 vision 时，通道会如实提示「该模型不支持图片输入」，图片仅保存至工作区、不会被解析。
        <router-link to="/config-publish">
          <el-button size="small" type="primary" link>去配置发布中心编辑 vision</el-button>
        </router-link>
      </div>
    </el-alert>

    <PageState
      :loading="list.loading.value"
      :error="list.error.value"
      :error-code="list.errorCode.value"
      :empty="list.isEmpty.value"
      empty-text="暂无 Provider，点击右上角新建"
      @retry="list.reload"
    >
      <el-table :data="filteredItems" stripe>
        <el-table-column prop="name" label="名称" min-width="140" />
        <el-table-column prop="model_id" label="模型 ID" min-width="160">
          <template #default="{ row }"><span class="fa-mono">{{ row.model_id }}</span></template>
        </el-table-column>
        <el-table-column prop="base_url" label="Base URL" min-width="220">
          <template #default="{ row }"><span class="fa-mono">{{ row.base_url }}</span></template>
        </el-table-column>
        <el-table-column label="上下文窗口" width="110">
          <template #default="{ row }">{{ coerceTokenLimit(row.options.context_window_tokens, 0).toLocaleString() }}</template>
        </el-table-column>
        <el-table-column label="API Key" width="130">
          <template #default="{ row }">
            <el-tag :type="row.secret_configured ? 'success' : 'info'" size="small">
              {{ row.secret_configured ? 'Secret 已配置' : '未配置' }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="更新时间" width="170">
          <template #default="{ row }">{{ formatDateTime(row.updated_at) }}</template>
        </el-table-column>
        <el-table-column label="操作" width="200" fixed="right">
          <template #default="{ row }">
            <el-button
              link
              type="primary"
              :loading="testingId === (row as ProviderPreset).id"
              :disabled="testingId !== null && testingId !== (row as ProviderPreset).id"
              @click="testConnection((row as ProviderPreset))"
            >
测试
</el-button>
            <el-button v-if="canEdit" link type="primary" @click="openEdit((row as ProviderPreset))">编辑</el-button>
            <el-button v-if="canEdit" link type="danger" @click="remove((row as ProviderPreset))">删除</el-button>
          </template>
        </el-table-column>
      </el-table>
      <el-pagination
        v-model:current-page="page"
        v-model:page-size="pageSize"
        :total="list.data.value?.total ?? 0"
        :page-sizes="[20, 50, 100]"
        layout="total, sizes, prev, pager, next"
        style="margin-top: 12px; justify-content: flex-end"
        @current-change="list.reload"
        @size-change="search"
      />
    </PageState>

    <!-- 新建 / 编辑 -->
    <el-dialog v-model="dialogVisible" :title="editing ? '编辑 Provider' : '新建 Provider'" width="640px" destroy-on-close>
      <el-alert
        type="info"
        :closable="false"
        style="margin-bottom: 12px"
        title="预设不含视觉能力字段：图片输入支持在 Runtime 生效配置 provider.vision 声明（配置发布中心编辑）；未声明的纯文本模型将如实提示不支持图片输入。"
      />
      <el-form label-width="130px">
        <el-form-item label="名称" required :error="formErrors.name">
          <el-input v-model="form.name" placeholder="例如 qwen-flash-prod" maxlength="100" />
        </el-form-item>
        <el-form-item label="Base URL" required :error="formErrors.base_url">
          <el-input v-model="form.base_url" :placeholder="PROVIDER_BASE_URL_PLACEHOLDER" />
        </el-form-item>
        <el-form-item label="模型 ID" required :error="formErrors.model_id">
          <div class="fa-model-discover">
            <el-select
              v-model="form.model_id"
              filterable
              allow-create
              default-first-option
              :loading="discovering"
              placeholder="从发现的模型中选择，或直接输入模型 ID 后回车"
              style="width: 100%"
            >
              <el-option v-for="m in discoveredModels" :key="m.id" :label="m.id" :value="m.id" />
            </el-select>
            <el-button
              type="primary"
              plain
              :loading="discovering"
              :disabled="!form.base_url.trim()"
              @click="loadModels"
            >
连接并加载模型列表
</el-button>
            <div v-if="discoverStatus === 'loading'" class="fa-muted">正在连接上游并加载模型列表…</div>
            <div v-else-if="discoverStatus === 'error'" class="fa-discover-error">加载失败：{{ discoverError }}</div>
            <div v-else-if="discoverStatus === 'empty'" class="fa-discover-warning">上游返回空模型列表，请手动输入模型 ID</div>
            <div v-else-if="discoverStatus === 'success'" class="fa-discover-success">{{ discoverInfo }}</div>
            <div v-else class="fa-muted">填好 Base URL 与密钥（本地模型可留空）后点击连接上游加载可选模型；也支持手动输入</div>
          </div>
        </el-form-item>
        <el-form-item label="API 类型">
          <el-select v-model="form.provider_kind" style="width: 200px">
            <el-option label="OpenAI 兼容" value="openai_compatible" />
            <el-option label="自定义适配器" value="custom_adapter" />
          </el-select>
        </el-form-item>
        <el-form-item label="API Key Secret" :error="formErrors.secret_ref_id">
          <el-select v-model="form.secret_ref_id" clearable placeholder="选择 Secret 引用" style="width: 100%">
            <el-option v-for="s in secrets" :key="s.id" :label="s.name" :value="s.id" />
          </el-select>
          <div class="fa-muted">密钥在「Secret 管理」页写入；此处仅引用，不回显明文。无密钥的本地模型可留空（不选择 Secret）</div>
        </el-form-item>
        <el-form-item label="上下文窗口" :error="formErrors.context_window_tokens">
          <el-input
            v-model="form.context_window_tokens"
            placeholder="如 1M / 262k"
            style="width: 220px"
            data-test="provider-context-window-input"
          />
          <div class="fa-muted" style="width: 100%">整数或带 K/M 单位（不分大小写，K=1024、M=1048576）；范围 {{ contextWindowHint }}</div>
        </el-form-item>
        <el-form-item label="请求超时" :error="formErrors.timeout_ms">
          <el-input-number v-model="form.timeout_ms" :min="1000" :max="600000" :step="1000" />
          <span class="fa-muted" style="margin-left: 8px">毫秒（1,000 ~ 600,000）</span>
        </el-form-item>
        <el-form-item label="最大输出 tokens" :error="formErrors.max_tokens">
          <el-input
            v-model="form.max_tokens"
            placeholder="如 384K / 262k"
            style="width: 220px"
            data-test="provider-max-tokens-input"
          />
          <div class="fa-muted" style="width: 100%">整数或带 K/M 单位（不分大小写，K=1024、M=1048576）；范围 {{ maxTokensHint }}</div>
        </el-form-item>
        <el-form-item label="Temperature" :error="formErrors.temperature">
          <el-input-number v-model="form.temperature" :min="0" :max="2" :step="0.1" :precision="2" />
        </el-form-item>
        <el-form-item label="流式输出">
          <el-switch v-model="form.stream" />
        </el-form-item>
        <el-form-item label="思考模式">
          <el-switch v-model="form.enable_thinking" />
          <el-select v-if="form.enable_thinking" v-model="form.reasoning_effort" style="width: 140px; margin-left: 12px">
            <el-option label="低" value="low" />
            <el-option label="中" value="medium" />
            <el-option label="高" value="high" />
          </el-select>
        </el-form-item>
        <el-form-item label="extra_params" :error="formErrors.extra_params">
          <el-input
            v-model="form.extra_params"
            type="textarea"
            :rows="3"
            placeholder="可选 JSON 对象（值仅限字符串/数字/布尔），例如 {&quot;top_k&quot;: 20}"
            class="fa-mono"
          />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="dialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="saving" @click="save">保存</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped lang="scss">
/* CR-003 模型发现：下拉 + 连接按钮 + 状态行（状态色走主题变量，浅色主题对比度达标） */
.fa-model-discover {
  display: flex;
  flex-direction: column;
  gap: 8px;
  width: 100%;

  .el-button {
    align-self: flex-start;
  }
}

.fa-discover-error {
  color: var(--fa-danger);
  font-size: 12px;
  line-height: 1.5;
  word-break: break-all;
}

.fa-discover-warning {
  color: var(--fa-warning);
  font-size: 12px;
  line-height: 1.5;
}

.fa-discover-success {
  color: var(--fa-success);
  font-size: 12px;
  line-height: 1.5;
}
</style>