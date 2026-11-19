<script setup lang="ts">
/** UI-14 / UI-15 测试中心：L1～L5 分级测试、异步 Job（WebSocket 事件 + 有界轮询兜底）、
 *  TTFT / TTFV 分列展示、Trace 时间线、L4 native 对照、操作确认与取消。 */
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { testsApi } from '@/api/modules/tests'
import { runtimesApi } from '@/api/modules/runtimes'
import { mcpApi } from '@/api/modules/mcp'
import { profilesApi } from '@/api/modules/profiles'
import { useAsyncData, errorMessage } from '@/composables/useAsyncData'
import { useJobWatch } from '@/composables/useJobWatch'
import { useAuthStore } from '@/stores/auth'
import { formatDateTime, formatDurationMs, formatNumber } from '@/utils/format'
import { TEST_DISPLAY, TEST_LEVEL_LABELS, isTerminalTest } from '@/utils/stateMachine'
import PageState from '@/components/PageState.vue'
import StatusTag from '@/components/StatusTag.vue'
import MarkdownView from '@/components/MarkdownView.vue'
import type {
  CreateTestRequest, McpServer, Page, Profile, RunnerMode, RuntimeInfo,
  TestLevel, TestRun, TestStatus, ToolPolicy,
} from '@/api/types'

const auth = useAuthStore()
const canRun = auth.hasPermission('tests:write')

const LEVELS: TestLevel[] = ['health', 'provider', 'mcp', 'agent_e2e', 'release_smoke']
const MODE_LABELS: Record<RunnerMode, string> = {
  direct: 'Direct', fast_tool: 'Fast Tool', complex: 'Complex',
}
const TOOL_POLICY_LABELS: Record<ToolPolicy, string> = {
  read_only: '只读工具', mock_write_tools: '写工具 Mock', deny_write: '禁止写工具',
}
const FINISH_LABELS: Record<string, string> = {
  complete: '正常完成', budget_exhausted: '预算耗尽', incomplete: '未完成',
  cancelled: '已取消', timeout: '超时', error: '错误',
}

// --- 列表 -------------------------------------------------------------------
const runtimes = ref<RuntimeInfo[]>([])
const runtimeFilter = ref('')
const levelFilter = ref<TestLevel | ''>('')
const statusFilter = ref<TestStatus | ''>('')
const page = ref(1)
const pageSize = ref(20)

const list = useAsyncData<Page<TestRun>>(
  () => testsApi.list({
    page: page.value, page_size: pageSize.value,
    runtime_id: runtimeFilter.value || undefined,
    level: levelFilter.value || undefined,
    status: statusFilter.value || undefined,
    sort_by: 'created_at', sort_order: 'desc',
  }),
  (p) => p.items.length === 0,
)
watch([runtimeFilter, levelFilter, statusFilter], () => { page.value = 1; void list.reload() })

// --- 发起测试 ----------------------------------------------------------------
const createVisible = ref(false)
const creating = ref(false)
const mcpServers = ref<McpServer[]>([])
const profiles = ref<Profile[]>([])
const form = reactive<CreateTestRequest & { runtime_id: string }>({
  runtime_id: '',
  level: 'health',
  mode: 'fast_tool',
  prompt: '你好，请做一次自检并简要说明当前能力。',
  tool_policy: 'read_only',
  timeout_seconds: 120,
  save_transcript: true,
  mcp_server_id: undefined,
  tool_name: undefined,
  compare_native: false,
  profile_id: undefined,
})

async function openCreate(): Promise<void> {
  form.runtime_id = runtimes.value[0]?.id ?? ''
  createVisible.value = true
  try { mcpServers.value = (await mcpApi.list({ page_size: 100 })).items } catch { mcpServers.value = [] }
  try { profiles.value = (await profilesApi.list({ page_size: 100 })).items } catch { profiles.value = [] }
}

