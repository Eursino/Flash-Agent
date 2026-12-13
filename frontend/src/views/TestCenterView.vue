<script setup lang="ts">
/** UI-14 / UI-15 测试中心：L1～L5 分级测试、异步 Job（事件通道 + 有界轮询兜底）、
 *  TTFT / TTFV 分列展示。契约对齐（M-04/M-08）：
 *  - 列表为 per-runtime（GET /runtimes/{id}/tests，后端无全局 /tests）；
 *  - level/status 过滤为前端当前页内存过滤（后端仅 page/page_size）；
 *  - TestCreate 无 mcp_server_id/tool_name/compare_native（L3 由 Runtime 服务端解析 MCP）；
 *  - 后端 result 不返回 trace/checks/tools/final_answer/baseline_diff —— 显式降级；
 *  - 取消端点未实现 —— 按钮禁用并提示（后端能力未就绪）。 */
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { testsApi } from '@/api/modules/tests'
import { runtimesApi } from '@/api/modules/runtimes'
import { profilesApi } from '@/api/modules/profiles'
import { useAsyncData, errorMessage } from '@/composables/useAsyncData'
import { useJobWatch } from '@/composables/useJobWatch'
import { useAuthStore } from '@/stores/auth'
import { formatDateTime, formatDurationMs, formatNumber } from '@/utils/format'
import { TEST_DISPLAY, TEST_LEVEL_LABELS, isTerminalTest, isUnresolvedIntercept, testStatusDisplay, UNRESOLVED_FINISH_LABEL } from '@/utils/stateMachine'
import {
  EXECUTION_PROFILE_CAPABILITY,
  EXECUTION_PROFILE_LABELS,
  EXECUTION_PROFILE_LEVELS,
  EXECUTION_PROFILE_OMITTED_LABEL,
  businessStatusDisplay,
  differenceFlagLabel,
  differenceFlags,
  differenceRows,
  effectiveBudgetOf,
  effectiveProfileIdOf,
  evaluationBasisLabel,
  executionProfileLabel,
  formatBudget,
  hasExecutionProfile,
  isBusinessEvaluated,
  isTechnicalBusinessDivergence,
  missingStepsOf,
  modelSourceDisplay,
  modelSourceOf,
  profileSummaryOf,
  runtimeSupportsExecutionProfile,
  taskReasonLabel,
  technicalPassDisplay,
  visibleToolsOf,
  zeroToolNoteOf,
} from '@/utils/testResult'
import PageState from '@/components/PageState.vue'
import StatusTag from '@/components/StatusTag.vue'
import type {
  CreateTestRequest, ExecutionProfile, Page, Profile, RunnerMode, RuntimeInfo,
  TestLevel, TestMetrics, TestRun, TestStatus, ToolPolicy,
} from '@/api/types'

const auth = useAuthStore()
const canRun = auth.hasPermission('tests:write')

const LEVELS: TestLevel[] = ['health', 'provider', 'mcp', 'agent_e2e', 'release_smoke']
const MODE_LABELS: Record<RunnerMode, string> = {
  direct: 'Direct', fast_tool: 'Fast Tool', complex: 'Complex',
}
const TOOL_POLICY_LABELS: Record<ToolPolicy, string> = {
  read_only: '只读工具', mock_write_tools: '写工具 Mock',
}
const FINISH_LABELS: Record<string, string> = {
  complete: '正常完成', budget_exhausted: '预算耗尽', incomplete: '未完成',
  cancelled: '已取消', timeout: '超时', error: '错误',
  mcp_not_configured: 'MCP 未配置', mcp_error: 'MCP 错误',
  // v1.3.4 P3-4：fail-closed 拦截的结束原因（非故障）
  unresolved_tool_intent: UNRESOLVED_FINISH_LABEL,
}

// --- 列表（per-runtime，M-04） ------------------------------------------------
const runtimes = ref<RuntimeInfo[]>([])
const runtimeFilter = ref('')
const levelFilter = ref<TestLevel | ''>('')
const statusFilter = ref<TestStatus | ''>('')
const page = ref(1)
const pageSize = ref(20)

const EMPTY_PAGE: Page<TestRun> = { items: [], total: 0, page: 1, page_size: 20 }

