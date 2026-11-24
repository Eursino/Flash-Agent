<script setup lang="ts">
/**
 * Secret 管理（SEC-004）：默认掩码、只换不读回、绑定引用展示、删除引用检查。
 * 契约对齐（B-06）：
 *  - SecretCreate/SecretRotate 请求字段为 value（非 secret_value）；
 *  - SecretOut 无 masked_value/bindings：值列固定掩码展示（明文仅 :reveal 响应携带，本页不揭示）；
 *    绑定引用来自独立端点 GET /secret-bindings（按 secret_id 分组），无 resource_name → 展示 resource_id。
 * DEF-016：展开行同时展示显式绑定（SecretBinding）与配置引用（GET /secrets/{id}/referrers，
 *  Provider/MCP/Channel 经 secret_ref_id 引用，与后端删除守卫 409 同源）；
 *  两来源皆空才显示「无引用，可安全删除」；任一查询失败 fail-closed 显示「未知」，绝不宣称可安全删除。
 */
import { computed, onMounted, reactive, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { secretsApi } from '@/api/modules/secrets'
import { ApiError } from '@/api/client'
import { useAsyncData, errorMessage } from '@/composables/useAsyncData'
import { useHighRiskConfirmation } from '@/composables/useHighRiskConfirmation'
import { useAuthStore } from '@/stores/auth'
import { isConfirmationCancelled } from '@/utils/confirmation'
import { formatDateTime } from '@/utils/format'
import { validateSecretName, validateSecretValue } from '@/utils/validation'
import PageState from '@/components/PageState.vue'
import SecretValueInput from '@/components/SecretValueInput.vue'
import HighRiskConfirmDialog from '@/components/HighRiskConfirmDialog.vue'
import type { Page, SecretBinding, SecretMeta, SecretReferrer, SecretReferrers } from '@/api/types'

const auth = useAuthStore()
const canManage = auth.hasPermission('secrets:read')
/** SEC-007：rotate/delete/rekey 全部被后端设闸 → 统一二次确认（执行者优先） */
const hr = useHighRiskConfirmation()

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
// DEF-016 fail-closed：绑定查询失败必须可见，不得以空数组冒充「无绑定」
const bindingsError = ref<string | null>(null)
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
    bindingsError.value = null
  } catch (e) {
    bindings.value = []
    bindingsError.value = errorMessage(e)
  }
}

// --- DEF-016：配置引用（GET /secrets/{id}/referrers，与删除守卫同源） ----------------
const referrersMap = ref(new Map<string, SecretReferrers>())
const referrersFailed = ref(new Set<string>())
const refsLoading = ref(false)

/** 逐密钥查询配置引用；单个失败不拖垮整页，但该密钥标记「引用未知」，禁止宣称可安全删除 */
async function loadReferrers(rows: SecretMeta[]): Promise<void> {
  refsLoading.value = true
  const results = await Promise.allSettled(rows.map((r) => secretsApi.referrers(r.id)))
  const map = new Map<string, SecretReferrers>()
  const failed = new Set<string>()
  results.forEach((res, i) => {
    if (res.status === 'fulfilled') map.set(rows[i].id, res.value)
    else failed.add(rows[i].id)
  })
  referrersMap.value = map
  referrersFailed.value = failed
  refsLoading.value = false
}

/** 列表刷新后同步刷新两类引用数据（挂载/重试/翻页/创建/删除后调用） */
async function reloadAll(): Promise<void> {
  await list.reload()
  await Promise.all([loadBindings(), loadReferrers(list.data.value?.items ?? [])])
}

async function changePage(): Promise<void> {
  await list.reload()
  await loadReferrers(list.data.value?.items ?? [])
}

function referrersOf(row: SecretMeta): SecretReferrers | undefined {
  return referrersMap.value.get(row.id)
}

function refsListOf(row: SecretMeta): SecretReferrer[] {
  return referrersMap.value.get(row.id)?.references ?? []
}

