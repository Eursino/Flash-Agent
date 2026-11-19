<script setup lang="ts">
/** UI-16 指标与日志：Runtime 级 TTFT/TTFV/总耗时 P95 趋势（表格 + 简易条形图）、
 *  采样口径说明；日志只读、已脱敏、纯文本渲染（绝不按 HTML 渲染，SEC-006）。 */
import { computed, onMounted, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { observabilityApi } from '@/api/modules/observability'
import { runtimesApi } from '@/api/modules/runtimes'
import { errorMessage } from '@/composables/useAsyncData'
import { useAuthStore } from '@/stores/auth'
import { formatDateTime, formatDurationMs } from '@/utils/format'
import PageState from '@/components/PageState.vue'
import type { LogLevel, LogsResponse, MetricsResponse, RuntimeInfo } from '@/api/types'

const auth = useAuthStore()
const canView = auth.hasPermission('metrics:view')

const runtimes = ref<RuntimeInfo[]>([])
const runtimeId = ref('')
const hours = ref(24)
const bucketMinutes = ref(60)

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
      hours: hours.value, bucket_minutes: bucketMinutes.value,
    })
  } catch (e) {
    metricsError.value = errorMessage(e)
  } finally {
    metricsLoading.value = false
  }
}

const maxP95 = computed(() => {
  const samples = metrics.value?.samples ?? []
  return Math.max(
    ...samples.map((s) => Math.max(s.ttft_p95_ms ?? 0, s.ttfv_p95_ms ?? 0, s.total_p95_ms ?? 0)),
    1,
  )
})

function barWidth(v: number | null): string {
  if (v === null) return '0%'
  return `${Math.max((v / maxP95.value) * 100, 1)}%`
}

// --- 日志 -------------------------------------------------------------------
const logs = ref<LogsResponse | null>(null)
const logsLoading = ref(false)
const logsError = ref<string | null>(null)
const logLevel = ref<LogLevel | ''>('')
const logKeyword = ref('')
const logPage = ref(1)
const logPageSize = ref(50)

async function loadLogs(): Promise<void> {
  if (!runtimeId.value) return
  logsLoading.value = true
  logsError.value = null
  try {
    logs.value = await observabilityApi.logs(runtimeId.value, {
      page: logPage.value, page_size: logPageSize.value,
      level: logLevel.value || undefined,
      keyword: logKeyword.value || undefined,
    })
  } catch (e) {
    logsError.value = errorMessage(e)
  } finally {
    logsLoading.value = false
  }
}

const LEVEL_TAG: Record<LogLevel, 'info' | 'warning' | 'danger' | 'primary'> = {
  debug: 'info', info: 'primary', warn: 'warning', error: 'danger',
}

watch(runtimeId, () => {
  logPage.value = 1
  void loadMetrics()
  void loadLogs()
})
watch([logLevel], () => { logPage.value = 1; void loadLogs() })

function searchLogs(): void {
  logPage.value = 1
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

    <el-alert v-if="!canView" type="warning" title="当前角色无指标查看权限（metrics:view）" :closable="false" />
    <template v-else>
      <div class="fa-toolbar">
        <el-select v-model="runtimeId" filterable placeholder="选择 Runtime" style="width: 240px">
          <el-option v-for="r in runtimes" :key="r.id" :label="r.name" :value="r.id" />
        </el-select>
        <el-select v-model="hours" style="width: 130px" @change="loadMetrics">
          <el-option :label="'近 6 小时'" :value="6" />
          <el-option :label="'近 24 小时'" :value="24" />
          <el-option :label="'近 7 天'" :value="168" />
        </el-select>
        <el-select v-model="bucketMinutes" style="width: 130px" @change="loadMetrics">
          <el-option :label="'5 分钟桶'" :value="5" />
          <el-option :label="'1 小时桶'" :value="60" />
        </el-select>
        <el-button @click="loadMetrics(); loadLogs()">刷新</el-button>
      </div>

      <el-card class="fa-card" style="margin-bottom: 16px">
        <template #header>性能指标（P95）</template>
        <PageState :loading="metricsLoading" :error="metricsError" :empty="(metrics?.samples.length ?? 0) === 0" empty-text="该时间段暂无采样数据" @retry="loadMetrics">
          <template v-if="metrics">
            <el-alert type="info" :title="metrics.sampling_note" :closable="false" style="margin-bottom: 12px" />
            <el-table :data="metrics.samples" size="small" border max-height="360">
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
          </template>
        </PageState>
      </el-card>

      <el-card class="fa-card">
        <template #header>
          <div style="display: flex; justify-content: space-between; align-items: center">
            <span>运行日志</span>
            <el-tag v-if="logs?.redacted" type="success" size="small">已脱敏</el-tag>
          </div>
        </template>
        <div class="fa-toolbar">
          <el-select v-model="logLevel" clearable placeholder="日志级别" style="width: 130px">
            <el-option label="debug" value="debug" />
            <el-option label="info" value="info" />
            <el-option label="warn" value="warn" />
            <el-option label="error" value="error" />
          </el-select>
          <el-input v-model="logKeyword" placeholder="关键字过滤" style="width: 240px" clearable @keyup.enter="searchLogs" />
          <el-button @click="searchLogs">搜索</el-button>
        </div>
        <PageState :loading="logsLoading" :error="logsError" :empty="(logs?.items.length ?? 0) === 0" empty-text="暂无日志" @retry="loadLogs">
          <template v-if="logs">
            <div class="fa-mono" style="font-size: 12px; max-height: 420px; overflow: auto; background: var(--el-fill-color-lighter); border-radius: 6px; padding: 12px">
              <div v-for="(entry, i) in logs.items" :key="i" style="margin-bottom: 4px; display: flex; gap: 8px">
                <span class="fa-muted" style="white-space: nowrap">{{ formatDateTime(entry.ts) }}</span>
                <el-tag :type="LEVEL_TAG[entry.level]" size="small" style="flex-shrink: 0">{{ entry.level }}</el-tag>
                <span class="fa-muted" style="flex-shrink: 0">[{{ entry.component }}]</span>
                <!-- 纯文本插值渲染：日志内容绝不按 HTML 解析（SEC-006） -->
                <span style="word-break: break-all">{{ entry.message }}</span>
              </div>
            </div>
            <el-pagination
              v-model:current-page="logPage"
              v-model:page-size="logPageSize"
              :total="logs.total"
              layout="total, prev, pager, next"
              style="margin-top: 12px; justify-content: flex-end"
              @current-change="loadLogs"
            />
          </template>
        </PageState>
      </el-card>
    </template>
  </div>
</template>