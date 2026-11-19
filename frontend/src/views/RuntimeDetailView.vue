<script setup lang="ts">
/**
 * UI-04 Runtime 详情：状态/能力/版本/组件健康 + 配置期望/实际差异 + 三级继承来源。
 * 重启等危险操作 → 确认对话框 → Job 跟踪页。
 */
import { computed, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import { runtimesApi } from '@/api/modules/runtimes'
import { operationsApi } from '@/api/modules/operations'
import { useAsyncData, errorMessage } from '@/composables/useAsyncData'
import { useAuthStore } from '@/stores/auth'
import {
  DEVICE_STATUS_DISPLAY,
  RECONCILE_DISPLAY,
  OPERATION_DISPLAY,
  OPERATION_TYPE_LABELS,
} from '@/utils/stateMachine'
import { formatDateTime, formatNumber, newIdempotencyKey, shortSha } from '@/utils/format'
import { formatDiffValue } from '@/utils/diff'
import PageState from '@/components/PageState.vue'
import StatusTag from '@/components/StatusTag.vue'
import OperationConfirmDialog from '@/components/OperationConfirmDialog.vue'
import type {
  ComponentHealth,
  ConfigSource,
  EffectiveConfig,
  Operation,
  OperationStatus,
  Page,
  RuntimeConfigDiff,
  RuntimeInfo,
} from '@/api/types'

const route = useRoute()
const router = useRouter()
const auth = useAuthStore()
const runtimeId = computed(() => String(route.params.id ?? ''))

const runtime = useAsyncData<RuntimeInfo>(() => runtimesApi.get(runtimeId.value))
const diff = useAsyncData<RuntimeConfigDiff>(() => runtimesApi.configDiff(runtimeId.value))
const effective = useAsyncData<EffectiveConfig>(() => runtimesApi.effectiveConfig(runtimeId.value))
const history = useAsyncData<Page<Operation>>(() =>
  operationsApi.list({ runtime_id: runtimeId.value, page_size: 10 }),
)

const tab = ref('overview')

async function loadAll(): Promise<void> {
  await Promise.all([runtime.reload(), diff.reload(), effective.reload(), history.reload()])
}
onMounted(loadAll)
watch(runtimeId, loadAll)

const COMPONENT_LABEL: Record<ComponentHealth, string> = {
  ok: '正常',
  degraded: '降级',
  down: '不可用',
  unknown: '未知',
}
const COMPONENT_TAG: Record<ComponentHealth, 'success' | 'warning' | 'danger' | 'info'> = {
  ok: 'success',
  degraded: 'warning',
  down: 'danger',
  unknown: 'info',
}
const SOURCE_LABEL: Record<ConfigSource, string> = {
  company_default: '公司默认',
  group_template: '组模板',
  runtime_override: 'Runtime 覆盖',
}
const SOURCE_TAG: Record<ConfigSource, 'info' | 'primary' | 'warning'> = {
  company_default: 'info',
  group_template: 'primary',
  runtime_override: 'warning',
}

// --- 重启 ---
const confirmVisible = ref(false)
async function onRestart(payload: { reason: string; grace_period_seconds: number }): Promise<void> {
  try {
    const op = await operationsApi.createForRuntime(
      runtimeId.value,
      {
        type: 'restart',
        reason: payload.reason,
        grace_period_seconds: payload.grace_period_seconds,
        require_healthy_after: true,
      },
      { idempotencyKey: newIdempotencyKey() },
    )
    confirmVisible.value = false
    ElMessage.success('重启 Job 已创建，跳转跟踪直至健康检查通过')
    void router.push(`/operations?job=${op.id}`)
  } catch (e) {
    ElMessage.error(errorMessage(e))
  }
}
</script>

<template>
  <div class="fa-page">
    <PageState :loading="runtime.loading.value" :error="runtime.error.value" @retry="runtime.reload()">
      <template v-if="runtime.data.value">
        <div class="fa-page-header">
          <div>
            <h2 class="fa-page-title">
              {{ runtime.data.value.name }}
              <StatusTag :display="DEVICE_STATUS_DISPLAY[runtime.data.value.status]" />
            </h2>
            <p class="fa-page-desc">
              {{ runtime.data.value.id }} · Node：{{ runtime.data.value.node_name ?? '未绑定' }} ·
              运行时版本 {{ runtime.data.value.runtime_version }}
            </p>
          </div>
          <div class="rd-actions">
            <el-button @click="router.push(`/tests?runtime=${runtimeId}`)">发起测试</el-button>
            <el-button @click="router.push(`/metrics-logs?runtime=${runtimeId}`)">指标 / 日志</el-button>
            <el-button @click="router.push('/config-publish')">配置发布</el-button>
            <el-button
              v-if="auth.hasPermission('runtimes:operate') && runtime.data.value.status !== 'revoked'"
              type="warning"
              @click="confirmVisible = true"
            >
              重启
            </el-button>
          </div>
        </div>

        <el-tabs v-model="tab">
          <el-tab-pane label="概览" name="overview">
            <el-descriptions :column="2" border>
              <el-descriptions-item label="期望版本">
                v{{ runtime.data.value.desired_version_no ?? '—' }}
                <span class="rd-sha">{{ shortSha(runtime.data.value.effective_config_sha256) }}</span>
              </el-descriptions-item>
              <el-descriptions-item label="实际版本">
                v{{ runtime.data.value.applied_version_no ?? '—' }}
              </el-descriptions-item>
              <el-descriptions-item label="Last Good 版本">
                {{ runtime.data.value.last_good_version_id ? shortSha(runtime.data.value.last_good_version_id) : '—' }}
              </el-descriptions-item>
              <el-descriptions-item label="在途任务">
                {{ formatNumber(runtime.data.value.in_flight_tasks) }}
              </el-descriptions-item>
              <el-descriptions-item label="能力">
                <el-tag v-for="c in runtime.data.value.capabilities" :key="c" size="small" class="rd-cap">{{ c }}</el-tag>
              </el-descriptions-item>
              <el-descriptions-item label="标签">
                <el-tag v-for="t in runtime.data.value.tags" :key="t" size="small" type="info" class="rd-cap">{{ t }}</el-tag>
                <span v-if="runtime.data.value.tags.length === 0">—</span>
              </el-descriptions-item>
              <el-descriptions-item label="Last Seen">{{ formatDateTime(runtime.data.value.last_seen_at) }}</el-descriptions-item>
              <el-descriptions-item label="创建时间">{{ formatDateTime(runtime.data.value.created_at) }}</el-descriptions-item>
            </el-descriptions>

            <h4 class="rd-subtitle">组件健康（模型 / Channel / MCP）</h4>
            <div class="rd-components">
              <div v-for="(health, key) in runtime.data.value.components" :key="key" class="rd-component">
                <span class="rd-component-name">{{ key === 'provider' ? '模型 Provider' : key === 'channel' ? '企微 Channel' : 'MCP' }}</span>
                <el-tag :type="COMPONENT_TAG[health]" size="small">{{ COMPONENT_LABEL[health] }}</el-tag>
              </div>
            </div>
          </el-tab-pane>

          <el-tab-pane label="配置差异（期望 / 实际）" name="diff">
            <PageState :loading="diff.loading.value" :error="diff.error.value" @retry="diff.reload()">
              <template v-if="diff.data.value">
                <div class="rd-diff-head">
                  <StatusTag :display="RECONCILE_DISPLAY[diff.data.value.reconcile_status]" />
                  <span>期望：{{ diff.data.value.desired ? `v${diff.data.value.desired.version_no}` : '无' }}</span>
                  <span>实际：{{ diff.data.value.applied ? `v${diff.data.value.applied.version_no}` : '无' }}</span>
                  <span>Last Good：{{ diff.data.value.last_good ? `v${diff.data.value.last_good.version_no}` : '无' }}</span>
                  <el-tag v-if="diff.data.value.last_error_code" type="danger" size="small">
                    {{ diff.data.value.last_error_code }}
                  </el-tag>
                </div>
                <el-alert
                  v-if="diff.data.value.field_diffs.length === 0"
                  type="success"
                  :closable="false"
                  show-icon
                >
                  期望配置与实际配置一致，无漂移字段。
                </el-alert>
                <el-table v-else :data="diff.data.value.field_diffs" border size="small">
                  <el-table-column prop="path" label="字段路径" min-width="220" />
                  <el-table-column label="期望值（desired）" min-width="180">
                    <template #default="{ row }"><code>{{ formatDiffValue(row.desired) }}</code></template>
                  </el-table-column>
                  <el-table-column label="实际值（applied）" min-width="180">
                    <template #default="{ row }"><code>{{ formatDiffValue(row.applied) }}</code></template>
                  </el-table-column>
                </el-table>
              </template>
            </PageState>
          </el-tab-pane>

          <el-tab-pane label="生效配置（三级继承来源）" name="effective">
            <PageState
              :loading="effective.loading.value"
              :error="effective.error.value"
              :empty="(effective.data.value?.entries.length ?? 0) === 0"
              @retry="effective.reload()"
            >
              <el-alert type="info" :closable="false" class="rd-source-tip">
                config source 继承规则：公司默认 → 组模板 → Runtime 覆盖（后者覆盖前者同名字段）。
              </el-alert>
              <el-table :data="effective.data.value?.entries ?? []" border size="small">
                <el-table-column prop="path" label="字段路径" min-width="220" />
                <el-table-column label="生效值" min-width="180">
                  <template #default="{ row }"><code>{{ formatDiffValue(row.value) }}</code></template>
                </el-table-column>
                <el-table-column label="来源（config source）" width="150">
                  <template #default="{ row }">
                    <el-tag :type="SOURCE_TAG[row.source as ConfigSource]" size="small">
                      {{ SOURCE_LABEL[row.source as ConfigSource] }}
                    </el-tag>
                  </template>
                </el-table-column>
                <el-table-column prop="source_name" label="来源名称" min-width="140" />
                <el-table-column label="来源版本" width="90">
                  <template #default="{ row }">{{ row.source_version_no !== null ? `v${row.source_version_no}` : '—' }}</template>
                </el-table-column>
              </el-table>
            </PageState>
          </el-tab-pane>

          <el-tab-pane label="操作历史" name="history">
            <PageState
              :loading="history.loading.value"
              :error="history.error.value"
              :empty="(history.data.value?.items.length ?? 0) === 0"
              empty-text="暂无操作记录"
              @retry="history.reload()"
            >
              <el-table :data="history.data.value?.items ?? []" border size="small">
                <el-table-column label="类型" width="110">
                  <template #default="{ row }">{{ OPERATION_TYPE_LABELS[row.operation_type] ?? row.operation_type }}</template>
                </el-table-column>
                <el-table-column label="状态" width="100">
                  <template #default="{ row }"><StatusTag :display="OPERATION_DISPLAY[(row.status as OperationStatus)]" /></template>
                </el-table-column>
                <el-table-column prop="requested_by_name" label="发起人" width="120" />
                <el-table-column prop="created_at" label="时间" width="170">
                  <template #default="{ row }">{{ formatDateTime(row.created_at) }}</template>
                </el-table-column>
                <el-table-column label="操作" width="100">
                  <template #default="{ row }">
                    <el-button link type="primary" size="small" @click="router.push(`/operations?job=${row.id}`)">
                      查看 Job
                    </el-button>
                  </template>
                </el-table-column>
              </el-table>
            </PageState>
          </el-tab-pane>
        </el-tabs>
      </template>
    </PageState>

    <OperationConfirmDialog
      v-model="confirmVisible"
      operation-type="restart"
      :runtime="runtime.data.value"
      :node="null"
      @confirm="onRestart"
    />
  </div>
</template>

<style scoped lang="scss">
.rd-actions {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
}
.rd-sha {
  margin-left: 8px;
  color: var(--fa-text-secondary);
  font-size: 12px;
}
.rd-cap {
  margin-right: 4px;
}
.rd-subtitle {
  margin: 16px 0 8px;
}
.rd-components {
  display: flex;
  gap: 24px;
}
.rd-component {
  display: flex;
  align-items: center;
  gap: 8px;
  background: #fff;
  border: 1px solid var(--fa-border);
  border-radius: 8px;
  padding: 10px 16px;
}
.rd-component-name {
  font-weight: 600;
}
.rd-diff-head {
  display: flex;
  align-items: center;
  gap: 16px;
  margin-bottom: 12px;
  flex-wrap: wrap;
}
.rd-source-tip {
  margin-bottom: 10px;
}
</style>