function refsCountLabel(row: SecretMeta): string {
  const r = referrersMap.value.get(row.id)
  if (r) return String(r.references_count)
  return refsLoading.value ? '…' : '?'
}

/** 引用总数 = 显式绑定 + 配置引用；null = 无法确认（加载中/任一来源查询失败） */
function totalRefCount(row: SecretMeta): number | null {
  if (bindingsError.value || refsLoading.value || referrersFailed.value.has(row.id)) return null
  const refs = referrersMap.value.get(row.id)
  if (!refs) return null
  return bindingsOf(row).length + refs.references_count
}

/** 仅当两个来源都成功返回且皆空，才允许显示「无引用，可安全删除」 */
function canSafelyDelete(row: SecretMeta): boolean {
  return totalRefCount(row) === 0
}

function rowRefsError(row: SecretMeta): string | null {
  if (bindingsError.value) return `绑定查询失败：${bindingsError.value}`
  if (referrersFailed.value.has(row.id)) return '配置引用查询失败'
  return null
}

onMounted(reloadAll)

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
    await reloadAll()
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
    // SEC-007：intent={"value": 新值} 与轮换请求体同形；403 CONFIRMATION_REQUIRED → 统一确认弹窗
    const target = rotateTarget.value
    const value = rotateValue.value
    await hr.run(
      {
        action: 'secret.rotate', targetType: 'secret',
        targetId: target.id, targetName: target.name,
        intent: { value },
      },
      (cred) => secretsApi.rotate(target.id, { value }, cred),
    )
    ElMessage.success('Secret 已轮换；旧值立即失效')
    rotateVisible.value = false
    rotateValue.value = ''
    await list.reload()
  } catch (e) {
    if (!isConfirmationCancelled(e)) rotateError.value = errorMessage(e)
  } finally {
    rotating.value = false
  }
}

async function remove(row: SecretMeta): Promise<void> {
  // SEC-007：删除密钥一律被后端设闸 → 统一二次确认弹窗（原因必填+凭据）承载确认，
  // 取代原轻量 ElMessageBox；取消时原请求绝不发送（幂等）
  try {
    await hr.run(
      { action: 'secret.delete', targetType: 'secret', targetId: row.id, targetName: row.name, intent: {} },
      (cred) => secretsApi.remove(row.id, cred),
    )
    ElMessage.success('已删除')
    await reloadAll()
  } catch (e) {
    if (isConfirmationCancelled(e)) return
    // DEF-016：后端删除守卫返回 409 SECRET_IN_USE（旧前端误判 IN_USE，真实后端从不返回该码）；
    // 文案逐字展示后端 message（与 referrers 查询同源，含绑定/引用处置指引），并刷新引用展示
    if (e instanceof ApiError && e.code === 'SECRET_IN_USE') {
      ElMessage.error(e.message)
      await reloadAll()
    } else {
      ElMessage.error(errorMessage(e))
    }
  }
}

