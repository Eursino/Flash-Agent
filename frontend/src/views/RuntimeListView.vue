<script setup lang="ts">
/**
 * UI-03 Runtime 列表：搜索 / 筛选 / 标签 / 排序 / 分页 / 批量操作。
 * 危险操作走确认对话框 → 创建 Job → 跳转运维中心跟踪。
 */
import { computed, onMounted, reactive, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import { runtimesApi } from '@/api/modules/runtimes'
import { operationsApi } from '@/api/modules/operations'
import { useAsyncData, errorMessage } from '@/composables/useAsyncData'
import { useAuthStore } from '@/stores/auth'
import { DEVICE_STATUS_DISPLAY } from '@/utils/stateMachine'
import { formatDateTime, newIdempotencyKey, relativeTime } from '@/utils/format'
import PageState from '@/components/PageState.vue'
import StatusTag from '@/components/StatusTag.vue'
import OperationConfirmDialog from '@/components/OperationConfirmDialog.vue'
import TokenOnceDialog from '@/components/TokenOnceDialog.vue'
import type {
  DeviceStatus,
  EnrollmentCreated,
  Page,
  RuntimeGroup,
  RuntimeInfo,
  RuntimeQuery,
} from '@/api/types'

const router = useRouter()
const route = useRoute()
const auth = useAuthStore()

const query = reactive<RuntimeQuery & { page: number; page_size: number }>({
  page: 1,
  page_size: 20,
  keyword: '',
  status: (route.query.status as DeviceStatus) || undefined,
  group_id: undefined,
  tag: undefined,
  sort_by: 'created_at',
  sort_order: 'desc',
})

const list = useAsyncData<Page<RuntimeInfo>>(
  () => runtimesApi.list({ ...query }),
  (p) => p.items.length === 0,
)
const groups = ref<RuntimeGroup[]>([])
const selection = ref<RuntimeInfo[]>([])

onMounted(async () => {
  await list.reload()
  try {
    groups.value = (await runtimesApi.groups.list()).items
  } catch {
    groups.value = []
  }
})

function search(): void {
  query.page = 1
  void list.reload()
}

function onSort({ prop, order }: { prop: string | null; order: string | null }): void {
  if (!order) return
  query.sort_by = prop ?? undefined
  query.sort_order = order === 'ascending' ? 'asc' : 'desc'
  void list.reload()
}

const allTags = computed(() => {
  const set = new Set<string>()
  for (const r of list.data.value?.items ?? []) r.tags.forEach((t) => set.add(t))
  return [...set]
})

// --- 注册凭证（一次性） ---
const tokenVisible = ref(false)
const enrollment = ref<EnrollmentCreated | null>(null)
async function issueToken(row: RuntimeInfo): Promise<void> {
  try {
    enrollment.value = await runtimesApi.createEnrollment(row.id)
    tokenVisible.value = true
  } catch (e) {
    ElMessage.error(errorMessage(e))
  }
}

// --- 危险操作：确认 → Job → 跳转 ---
const confirmVisible = ref(false)
const confirmTarget = ref<RuntimeInfo | null>(null)
const batchMode = ref(false)

function askRestart(row: RuntimeInfo): void {
  batchMode.value = false
  confirmTarget.value = row
  confirmVisible.value = true
}

function askBatchRestart(): void {
  if (selection.value.length === 0) return
  batchMode.value = true
  confirmTarget.value = selection.value[0]
  confirmVisible.value = true
}

async function onConfirm(payload: { reason: string; grace_period_seconds: number }): Promise<void> {
  const targets = batchMode.value ? selection.value : confirmTarget.value ? [confirmTarget.value] : []
  try {
    let firstJobId = ''
    for (const rt of targets) {
      const op = await operationsApi.createForRuntime(
        rt.id,
        {
          type: 'restart',
          reason: payload.reason,
          grace_period_seconds: payload.grace_period_seconds,
          require_healthy_after: true,
        },
        { idempotencyKey: newIdempotencyKey() },
      )
      if (!firstJobId) firstJobId = op.id
    }
    confirmVisible.value = false
    ElMessage.success(`已创建 ${targets.length} 个重启 Job，跳转跟踪`)
    void router.push(`/operations?job=${firstJobId}`)
  } catch (e) {
    ElMessage.error(errorMessage(e))
  }
}

async function removeRuntime(row: RuntimeInfo): Promise<void> {
  try {
    await ElMessageBox.confirm(
      `确认删除 Runtime「${row.name}」？仅离线/已注销的 Runtime 可删除，删除后不可恢复。`,
      '删除 Runtime',
      { type: 'warning', confirmButtonText: '删除', confirmButtonClass: 'el-button--danger' },
    )
  } catch {
    return
  }
  try {
    await runtimesApi.remove(row.id)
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
        <h2 class="fa-page-title">Runtime 列表</h2>
        <p class="fa-page-desc">共 {{ list.data.value?.total ?? 0 }} 个 Runtime · 支持排序与分页</p>
      </div>
      <div class="rt-actions">
        <el-button
          v-if="auth.hasPermission('runtime:operate')"
          :disabled="selection.length === 0"
          @click="askBatchRestart"
        >
          批量重启（{{ selection.length }}）
        </el-button>
        <el-button
          v-if="auth.hasPermission('runtime:register')"
          type="primary"
          :icon="'Plus'"
          @click="router.push('/runtimes/register')"
        >
          注册 Runtime
        </el-button>
      </div>
    </div>

    <el-card shadow="never">
      <div class="rt-filters">
        <el-input
          v-model="query.keyword"
          placeholder="搜索名称 / ID…"
          clearable
          style="width: 220px"
          @keyup.enter="search"
          @clear="search"
        />
        <el-select v-model="query.status" placeholder="状态" clearable style="width: 130px" @change="search">
          <el-option v-for="(d, s) in DEVICE_STATUS_DISPLAY" :key="s" :label="d.label" :value="s" />
        </el-select>
        <el-select v-model="query.group_id" placeholder="资源组" clearable style="width: 170px" @change="search">
          <el-option v-for="g in groups" :key="g.id" :label="g.name" :value="g.id" />
        </el-select>
        <el-select v-model="query.tag" placeholder="标签" clearable style="width: 150px" @change="search">
          <el-option v-for="t in allTags" :key="t" :label="t" :value="t" />
        </el-select>
        <el-button type="primary" plain @click="search">查询</el-button>
      </div>

      <PageState
        :loading="list.loading.value"
        :error="list.error.value"
        :empty="list.isEmpty.value"
        empty-text="暂无 Runtime，点击右上角注册"
        @retry="list.reload()"
      >
        <el-table
          :data="list.data.value?.items ?? []"
          border
          size="default"
          @sort-change="onSort"
          @selection-change="(rows: RuntimeInfo[]) => (selection = rows)"
        >
          <el-table-column type="selection" width="42" />
          <el-table-column prop="name" label="名称" min-width="160" sortable="custom">
            <template #default="{ row }">
              <el-button link type="primary" @click="router.push(`/runtimes/${row.id}`)">{{ row.name }}</el-button>
              <div class="rt-id">{{ row.id }}</div>
            </template>
          </el-table-column>
          <el-table-column prop="status" label="状态" width="95" sortable="custom">
            <template #default="{ row }">
              <StatusTag :display="DEVICE_STATUS_DISPLAY[row.status as DeviceStatus]" />
            </template>
          </el-table-column>
          <el-table-column label="标签" min-width="130">
            <template #default="{ row }">
              <el-tag v-for="t in row.tags" :key="t" size="small" type="info" class="rt-tag">{{ t }}</el-tag>
              <span v-if="row.tags.length === 0" class="rt-muted">—</span>
            </template>
          </el-table-column>
          <el-table-column prop="node_name" label="Node" min-width="110" />
          <el-table-column label="期望 / 实际" width="105">
            <template #default="{ row }">
              <span :class="{ 'rt-drift': row.desired_version_no !== row.applied_version_no }">
                v{{ row.desired_version_no ?? '—' }} / v{{ row.applied_version_no ?? '—' }}
              </span>
            </template>
          </el-table-column>
          <el-table-column prop="last_seen_at" label="Last Seen" width="150" sortable="custom">
            <template #default="{ row }">
              <span :title="formatDateTime(row.last_seen_at)">{{ relativeTime(row.last_seen_at) }}</span>
            </template>
          </el-table-column>
          <el-table-column prop="created_at" label="创建时间" width="160" sortable="custom">
            <template #default="{ row }">{{ formatDateTime(row.created_at) }}</template>
          </el-table-column>
          <el-table-column label="操作" width="230" fixed="right">
            <template #default="{ row }">
              <el-button link type="primary" size="small" @click="router.push(`/runtimes/${row.id}`)">详情</el-button>
              <el-button
                v-if="auth.hasPermission('runtime:register') && (row.status === 'pending' || row.status === 'offline')"
                link
                type="primary"
                size="small"
                @click="issueToken((row as RuntimeInfo))"
              >
                注册凭证
              </el-button>
              <el-button
                v-if="auth.hasPermission('runtime:operate') && row.status !== 'revoked'"
                link
                type="warning"
                size="small"
                @click="askRestart((row as RuntimeInfo))"
              >
                重启
              </el-button>
              <el-button
                v-if="auth.hasPermission('runtime:delete')"
                link
                type="danger"
                size="small"
                @click="removeRuntime((row as RuntimeInfo))"
              >
                删除
              </el-button>
            </template>
          </el-table-column>
        </el-table>
        <el-pagination
          v-model:current-page="query.page"
          v-model:page-size="query.page_size"
          :total="list.data.value?.total ?? 0"
          :page-sizes="[10, 20, 50]"
          layout="total, sizes, prev, pager, next"
          class="rt-pagination"
          @current-change="list.reload()"
          @size-change="search"
        />
      </PageState>
    </el-card>

    <OperationConfirmDialog
      v-model="confirmVisible"
      operation-type="restart"
      :runtime="confirmTarget"
      :node="null"
      @confirm="onConfirm"
    />
    <TokenOnceDialog v-model="tokenVisible" :enrollment="enrollment" />
  </div>
</template>

<style scoped lang="scss">
.rt-actions {
  display: flex;
  gap: 8px;
}
.rt-filters {
  display: flex;
  gap: 10px;
  margin-bottom: 12px;
  flex-wrap: wrap;
}
.rt-id {
  font-size: 11px;
  color: var(--fa-text-secondary);
}
.rt-tag {
  margin-right: 4px;
}
.rt-muted {
  color: var(--fa-text-secondary);
}
.rt-drift {
  color: var(--fa-warning);
  font-weight: 600;
}
.rt-pagination {
  margin-top: 12px;
  justify-content: flex-end;
}
</style>