const list = useAsyncData<Page<TestRun>>(
  () => {
    // 后端无全局测试列表：未选择 Runtime 时不发请求（显式降级，禁止 mock 假装）
    if (!runtimeFilter.value) return Promise.resolve(EMPTY_PAGE)
    return testsApi.listByRuntime(runtimeFilter.value, {
      page: page.value, page_size: pageSize.value,
    })
  },
  (p) => p.items.length === 0,
)
watch([runtimeFilter, levelFilter, statusFilter], () => { page.value = 1; void list.reload() })

/** level/status 为前端内存过滤（后端列表仅支持 page/page_size，作用于当前页） */
const filteredItems = computed(() => {
  const items = list.data.value?.items ?? []
  return items.filter((t) =>
    (!levelFilter.value || t.level === levelFilter.value)
    && (!statusFilter.value || t.status === statusFilter.value))
})
const runtimeName = (id: string): string =>
  runtimes.value.find((r) => r.id === id)?.name ?? id

// --- 发起测试 ----------------------------------------------------------------
const createVisible = ref(false)
const creating = ref(false)
const profiles = ref<Profile[]>([])
const form = reactive<CreateTestRequest & { runtime_id: string; mode: RunnerMode }>({
  runtime_id: '',
  level: 'health',
  mode: 'fast_tool',
  prompt: '请回复 pong',
  tool_policy: 'mock_write_tools',
  timeout_seconds: 40,
  save_transcript: false,
  profile_id: undefined,
  // SEC-007 卡契约重生成带入：后端 TestRunCreate 新增必填 dry_run（真实执行=false）
  dry_run: false,
})

/** FA-03 执行口径：新界面优先「按运行时配置复现」；omit = 省略字段 = 旧客户端行为（后端维持原口径） */
const executionProfile = ref<ExecutionProfile | 'omit'>('runtime_equivalent')
const profileClearedByExplicit = ref(false)

/** execution_profile 仅适用于 L4（后端非 L4 → 400 EXECUTION_PROFILE_REQUIRES_L4） */
const isL4Level = computed(() => EXECUTION_PROFILE_LEVELS.includes(form.level))
const selectedRuntime = computed<RuntimeInfo | null>(
  () => runtimes.value.find((r) => r.id === form.runtime_id) ?? null,
)
/** null = capabilities 字段缺失（未知，交后端裁决）；false = Runtime 未声明能力 */
const runtimeProfileSupport = computed(() => runtimeSupportsExecutionProfile(selectedRuntime.value))
/** Runtime 未声明能力 → 显式报错，禁止悄悄降级为旧行为（后端 409 RUNTIME_CAPABILITY_UNSUPPORTED） */
const profileCapabilityBlocked = computed(
  () => isL4Level.value && executionProfile.value !== 'omit' && runtimeProfileSupport.value === false,
)

// explicit 不接受 profile_id（后端 400 PROFILE_REQUIRES_RUNTIME_EQUIVALENT）
watch(executionProfile, (v) => {
  if (v === 'explicit' && form.profile_id) {
    form.profile_id = undefined
    profileClearedByExplicit.value = true
  } else {
    profileClearedByExplicit.value = false
  }
})

async function openCreate(): Promise<void> {
  form.runtime_id = runtimeFilter.value || runtimes.value[0]?.id || ''
  createVisible.value = true
  try { profiles.value = (await profilesApi.list({ page_size: 100 })).items } catch { profiles.value = [] }
}