// --- SEC-007：主密钥 rekey（全库重加密；闸门 target_id="all"，intent={}） ---------
const rekeying = ref(false)
async function rekey(): Promise<void> {
  rekeying.value = true
  try {
    await hr.run(
      { action: 'secret.rekey', targetType: 'secret', targetId: 'all', targetName: '全部密钥', intent: {} },
      (cred) => secretsApi.rekey(cred),
    )
    ElMessage.success('主密钥 rekey 完成：全部密钥已用新主密钥重加密')
    await reloadAll()
  } catch (e) {
    if (!isConfirmationCancelled(e)) ElMessage.error(errorMessage(e))
  } finally {
    rekeying.value = false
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
      <div v-if="canManage" class="secret-header-actions">
        <el-button type="warning" plain :loading="rekeying" data-test="rekey-btn" @click="rekey">主密钥 Rekey</el-button>
        <el-button type="primary" @click="openCreate">新建 Secret</el-button>
      </div>
    </div>

    <PageState
      :loading="list.loading.value"
      :error="list.error.value"
      :empty="list.isEmpty.value"
      empty-text="暂无 Secret"
      @retry="reloadAll"
    >
      <el-table :data="list.data.value?.items ?? []" stripe row-key="id">
        <el-table-column type="expand">
          <template #default="{ row }">
            <div style="padding: 8px 24px" :data-test="`secret-expand-${(row as SecretMeta).id}`">
              <!-- DEF-016：显式绑定（SecretBinding）与配置引用（secret_ref_id）分开如实展示 -->
              <div class="fa-muted" style="margin-bottom: 6px">显式绑定（{{ bindingsOf(row as SecretMeta).length }}）</div>
              <el-table v-if="bindingsOf(row as SecretMeta).length > 0" :data="bindingsOf(row as SecretMeta)" size="small" data-test="bindings-table">
                <el-table-column label="资源类型" width="110">
                  <template #default="{ row: b }">{{ resourceTypeLabel((b as SecretBinding).resource_type) }}</template>
                </el-table-column>
                <el-table-column label="资源 ID" min-width="200">
                  <template #default="{ row: b }"><span class="fa-mono">{{ (b as SecretBinding).resource_id }}</span></template>
                </el-table-column>
                <el-table-column prop="purpose" label="用途" width="140" />
              </el-table>
              <span v-else class="fa-muted">无显式绑定</span>

              <div class="fa-muted" style="margin: 10px 0 6px">配置引用（{{ refsCountLabel(row as SecretMeta) }}）</div>
              <el-table v-if="refsListOf(row as SecretMeta).length > 0" :data="refsListOf(row as SecretMeta)" size="small" data-test="referrers-table">
                <el-table-column label="资源类型" width="110">
                  <template #default="{ row: r }">{{ resourceTypeLabel((r as SecretReferrer).resource_type) }}</template>
                </el-table-column>
                <el-table-column label="名称" min-width="160">
                  <template #default="{ row: r }">{{ (r as SecretReferrer).name }}</template>
                </el-table-column>
                <el-table-column label="资源 ID" min-width="200">
                  <template #default="{ row: r }"><span class="fa-mono">{{ (r as SecretReferrer).resource_id }}</span></template>
                </el-table-column>
              </el-table>
              <span v-else-if="referrersOf(row as SecretMeta)" class="fa-muted">无配置引用</span>
              <span v-else class="fa-muted">{{ refsLoading ? '引用查询中…' : '配置引用未知' }}</span>

              <!-- fail-closed：任一来源查询失败 → 明示失败，绝不宣称可安全删除 -->
              <el-alert
                v-if="rowRefsError(row as SecretMeta)"
                type="error"
                :closable="false"
                style="margin-top: 8px"
                data-test="refs-error-hint"
                :title="`引用查询失败，无法确认是否可安全删除：${rowRefsError(row as SecretMeta)}`"
              />
              <span v-else-if="canSafelyDelete(row as SecretMeta)" class="fa-muted" style="display: inline-block; margin-top: 8px" data-test="safe-delete-hint">无引用，可安全删除</span>
              <el-alert
                v-else-if="(totalRefCount(row as SecretMeta) ?? 0) > 0"
                type="warning"
                :closable="false"
                style="margin-top: 8px"
                data-test="in-use-hint"
                title="该密钥仍被引用，删除将被服务端拒绝（409）；请先解除绑定/引用"
              />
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
          <template #default="{ row }">
            <!-- DEF-016：显式绑定 + 配置引用合计；无法确认时显示「未知」而非 0 -->
            <span :data-test="`ref-count-${(row as SecretMeta).id}`">{{ totalRefCount(row as SecretMeta) ?? '未知' }}</span>
          </template>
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
        @current-change="changePage"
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

    <!-- SEC-007 高风险操作统一二次确认（轮换/删除/rekey） -->
    <HighRiskConfirmDialog
      v-bind="hr.dialogProps.value"
      @confirm="hr.confirmAndExecute"
      @cancel="hr.cancel"
    />
  </div>
</template>

<style scoped lang="scss">
.secret-header-actions {
  display: flex;
  gap: 8px;
}
</style>