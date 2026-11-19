<script setup lang="ts">
/**
 * UI-02 工作台概览：状态与 API 一致（/overview 聚合），无虚假实时；
 * 支持按组过滤 Runtime 与指标下钻。
 */
import { computed, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import { overviewApi, type OverviewData } from '@/api/modules/overview'
import { runtimesApi } from '@/api/modules/runtimes'
import { useAsyncData } from '@/composables/useAsyncData'
import { DEVICE_STATUS_DISPLAY } from '@/utils/stateMachine'
import { formatDateTime, formatNumber } from '@/utils/format'
import PageState from '@/components/PageState.vue'
import StatusTag from '@/components/StatusTag.vue'
import type { DeviceStatus, RuntimeGroup, RuntimeInfo } from '@/api/types'

const router = useRouter()

const overview = useAsyncData<OverviewData>(() => overviewApi.get())
const runtimeList = useAsyncData<{ items: RuntimeInfo[] }>(() =>
  runtimesApi.list({ page_size: 200 }).then((p) => ({ items: p.items })),
)
const groups = ref<RuntimeGroup[]>([])
const groupFilter = ref('')

onMounted(async () => {
  await Promise.all([overview.reload(), runtimeList.reload()])
  try {
    groups.value = (await runtimesApi.groups.list()).items
  } catch {
    groups.value = []
  }
})

const filteredRuntimes = computed(() => {
  const items = runtimeList.data.value?.items ?? []
  if (!groupFilter.value) return items
  return items.filter((r) => r.group_ids.includes(groupFilter.value))
})

const cards = computed(() => {
  const d = overview.data.value
  if (!d) return []
  return [
    { label: 'Runtime 在线', value: d.runtime_by_status.online ?? 0, type: 'success' as const, to: '/runtimes?status=online' },
    { label: 'Runtime 降级', value: d.runtime_by_status.degraded ?? 0, type: 'warning' as const, to: '/runtimes?status=degraded' },
    { label: 'Runtime 离线', value: d.runtime_by_status.offline ?? 0, type: 'danger' as const, to: '/runtimes?status=offline' },
    { label: 'Node 在线 / 总数', value: `${d.node_online} / ${d.node_total}`, type: 'primary' as const, to: '/nodes' },
    { label: '在途任务', value: d.running_tasks, type: 'primary' as const, to: '/operations' },
    { label: '24h 失败操作', value: d.failed_operations_24h, type: 'danger' as const, to: '/operations?status=failed' },
    {
      label: '24h 成功率',
      value: d.success_rate_24h === null ? '—' : `${(d.success_rate_24h * 100).toFixed(1)}%`,
      type: 'success' as const,
      to: '/operations',
    },
    { label: '待发布任务', value: d.pending_publishes, type: 'warning' as const, to: '/config-publish' },
  ]
})

const statusOrder: DeviceStatus[] = ['online', 'degraded', 'offline', 'pending', 'revoked']

function drill(to: string): void {
  void router.push(to)
}

async function refreshAll(): Promise<void> {
  await Promise.all([overview.reload(), runtimeList.reload()])
}
</script>

<template>
  <div class="fa-page">
    <div class="fa-page-header">
      <div>
        <h2 class="fa-page-title">工作台概览</h2>
        <p class="fa-page-desc">
          数据来自 /overview 聚合接口 · 生成时间 {{ formatDateTime(overview.data.value?.generated_at) }}（非实时推送）
        </p>
      </div>
      <el-button :icon="'Refresh'" @click="refreshAll">刷新</el-button>
    </div>

    <PageState :loading="overview.loading.value" :error="overview.error.value" @retry="overview.reload()">
      <div class="overview-cards">
        <div
          v-for="c in cards"
          :key="c.label"
          class="overview-card"
          :class="`overview-card-${c.type}`"
          role="button"
          tabindex="0"
          @click="drill(c.to)"
          @keyup.enter="drill(c.to)"
        >
          <div class="overview-card-value">{{ typeof c.value === 'number' ? formatNumber(c.value) : c.value }}</div>
          <div class="overview-card-label">{{ c.label }}</div>
        </div>
      </div>
    </PageState>

    <el-card shadow="never" class="overview-section">
      <template #header>
        <div class="overview-section-head">
          <span>Runtime 状态分布（按组过滤）</span>
          <el-select v-model="groupFilter" placeholder="全部资源组" clearable style="width: 220px">
            <el-option v-for="g in groups" :key="g.id" :label="g.name" :value="g.id" />
          </el-select>
        </div>
      </template>
      <PageState
        :loading="runtimeList.loading.value"
        :error="runtimeList.error.value"
        :empty="filteredRuntimes.length === 0"
        empty-text="该筛选条件下暂无 Runtime"
        @retry="runtimeList.reload()"
      >
        <el-table :data="filteredRuntimes" size="small" border>
          <el-table-column prop="name" label="名称" min-width="150">
            <template #default="{ row }">
              <el-button link type="primary" @click="router.push(`/runtimes/${row.id}`)">{{ row.name }}</el-button>
            </template>
          </el-table-column>
          <el-table-column label="状态" width="100">
            <template #default="{ row }">
              <StatusTag :display="DEVICE_STATUS_DISPLAY[row.status as DeviceStatus]" />
            </template>
          </el-table-column>
          <el-table-column prop="node_name" label="Node" min-width="120" />
          <el-table-column label="期望 / 实际版本" width="140">
            <template #default="{ row }">
              v{{ row.desired_version_no ?? '—' }} / v{{ row.applied_version_no ?? '—' }}
            </template>
          </el-table-column>
          <el-table-column prop="in_flight_tasks" label="在途任务" width="90" />
          <el-table-column label="Last Seen" width="170">
            <template #default="{ row }">{{ formatDateTime(row.last_seen_at) }}</template>
          </el-table-column>
        </el-table>
        <div class="overview-status-summary">
          <span v-for="s in statusOrder" :key="s" class="overview-status-item">
            <StatusTag :display="DEVICE_STATUS_DISPLAY[s]" />
            × {{ filteredRuntimes.filter((r) => r.status === s).length }}
          </span>
        </div>
      </PageState>
    </el-card>
  </div>
</template>

<style scoped lang="scss">
.overview-cards {
  display: grid;
  grid-template-columns: repeat(4, 1fr);
  gap: 12px;
  margin-bottom: 16px;
}
.overview-card {
  background: #fff;
  border: 1px solid var(--fa-border);
  border-radius: 8px;
  padding: 16px;
  cursor: pointer;
  transition: box-shadow 0.15s;

  &:hover {
    box-shadow: 0 4px 14px rgba(15, 23, 42, 0.08);
  }
}
.overview-card-value {
  font-size: 26px;
  font-weight: 700;
}
.overview-card-label {
  color: var(--fa-text-secondary);
  font-size: 12px;
  margin-top: 4px;
}
.overview-card-success .overview-card-value { color: var(--fa-success); }
.overview-card-warning .overview-card-value { color: var(--fa-warning); }
.overview-card-danger .overview-card-value { color: var(--fa-danger); }
.overview-card-primary .overview-card-value { color: var(--fa-primary); }
.overview-section {
  margin-bottom: 16px;
}
.overview-section-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
}
.overview-status-summary {
  display: flex;
  gap: 18px;
  margin-top: 10px;
}
.overview-status-item {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 13px;
}
</style>