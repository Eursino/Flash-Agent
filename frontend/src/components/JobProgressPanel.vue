<script setup lang="ts">
/**
 * Job 进度面板（§6.3 / §7.6）：WebSocket 事件 + 有界轮询兜底；
 * 展示阶段事件时间线、逐 Runtime 结果与健康检查结论。
 * 契约对齐（M-04）：OperationOut lean —— requested_by/runtime_id/node_id（无 *_name）；
 * result 为自由 dict，per_runtime 经 Array.isArray 收窄后展示；status 安全查表。
 */
import { computed, toRef } from 'vue'
import { operationsApi } from '@/api/modules/operations'
import { useJobWatch } from '@/composables/useJobWatch'
import {
  OPERATION_TYPE_LABELS,
  isTerminalOperation,
  operationDisplay,
  phaseLabel,
} from '@/utils/stateMachine'
import { formatDateTime, formatDurationMs } from '@/utils/format'
import StatusTag from './StatusTag.vue'
import type { Operation } from '@/api/types'

const props = defineProps<{ operationId: string | null }>()
const idRef = toRef(props, 'operationId')

const { data, error, polling, pollsUsed, terminal, refresh, renew } = useJobWatch<Operation>(
  idRef,
  (id) => operationsApi.get(id),
  (status) => isTerminalOperation(status),
  'operation_progress',
  // R2-MAJOR-1：终态须取到完整 result 再停轮询（不以 status 早退丢 result_json）
  (op) => op.result != null,
)

const op = data
const statusDisplay = computed(() =>
  op.value ? operationDisplay(op.value.status) : null,
)
const duration = computed(() => {
  if (!op.value?.started_at) return null
  const end = op.value.finished_at ? Date.parse(op.value.finished_at) : Date.now()
  return end - Date.parse(op.value.started_at)
})

/** result.per_runtime 自由 dict → 收窄为行数组（M-04：禁止对 unknown 直接取属性） */
interface PerRuntimeRow {
  runtime_id?: string
  runtime_name?: string
  status?: string
  version_no?: number | null
  error_code?: string | null
  message?: string
}
const perRuntime = computed<PerRuntimeRow[]>(() => {
  const raw = op.value?.result?.per_runtime
  if (!Array.isArray(raw)) return []
  return raw.filter((r): r is PerRuntimeRow => typeof r === 'object' && r !== null)
})
const resultSummary = computed(() => {
  const s = op.value?.result?.summary
  return typeof s === 'string' ? s : ''
})
const healthyAfter = computed<boolean | null>(() => {
  const h = op.value?.result?.healthy_after
  return typeof h === 'boolean' ? h : null
})

const PER_RUNTIME_TAG: Record<string, 'success' | 'danger' | 'warning' | 'info' | 'primary'> = {
  pending: 'info',
  applying: 'primary',
  applied: 'success',
  failed: 'danger',
  skipped: 'warning',
}
const PER_RUNTIME_LABEL: Record<string, string> = {
  pending: '等待中',
  applying: '应用中',
  applied: '已应用',
  failed: '失败',
  skipped: '跳过',
}
function perTag(status: string | undefined): 'success' | 'danger' | 'warning' | 'info' | 'primary' {
  return (status && PER_RUNTIME_TAG[status]) || 'info'
}
function perLabel(status: string | undefined): string {
  return (status && PER_RUNTIME_LABEL[status]) || status || '未知'
}
</script>

