<script setup lang="ts">
/** UI-15 Job / 操作状态页：操作列表 + 详情（阶段事件时间线、逐 Runtime 结果、健康检查结论）；
 *  WebSocket 事件 + 有界轮询兜底；「未知」状态显式提示（OPS-005）。
 *  契约对齐（M-04）：GET /operations 仅 runtime_id/status/operation_type/page/page_size（无排序参数）；
 *  OperationOut lean：requested_by/runtime_id/node_id（无 *_name/idempotency_key），
 *  Runtime 名称由已加载列表 join 推导；status 安全查表。 */
import { computed, onMounted, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { operationsApi } from '@/api/modules/operations'
import { runtimesApi } from '@/api/modules/runtimes'
import { useAsyncData } from '@/composables/useAsyncData'
import { useJobWatch } from '@/composables/useJobWatch'
import { formatDateTime, formatDurationMs } from '@/utils/format'
import {
  OPERATION_DISPLAY, OPERATION_TYPE_LABELS, isTerminalOperation,
  isUncertainOperation, operationDisplay, phaseLabel,
} from '@/utils/stateMachine'
import PageState from '@/components/PageState.vue'
import StatusTag from '@/components/StatusTag.vue'
import JobProgressPanel from '@/components/JobProgressPanel.vue'
import ManualCommandPanel from '@/components/ManualCommandPanel.vue'
import { parseManualFallback } from '@/utils/provisioning'
import type { Operation, OperationStatus, OperationType, Page, RuntimeInfo } from '@/api/types'

const route = useRoute()

const runtimes = ref<RuntimeInfo[]>([])
const runtimeFilter = ref('')
const statusFilter = ref<OperationStatus | ''>('')
const typeFilter = ref<OperationType | ''>('')
const page = ref(1)
const pageSize = ref(20)

const list = useAsyncData<Page<Operation>>(
  () => operationsApi.list({
    page: page.value, page_size: pageSize.value,
    runtime_id: runtimeFilter.value || undefined,
    status: statusFilter.value || undefined,
    operation_type: typeFilter.value || undefined,
  }),
  (p) => p.items.length === 0,
)
watch([runtimeFilter, statusFilter, typeFilter], () => { page.value = 1; void list.reload() })

/** OperationOut 无 runtime_name：用已加载 Runtime 列表 join，回退 ID */
function runtimeLabel(id: string | null | undefined): string {
  if (!id) return '—'
  return runtimes.value.find((r) => r.id === id)?.name ?? id
}

// --- 详情 -------------------------------------------------------------------
const detailVisible = ref(false)
const detailId = ref<string | null>(null)
const detailWatch = useJobWatch<Operation>(
  detailId,
  (id) => operationsApi.get(id),
  (status) => isTerminalOperation(status),
  'operation_progress',
  // R2-MAJOR-1：终态须取到完整 result 再停轮询（不以 status 早退丢 result_json）
  (op) => op.result != null,
)
const op = computed(() => detailWatch.data.value)
const uncertain = computed(() => (op.value ? isUncertainOperation(op.value.status) : false))
const healthyAfter = computed<boolean | null>(() => {
  const h = op.value?.result?.healthy_after
  return typeof h === 'boolean' ? h : null
})
const resultSummary = computed(() => {
  const s = op.value?.result?.summary
  return typeof s === 'string' ? s : ''
})
/** W4-FIX P2-1：失败/被拒终态 result.manual_fallback → 人工出口面板（可复制）；
 *  command="" 时 ManualCommandPanel 只给 message 引导（MAJOR-3 同源）。 */
const detailFallback = computed(() => parseManualFallback(op.value?.result))

function openDetail(id: string): void {
  detailId.value = id
  detailVisible.value = true
}
watch(detailVisible, (v) => { if (!v) { detailWatch.stop(); detailId.value = null } })

const duration = computed(() => {
  if (!op.value?.started_at) return null
  const end = op.value.finished_at ? Date.parse(op.value.finished_at) : Date.now()
  return end - Date.parse(op.value.started_at)
})

onMounted(async () => {
  try {
    runtimes.value = await runtimesApi.listAll()
  } catch { runtimes.value = [] }
  await list.reload()
  const q = route.query.job
  if (typeof q === 'string' && q) openDetail(q)
})
</script>

<template>
  <div class="fa-page">
    <div class="fa-page-header">
      <div>
        <h2 class="fa-page-title">Job / 操作状态</h2>
        <p class="fa-page-desc">配置应用 / 重启 / 重建等异步操作：阶段事件、逐 Runtime 结果与健康检查结论（UI-15，OPS-001～005）</p>
      </div>
      <el-button @click="list.reload()">刷新</el-button>
    </div>
    <div class="fa-toolbar">
      <el-select v-model="runtimeFilter" clearable filterable placeholder="按 Runtime" style="width: 200px">
        <el-option v-for="r in runtimes" :key="r.id" :label="r.name" :value="r.id" />
      </el-select>
      <el-select v-model="typeFilter" clearable placeholder="按类型" style="width: 170px">
        <el-option v-for="(label, t) in OPERATION_TYPE_LABELS" :key="t" :label="label" :value="t" />
      </el-select>
      <el-select v-model="statusFilter" clearable placeholder="按状态" style="width: 140px">
        <el-option v-for="(d, s) in OPERATION_DISPLAY" :key="s" :label="d.label" :value="s" />
      </el-select>
    </div>

    <PageState :loading="list.loading.value" :error="list.error.value" :empty="list.isEmpty.value" empty-text="暂无操作记录" @retry="list.reload()">
      <el-table :data="list.data.value?.items ?? []" border stripe>
        <el-table-column label="类型" width="130">
          <template #default="{ row }">{{ OPERATION_TYPE_LABELS[row.operation_type] ?? row.operation_type }}</template>
        </el-table-column>
        <el-table-column label="目标" min-width="150">
          <template #default="{ row }">
            <span v-if="row.runtime_id">{{ runtimeLabel(row.runtime_id) }}</span>
            <span v-else class="fa-mono">{{ row.node_id ?? '—' }}</span>
          </template>
        </el-table-column>
        <el-table-column label="状态" width="110">
          <template #default="{ row }"><StatusTag :display="operationDisplay(row.status)" /></template>
        </el-table-column>
        <el-table-column label="阶段" width="140">
          <template #default="{ row }">{{ phaseLabel(row.phase) }}</template>
        </el-table-column>
        <el-table-column label="发起人" width="110">
          <template #default="{ row }">{{ row.requested_by ?? '—' }}</template>
        </el-table-column>
        <el-table-column label="创建时间" width="170">
          <template #default="{ row }">{{ formatDateTime(row.created_at) }}</template>
        </el-table-column>
        <el-table-column label="操作" width="90" fixed="right">
          <template #default="{ row }">
            <el-button link type="primary" @click="openDetail(row.id)">详情</el-button>
          </template>
        </el-table-column>
      </el-table>
      <el-pagination
        v-model:current-page="page"
        v-model:page-size="pageSize"
        :total="list.data.value?.total ?? 0"
        layout="total, sizes, prev, pager, next"
        style="margin-top: 12px; justify-content: flex-end"
        @current-change="list.reload()"
        @size-change="page = 1; list.reload()"
      />
    </PageState>

    <!-- 详情 -->
    <el-dialog v-model="detailVisible" title="Job 详情" width="860px" destroy-on-close>
      <div v-if="detailWatch.error.value" class="fa-error">{{ detailWatch.error.value }}</div>
      <div v-if="!op" v-loading="true" style="min-height: 200px" />
      <template v-else>
        <el-alert
          v-if="uncertain"
          type="warning"
          title="操作结果未知：与执行端的连接曾中断，最终状态以 Runtime 上报为准，请勿重复发起相同操作。"
          :closable="false"
          style="margin-bottom: 12px"
        />
        <div class="fa-toolbar">
          <StatusTag :display="operationDisplay(op.status)" />
          <span>{{ OPERATION_TYPE_LABELS[op.operation_type] ?? op.operation_type }}</span>
          <span class="fa-muted">{{ op.runtime_id ? runtimeLabel(op.runtime_id) : (op.node_id ?? '') }}</span>
          <el-tag v-if="detailWatch.polling.value" type="info" size="small">轮询中（{{ detailWatch.pollsUsed.value }}/150）</el-tag>
          <span class="fa-muted">耗时 {{ formatDurationMs(duration) }}</span>
        </div>
        <JobProgressPanel :operation-id="detailId" />
        <el-descriptions :column="2" border size="small" style="margin-top: 12px">
          <el-descriptions-item label="Job ID">{{ op.id }}</el-descriptions-item>
          <el-descriptions-item label="目标">
            <span class="fa-mono">{{ op.runtime_id ?? op.node_id ?? '—' }}</span>
          </el-descriptions-item>
          <el-descriptions-item label="发起人">{{ op.requested_by ?? '—' }}</el-descriptions-item>
          <el-descriptions-item label="创建时间">{{ formatDateTime(op.created_at) }}</el-descriptions-item>
          <el-descriptions-item label="开始时间">{{ formatDateTime(op.started_at) }}</el-descriptions-item>
          <el-descriptions-item label="结束时间">{{ formatDateTime(op.finished_at) }}</el-descriptions-item>
          <el-descriptions-item v-if="op.error_code" label="错误码">{{ op.error_code }}</el-descriptions-item>
          <el-descriptions-item v-if="op.error_message" label="错误信息">{{ op.error_message }}</el-descriptions-item>
        </el-descriptions>
        <template v-if="op.result">
          <el-divider content-position="left">结果</el-divider>
          <p v-if="resultSummary">{{ resultSummary }}</p>
          <p v-if="healthyAfter !== null">
            <span class="fa-muted">操作后健康检查：</span>
            <el-tag :type="healthyAfter ? 'success' : 'danger'" size="small">
              {{ healthyAfter ? '通过' : '未通过' }}
            </el-tag>
          </p>
          <!-- W4-FIX P2-1：失败终态人工出口（镜像 backend result_json.manual_fallback） -->
          <div v-if="detailFallback" data-test="op-manual-fallback">
            <el-divider content-position="left">人工出口</el-divider>
            <ManualCommandPanel
              :command="detailFallback.command"
              :message="detailFallback.message"
              :endpoint="detailFallback.endpoint"
              test-id="op-fallback"
            />
          </div>
        </template>
      </template>
    </el-dialog>
  </div>
</template>