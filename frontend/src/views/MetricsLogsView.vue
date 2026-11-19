<script setup lang="ts">
/** UI-16 指标与日志：Runtime 级 TTFT/TTFV/总耗时 P95 趋势（表格 + 简易条形图）、
 *  采样口径说明；日志只读、已脱敏、纯文本渲染（绝不按 HTML 渲染，SEC-006）。
 *  契约对齐（M-07）：
 *  - GET /runtimes/{id}/metrics 仅分页（Page<MetricOut>），无 hours/bucket_minutes 参数，
 *    桶聚合由后端完成；sampling_note 为前端静态口径说明。
 *  - GET /runtimes/{id}/logs 参数 limit/before/level（无分页/keyword）：
 *    「加载更早」用 before=最早一条 ts 游标；关键字为当前批本地过滤。
 *  - RuntimeLogOut：ts/level/message/source/operation_id（无 component/redacted 标志）。 */
import { computed, onMounted, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { observabilityApi } from '@/api/modules/observability'
import { runtimesApi } from '@/api/modules/runtimes'
import { errorMessage } from '@/composables/useAsyncData'
import { useAuthStore } from '@/stores/auth'
import { formatDateTime, formatDurationMs } from '@/utils/format'
import PageState from '@/components/PageState.vue'
import type { LogEntry, LogLevel, LogsResponse, MetricSample, MetricsResponse, RuntimeInfo } from '@/api/types'

const auth = useAuthStore()
const canView = auth.hasPermission('metrics:read')

const runtimes = ref<RuntimeInfo[]>([])
const runtimeId = ref('')
const metricsPage = ref(1)
const metricsPageSize = ref(50)

// --- 指标 -------------------------------------------------------------------
const metrics = ref<MetricsResponse | null>(null)
const metricsLoading = ref(false)
const metricsError = ref<string | null>(null)

async function loadMetrics(): Promise<void> {
  if (!runtimeId.value) return
  metricsLoading.value = true
  metricsError.value = null
  try {
    metrics.value = await observabilityApi.metrics(runtimeId.value, {
      page: metricsPage.value, page_size: metricsPageSize.value,
    })
  } catch (e) {
    metricsError.value = errorMessage(e)
  } finally {
    metricsLoading.value = false
  }
}

const maxP95 = computed(() => {
  const samples: MetricSample[] = metrics.value?.items ?? []
  return Math.max(
    ...samples.map((s) => Math.max(s.ttft_p95_ms ?? 0, s.ttfv_p95_ms ?? 0, s.total_p95_ms ?? 0)),
    1,
  )
})

function barWidth(v: number | null): string {
  if (v === null) return '0%'
  return `${Math.max((v / maxP95.value) * 100, 1)}%`
}

/** M-07：指标 CSV 导出——基于当前页数据前端生成（后端 metrics 无导出端点） */
function exportMetricsCsv(): void {
  const items = metrics.value?.items ?? []
  if (items.length === 0) return
  const columns: (keyof MetricSample)[] = [
    'bucket_start', 'sample_count', 'ttft_p95_ms', 'ttfv_p95_ms',
    'total_p95_ms', 'model_calls_avg', 'success_count', 'error_count',
  ]
  const esc = (v: unknown): string => {
    const s = v === null || v === undefined ? '' : String(v)
    return /[",\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s
  }
  const lines = [
    columns.join(','),
    ...items.map((row) => columns.map((c) => esc(row[c])).join(',')),
  ]
  const blob = new Blob([`\ufeff${lines.join('\n')}`], { type: 'text/csv;charset=utf-8' })
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = `metrics-${runtimeId.value || 'all'}-${new Date().toISOString().slice(0, 10)}.csv`
  a.click()
  URL.revokeObjectURL(url)
  ElMessage.success(`已导出当前页 ${items.length} 条指标采样`)
}

// --- 日志 -------------------------------------------------------------------
const logs = ref<LogsResponse | null>(null)
const logsLoading = ref(false)
const logsError = ref<string | null>(null)
const logLevel = ref<LogLevel | ''>('')
const logKeyword = ref('')
const logLimit = ref(100)
/** before 游标：加载更早一批（后端无分页，M-07） */
const logBefore = ref<string | null>(null)
const logHistory = ref<LogEntry[]>([])

async function loadLogs(appendOlder = false): Promise<void> {
  if (!runtimeId.value) return
  logsLoading.value = true
  logsError.value = null
  try {
    const resp = await observabilityApi.logs(runtimeId.value, {
      limit: logLimit.value,
      before: appendOlder ? logBefore.value : null,
      level: logLevel.value || undefined,
    })
    if (appendOlder) {
      logHistory.value = [...logHistory.value, ...resp.items]
      logs.value = { ...resp, items: [...(logs.value?.items ?? []), ...resp.items] }
    } else {
      logHistory.value = resp.items
      logs.value = resp
    }
    const oldest = resp.items.at(-1)
    logBefore.value = oldest?.ts ?? null
  } catch (e) {
    logsError.value = errorMessage(e)
  } finally {
    logsLoading.value = false
  }
}

/** 关键字为当前已加载批次的本地过滤（后端 logs 无 keyword 参数） */
const filteredLogs = computed(() => {
  const items = logs.value?.items ?? []
  const kw = logKeyword.value.trim().toLowerCase()
  if (!kw) return items
  return items.filter((e) => e.message.toLowerCase().includes(kw) || e.source.toLowerCase().includes(kw))
})
const hasOlder = computed(() => logBefore.value !== null && (logs.value?.items.length ?? 0) >= logLimit.value)

const LEVEL_TAG: Record<LogLevel, 'info' | 'warning' | 'danger' | 'primary'> = {
  debug: 'info', info: 'primary', warn: 'warning', error: 'danger',
}

watch(runtimeId, () => {
  logBefore.value = null
  logHistory.value = []
  metricsPage.value = 1
  void loadMetrics()
  void loadLogs()
})
watch([logLevel, logLimit], () => { logBefore.value = null; void loadLogs() })

function searchLogs(): void {
  logBefore.value = null
  void loadLogs()
}

onMounted(async () => {
  if (!canView) return
  try {
    runtimes.value = (await runtimesApi.list({ page_size: 200 })).items
    runtimeId.value = runtimes.value[0]?.id ?? ''
  } catch (e) {
    ElMessage.error(errorMessage(e))
  }
})
</script>

<template>
  <div class="fa-page">
    <div class="fa-page-header">
      <div>
        <h2 class="fa-page-title">指标与日志</h2>
        <p class="fa-page-desc">TTFT / TTFV / 总耗时 P95 与成功率；日志只读、已脱敏、纯文本展示（UI-16，OBS-001/002）</p>
      </div>
    </div>

    <el-alert v-if="!canView" type="warning" title="当前角色无指标查看权限（metrics:read）" :closable="false" />
    <template v-else>
      <div class="fa-toolbar">
        <el-select v-model="runtimeId" filterable placeholder="选择 Runtime" style="width: 240px">
          <el-option v-for="r in runtimes" :key="r.id" :label="r.name" :value="r.id" />
        </el-select>
        <el-button @click="loadMetrics(); loadLogs()">刷新</el-button>
      </div>

      <el-card class="fa-card" style="margin-bottom: 16px">
        <template #header>
        <div style="display: flex; justify-content: space-between; align-items: center">
          <span>性能指标（P95）</span>
          <el-button
            size="small"
            :disabled="!metrics || metrics.items.length === 0"
            @click="exportMetricsCsv"
          >
导出 CSV（当前页）
</el-button>
        </div>
      </template>
        <PageState :loading="metricsLoading" :error="metricsError" :empty="(metrics?.items.length ?? 0) === 0" empty-text="该时间段暂无采样数据" @retry="loadMetrics">
          <template v-if="metrics">
            <el-alert
              type="info"
              title="采样口径：P95 由后端按时间桶聚合（前端仅分页展示）；TTFT=首 token 延迟，TTFV=首可见输出延迟，总耗时含工具调用。"
              :closable="false"
              style="margin-bottom: 12px"
            />
            <el-table :data="metrics.items" size="small" border max-height="360">
              <el-table-column label="时间桶" width="170">
                <template #default="{ row }">{{ formatDateTime(row.bucket_start) }}</template>
              </el-table-column>
              <el-table-column label="样本数" width="80">
                <template #default="{ row }">{{ row.sample_count }}</template>
              </el-table-column>
              <el-table-column label="TTFT P95" min-width="180">
                <template #default="{ row }">
                  <div style="display: flex; align-items: center; gap: 8px">
                    <div style="flex: 1; background: var(--el-fill-color-light); height: 8px; border-radius: 4px">
                      <div :style="{ width: barWidth(row.ttft_p95_ms), height: '100%', background: 'var(--el-color-primary)', borderRadius: '4px' }" />
                    </div>
                    <span style="width: 70px; text-align: right">{{ formatDurationMs(row.ttft_p95_ms) }}</span>
                  </div>
                </template>
              </el-table-column>
              <el-table-column label="TTFV P95" min-width="180">
                <template #default="{ row }">
                  <div style="display: flex; align-items: center; gap: 8px">
                    <div style="flex: 1; background: var(--el-fill-color-light); height: 8px; border-radius: 4px">
                      <div :style="{ width: barWidth(row.ttfv_p95_ms), height: '100%', background: 'var(--el-color-success)', borderRadius: '4px' }" />
                    </div>
                    <span style="width: 70px; text-align: right">{{ formatDurationMs(row.ttfv_p95_ms) }}</span>
                  </div>
                </template>
              </el-table-column>
              <el-table-column label="总耗时 P95" width="110">
                <template #default="{ row }">{{ formatDurationMs(row.total_p95_ms) }}</template>
              </el-table-column>
              <el-table-column label="模型调用均值" width="110">
                <template #default="{ row }">{{ row.model_calls_avg === null ? '—' : row.model_calls_avg.toFixed(1) }}</template>
              </el-table-column>
              <el-table-column label="成功 / 失败" width="110">
                <template #default="{ row }">
                  <span style="color: var(--el-color-success)">{{ row.success_count }}</span> /
                  <span style="color: var(--el-color-danger)">{{ row.error_count }}</span>
                </template>
              </el-table-column>
            </el-table>
            <el-pagination
              v-model:current-page="metricsPage"
              v-model:page-size="metricsPageSize"
              :total="metrics.total"
              :page-sizes="[20, 50, 100]"
              layout="total, sizes, prev, pager, next"
              style="margin-top: 12px; justify-content: flex-end"
              @current-change="loadMetrics()"
              @size-change="metricsPage = 1; loadMetrics()"
            />
          </template>
        </PageState>
      </el-card>

      <el-card class="fa-card">
        <template #header>
          <div style="display: flex; justify-content: space-between; align-items: center">
            <span>运行日志</span>
            <el-tag type="info" size="small">只读 · 纯文本渲染（SEC-006）</el-tag>
          </div>
        </template>
        <div class="fa-toolbar">
          <el-select v-model="logLevel" clearable placeholder="日志级别" style="width: 130px">
            <el-option label="debug" value="debug" />
            <el-option label="info" value="info" />
            <el-option label="warn" value="warn" />
            <el-option label="error" value="error" />
          </el-select>
          <el-select v-model="logLimit" style="width: 130px">
            <el-option :label="'最近 50 条'" :value="50" />
            <el-option :label="'最近 100 条'" :value="100" />
            <el-option :label="'最近 200 条'" :value="200" />
          </el-select>
          <el-input v-model="logKeyword" placeholder="关键字过滤（当前批）" style="width: 240px" clearable @keyup.enter="searchLogs" />
          <el-button @click="searchLogs">搜索</el-button>
        </div>
        <PageState :loading="logsLoading" :error="logsError" :empty="filteredLogs.length === 0" empty-text="暂无日志" @retry="loadLogs()">
          <template v-if="logs">
            <div class="fa-mono" style="font-size: 12px; max-height: 420px; overflow: auto; background: var(--el-fill-color-lighter); border-radius: 6px; padding: 12px">
              <div v-for="(entry, i) in filteredLogs" :key="i" style="margin-bottom: 4px; display: flex; gap: 8px">
                <span class="fa-muted" style="white-space: nowrap">{{ formatDateTime(entry.ts) }}</span>
                <el-tag :type="LEVEL_TAG[entry.level]" size="small" style="flex-shrink: 0">{{ entry.level }}</el-tag>
                <span class="fa-muted" style="flex-shrink: 0">[{{ entry.source }}]</span>
                <!-- 纯文本插值渲染：日志内容绝不按 HTML 解析（SEC-006） -->
                <span style="word-break: break-all">{{ entry.message }}</span>
              </div>
            </div>
            <div style="margin-top: 12px; display: flex; justify-content: flex-end; gap: 8px; align-items: center">
              <span class="fa-muted">已加载 {{ logs.items.length }} 条</span>
              <el-button v-if="hasOlder" :loading="logsLoading" @click="loadLogs(true)">加载更早</el-button>
            </div>
          </template>
        </PageState>
      </el-card>
    </template>
  </div>
</template>