async function submitCreate(): Promise<void> {
  if (!form.runtime_id) { ElMessage.warning('请选择 Runtime'); return }
  if (!form.prompt.trim()) { ElMessage.warning('请输入测试提示词'); return }
  if (form.level === 'mcp' && !form.mcp_server_id) { ElMessage.warning('L3 测试需选择 MCP 服务器'); return }
  try {
    await ElMessageBox.confirm(
      `将在 Runtime 上发起 ${TEST_LEVEL_LABELS[form.level]} 测试（${MODE_LABELS[form.mode]}，工具策略：${TOOL_POLICY_LABELS[form.tool_policy]}）。测试会消耗模型配额，确认发起？`,
      '发起测试确认',
      { type: 'info', confirmButtonText: '发起', cancelButtonText: '取消' },
    )
  } catch { return }
  creating.value = true
  try {
    const { runtime_id, ...body } = form
    const run = await testsApi.create(runtime_id, {
      ...body,
      mcp_server_id: form.level === 'mcp' ? form.mcp_server_id : undefined,
      tool_name: form.level === 'mcp' ? form.tool_name : undefined,
      compare_native: form.level === 'agent_e2e' ? form.compare_native : undefined,
      profile_id: form.profile_id || undefined,
    })
    ElMessage.success('测试已接受，Job 已创建')
    createVisible.value = false
    await list.reload()
    openDetail(run.id)
  } catch (e) {
    ElMessage.error(errorMessage(e))
  } finally {
    creating.value = false
  }
}

async function cancelTest(t: TestRun): Promise<void> {
  try {
    await ElMessageBox.confirm(`确认取消测试 ${t.id}？`, '取消测试', {
      type: 'warning', confirmButtonText: '取消测试', cancelButtonText: '返回',
    })
  } catch { return }
  try {
    await testsApi.cancel(t.id)
    ElMessage.success('已取消')
    await list.reload()
  } catch (e) {
    ElMessage.error(errorMessage(e))
  }
}

// --- 详情 + 实时跟踪 -----------------------------------------------------------
const detailVisible = ref(false)
const detailId = ref<string | null>(null)
const testWatch = useJobWatch<TestRun>(
  detailId,
  (id) => testsApi.get(id),
  (status) => isTerminalTest(status as TestStatus),
  'test_progress',
)
const run = computed(() => testWatch.data.value)

function openDetail(id: string): void {
  detailId.value = id
  detailVisible.value = true
}
watch(detailVisible, (v) => { if (!v) { testWatch.stop(); detailId.value = null } })

const traceTotal = computed(() => {
  const spans = run.value?.result.trace ?? []
  if (spans.length === 0) return 1
  return Math.max(...spans.map((s) => s.start_ms + s.duration_ms), 1)
})
const KIND_COLOR: Record<string, string> = {
  model: 'var(--el-color-primary)',
  tool: 'var(--el-color-success)',
  runner: 'var(--el-color-warning)',
  channel: 'var(--el-color-info)',
}

onMounted(async () => {
  try {
    runtimes.value = (await runtimesApi.list({ page_size: 200 })).items.filter((r) => r.status !== 'revoked')
  } catch { runtimes.value = [] }
  await list.reload()
})
</script>

