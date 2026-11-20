<script setup lang="ts">
/**
 * Secret 管理（SEC-004）：默认掩码、只换不读回、绑定引用展示、删除引用检查。
 * 契约对齐（B-06）：
 *  - SecretCreate/SecretRotate 请求字段为 value（非 secret_value）；
 *  - SecretOut 无 masked_value/bindings：值列固定掩码展示（明文仅 :reveal 响应携带，本页不揭示）；
 *    绑定引用来自独立端点 GET /secret-bindings（按 secret_id 分组），无 resource_name → 展示 resource_id。
 */
import { computed, onMounted, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { secretsApi } from '@/api/modules/secrets'
import { ApiError } from '@/api/client'
import { useAsyncData, errorMessage } from '@/composables/useAsyncData'
import { useAuthStore } from '@/stores/auth'
import { formatDateTime } from '@/utils/format'
import { validateSecretName, validateSecretValue } from '@/utils/validation'
import PageState from '@/components/PageState.vue'
import SecretValueInput from '@/components/SecretValueInput.vue'
import type { Page, SecretBinding, SecretMeta } from '@/api/types'

const auth = useAuthStore()
const canManage = auth.hasPermission('secrets:read')

const RESOURCE_TYPE_LABELS: Record<string, string> = {
  provider: 'Provider',
  mcp: 'MCP',
  channel: 'Channel',
  runtime: 'Runtime',
  node: 'Node',
  memory: 'Memory',
}
/** resource_type 为自由 string：安全查表，未知值原样展示 */
function resourceTypeLabel(t: string): string {
  return RESOURCE_TYPE_LABELS[t] ?? t
}

const list = useAsyncData<Page<SecretMeta>>(
  () => secretsApi.list({ page: page.value, page_size: pageSize.value }),
  (p) => p.items.length === 0,
)
const page = ref(1)
const pageSize = ref(20)

/** 绑定引用独立端点（SecretOut 无 bindings 字段，B-06） */
const bindings = ref<SecretBinding[]>([])
const bindingsBySecret = computed(() => {
  const map = new Map<string, SecretBinding[]>()
  for (const b of bindings.value) {
    const arr = map.get(b.secret_id) ?? []
    arr.push(b)
    map.set(b.secret_id, arr)
  }
  return map
})
function bindingsOf(row: SecretMeta): SecretBinding[] {
  return bindingsBySecret.value.get(row.id) ?? []
}

async function loadBindings(): Promise<void> {
  try {
    bindings.value = await secretsApi.bindings.listAll()
  } catch {
    /* 引用数据失败不阻塞列表 */
  }
}

onMounted(async () => {
  await list.reload()
  await loadBindings()
})

// --- 新建 -------------------------------------------------------------------
const createVisible = ref(false)
const creating = ref(false)
const createError = ref<string | null>(null)
const form = reactive({ name: '', value: '' })

function openCreate(): void {
  Object.assign(form, { name: '', value: '' })
  createError.value = null
  createVisible.value = true
}

async function create(): Promise<void> {
  createError.value = null
  const nameErr = validateSecretName(form.name)
  if (nameErr) {
    createError.value = nameErr
    return
  }
  const valueErr = validateSecretValue(form.value)
  if (valueErr) {
    createError.value = valueErr
    return
  }
  creating.value = true
  try {
    // SecretCreate 字段为 value（B-06）
    await secretsApi.create({ name: form.name.trim(), value: form.value })
    ElMessage.success('Secret 已创建（明文不会再次展示）')
    createVisible.value = false
    form.value = ''
    await list.reload()
    await loadBindings()
  } catch (e) {
    createError.value = errorMessage(e)
  } finally {
    creating.value = false
  }
}

// --- 轮换（只换不读回） --------------------------------------------------------
const rotateVisible = ref(false)
const rotateTarget = ref<SecretMeta | null>(null)
const rotateValue = ref('')
const rotateError = ref<string | null>(null)
const rotating = ref(false)

function openRotate(row: SecretMeta): void {
  rotateTarget.value = row
  rotateValue.value = ''
  rotateError.value = null
  rotateVisible.value = true
}

async function rotate(): Promise<void> {
  if (!rotateTarget.value) return
  rotateError.value = null
  const err = validateSecretValue(rotateValue.value)
  if (err) {
    rotateError.value = err
    return
  }
  rotating.value = true
  try {
    // SecretRotate 字段为 value（B-06）
    await secretsApi.rotate(rotateTarget.value.id, { value: rotateValue.value })
    ElMessage.success('Secret 已轮换；旧值立即失效')
    rotateVisible.value = false
    rotateValue.value = ''
    await list.reload()
  } catch (e) {
    rotateError.value = errorMessage(e)
  } finally {
    rotating.value = false
  }
}

async function remove(row: SecretMeta): Promise<void> {
  try {
    await ElMessageBox.confirm(
      `确认删除 Secret「${row.name}」？被 Provider / MCP / Channel 等引用时将拒绝删除。`,
      '删除 Secret',
      { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  try {
    await secretsApi.remove(row.id)
    ElMessage.success('已删除')
    await list.reload()
    await loadBindings()
  } catch (e) {
    if (e instanceof ApiError && e.code === 'IN_USE') {
      ElMessage.error('该 Secret 仍被引用，请先解除引用后再删除')
    } else {
      ElMessage.error(errorMessage(e))
    }
  }
}
</script>

<template>
  <div class="fa-page">
    <div class="fa-page-header">
      <div>
        <h2 class="fa-page-title">Secret 管理</h2>
        <p class="fa-page-desc">密钥默认掩码、只写不读回；轮换立即生效；审计不记录明文（SEC-004）</p>
      </div>
      <el-button v-if="canManage" type="primary" @click="openCreate">新建 Secret</el-button>
    </div>

    <PageState
      :loading="list.loading.value"
      :error="list.error.value"
      :empty="list.isEmpty.value"
      empty-text="暂无 Secret"
      @retry="list.reload"
    >
      <el-table :data="list.data.value?.items ?? []" stripe row-key="id">
        <el-table-column type="expand">
          <template #default="{ row }">
            <div style="padding: 8px 24px">
              <div class="fa-muted" style="margin-bottom: 6px">绑定引用（{{ bindingsOf(row as SecretMeta).length }}）</div>
              <el-table v-if="bindingsOf(row as SecretMeta).length > 0" :data="bindingsOf(row as SecretMeta)" size="small">
                <el-table-column label="资源类型" width="110">
                  <template #default="{ row: b }">{{ resourceTypeLabel((b as SecretBinding).resource_type) }}</template>
                </el-table-column>
                <el-table-column label="资源 ID" min-width="200">
                  <template #default="{ row: b }"><span class="fa-mono">{{ (b as SecretBinding).resource_id }}</span></template>
                </el-table-column>
                <el-table-column prop="purpose" label="用途" width="140" />
              </el-table>
              <span v-else class="fa-muted">无绑定，可安全删除</span>
            </div>
          </template>
        </el-table-column>
        <el-table-column prop="name" label="名称" min-width="160" />
        <el-table-column label="值" width="140">
          <template #default="{ row }">
            <!-- SecretOut 不返回掩码值：固定掩码展示，明文永不读回（SEC-004） -->
            <span class="fa-mono">••••••••</span>
            <el-tag v-if="!(row as SecretMeta).configured" type="danger" size="small" style="margin-left: 6px">未配置</el-tag>
          </template>
        </el-table-column>
        <el-table-column label="密钥版本" width="90">
          <template #default="{ row }">v{{ (row as SecretMeta).key_version }}</template>
        </el-table-column>
        <el-table-column prop="algorithm" label="算法" width="130" />
        <el-table-column label="引用数" width="80">
          <template #default="{ row }">{{ bindingsOf(row as SecretMeta).length }}</template>
        </el-table-column>
        <el-table-column label="最近轮换" width="170">
          <template #default="{ row }">{{ formatDateTime((row as SecretMeta).rotated_at) }}</template>
        </el-table-column>
        <el-table-column label="操作" width="150" fixed="right">
          <template #default="{ row }">
            <el-button v-if="canManage" link type="primary" @click="openRotate(row as SecretMeta)">轮换</el-button>
            <el-button v-if="canManage" link type="danger" @click="remove(row as SecretMeta)">删除</el-button>
          </template>
        </el-table-column>
      </el-table>
      <el-pagination
        v-model:current-page="page"
        v-model:page-size="pageSize"
        :total="list.data.value?.total ?? 0"
        layout="total, prev, pager, next"
        style="margin-top: 12px; justify-content: flex-end"
        @current-change="list.reload"
      />
    </PageState>

    <!-- 新建 -->
    <el-dialog v-model="createVisible" title="新建 Secret" width="520px" destroy-on-close>
      <el-alert type="warning" :closable="false" title="明文仅在创建时提交一次，之后任何接口都不会返回" style="margin-bottom: 12px" />
      <el-form label-width="100px">
        <el-form-item label="名称" required>
          <el-input v-model="form.name" maxlength="100" placeholder="例如 qwen-api-key" />
        </el-form-item>
        <el-form-item label="密钥值" required>
          <SecretValueInput v-model="form.value" placeholder="1 ~ 8192 字符（无最小长度限制）" />
        </el-form-item>
      </el-form>
      <el-alert type="info" :closable="false" title="无密钥的本地模型无需创建 Secret：在 Provider 表单将 API Key Secret 留空即可" style="margin-bottom: 12px" />
      <el-alert v-if="createError" type="error" :title="createError" :closable="false" />
      <template #footer>
        <el-button @click="createVisible = false">取消</el-button>
        <el-button type="primary" :loading="creating" @click="create">创建</el-button>
      </template>
    </el-dialog>

    <!-- 轮换 -->
    <el-dialog v-model="rotateVisible" :title="`轮换 Secret：${rotateTarget?.name ?? ''}`" width="520px" destroy-on-close>
      <el-alert type="info" :closable="false" title="只换不读回：无法查看旧值，输入新值后立即生效" style="margin-bottom: 12px" />
      <SecretValueInput v-model="rotateValue" placeholder="新密钥值（1 ~ 8192 字符，无最小长度限制）" />
      <el-alert v-if="rotateError" type="error" :title="rotateError" :closable="false" style="margin-top: 12px" />
      <template #footer>
        <el-button @click="rotateVisible = false">取消</el-button>
        <el-button type="primary" :loading="rotating" @click="rotate">确认轮换</el-button>
      </template>
    </el-dialog>
  </div>
</template>