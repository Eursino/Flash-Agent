<script setup lang="ts">
/** Secret 管理（SEC-004）：默认掩码、只换不读回、作用域绑定、删除引用检查 */
import { onMounted, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { secretsApi } from '@/api/modules/secrets'
import { runtimesApi } from '@/api/modules/runtimes'
import { ApiError } from '@/api/client'
import { useAsyncData, errorMessage } from '@/composables/useAsyncData'
import { useAuthStore } from '@/stores/auth'
import { formatDateTime } from '@/utils/format'
import { validateSecretValue } from '@/utils/validation'
import PageState from '@/components/PageState.vue'
import SecretValueInput from '@/components/SecretValueInput.vue'
import type { Page, RuntimeGroup, RuntimeInfo, SecretMeta, SecretScope } from '@/api/types'

const auth = useAuthStore()
const canManage = auth.hasPermission('secret:manage')

const SCOPE_LABEL: Record<SecretScope, string> = {
  global: '全局',
  runtime_group: 'Runtime 分组',
  runtime: '单个 Runtime',
}

const list = useAsyncData<Page<SecretMeta>>(
  () => secretsApi.list({ page: page.value, page_size: pageSize.value }),
  (p) => p.items.length === 0,
)
const page = ref(1)
const pageSize = ref(20)
const runtimes = ref<RuntimeInfo[]>([])
const groups = ref<RuntimeGroup[]>([])

onMounted(async () => {
  await list.reload()
  try {
    runtimes.value = (await runtimesApi.list({ page_size: 200 })).items
    groups.value = (await runtimesApi.groups.list({ page_size: 200 })).items
  } catch {
    /* 下拉失败不阻塞 */
  }
})

// --- 新建 -------------------------------------------------------------------
const createVisible = ref(false)
const creating = ref(false)
const createError = ref<string | null>(null)
const form = reactive({
  name: '',
  scope: 'global' as SecretScope,
  scope_id: '',
  value: '',
})

function openCreate(): void {
  Object.assign(form, { name: '', scope: 'global', scope_id: '', value: '' })
  createError.value = null
  createVisible.value = true
}

async function create(): Promise<void> {
  createError.value = null
  if (!form.name.trim()) {
    createError.value = '请输入 Secret 名称'
    return
  }
  const valueErr = validateSecretValue(form.value)
  if (valueErr) {
    createError.value = valueErr
    return
  }
  if (form.scope !== 'global' && !form.scope_id) {
    createError.value = '请选择作用域对象'
    return
  }
  creating.value = true
  try {
    await secretsApi.create({
      name: form.name.trim(),
      scope: form.scope,
      scope_id: form.scope === 'global' ? null : form.scope_id,
      value: form.value,
    })
    ElMessage.success('Secret 已创建（明文不会再次展示）')
    createVisible.value = false
    form.value = ''
    await list.reload()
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
    await secretsApi.updateValue(rotateTarget.value.id, rotateValue.value, { ifMatch: rotateTarget.value.etag })
    ElMessage.success('Secret 已轮换；旧值立即失效')
    rotateVisible.value = false
    rotateValue.value = ''
    await list.reload()
  } catch (e) {
    if (e instanceof ApiError && e.code === 'ETAG_MISMATCH') {
      rotateError.value = '数据已被他人修改，请刷新后重试'
      rotateVisible.value = false
      await list.reload()
    } else {
      rotateError.value = errorMessage(e)
    }
  } finally {
    rotating.value = false
  }
}

async function remove(row: SecretMeta): Promise<void> {
  try {
    await ElMessageBox.confirm(
      `确认删除 Secret「${row.name}」？被 Provider / MCP / Channel 引用时将拒绝删除。`,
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
  } catch (e) {
    if (e instanceof ApiError && e.code === 'SECRET_IN_USE') {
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
      :error-code="list.errorCode.value"
      :empty="list.isEmpty.value"
      empty-text="暂无 Secret"
      @retry="list.reload"
    >
      <el-table :data="list.data.value?.items ?? []" stripe>
        <el-table-column prop="name" label="名称" min-width="160" />
        <el-table-column label="值" width="140">
          <template #default="{ row }"><span class="fa-mono">{{ row.masked_value }}</span></template>
        </el-table-column>
        <el-table-column label="作用域" width="130">
          <template #default="{ row }">{{ SCOPE_LABEL[row.scope] }}</template>
        </el-table-column>
        <el-table-column prop="scope_name" label="作用域对象" min-width="140">
          <template #default="{ row }">{{ row.scope_name ?? '—' }}</template>
        </el-table-column>
        <el-table-column label="引用数" width="90">
          <template #default="{ row }">{{ row.reference_count }}</template>
        </el-table-column>
        <el-table-column label="最近轮换" width="170">
          <template #default="{ row }">{{ formatDateTime(row.rotated_at) }}</template>
        </el-table-column>
        <el-table-column label="操作" width="150" fixed="right">
          <template #default="{ row }">
            <el-button v-if="canManage" link type="primary" @click="openRotate((row as SecretMeta))">轮换</el-button>
            <el-button v-if="canManage" link type="danger" @click="remove((row as SecretMeta))">删除</el-button>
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
        <el-form-item label="作用域">
          <el-select v-model="form.scope" style="width: 100%" @change="form.scope_id = ''">
            <el-option label="全局" value="global" />
            <el-option label="Runtime 分组" value="runtime_group" />
            <el-option label="单个 Runtime" value="runtime" />
          </el-select>
        </el-form-item>
        <el-form-item v-if="form.scope === 'runtime_group'" label="分组" required>
          <el-select v-model="form.scope_id" filterable style="width: 100%">
            <el-option v-for="g in groups" :key="g.id" :label="g.name" :value="g.id" />
          </el-select>
        </el-form-item>
        <el-form-item v-if="form.scope === 'runtime'" label="Runtime" required>
          <el-select v-model="form.scope_id" filterable style="width: 100%">
            <el-option v-for="r in runtimes" :key="r.id" :label="r.name" :value="r.id" />
          </el-select>
        </el-form-item>
        <el-form-item label="密钥值" required>
          <SecretValueInput v-model="form.value" placeholder="8 ~ 4096 字符" />
        </el-form-item>
      </el-form>
      <el-alert v-if="createError" type="error" :title="createError" :closable="false" />
      <template #footer>
        <el-button @click="createVisible = false">取消</el-button>
        <el-button type="primary" :loading="creating" @click="create">创建</el-button>
      </template>
    </el-dialog>

    <!-- 轮换 -->
    <el-dialog v-model="rotateVisible" :title="`轮换 Secret：${rotateTarget?.name ?? ''}`" width="520px" destroy-on-close>
      <el-alert type="info" :closable="false" title="只换不读回：无法查看旧值，输入新值后立即生效" style="margin-bottom: 12px" />
      <SecretValueInput v-model="rotateValue" placeholder="新密钥值（8 ~ 4096 字符）" />
      <el-alert v-if="rotateError" type="error" :title="rotateError" :closable="false" style="margin-top: 12px" />
      <template #footer>
        <el-button @click="rotateVisible = false">取消</el-button>
        <el-button type="primary" :loading="rotating" @click="rotate">确认轮换</el-button>
      </template>
    </el-dialog>
  </div>
</template>