<template>
  <div class="fa-page">
    <div class="fa-page-header">
      <div>
        <h2 class="fa-page-title">测试中心</h2>
        <p class="fa-page-desc">L1 健康检查 → L5 发布冒烟；异步 Job 跟踪，TTFT / TTFV 分列（UI-14/15，TST-001～005）</p>
      </div>
      <el-button v-if="canRun" type="primary" @click="openCreate">发起测试</el-button>
    </div>

    <div class="fa-toolbar">
      <el-select v-model="runtimeFilter" clearable filterable placeholder="按 Runtime" style="width: 200px">
        <el-option v-for="r in runtimes" :key="r.id" :label="r.name" :value="r.id" />
      </el-select>
      <el-select v-model="levelFilter" clearable placeholder="按级别" style="width: 170px">
        <el-option v-for="l in LEVELS" :key="l" :label="TEST_LEVEL_LABELS[l]" :value="l" />
      </el-select>
      <el-select v-model="statusFilter" clearable placeholder="按状态" style="width: 140px">
        <el-option v-for="(d, s) in TEST_DISPLAY" :key="s" :label="d.label" :value="s" />
      </el-select>
      <el-button @click="list.reload()">刷新</el-button>
    </div>

    <PageState :loading="list.loading.value" :error="list.error.value" :empty="list.isEmpty.value" empty-text="暂无测试记录" @retry="list.reload()">
      <el-table :data="list.data.value?.items ?? []" border stripe>
        <el-table-column prop="runtime_name" label="Runtime" min-width="130" />
        <el-table-column label="级别" width="140">
          <template #default="{ row }">{{ TEST_LEVEL_LABELS[row.level] }}</template>
        </el-table-column>
        <el-table-column label="模式" width="100">
          <template #default="{ row }">{{ MODE_LABELS[row.mode as RunnerMode] }}</template>
        </el-table-column>
        <el-table-column label="状态" width="100">
          <template #default="{ row }"><StatusTag :display="TEST_DISPLAY[row.status as TestStatus]" /></template>
        </el-table-column>
        <el-table-column label="TTFT" width="90">
          <template #default="{ row }">{{ formatDurationMs(row.metrics.ttft_ms) }}</template>
        </el-table-column>
        <el-table-column label="TTFV" width="90">
          <template #default="{ row }">{{ formatDurationMs(row.metrics.ttfv_ms) }}</template>
        </el-table-column>
        <el-table-column label="总耗时" width="90">
          <template #default="{ row }">{{ formatDurationMs(row.metrics.total_ms) }}</template>
        </el-table-column>
        <el-table-column label="结果" width="80">
          <template #default="{ row }">
            <el-tag v-if="row.result.passed === true" type="success" size="small">通过</el-tag>
            <el-tag v-else-if="row.result.passed === false" type="danger" size="small">失败</el-tag>
            <span v-else class="fa-muted">—</span>
          </template>
        </el-table-column>
        <el-table-column label="创建时间" width="170">
          <template #default="{ row }">{{ formatDateTime(row.created_at) }}</template>
        </el-table-column>
        <el-table-column label="操作" width="130" fixed="right">
          <template #default="{ row }">
            <el-button link type="primary" @click="openDetail(row.id)">详情</el-button>
            <el-button v-if="canRun && !isTerminalTest(row.status)" link type="danger" @click="cancelTest((row as TestRun))">取消</el-button>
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

    <!-- 发起测试 -->
    <el-dialog v-model="createVisible" title="发起测试" width="680px" destroy-on-close>
      <el-form label-width="130px">
        <el-form-item label="Runtime" required>
          <el-select v-model="form.runtime_id" filterable style="width: 100%">
            <el-option v-for="r in runtimes" :key="r.id" :label="r.name" :value="r.id" />
          </el-select>
        </el-form-item>
        <el-form-item label="测试级别">
          <el-select v-model="form.level" style="width: 100%">
            <el-option v-for="l in LEVELS" :key="l" :label="TEST_LEVEL_LABELS[l]" :value="l" />
          </el-select>
        </el-form-item>
        <el-form-item label="Runner 模式">
          <el-radio-group v-model="form.mode">
            <el-radio v-for="(label, m) in MODE_LABELS" :key="m" :value="m">{{ label }}</el-radio>
          </el-radio-group>
        </el-form-item>
        <el-form-item label="提示词" required>
          <el-input v-model="form.prompt" type="textarea" :rows="3" />
        </el-form-item>
        <el-form-item label="工具策略">
          <el-select v-model="form.tool_policy" style="width: 100%">
            <el-option v-for="(label, p) in TOOL_POLICY_LABELS" :key="p" :label="label" :value="p" />
          </el-select>
        </el-form-item>
        <el-form-item v-if="form.level === 'mcp'" label="MCP 服务器" required>
          <el-select v-model="form.mcp_server_id" filterable style="width: 100%">
            <el-option v-for="s in mcpServers" :key="s.id" :label="s.name" :value="s.id" />
          </el-select>
        </el-form-item>
        <el-form-item v-if="form.level === 'mcp'" label="指定工具">
          <el-input v-model="form.tool_name" placeholder="可选：仅测试某个工具" />
        </el-form-item>
        <el-form-item v-if="form.level === 'agent_e2e' || form.level === 'release_smoke'" label="Profile">
          <el-select v-model="form.profile_id" clearable filterable style="width: 100%">
            <el-option v-for="p in profiles" :key="p.id" :label="p.name" :value="p.id" />
          </el-select>
        </el-form-item>
        <el-form-item v-if="form.level === 'agent_e2e'" label="native 对照">
          <el-switch v-model="form.compare_native" />
          <span class="fa-muted" style="margin-left: 8px">L4 同时跑 native 基线并输出差异</span>
        </el-form-item>
        <el-form-item label="超时（秒）">
          <el-input-number v-model="form.timeout_seconds" :min="1" :max="600" />
        </el-form-item>
        <el-form-item label="保存 Transcript">
          <el-switch v-model="form.save_transcript" />
        </el-form-item>
      </el-form>
      <el-alert
        type="info"
        :closable="false"
        show-icon
        title="隔离测试会话（TEST-001）"
        description="测试在独立 test_session_id 中执行，与线上企微会话数据完全隔离；写入型工具按所选策略 Mock 或禁用，默认不在生产执行业务写操作（TEST-006）。"
      />
      <template #footer>
        <el-button @click="createVisible = false">取消</el-button>
        <el-button type="primary" :loading="creating" @click="submitCreate">发起测试</el-button>
      </template>
    </el-dialog>

    <!-- 详情 / Trace -->
    <el-dialog v-model="detailVisible" title="测试详情与 Trace" width="960px" destroy-on-close>
      <div v-if="testWatch.error.value" class="fa-error">{{ testWatch.error.value }}</div>
      <div v-if="!run" v-loading="true" style="min-height: 200px" />
      <template v-else>
        <div class="fa-toolbar">
          <StatusTag :display="TEST_DISPLAY[run.status]" />
          <el-tag type="info" size="small" effect="plain">隔离测试会话（TEST-001）</el-tag>
          <span class="fa-muted">{{ TEST_LEVEL_LABELS[run.level] }} · {{ MODE_LABELS[run.mode] }} · {{ run.runtime_name }}</span>
          <el-tag v-if="testWatch.polling.value" type="info" size="small">轮询中（{{ testWatch.pollsUsed.value }}/150）</el-tag>
          <el-tag v-if="testWatch.terminal.value" type="success" size="small">已到终态</el-tag>
          <el-button size="small" @click="testWatch.refresh()">刷新</el-button>
        </div>

        <el-descriptions :column="4" border size="small" style="margin-bottom: 12px">
          <el-descriptions-item label="TTFT">{{ formatDurationMs(run.metrics.ttft_ms) }}</el-descriptions-item>
          <el-descriptions-item label="TTFV">{{ formatDurationMs(run.metrics.ttfv_ms) }}</el-descriptions-item>
          <el-descriptions-item label="总耗时">{{ formatDurationMs(run.metrics.total_ms) }}</el-descriptions-item>
          <el-descriptions-item label="模型调用">{{ formatNumber(run.metrics.model_calls) }}</el-descriptions-item>
          <el-descriptions-item label="工具轮数">{{ formatNumber(run.metrics.tool_rounds) }}</el-descriptions-item>
          <el-descriptions-item label="Prompt tokens">{{ formatNumber(run.metrics.prompt_tokens) }}</el-descriptions-item>
          <el-descriptions-item label="Completion tokens">{{ formatNumber(run.metrics.completion_tokens) }}</el-descriptions-item>
          <el-descriptions-item label="工具执行耗时">{{ formatDurationMs(run.metrics.tool_exec_ms) }}</el-descriptions-item>
        </el-descriptions>
        <p v-if="run.metrics.tokens_estimated" class="fa-muted">注：token 数为估算值（Mock Provider 未返回精确用量）。</p>

        <template v-if="run.result.passed !== null">
          <el-alert
            :type="run.result.passed ? 'success' : 'error'"
            :title="`${run.result.passed ? '测试通过' : '测试失败'} · 结束原因：${FINISH_LABELS[run.result.finish_reason ?? ''] ?? run.result.finish_reason ?? '—'}`"
            :closable="false"
            style="margin-bottom: 12px"
          />
        </template>

        <el-tabs>
          <el-tab-pane label="最终回答">
            <div class="fa-markdown" style="min-height: 80px">
              <MarkdownView :source="run.result.final_answer || '（暂无输出）'" />
            </div>
          </el-tab-pane>
          <el-tab-pane :label="`Trace（${run.result.trace.length}）`">
            <div v-if="run.result.trace.length === 0" class="fa-muted">暂无 Trace 数据</div>
            <div v-for="s in run.result.trace" :key="s.span_id" style="margin-bottom: 6px">
              <div style="display: flex; justify-content: space-between; font-size: 12px">
                <span>
                  <el-tag size="small" :type="s.status === 'ok' ? 'success' : 'danger'">{{ s.kind }}</el-tag>
                  {{ s.name }}
                </span>
                <span class="fa-muted">{{ formatDurationMs(s.duration_ms) }} @ {{ s.start_ms }}ms</span>
              </div>
              <div style="background: var(--el-fill-color-light); border-radius: 3px; height: 10px; position: relative">
                <div
                  :style="{
                    position: 'absolute',
                    left: `${(s.start_ms / traceTotal) * 100}%`,
                    width: `${Math.max((s.duration_ms / traceTotal) * 100, 1)}%`,
                    height: '100%',
                    background: KIND_COLOR[s.kind] ?? 'var(--el-color-info)',
                    borderRadius: '3px',
                  }"
                />
              </div>
              <div v-if="s.detail" class="fa-muted" style="font-size: 12px">{{ s.detail }}</div>
            </div>
          </el-tab-pane>
          <el-tab-pane :label="`健康检查（${run.result.checks.length}）`">
            <el-table :data="run.result.checks" size="small">
              <el-table-column prop="name" label="检查项" />
              <el-table-column label="结果" width="90">
                <template #default="{ row }">
                  <el-tag :type="row.passed ? 'success' : 'danger'" size="small">{{ row.passed ? '通过' : '失败' }}</el-tag>
                </template>
              </el-table-column>
              <el-table-column label="延迟" width="100">
                <template #default="{ row }">{{ formatDurationMs(row.latency_ms) }}</template>
              </el-table-column>
              <el-table-column prop="message" label="说明" />
            </el-table>
          </el-tab-pane>
          <el-tab-pane :label="`工具调用（${run.result.tools.length}）`">
            <el-table :data="run.result.tools" size="small">
              <el-table-column prop="tool_name" label="工具" />
              <el-table-column label="耗时" width="100">
                <template #default="{ row }">{{ formatDurationMs(row.duration_ms) }}</template>
              </el-table-column>
              <el-table-column prop="result_category" label="结果类别" width="110" />
              <el-table-column label="截断字节" width="100">
                <template #default="{ row }">{{ row.truncated_bytes ?? '—' }}</template>
              </el-table-column>
            </el-table>
          </el-tab-pane>
          <el-tab-pane v-if="run.result.errors.length" :label="`错误（${run.result.errors.length}）`">
            <el-alert
              v-for="(err, i) in run.result.errors"
              :key="i"
              type="error"
              :title="`[${err.phase}] ${err.code}：${err.message}`"
              :closable="false"
              style="margin-bottom: 8px"
            />
          </el-tab-pane>
          <el-tab-pane v-if="run.result.baseline_diff" label="native 对照">
            <el-table
              :data="Object.entries(run.result.baseline_diff).map(([k, v]) => ({ metric: k, diff: v }))"
              size="small"
            >
              <el-table-column prop="metric" label="指标" />
              <el-table-column label="flash − native" width="160">
                <template #default="{ row }">{{ row.diff > 0 ? '+' : '' }}{{ row.diff }}</template>
              </el-table-column>
            </el-table>
          </el-tab-pane>
        </el-tabs>
      </template>
    </el-dialog>
  </div>
</template>