<template>
  <div class="job-panel" v-loading="!op && polling">
    <el-alert v-if="error" type="warning" :closable="false" show-icon class="job-error">
      {{ error }}
      <el-button link type="primary" @click="refresh">手动刷新</el-button>
      <!-- N-m6：仅在轮询耗尽停止（polling=false）且未终态时显示续期，而非 !terminal 恒显示 -->
      <el-button v-if="!terminal && !polling" link type="primary" @click="renew">续期轮询</el-button>
    </el-alert>

    <template v-if="op">
      <div class="job-head">
        <StatusTag :display="statusDisplay" />
        <span class="job-type">{{ OPERATION_TYPE_LABELS[op.operation_type] ?? op.operation_type }}</span>
        <span class="job-phase">阶段：{{ phaseLabel(op.phase) }}</span>
        <span v-if="duration !== null" class="job-duration">耗时 {{ formatDurationMs(duration) }}</span>
        <el-tag v-if="polling && !terminal" size="small" type="info" effect="plain">
          轮询兜底中（{{ pollsUsed }}/150）
        </el-tag>
        <el-tag v-if="terminal" size="small" type="success" effect="plain">已结束</el-tag>
        <el-button link type="primary" size="small" @click="refresh">刷新</el-button>
      </div>

      <el-descriptions :column="2" size="small" border class="job-desc">
        <el-descriptions-item label="Job ID">{{ op.id }}</el-descriptions-item>
        <el-descriptions-item label="发起人">{{ op.requested_by ?? '系统' }}</el-descriptions-item>
        <el-descriptions-item label="目标">
          <span class="fa-mono">{{ op.runtime_id ?? op.node_id ?? '—' }}</span>
        </el-descriptions-item>
        <el-descriptions-item label="创建时间">{{ formatDateTime(op.created_at) }}</el-descriptions-item>
        <el-descriptions-item v-if="op.error_code" label="错误码">
          <el-tag type="danger" size="small">{{ op.error_code }}</el-tag>
        </el-descriptions-item>
        <el-descriptions-item v-if="op.error_message" label="错误信息">
          {{ op.error_message }}
        </el-descriptions-item>
      </el-descriptions>

      <template v-if="op.result">
        <el-alert
          v-if="healthyAfter === true"
          type="success"
          :closable="false"
          show-icon
          class="job-health"
        >
          健康检查通过，操作成功
        </el-alert>
        <el-alert
          v-else-if="healthyAfter === false"
          type="error"
          :closable="false"
          show-icon
          class="job-health"
        >
          健康检查未通过——请检查 Runtime 状态或执行回滚
        </el-alert>
        <p v-if="resultSummary" class="job-summary">{{ resultSummary }}</p>
        <el-table
          v-if="perRuntime.length > 0"
          :data="perRuntime"
          size="small"
          border
          class="job-pertable"
        >
          <el-table-column label="Runtime" min-width="140">
            <template #default="{ row }">{{ row.runtime_name || row.runtime_id || '—' }}</template>
          </el-table-column>
          <el-table-column label="状态" width="100">
            <template #default="{ row }">
              <el-tag :type="perTag(row.status)" size="small">
                {{ perLabel(row.status) }}
              </el-tag>
            </template>
          </el-table-column>
          <el-table-column label="版本" width="70">
            <template #default="{ row }">{{ row.version_no ?? '—' }}</template>
          </el-table-column>
          <el-table-column label="错误码" width="150">
            <template #default="{ row }">{{ row.error_code ?? '—' }}</template>
          </el-table-column>
          <el-table-column label="说明" min-width="180" show-overflow-tooltip>
            <template #default="{ row }">{{ row.message ?? '' }}</template>
          </el-table-column>
        </el-table>
      </template>

      <div v-if="op.events && op.events.length > 0" class="job-events">
        <div class="job-events-title">阶段事件</div>
        <el-timeline>
          <el-timeline-item
            v-for="ev in op.events"
            :key="ev.id"
            :timestamp="`${formatDateTime(ev.created_at)} · ${phaseLabel(ev.phase)}`"
            :type="ev.status === 'failed' ? 'danger' : ev.status === 'succeeded' ? 'success' : 'primary'"
            size="normal"
          >
            {{ ev.message }}
          </el-timeline-item>
        </el-timeline>
      </div>
    </template>
    <el-empty v-else-if="!polling && !error" description="选择或创建一个 Job 以查看进度" />
  </div>
</template>

<style scoped lang="scss">
.job-panel {
  min-height: 100px;
}
.job-error {
  margin-bottom: 10px;
}
.job-head {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  margin-bottom: 10px;
}
.job-type {
  font-weight: 600;
}
.job-phase,
.job-duration {
  color: var(--fa-text-secondary);
  font-size: 13px;
}
.job-desc {
  margin-bottom: 10px;
}
.job-health {
  margin-bottom: 8px;
}
.job-summary {
  margin: 6px 0;
  color: var(--fa-text);
}
.job-pertable {
  margin-bottom: 12px;
}
.job-events-title {
  font-weight: 600;
  margin: 8px 0;
}
</style>