async function submitCreate(): Promise<void> {
  if (!form.runtime_id) { ElMessage.warning('请选择 Runtime'); return }
  if (!form.prompt.trim()) { ElMessage.warning('请输入测试提示词'); return }
  if (executionProfile.value === 'explicit' && form.profile_id) {
    ElMessage.error('显式指定（explicit）不接受 Profile：请清空 Profile 或改用「按运行时配置复现」')
    return
  }
  if (profileCapabilityBlocked.value) {
    ElMessage.error(
      `当前 Runtime 未声明 ${EXECUTION_PROFILE_CAPABILITY} 能力，提交将被后端拒绝（409）；` +
      `系统不会自动降级，请升级 Runtime 或显式选择「${EXECUTION_PROFILE_OMITTED_LABEL}」`,
    )
    return
  }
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
    // N-M1：契约 TestCreate.timeout_seconds le=300 —— 提交前兜底截断（表单 :max 已 300）
    const timeoutClamped = Math.min(300, Math.max(1, Math.round(Number(body.timeout_seconds) || 40)))
    const payload: CreateTestRequest = {
      ...body,
      timeout_seconds: timeoutClamped,
      profile_id: form.profile_id || undefined,
    }
    // 仅 L4 发送 execution_profile；非 L4 发送会触发后端 400 EXECUTION_PROFILE_REQUIRES_L4
    if (isL4Level.value && executionProfile.value !== 'omit') payload.execution_profile = executionProfile.value
    else delete payload.execution_profile
    // B-10：Idempotency-Key 由 api client 对写操作自动附带
    const run = await testsApi.create(runtime_id, payload)
    ElMessage.success('测试已接受，Job 已创建')
    createVisible.value = false
    if (runtimeFilter.value === runtime_id) await list.reload()
    openDetail(run.id)
  } catch (e) {
    ElMessage.error(errorMessage(e))
  } finally {
    creating.value = false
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
const runMetrics = computed<TestMetrics>(() => run.value?.metrics ?? {})
const runResult = computed(() => run.value?.result)

// --- FA-05 业务结果（与技术判据分离；无可靠判据一律「未评估」） ------------------
const businessDisplay = computed(() => businessStatusDisplay(runResult.value))
const businessEvaluated = computed(() => isBusinessEvaluated(runResult.value))
const technicalDisplay = computed(() => technicalPassDisplay(runResult.value))
const technicalBusinessDivergence = computed(() => isTechnicalBusinessDivergence(runResult.value))
const missingSteps = computed(() => missingStepsOf(runResult.value))

// --- 预置用例分栏：model_source=fixture 标记「模拟模型」 -------------------------
const modelSourceTag = computed(() => modelSourceDisplay(runResult.value))
const modelSourceStats = computed(() => {
  const stats = {
    runtime: { total: 0, passed: 0 },
    fixture: { total: 0, passed: 0 },
    unknown: { total: 0, passed: 0 },
  }
  for (const item of filteredItems.value) {
    const bucket = stats[modelSourceOf(item.result)]
    bucket.total += 1
    if (item.result?.passed === true) bucket.passed += 1
  }
  return stats
})

// --- FA-03 实际配置差异（按 execution_profile 门控出现） ------------------------
const showExecutionProfilePanel = computed(() => hasExecutionProfile(runResult.value))
const differenceTable = computed(() => differenceRows(runResult.value?.differences ?? null))
const differenceFlagList = computed(() => differenceFlags(runResult.value?.differences ?? null))
const visibleTools = computed(() => visibleToolsOf(runResult.value))
const effectiveBudget = computed(() => effectiveBudgetOf(runResult.value))
const profileSummary = computed(() => profileSummaryOf(runResult.value))
const effectiveProfileId = computed(() => effectiveProfileIdOf(runResult.value))
const zeroToolNote = computed(() => zeroToolNoteOf(runResult.value))

function openDetail(id: string): void {
  detailId.value = id
  detailVisible.value = true
}
watch(detailVisible, (v) => { if (!v) { testWatch.stop(); detailId.value = null } })

onMounted(async () => {
  try {
    runtimes.value = (await runtimesApi.listAll()).filter((r) => r.status !== 'revoked')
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
      <el-select v-model="runtimeFilter" clearable filterable placeholder="选择 Runtime（必选）" style="width: 220px" data-test="test-runtime-filter">
        <el-option v-for="r in runtimes" :key="r.id" :label="r.name" :value="r.id" />
      </el-select>
      <el-select v-model="levelFilter" clearable placeholder="按级别（当前页）" style="width: 170px">
        <el-option v-for="l in LEVELS" :key="l" :label="TEST_LEVEL_LABELS[l]" :value="l" />
      </el-select>
      <el-select v-model="statusFilter" clearable placeholder="按状态（当前页）" style="width: 160px">
        <el-option v-for="(d, s) in TEST_DISPLAY" :key="s" :label="d.label" :value="s" />
      </el-select>
      <el-button :disabled="!runtimeFilter" @click="list.reload()">刷新</el-button>
    </div>
    <el-alert
      v-if="!runtimeFilter"
      type="info"
      :closable="false"
      show-icon
      title="请先选择 Runtime"
      description="后端按 Runtime 维度提供测试列表（GET /runtimes/{id}/tests），无全局测试列表；级别/状态过滤作用于当前页。"
      style="margin-bottom: 12px"
    />

    <PageState :loading="list.loading.value" :error="list.error.value" :empty="list.isEmpty.value" empty-text="暂无测试记录" @retry="list.reload()">
      <!-- 预置用例分栏：model_source=fixture 为「模拟模型」，不与真实模型结果混算 -->
      <div class="fa-toolbar" data-test="model-source-stats" style="margin-bottom: 8px">
        <span class="fa-muted">当前页分栏统计：</span>
        <el-tag type="success" effect="plain" size="small" data-test="stats-runtime">真实模型 {{ modelSourceStats.runtime.total }} 条 · 通过 {{ modelSourceStats.runtime.passed }}</el-tag>
        <el-tag type="warning" effect="plain" size="small" data-test="stats-fixture">模拟模型 {{ modelSourceStats.fixture.total }} 条 · 通过 {{ modelSourceStats.fixture.passed }}</el-tag>
        <el-tag v-if="modelSourceStats.unknown.total" type="info" effect="plain" size="small" data-test="stats-unknown">未标注 {{ modelSourceStats.unknown.total }} 条</el-tag>
      </div>
      <el-table :data="filteredItems" border stripe>
        <el-table-column label="Runtime" min-width="130">
          <template #default="{ row }">{{ runtimeName(row.runtime_id) }}</template>
        </el-table-column>
        <el-table-column label="级别" width="110">
          <template #default="{ row }">{{ TEST_LEVEL_LABELS[row.level as TestLevel] ?? row.level_label ?? row.level }}</template>
        </el-table-column>
        <el-table-column label="模式" width="90">
          <template #default="{ row }">{{ MODE_LABELS[row.mode as RunnerMode] ?? row.mode }}</template>
        </el-table-column>
        <el-table-column label="状态" width="160">
          <template #default="{ row }">
            <span :data-test="`test-status-${(row as TestRun).id}`">
              <StatusTag :display="testStatusDisplay(row as TestRun)" />
            </span>
          </template>
        </el-table-column>
        <el-table-column label="TTFT" width="80">
          <template #default="{ row }">{{ formatDurationMs(row.metrics?.ttft_ms) }}</template>
        </el-table-column>
        <el-table-column label="TTFV" width="80">
          <template #default="{ row }">{{ formatDurationMs(row.metrics?.ttfv_ms) }}</template>
        </el-table-column>
        <el-table-column label="总耗时" width="80">
          <template #default="{ row }">{{ formatDurationMs(row.metrics?.total_ms) }}</template>
        </el-table-column>
        <el-table-column label="结果" width="130">
          <template #default="{ row }">
            <el-tag v-if="(row as TestRun).result?.passed === true" type="success" size="small" :data-test="`test-verdict-${(row as TestRun).id}`">通过</el-tag>
            <!-- v1.3.4 P3-4：unresolved_tool_intent 是 fail-closed 正确拦截 → 警示标注，非红色故障 -->
            <el-tag v-else-if="isUnresolvedIntercept(row as TestRun)" type="warning" size="small" :data-test="`test-verdict-${(row as TestRun).id}`">已拦截</el-tag>
            <el-tag v-else-if="(row as TestRun).result?.passed === false" type="danger" size="small" :data-test="`test-verdict-${(row as TestRun).id}`">失败</el-tag>
            <span v-else class="fa-muted">—</span>
          </template>
        </el-table-column>
        <el-table-column label="创建时间" width="150">
          <template #default="{ row }">{{ formatDateTime(row.created_at) }}</template>
        </el-table-column>
        <el-table-column label="模型来源" width="110">
          <template #default="{ row }">
            <el-tag
              v-if="modelSourceOf((row as TestRun).result) !== 'unknown'"
              :type="modelSourceDisplay((row as TestRun).result).tag"
              size="small"
              effect="plain"
              :data-test="`test-model-source-${(row as TestRun).id}`"
            >
              {{ modelSourceDisplay((row as TestRun).result).label }}
            </el-tag>
            <span v-else class="fa-muted">—</span>
          </template>
        </el-table-column>
        <el-table-column label="操作" width="110" fixed="right">
          <template #default="{ row }">
            <el-button link type="primary" @click="openDetail(row.id)">详情</el-button>
            <el-tooltip content="后端能力未就绪：无测试取消端点" placement="top">
              <span>
                <el-button v-if="canRun && !isTerminalTest(row.status)" link type="danger" disabled>取消</el-button>
              </span>
            </el-tooltip>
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
          <el-select v-model="form.runtime_id" filterable style="width: 100%" data-test="create-runtime-select">
            <el-option v-for="r in runtimes" :key="r.id" :label="r.name" :value="r.id" />
          </el-select>
        </el-form-item>
        <el-form-item label="测试级别">
          <el-select v-model="form.level" style="width: 100%" data-test="create-level-select">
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
        <el-form-item v-if="form.level === 'mcp'" label="MCP 连接">
          <el-alert
            type="info"
            :closable="false"
            title="L3 使用 Runtime 已配置的 MCP 连接（服务端解析），无需在此指定服务器。"
          />
        </el-form-item>
        <el-form-item v-if="isL4Level" label="执行口径">
          <el-radio-group v-model="executionProfile" data-test="execution-profile-group">
            <el-radio value="runtime_equivalent">{{ EXECUTION_PROFILE_LABELS.runtime_equivalent }}</el-radio>
            <el-radio value="explicit">{{ EXECUTION_PROFILE_LABELS.explicit }}</el-radio>
            <el-radio value="omit">{{ EXECUTION_PROFILE_OMITTED_LABEL }}</el-radio>
          </el-radio-group>
          <div class="fa-muted" data-test="execution-profile-hint" style="margin-top: 4px">
            <template v-if="executionProfile === 'runtime_equivalent'">按 Runtime 生效配置、授权工具与隔离历史复现（可选已发布 Profile）——新界面推荐口径。</template>
            <template v-else-if="executionProfile === 'explicit'">保留调用者显式指定的工具、参数与提示词，用于单项测试；不接受 Profile。</template>
            <template v-else>不发送 execution_profile 字段，后端维持旧客户端行为。</template>
          </div>
        </el-form-item>
        <el-form-item v-if="!isL4Level" label="执行口径">
          <span class="fa-muted" data-test="execution-profile-l4-only">execution_profile 仅适用于 L4（agent_e2e / release_smoke）；当前级别不发送该字段。</span>
        </el-form-item>
        <el-form-item v-if="isL4Level" label="Profile">
          <el-select
            v-model="form.profile_id"
            clearable
            filterable
            style="width: 100%"
            :disabled="executionProfile === 'explicit'"
            data-test="execution-profile-profile-select"
          >
            <el-option v-for="p in profiles" :key="p.id" :label="p.name" :value="p.id" />
          </el-select>
          <span v-if="executionProfile === 'explicit'" class="fa-muted" data-test="explicit-profile-disabled">
            显式指定（explicit）不接受 Profile（后端 400 PROFILE_REQUIRES_RUNTIME_EQUIVALENT）。
            <!-- R1-MINOR-1：原 v-else-if 与本 v-if 互斥 → 提示恒不可达；并入 explicit 分支（可随清空事件出现） -->
            <span v-if="profileClearedByExplicit" data-test="explicit-profile-cleared">已清空 Profile：切换为显式指定时自动移除。</span>
          </span>
        </el-form-item>
        <el-form-item label="超时（秒）">
          <!-- N-M1：契约 TestCreate.timeout_seconds le=300（原 600 超限 → 真实后端 400） -->
          <el-input-number v-model="form.timeout_seconds" :min="1" :max="300" />
        </el-form-item>
        <el-form-item label="保存 Transcript">
          <el-switch v-model="form.save_transcript" />
          <span class="fa-muted" style="margin-left: 8px">opt-in：仅保存脱敏摘要</span>
        </el-form-item>
      </el-form>
      <el-alert
        v-if="profileCapabilityBlocked"
        data-test="execution-profile-capability-error"
        type="error"
        :closable="false"
        show-icon
        style="margin-bottom: 8px"
        title="当前 Runtime 不支持 execution_profile"
        :description="`所选 Runtime 未声明 ${EXECUTION_PROFILE_CAPABILITY} 能力，提交将被后端拒绝（409 RUNTIME_CAPABILITY_UNSUPPORTED）。系统不会自动降级为旧行为：请升级 Runtime，或显式选择「${EXECUTION_PROFILE_OMITTED_LABEL}」。`"
      />
      <el-alert
        v-if="isL4Level && executionProfile === 'explicit'"
        data-test="explicit-zero-tools-note"
        type="info"
        :closable="false"
        show-icon
        style="margin-bottom: 8px"
        title="显式指定：本次仅测模型回复"
        description="当前表单未提交工具清单（零工具），Runtime 会在结果中标记 zero_tool_reason=model_only 与「本次仅测模型回复」；该标记不代表工具执行成功。"
      />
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

    <!-- 详情 -->
    <el-dialog v-model="detailVisible" title="测试详情" width="960px" destroy-on-close>
      <div v-if="testWatch.error.value" class="fa-error">{{ testWatch.error.value }}</div>
      <div v-if="!run" v-loading="true" style="min-height: 200px" />
      <template v-else>
        <div class="fa-toolbar">
          <span data-test="test-detail-status"><StatusTag :display="testStatusDisplay(run)" /></span>
          <el-tag type="info" size="small" effect="plain">隔离测试会话（TEST-001）</el-tag>
          <span class="fa-muted">{{ TEST_LEVEL_LABELS[run.level as TestLevel] ?? run.level }} · {{ MODE_LABELS[run.mode as RunnerMode] ?? run.mode }} · {{ runtimeName(run.runtime_id) }}</span>
          <el-tag v-if="testWatch.polling.value" type="info" size="small">轮询中（{{ testWatch.pollsUsed.value }}/150）</el-tag>
          <el-tag v-if="testWatch.terminal.value" type="success" size="small">已到终态</el-tag>
          <el-button size="small" @click="testWatch.refresh()">刷新</el-button>
        </div>

        <el-descriptions :column="4" border size="small" style="margin-bottom: 12px">
          <el-descriptions-item label="TTFT">{{ formatDurationMs(runMetrics.ttft_ms) }}</el-descriptions-item>
          <el-descriptions-item label="TTFV">{{ formatDurationMs(runMetrics.ttfv_ms) }}</el-descriptions-item>
          <el-descriptions-item label="总耗时">{{ formatDurationMs(runMetrics.total_ms) }}</el-descriptions-item>
          <el-descriptions-item label="模型调用">{{ formatNumber(runMetrics.model_calls) }}</el-descriptions-item>
          <el-descriptions-item label="工具轮数">{{ formatNumber(runMetrics.tool_rounds) }}</el-descriptions-item>
          <el-descriptions-item label="Prompt tokens">{{ formatNumber(runMetrics.prompt_tokens) }}</el-descriptions-item>
          <el-descriptions-item label="Completion tokens">{{ formatNumber(runMetrics.completion_tokens) }}</el-descriptions-item>
          <el-descriptions-item label="恢复调用">{{ formatNumber(runMetrics.recovery_calls) }}</el-descriptions-item>
        </el-descriptions>

        <template v-if="runResult && runResult.passed != null">
          <el-alert
            data-test="test-result"
            :type="runResult.passed ? 'success' : isUnresolvedIntercept(run) ? 'warning' : 'error'"
            :title="`${runResult.passed ? '测试通过' : isUnresolvedIntercept(run) ? '未解析工具意图（已拦截）' : '测试失败'} · 结束原因：${FINISH_LABELS[runResult.finish_reason ?? ''] ?? runResult.finish_reason ?? '—'}`"
            :closable="false"
            style="margin-bottom: 12px"
          />
        </template>

        <!-- FA-05 业务结果：与技术判据分离展示；旧记录缺业务字段 → 如实「未评估」 -->
        <div v-if="runResult" class="fa-panel" data-test="business-result-panel">
          <div class="fa-toolbar">
            <span class="fa-panel-title">业务结果（FA-05）</span>
            <el-tag :type="businessDisplay.tag" data-test="business-status-tag">{{ businessDisplay.label }}</el-tag>
            <el-tag :type="technicalDisplay.tag" effect="plain" data-test="technical-passed-tag">{{ technicalDisplay.label }}</el-tag>
            <el-tag
              :type="runResult.passed === true ? 'success' : runResult.passed === false ? 'danger' : 'info'"
              effect="plain"
              data-test="overall-passed-tag"
            >
              总体：{{ runResult.passed === true ? '通过' : runResult.passed === false ? '未通过' : '未定' }}
            </el-tag>
            <el-tag :type="modelSourceTag.tag" effect="plain" data-test="detail-model-source-tag">{{ modelSourceTag.label }}</el-tag>
          </div>
          <el-alert
            v-if="technicalBusinessDivergence"
            data-test="technical-business-divergence"
            type="warning"
            :closable="false"
            show-icon
            style="margin: 6px 0"
            title="技术通过，但业务未成功"
            description="技术判据（technical_passed）与业务状态（task_status）不一致：不能把 Runner 的技术终止或非空回答当作业务完成。"
          />
          <el-descriptions :column="2" border size="small">
            <el-descriptions-item label="业务状态">
              <span data-test="business-status-raw">{{ businessEvaluated ? String(runResult.task_status ?? '') : '—' }}</span>
              <span class="fa-muted">（{{ businessDisplay.label }}）</span>
            </el-descriptions-item>
            <el-descriptions-item label="判定依据">
              <span data-test="evaluation-basis">{{ businessEvaluated ? evaluationBasisLabel(runResult.evaluation_basis) : '—' }}</span>
            </el-descriptions-item>
            <el-descriptions-item label="原因码">
              <span data-test="task-reason">{{ businessEvaluated ? taskReasonLabel(runResult.task_reason) : '未评估' }}</span>
            </el-descriptions-item>
            <el-descriptions-item label="模型结束原因">{{ runResult.model_finish_reason ?? '—' }}</el-descriptions-item>
          </el-descriptions>
          <div v-if="missingSteps.length" style="margin-top: 8px">
            <p class="fa-muted">未完成的必要步骤（missing_steps）：</p>
            <ul class="fa-missing-steps" data-test="missing-steps">
              <li v-for="(step, i) in missingSteps" :key="i">{{ step }}</li>
            </ul>
          </div>
          <p v-else class="fa-muted" data-test="missing-steps-empty">无缺失步骤记录。</p>
        </div>

        <!-- FA-03 实际配置差异：仅在实际执行口径存在时出现（后端按 execution_profile 门控写入） -->
        <div v-if="runResult && showExecutionProfilePanel" class="fa-panel" data-test="execution-profile-panel">
          <div class="fa-toolbar">
            <span class="fa-panel-title">实际配置（FA-03）</span>
            <el-tag type="primary" data-test="execution-profile-value">{{ executionProfileLabel(runResult.execution_profile) }}</el-tag>
            <el-tag :type="modelSourceTag.tag" effect="plain">{{ modelSourceTag.label }}</el-tag>
            <el-tag v-if="zeroToolNote" type="warning" data-test="zero-tool-note">{{ zeroToolNote }}</el-tag>
          </div>
          <el-descriptions :column="2" border size="small">
            <el-descriptions-item label="实际 Profile"><span data-test="effective-profile">{{ effectiveProfileId }}</span></el-descriptions-item>
            <el-descriptions-item label="Profile 版本">{{ profileSummary?.version ?? '—' }}</el-descriptions-item>
            <el-descriptions-item label="提示词（字符 / tokens）">
              {{ profileSummary ? `${profileSummary.prompt_chars ?? profileSummary.chars ?? '—'} / ${profileSummary.prompt_tokens ?? profileSummary.tokens ?? '—'}` : '—' }}
            </el-descriptions-item>
            <el-descriptions-item label="有效预算"><span data-test="effective-budget">{{ formatBudget(effectiveBudget) }}</span></el-descriptions-item>
            <el-descriptions-item label="可见工具" :span="2">
              <span v-if="visibleTools.length" data-test="visible-tools">{{ visibleTools.join('、') }}</span>
              <span v-else class="fa-muted" data-test="visible-tools-empty">（无可见工具）</span>
            </el-descriptions-item>
          </el-descriptions>
          <table v-if="differenceTable.length" class="fa-diff-table" data-test="difference-table">
            <thead>
              <tr><th>项目</th><th>请求</th><th>实际</th><th>是否差异</th></tr>
            </thead>
            <tbody>
              <tr v-for="row in differenceTable" :key="row.key" :data-test="`difference-row-${row.key}`">
                <td>{{ row.label }}</td>
                <td>{{ row.requested }}</td>
                <td>{{ row.effective }}</td>
                <td>
                  <el-tag :type="row.differs ? 'warning' : 'info'" size="small" effect="plain">
                    {{ row.differs ? '有差异' : '一致' }}
                  </el-tag>
                </td>
              </tr>
            </tbody>
          </table>
          <div v-if="differenceFlagList.length" class="fa-toolbar" data-test="difference-flags" style="margin-top: 8px">
            <span class="fa-muted">差异标记：</span>
            <el-tag v-for="flag in differenceFlagList" :key="flag" type="info" size="small" effect="plain">{{ differenceFlagLabel(flag) }}</el-tag>
          </div>
        </div>

        <el-tabs>
          <el-tab-pane label="结果摘要">
            <div v-if="runResult?.summary" class="fa-markdown" style="min-height: 60px; white-space: pre-wrap">{{ runResult.summary }}</div>
            <el-descriptions v-if="runResult" :column="2" border size="small" style="margin-top: 8px">
              <el-descriptions-item label="引擎">{{ runResult.engine ?? '—' }}</el-descriptions-item>
              <el-descriptions-item label="状态">{{ runResult.state ?? '—' }}</el-descriptions-item>
              <el-descriptions-item label="停止原因">{{ runResult.stop_reason ?? '—' }}</el-descriptions-item>
              <el-descriptions-item label="测试会话">{{ runResult.test_session_id ?? run.test_session_id ?? '—' }}</el-descriptions-item>
            </el-descriptions>
            <div v-if="runResult?.transcript" style="margin-top: 8px">
              <p class="fa-muted">Transcript（脱敏摘要，opt-in）：</p>
              <pre class="fa-json">{{ JSON.stringify(runResult.transcript, null, 2) }}</pre>
            </div>
            <div v-if="!runResult" class="fa-muted">测试尚未产出结果。</div>
          </el-tab-pane>
          <el-tab-pane v-if="runResult?.errors?.length" :label="`错误（${runResult.errors.length}）`">
            <el-alert
              v-for="(err, i) in runResult.errors"
              :key="i"
              type="error"
              :title="err"
              :closable="false"
              style="margin-bottom: 8px"
            />
          </el-tab-pane>
          <el-tab-pane label="Trace / 明细">
            <el-alert
              type="warning"
              :closable="false"
              show-icon
              title="后端能力未就绪"
              description="后端测试结果暂不返回 Trace 时间线、健康检查项、工具调用明细、最终回答与 native 基线对照（M-08 缺口，待后端对齐）。当前仅展示结果摘要与错误列表。"
            />
          </el-tab-pane>
        </el-tabs>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
.fa-json {
  background: var(--el-fill-color-light);
  border-radius: 4px;
  padding: 8px;
  font-size: 12px;
  max-height: 240px;
  overflow: auto;
}

.fa-panel {
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 6px;
  padding: 10px 12px;
  margin-bottom: 12px;
}

.fa-panel-title {
  font-weight: 600;
  margin-right: 8px;
}

.fa-missing-steps {
  margin: 4px 0 0 18px;
  font-size: 13px;
}

.fa-diff-table {
  width: 100%;
  border-collapse: collapse;
  margin-top: 8px;
  font-size: 13px;
}

.fa-diff-table th,
.fa-diff-table td {
  border: 1px solid var(--el-border-color-lighter);
  padding: 4px 8px;
  text-align: left;
  vertical-align: top;
}

.fa-diff-table th {
  background: var(--el-fill-color-light);
  font-weight: 600;
}
</style>