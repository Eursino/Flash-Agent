<script setup lang="ts">
/** UI-07 Provider 管理：列表 / 新建 / 编辑 / 连接测试（CFG-003，§6.4 校验） */
import { computed, onMounted, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { providersApi } from '@/api/modules/providers'
import { secretsApi } from '@/api/modules/secrets'
import { ApiError } from '@/api/client'
import { useAsyncData, errorMessage } from '@/composables/useAsyncData'
import { useAuthStore } from '@/stores/auth'
import { formatDateTime, formatDurationMs } from '@/utils/format'
import { validateProviderForm } from '@/utils/validation'
import PageState from '@/components/PageState.vue'
import StatusTag from '@/components/StatusTag.vue'
import type {
  ConnectionTestResult,
  Page,
  ProviderKind,
  ProviderPreset,
  ProviderPresetInput,
  ReasoningEffort,
  SecretMeta,
} from '@/api/types'

const auth = useAuthStore()
const canEdit = auth.hasPermission('configs:write')
const canTest = auth.hasPermission('providers:read')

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
    secrets.value = (await secretsApi.list({ page_size: 200 })).items
  } catch {
    secrets.value = []
  }
})

async function search(): Promise<void> {
  page.value = 1
  await list.reload()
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
  context_window_tokens: 32768,
  timeout_ms: 120000,
  max_tokens: 4096,
  temperature: 0.7,
  stream: true,
  enable_thinking: false,
  reasoning_effort: 'none' as ReasoningEffort,
  extra_params: '',
})

function openCreate(): void {
  editing.value = null
  Object.assign(form, {
    name: '', base_url: '', model_id: '', provider_kind: 'openai_compatible', secret_ref_id: '',
    context_window_tokens: 32768, timeout_ms: 120000, max_tokens: 4096, temperature: 0.7,
    stream: true, enable_thinking: false, reasoning_effort: 'none', extra_params: '',
  })
  formErrors.value = {}
  dialogVisible.value = true
}

function openEdit(row: ProviderPreset): void {
  editing.value = row
  Object.assign(form, {
    name: row.name,
    base_url: row.base_url,
    model_id: row.model_id,
    provider_kind: row.provider_kind,
    secret_ref_id: row.secret_ref_id ?? '',
    context_window_tokens: row.options.context_window_tokens,
    timeout_ms: row.options.timeout_ms,
    max_tokens: row.options.max_tokens,
    temperature: row.options.temperature ?? 0.7,
    stream: row.options.stream,
    enable_thinking: row.options.enable_thinking,
    reasoning_effort: row.options.reasoning_effort,
    extra_params: Object.keys(row.options.extra_params ?? {}).length > 0
      ? JSON.stringify(row.options.extra_params, null, 2)
      : '',
  })
  formErrors.value = {}
  dialogVisible.value = true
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
      extra_params: extraParams,
    },
  }
  const errors = validateProviderForm(input)
  formErrors.value = errors
  return Object.keys(errors).length === 0 ? input : null
}

