<script setup lang="ts">
/**
 * UI-02 工作台概览（B-08 显式降级）：后端无 /overview 聚合端点 ——
 * 本页由真实列表端点本地聚合：GET /runtimes、/nodes、/operations、/config-versions。
 * 计数口径：各列表取前 100 条采样（页面明示；B-12：契约 page_size 上限 100），禁止 mock 假装有聚合能力。
 * 在途任务数 = Σ RuntimeOut.in_flight_tasks（真实值，C-02 同源）。
 */
import { computed, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import { runtimesApi } from '@/api/modules/runtimes'
import { nodesApi } from '@/api/modules/nodes'
import { operationsApi } from '@/api/modules/operations'
import { configApi } from '@/api/modules/config'
import { errorMessage } from '@/composables/useAsyncData'
import { deviceStatusDisplay, DEVICE_STATUS_DISPLAY } from '@/utils/stateMachine'
import { formatDateTime, formatNumber, shortSha } from '@/utils/format'
import PageState from '@/components/PageState.vue'
import StatusTag from '@/components/StatusTag.vue'
import type { ConfigVersion, DeviceStatus, NodeInfo, Operation, RuntimeGroup, RuntimeInfo } from '@/api/types'

const router = useRouter()

const loading = ref(false)
const loadError = ref<string | null>(null)
const generatedAt = ref<string | null>(null)
const runtimes = ref<RuntimeInfo[]>([])
const runtimeTotal = ref(0)
const nodes = ref<NodeInfo[]>([])
const nodeTotal = ref(0)
const operations = ref<Operation[]>([])
const versions = ref<ConfigVersion[]>([])
const groups = ref<RuntimeGroup[]>([])
const groupFilter = ref('')

// B-12：契约 page_size 上限 100（原 200 超限 → 真实后端 400）；采样口径页面明示
const SAMPLE_LIMIT = 100

async function loadAll(): Promise<void> {
  loading.value = true
  loadError.value = null
  const results = await Promise.allSettled([
    runtimesApi.list({ page_size: SAMPLE_LIMIT }),
    nodesApi.list({ page_size: SAMPLE_LIMIT }),
    operationsApi.list({ page_size: SAMPLE_LIMIT }),
    configApi.versions.list({ page_size: SAMPLE_LIMIT }),
    runtimesApi.groups.list(),
  ])
  const [rt, nd, op, cv, gr] = results
  if (rt.status === 'fulfilled') { runtimes.value = rt.value.items; runtimeTotal.value = rt.value.total }
  if (nd.status === 'fulfilled') { nodes.value = nd.value.items; nodeTotal.value = nd.value.total }
  if (op.status === 'fulfilled') operations.value = op.value.items
  if (cv.status === 'fulfilled') versions.value = cv.value.items
  if (gr.status === 'fulfilled') groups.value = gr.value.items
  const failures = results.filter((r) => r.status === 'rejected') as PromiseRejectedResult[]
  if (failures.length > 0) {
    loadError.value = `部分数据加载失败：${failures.map((f) => errorMessage(f.reason)).join('；')}`
  }
  generatedAt.value = new Date().toISOString()
  loading.value = false
}

onMounted(() => loadAll())

const filteredRuntimes = computed(() => {
  const items = runtimes.value
  if (!groupFilter.value) return items
  return items.filter((r) => (r.group_ids ?? []).includes(groupFilter.value))
})

function countStatus(s: DeviceStatus): number {
  return runtimes.value.filter((r) => r.status === s).length
}

const DAY_MS = 24 * 3600 * 1000
const ops24h = computed(() => {
  const cutoff = Date.now() - DAY_MS
  return operations.value.filter((o) => Date.parse(o.created_at) >= cutoff)
})
const failed24h = computed(() => ops24h.value.filter((o) => o.status === 'failed').length)
const successRate24h = computed<number | null>(() => {
  const terminal = ops24h.value.filter((o) => o.status === 'succeeded' || o.status === 'failed')
  if (terminal.length === 0) return null
  return terminal.filter((o) => o.status === 'succeeded').length / terminal.length
})
const inFlightTotal = computed(() =>
  runtimes.value.reduce((sum, r) => sum + (typeof r.in_flight_tasks === 'number' ? r.in_flight_tasks : 0), 0),
)
// BUG-R4-001 同源核查：待发布=draft 版本；apply_status 只有 ''/applying/applied/failed/rolled_back，
// 旧写法 apply_status==='draft' 恒为 0（误用字段），改判生命周期 status
const pendingPublishes = computed(() => versions.value.filter((v) => v.status === 'draft').length)

const cards = computed(() => [
  { label: 'Runtime 在线', value: countStatus('online'), type: 'success' as const, to: '/runtimes?status=online' },
  { label: 'Runtime 降级', value: countStatus('degraded'), type: 'warning' as const, to: '/runtimes?status=degraded' },
  { label: 'Runtime 离线', value: countStatus('offline'), type: 'danger' as const, to: '/runtimes?status=offline' },
  {
    label: 'Node 在线 / 总数',
    value: `${nodes.value.filter((n) => n.status === 'online').length} / ${nodeTotal.value}`,
    type: 'primary' as const,
    to: '/nodes',
  },
  { label: '在途任务', value: inFlightTotal.value, type: 'primary' as const, to: '/operations' },
  { label: '24h 失败操作', value: failed24h.value, type: 'danger' as const, to: '/operations?status=failed' },
  {
    label: '24h 成功率',
    value: successRate24h.value === null ? '—' : `${(successRate24h.value * 100).toFixed(1)}%`,
    type: 'success' as const,
    to: '/operations',
  },
  { label: '待发布版本（draft）', value: pendingPublishes.value, type: 'warning' as const, to: '/config-publish' },
])

const statusOrder: DeviceStatus[] = ['online', 'degraded', 'offline', 'pending', 'revoked']

function drill(to: string): void {
  void router.push(to)
}
</script>

<template>
  <div class="fa-page">
    <div class="fa-page-header">
      <div>
        <h2 class="fa-page-title">工作台概览</h2>
        <p class="fa-page-desc">
          后端无 /overview 聚合端点：本页由 runtimes / nodes / operations / config-versions 真实列表本地聚合
          （各取前 {{ SAMPLE_LIMIT }} 条采样）· 聚合时间 {{ formatDateTime(generatedAt) }}（非实时推送）
        </p>
      </div>
      <el-button :icon="'Refresh'" @click="loadAll">刷新</el-button>
    </div>
    <el-alert
      v-if="loadError"
      type="warning"
      :title="loadError"
      :closable="false"
      style="margin-bottom: 12px"
    />
    <PageState :loading="loading" :error="null" @retry="loadAll">
      <div class="overview-cards">
        <div
          v-for="c in cards"
          :key="c.label"
          class="overview-card"
          :class="`overview-card-${c.type}`"
          role="button"
          tabindex="0"
          :aria-label="`${c.label}：${typeof c.value === 'number' ? formatNumber(c.value) : c.value}，回车下钻查看`"
          @click="drill(c.to)"
          @keyup.enter="drill(c.to)"
          @keyup.space.prevent="drill(c.to)"
        >
          <div class="overview-card-value">{{ typeof c.value === 'number' ? formatNumber(c.value) : c.value }}</div>
          <div class="overview-card-label">{{ c.label }}</div>
        </div>
      </div>
    </PageState>
    <el-card shadow="never" class="overview-section">
      <template #header>
        <div class="overview-section-head">
          <span>Runtime 状态分布（共 {{ runtimeTotal }} 个，按组过滤）</span>
          <el-select v-model="groupFilter" placeholder="全部资源组" clearable style="width: 220px">
            <el-option v-for="g in groups" :key="g.id" :label="g.name" :value="g.id" />
          </el-select>
        </div>
      </template>
      <PageState
        :loading="loading"
        :error="null"
        :empty="filteredRuntimes.length === 0"
        empty-text="该筛选条件下暂无 Runtime"
        @retry="loadAll"
      >
        <el-table :data="filteredRuntimes" size="small" border>
          <el-table-column prop="name" label="名称" min-width="150">
            <template #default="{ row }">
              <el-button link type="primary" :aria-label="`查看 Runtime ${row.name} 详情`" @click="router.push(`/runtimes/${row.id}`)">{{ row.name }}</el-button>
            </template>
          </el-table-column>
          <el-table-column label="状态" width="100">
            <template #default="{ row }">
              <StatusTag :display="deviceStatusDisplay(row.status)" />
            </template>
          </el-table-column>
          <el-table-column label="Node" min-width="120">
            <template #default="{ row }"><span class="fa-mono">{{ row.node_id ?? '—' }}</span></template>
          </el-table-column>
          <el-table-column label="期望 / 实际版本" width="150">
            <template #default="{ row }">
              {{ row.desired_version_id ? shortSha(row.desired_version_id) : '—' }} /
              {{ row.applied_version_id ? shortSha(row.applied_version_id) : '—' }}
            </template>
          </el-table-column>
          <el-table-column label="在途任务" width="90">
            <template #default="{ row }">{{ row.in_flight_tasks ?? '未知' }}</template>
          </el-table-column>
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

  /* MINOR-2：键盘焦点可见样式（可访问性） */
  &:focus-visible {
    outline: 2px solid var(--fa-primary);
    outline-offset: 2px;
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