async function save(): Promise<void> {
  const input = buildInput()
  if (!input) return
  saving.value = true
  try {
    if (editing.value) {
      await providersApi.update(editing.value.id, input, { ifMatch: editing.value.etag })
      ElMessage.success('Provider 已更新')
    } else {
      await providersApi.create(input)
      ElMessage.success('Provider 已创建')
    }
    dialogVisible.value = false
    await list.reload()
  } catch (e) {
    if (e instanceof ApiError && e.code === 'ETAG_MISMATCH') {
      ElMessage.error('数据已被他人修改，请刷新后重试')
      dialogVisible.value = false
      await list.reload()
    } else {
      ElMessage.error(errorMessage(e))
    }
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

// --- 连接测试 ----------------------------------------------------------------
const testVisible = ref(false)
const testing = ref(false)
const testTarget = ref<ProviderPreset | null>(null)
const testResult = ref<ConnectionTestResult | null>(null)
const testError = ref<string | null>(null)

async function runTest(row: ProviderPreset): Promise<void> {
  testTarget.value = row
  testResult.value = null
  testError.value = null
  testVisible.value = true
  testing.value = true
  try {
    testResult.value = await providersApi.testConnection(row.id)
  } catch (e) {
    testError.value = errorMessage(e)
  } finally {
    testing.value = false
  }
}

const HEALTH_LABEL: Record<string, string> = {
  verified: '已验证',
  unverified: '未验证',
  unsupported: '不支持',
}
const HEALTH_TAG: Record<string, 'success' | 'info' | 'warning'> = {
  verified: 'success',
  unverified: 'info',
  unsupported: 'warning',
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
          <template #default="{ row }">{{ row.options.context_window_tokens.toLocaleString() }}</template>
        </el-table-column>
        <el-table-column label="API Key" width="130">
          <template #default="{ row }">
            <span v-if="row.secret_ref_id" class="fa-muted">{{ row.secret_name ?? 'Secret 引用' }}（掩码）</span>
            <span v-else class="fa-muted">未配置</span>
          </template>
        </el-table-column>
        <el-table-column label="健康状态" width="100">
          <template #default="{ row }">
            <el-tag :type="HEALTH_TAG[row.health]" size="small">{{ HEALTH_LABEL[row.health] }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column label="更新时间" width="170">
          <template #default="{ row }">{{ formatDateTime(row.updated_at) }}</template>
        </el-table-column>
        <el-table-column label="操作" width="200" fixed="right">
          <template #default="{ row }">
            <el-button v-if="canTest" link type="primary" @click="runTest((row as ProviderPreset))">测试</el-button>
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
      <el-form label-width="130px">
        <el-form-item label="名称" required :error="formErrors.name">
          <el-input v-model="form.name" placeholder="例如 qwen-flash-prod" maxlength="100" />
        </el-form-item>
        <el-form-item label="Base URL" required :error="formErrors.base_url">
          <el-input v-model="form.base_url" placeholder="https://…/v1（开发期使用 Mock 端点）" />
        </el-form-item>
        <el-form-item label="模型 ID" required :error="formErrors.model_id">
          <el-input v-model="form.model_id" placeholder="例如 qwen-flash" maxlength="200" />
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
          <div class="fa-muted">密钥在「Secret 管理」页写入；此处仅引用，不回显明文</div>
        </el-form-item>
        <el-form-item label="上下文窗口" :error="formErrors.context_window_tokens">
          <el-input-number v-model="form.context_window_tokens" :min="2048" :max="262144" :step="1024" />
          <span class="fa-muted" style="margin-left: 8px">2,048 ~ 262,144 tokens</span>
        </el-form-item>
        <el-form-item label="请求超时" :error="formErrors.timeout_ms">
          <el-input-number v-model="form.timeout_ms" :min="1000" :max="600000" :step="1000" />
          <span class="fa-muted" style="margin-left: 8px">毫秒（1,000 ~ 600,000）</span>
        </el-form-item>
        <el-form-item label="最大输出 tokens" :error="formErrors.max_tokens">
          <el-input-number v-model="form.max_tokens" :min="1" :max="262144" />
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
            placeholder='可选 JSON 对象（值仅限字符串/数字/布尔），例如 {"top_k": 20}'
            class="fa-mono"
          />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="dialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="saving" @click="save">保存</el-button>
      </template>
    </el-dialog>

    <!-- 连接测试 -->
    <el-dialog v-model="testVisible" :title="`连接测试：${testTarget?.name ?? ''}`" width="560px">
      <div v-if="testing" v-loading="true" style="min-height: 120px" />
      <el-alert v-else-if="testError" type="error" :title="testError" :closable="false" />
      <template v-else-if="testResult">
        <el-alert
          :type="testResult.ok ? 'success' : 'error'"
          :title="testResult.ok ? '连接成功' : '连接失败'"
          :description="testResult.message"
          :closable="false"
          show-icon
        />
        <el-descriptions :column="2" border style="margin-top: 12px">
          <el-descriptions-item label="延迟">{{ formatDurationMs(testResult.latency_ms) }}</el-descriptions-item>
          <el-descriptions-item label="工具调用">
            <StatusTag :display="{ label: testResult.tool_call_support === 'verified' ? '已验证' : testResult.tool_call_support === 'unsupported' ? '不支持' : '未验证', tag: testResult.tool_call_support === 'verified' ? 'success' : 'info' }" />
          </el-descriptions-item>
          <el-descriptions-item label="流式输出">{{ testResult.streaming_support === 'verified' ? '已验证' : '未验证' }}</el-descriptions-item>
          <el-descriptions-item label="关闭思考">{{ testResult.thinking_disable_support === 'verified' ? '已验证' : '未验证' }}</el-descriptions-item>
          <el-descriptions-item label="模型列表" :span="2">
            <span class="fa-mono">{{ (testResult.model_list ?? []).join(', ') || '—' }}</span>
          </el-descriptions-item>
        </el-descriptions>
      </template>
      <template #footer>
        <el-button @click="testVisible = false">关闭</el-button>
      </template>
    </el-dialog>
  </div>
</template>