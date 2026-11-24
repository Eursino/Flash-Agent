<script setup lang="ts">
/**
 * UI-12 Runner 策略（M-09 已启用，2026-11-24）：接真实 /runner-policy API 族。
 * - 生效策略 + 全局默认 + 逐字段来源（三层覆盖可视化：公司默认 → 分组模板 → Runtime 覆盖，内置默认兜底）
 * - §6.4 五字段可编辑（mode/max_model_calls/max_tool_rounds/max_visible_tools/timeout_seconds），
 *   校验与后端同源（shared/protocols/runner_policy.py 镜像，见 utils/validation.ts）
 * - 保存草稿（PUT，部分更新；只提交 mode 时后端按 §4.2 预设补齐并回显）→ 发布（复用 validate+publish 管线）
 * - 测试按钮：L4 agent_e2e 隔离会话试跑候选策略（202 + Idempotency-Key），useJobWatch 跟踪至终态
 * - 错误态如实：后端不可达/校验失败原样展示，不假装有能力。
 */
import { computed, onMounted, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { configApi } from '@/api/modules/config'
import { runtimesApi } from '@/api/modules/runtimes'
import { testsApi } from '@/api/modules/tests'
import { ApiError, newIdempotencyKey } from '@/api/client'
import { useAuthStore } from '@/stores/auth'
import { useJobWatch } from '@/composables/useJobWatch'
import { errorMessage } from '@/composables/useAsyncData'
import { deviceStatusDisplay, TEST_DISPLAY, configVersionDisplay, isTerminalTest } from '@/utils/stateMachine'
import {
  RUNNER_LIMITS, RUNNER_MODE_LABELS, RUNNER_FIELD_LABELS,
  validateRunnerPolicyIssues, runnerFieldRangeMax,
} from '@/utils/validation'
import PageState from '@/components/PageState.vue'
import type {
  RuntimeInfo, RunnerPolicy, RunnerPolicyFields, RunnerPolicyIssue,
  RunnerPolicyTestResult, RunnerPolicyUpdate, TestRun, TestStatus,
} from '@/api/types'

const auth = useAuthStore()
const canEdit = auth.hasPermission('configs:write')
const canPublish = auth.hasPermission('configs:publish')
const canTest = auth.hasPermission('tests:write')

/** 策略来源标签（三层覆盖 + 内置兜底；与 RuntimeDetailView 配置 tab 同口径） */
const SOURCE_LABEL: Record<string, string> = {
  builtin: '内置默认',
  global: '公司默认',
  runtime_group: '分组模板',
  runtime: 'Runtime 覆盖',
}
const SOURCE_TAG: Record<string, 'info' | 'success' | 'warning' | 'primary'> = {
  builtin: 'info',
  global: 'success',
  runtime_group: 'warning',
  runtime: 'primary',
}
const POLICY_FIELDS: (keyof RunnerPolicyFields)[] = [
  'mode', 'max_model_calls', 'max_tool_rounds', 'max_visible_tools', 'timeout_seconds',
]

function fieldValue(v: RunnerPolicyFields[keyof RunnerPolicyFields]): string {
  return v === null || v === undefined ? '—' : String(v)
}

// --- Runtime 选择（真实端点） ---------------------------------------------------
const runtimes = ref<RuntimeInfo[]>([])
const runtimesLoading = ref(false)
const runtimesError = ref<string | null>(null)
const selectedRuntimeId = ref<string | null>(null)

async function loadRuntimes(): Promise<void> {
  runtimesLoading.value = true
  runtimesError.value = null
  try {
    runtimes.value = await runtimesApi.listAll()
  } catch (e) {
    runtimesError.value = errorMessage(e)
  } finally {
    runtimesLoading.value = false
  }
}

// --- 策略加载（GET /runner-policy） ---------------------------------------------
const policy = ref<RunnerPolicy | null>(null)
const policyLoading = ref(false)
const policyError = ref<string | null>(null)

const form = ref<RunnerPolicyFields>({
  mode: 'fast_tool', max_model_calls: 2, max_tool_rounds: 1, max_visible_tools: 16, timeout_seconds: 60,
})
const baseline = ref<RunnerPolicyFields>({ ...form.value })
const formReady = ref(false)
const serverIssues = ref<RunnerPolicyIssue[]>([])
const changeSummary = ref('')

const limits = computed(() => policy.value?.limits ?? RUNNER_LIMITS)
/** 本地同源校验（§6.4 范围 ∧ 组织上限 ∧ 模式硬上限 ∧ direct 0 批次） */
const issues = computed(() => validateRunnerPolicyIssues({ ...form.value }, limits.value))
function fieldIssue(field: keyof RunnerPolicyFields): RunnerPolicyIssue | undefined {
  return issues.value.find((i) => i.field === field)
    ?? serverIssues.value.find((i) => i.field === field)
}
const changedFields = computed(() =>
  POLICY_FIELDS.filter((k) => form.value[k] !== baseline.value[k]),
)

/** 从 body.runner 窄化出 §6.4 五字段（缺失回落当前值，不臆造） */
function pickFields(src: Partial<RunnerPolicyFields> | undefined, fallback: RunnerPolicyFields): RunnerPolicyFields {
  const out = { ...fallback }
  if (src) {
    for (const k of POLICY_FIELDS) {
      const v = src[k]
      if (v !== undefined && v !== null) (out as Record<string, unknown>)[k] = v
    }
  }
  return out
}

/** 表单基准：有草稿读草稿 body（经 versions 列表，后端无 GET /config-versions/{id}），否则当前生效 */
async function initForm(view: RunnerPolicy): Promise<void> {
  let base = pickFields(view.effective, form.value)
  if (view.draft_version && view.policy_template_id) {
    try {
      const page = await configApi.versions.list({ template_id: view.policy_template_id, page_size: 100 })
      const draft = page.items.find((v) => v.id === view.draft_version?.version_id)
      if (draft?.body?.runner) {
        base = pickFields(draft.body.runner, base)
      } else if (!draft) {
        // N-6（t_00ba0de4）：草稿版本落在前 100 个版本之外（或分页变化）时显式告警，
        // 不再静默回落生效值——用户看到的表单值与实际提交基准（服务端草稿）可能不同。
        ElMessage.warning('未能定位草稿版本内容（可能超出最近 100 个版本），表单暂以当前生效策略为基准（保存仍基于服务端草稿合并）')
      }
    } catch {
      ElMessage.warning('草稿内容读取失败，表单暂以当前生效策略为基准（保存仍基于服务端草稿合并）')
    }
  }
  form.value = { ...base }
  baseline.value = { ...base }
  serverIssues.value = []
  formReady.value = true
}

async function loadPolicy(keepForm = false): Promise<void> {
  if (!selectedRuntimeId.value) return
  policyLoading.value = true
  policyError.value = null
  try {
    const view = await configApi.runner.get(selectedRuntimeId.value)
    policy.value = view
    if (!keepForm) await initForm(view)
  } catch (e) {
    policyError.value = errorMessage(e)
    policy.value = null
    formReady.value = false
  } finally {
    policyLoading.value = false
  }
}

watch(selectedRuntimeId, (id) => {
  policy.value = null
  formReady.value = false
  testId.value = null
  testMeta.value = null
  lastTestFormTimeout.value = null
  if (id) void loadPolicy()
})

// direct 模式不允许工具批次：切换时本地归零（与后端 DIRECT_REQUIRES_ZERO_TOOL_ROUNDS 一致）
watch(() => form.value.mode, (mode, old) => {
  if (mode === 'direct' && old !== 'direct') form.value.max_tool_rounds = 0
  serverIssues.value = []
})

function rangeMax(field: 'max_model_calls' | 'max_tool_rounds' | 'max_visible_tools' | 'timeout_seconds'): number {
  return runnerFieldRangeMax(field, limits.value)
}

// --- 保存草稿（PUT /runner-policy） ---------------------------------------------
const saving = ref(false)
const canSave = computed(() =>
  canEdit && formReady.value && !saving.value && changedFields.value.length > 0 && issues.value.length === 0,
)

async function saveDraft(): Promise<void> {
  if (!selectedRuntimeId.value || !canSave.value) return
  saving.value = true
  serverIssues.value = []
  try {
    const patch = Object.fromEntries(
      changedFields.value.map((k) => [k, form.value[k]]),
    ) as Partial<RunnerPolicyFields>
    const body: RunnerPolicyUpdate = {
      runtime_id: selectedRuntimeId.value,
      ...patch,
      change_summary: changeSummary.value.trim().slice(0, 200),
    }
    const draft = await configApi.runner.saveDraft(body)
    // 回显：只提交 mode 时后端按 §4.2 预设补齐未提交预算
    form.value = pickFields(draft.runner, form.value)
    baseline.value = { ...form.value }
    changeSummary.value = ''
    ElMessage.success(
      draft.unchanged
        ? '与当前草稿一致，未产生新版本'
        : `草稿 v${draft.version_no} 已保存（${draft.reused_draft ? '原地更新' : '新建版本'}），发布后生效`,
    )
    await loadPolicy(true)
  } catch (e) {
    if (e instanceof ApiError && Array.isArray(e.details.issues)) {
      serverIssues.value = e.details.issues as RunnerPolicyIssue[]
    }
    ElMessage.error(errorMessage(e))
  } finally {
    saving.value = false
  }
}

// --- 发布（POST /runner-policy/publish） ----------------------------------------
const publishing = ref(false)
const draftBrief = computed(() => policy.value?.draft_version ?? null)
const canPublishNow = computed(() =>
  canPublish && !!draftBrief.value && !publishing.value
  && (draftBrief.value.status === 'draft' || draftBrief.value.status === 'validated'),
)

async function publishDraft(): Promise<void> {
  const draft = draftBrief.value
  if (!draft || !selectedRuntimeId.value || !canPublishNow.value) return
  try {
    await ElMessageBox.confirm(
      `发布草稿 v${draft.version_no}？发布将复用校验+发布管线，生效后下发至受影响 Runtime。`,
      '发布 Runner 策略',
      { type: 'warning', confirmButtonText: '发布', cancelButtonText: '取消' },
    )
  } catch {
    return // 用户取消
  }
  publishing.value = true
  try {
    const res = await configApi.runner.publish(draft.version_id, selectedRuntimeId.value)
    ElMessage.success(`已发布 v${res.version.version_no}，受影响 Runtime ${res.affected_runtime_ids?.length ?? 0} 个`)
    await loadPolicy()
  } catch (e) {
    ElMessage.error(errorMessage(e))
  } finally {
    publishing.value = false
  }
}

// --- 隔离测试（POST /runner-policy/test，L4 agent_e2e） --------------------------
const testing = ref(false)
const testPrompt = ref('请回复 pong')
const testId = ref<string | null>(null)
const testMeta = ref<RunnerPolicyTestResult | null>(null)
// N-1（t_00ba0de4）：快照「提交试跑时」的超时值。夹取横幅与提交值比较，
// 而非当前表单值——否则测试后用户再改超时，横幅会漂移甚至误报「已夹取」。
const lastTestFormTimeout = ref<number | null>(null)
const testWatch = useJobWatch<TestRun>(
  testId,
  (id) => testsApi.get(id),
  (status) => isTerminalTest(status as TestStatus),
  'test_progress',
)
const testRun = computed(() => testWatch.data.value)
const testTimeoutClamped = computed(() =>
  !!testMeta.value && lastTestFormTimeout.value != null
  && testMeta.value.timeout_seconds < lastTestFormTimeout.value,
)

async function runTest(): Promise<void> {
  if (!selectedRuntimeId.value || !canTest || testing.value) return
  testing.value = true
  // N-1：提交瞬间快照超时（夹取判定基准），此后表单改动不影响本次横幅
  lastTestFormTimeout.value = form.value.timeout_seconds ?? null
  try {
    const res = await configApi.runner.test(
      {
        runtime_id: selectedRuntimeId.value,
        ...form.value,
        prompt: testPrompt.value.trim() || '请回复 pong',
        tool_policy: 'mock_write_tools',
        save_transcript: false,
      },
      newIdempotencyKey(),
    )
    testMeta.value = res
    testId.value = res.test.id // useJobWatch 自动开始 WS+轮询
    ElMessage.success(`隔离测试已创建（${res.test.id.slice(0, 8)}…），跟踪中`)
  } catch (e) {
    ElMessage.error(errorMessage(e))
  } finally {
    testing.value = false
  }
}

// --- 预设（§4.2，来自 GET presets，不在前端臆造） --------------------------------
function applyPreset(presetPolicy: Partial<RunnerPolicyFields>): void {
  form.value = pickFields(presetPolicy, form.value)
  if (form.value.mode === 'direct') form.value.max_tool_rounds = 0
  serverIssues.value = []
}

onMounted(() => void loadRuntimes())
</script>

<template>
  <div class="fa-page">
    <div class="fa-page-header">
      <div>
        <h2 class="fa-page-title">Runner 策略</h2>
        <p class="fa-page-desc">
          三层覆盖（公司默认 → 分组模板 → Runtime 覆盖）+ 内置默认兜底（CFG-002/004）。
          direct 模式 max_tool_rounds 必须为 0；max_model_calls 范围 1~20（组织上限）；策略超时 1~600 秒。
        </p>
      </div>
    </div>

    <el-card class="fa-card" style="margin-bottom: 16px">
      <template #header><span>选择 Runtime</span></template>
      <PageState :loading="runtimesLoading" :error="runtimesError" @retry="loadRuntimes">
        <el-select
          v-model="selectedRuntimeId"
          placeholder="选择 Runtime（真实列表）"
          filterable
          clearable
          style="width: 100%"
          data-testid="runner-runtime-select"
        >
          <el-option
            v-for="r in runtimes"
            :key="r.id"
            :label="`${r.name}（${deviceStatusDisplay(r.status).label}）`"
            :value="r.id"
          />
        </el-select>
      </PageState>
    </el-card>

    <el-empty v-if="!selectedRuntimeId" description="选择 Runtime 后加载其生效 Runner 策略" :image-size="80" />

    <PageState v-else :loading="policyLoading" :error="policyError" @retry="() => loadPolicy()">
      <template v-if="policy">
        <el-row :gutter="16">
          <el-col :span="14">
            <el-card class="fa-card">
              <template #header>
                <div style="display: flex; justify-content: space-between; align-items: center">
                  <span>生效策略（三层覆盖 + 内置兜底）</span>
                  <span>
                    <el-tag v-if="policy.draft_version" size="small" :type="configVersionDisplay(policy.draft_version.status).tag" style="margin-right: 6px">
                      草稿 v{{ policy.draft_version.version_no }} · {{ configVersionDisplay(policy.draft_version.status).label }}
                    </el-tag>
                    <el-tag v-if="policy.published_version" size="small" :type="configVersionDisplay(policy.published_version.status).tag">
                      已发布 v{{ policy.published_version.version_no }}
                    </el-tag>
                    <el-tag v-if="!policy.draft_version && !policy.published_version" size="small" type="info">无专属版本（继承）</el-tag>
                  </span>
                </div>
              </template>
              <table class="policy-table" data-testid="runner-effective-table">
                <thead>
                  <tr><th>字段</th><th>生效值</th><th>来源</th></tr>
                </thead>
                <tbody>
                  <tr v-for="f in POLICY_FIELDS" :key="f">
                    <td>{{ RUNNER_FIELD_LABELS[f] }}</td>
                    <td class="policy-value">{{ fieldValue(policy.effective[f]) }}</td>
                    <td>
                      <el-tag
                        v-if="policy.sources[f]"
                        size="small"
                        :type="SOURCE_TAG[policy.sources[f].scope_type] ?? 'info'"
                      >
                        {{ SOURCE_LABEL[policy.sources[f].scope_type] ?? policy.sources[f].scope_type }}
                        <template v-if="policy.sources[f].name"> · {{ policy.sources[f].name }}</template>
                        <template v-if="policy.sources[f].version_no !== null"> v{{ policy.sources[f].version_no }}</template>
                      </el-tag>
                    </td>
                  </tr>
                </tbody>
              </table>
              <div class="fa-muted" style="margin-top: 10px">
                继承链：
                <template v-for="(layer, i) in policy.layers" :key="`${layer.scope_type}-${layer.scope_id}`">
                  <span v-if="i > 0"> → </span>
                  <el-tag size="small" :type="SOURCE_TAG[layer.scope_type] ?? 'info'" effect="plain">
                    {{ SOURCE_LABEL[layer.scope_type] ?? layer.scope_type }} · {{ layer.name }}
                    <template v-if="layer.version_no !== null"> v{{ layer.version_no }}</template>
                  </el-tag>
                </template>
              </div>
            </el-card>
          </el-col>
          <el-col :span="10">
            <el-card class="fa-card">
              <template #header>
                <div style="display: flex; justify-content: space-between; align-items: center">
                  <span>全局默认（公司默认模板）</span>
                  <el-tag type="success" size="small">global 层</el-tag>
                </div>
              </template>
              <table class="policy-table" data-testid="runner-global-table">
                <tbody>
                  <tr v-for="f in POLICY_FIELDS" :key="f">
                    <td>{{ RUNNER_FIELD_LABELS[f] }}</td>
                    <td class="policy-value">{{ fieldValue(policy.global_default[f]) }}</td>
                  </tr>
                </tbody>
              </table>
              <p class="fa-muted" style="margin-top: 10px">
                修改全局默认请前往配置中心（公司默认模板）；本页保存仅产生 Runtime 覆盖草稿。
              </p>
            </el-card>
          </el-col>
        </el-row>

        <el-card class="fa-card" style="margin-top: 16px">
          <template #header>
            <div style="display: flex; justify-content: space-between; align-items: center">
              <span>编辑 Runtime 覆盖（§6.4）</span>
              <span v-if="policy.presets.length">
                <el-button
                  v-for="p in policy.presets"
                  :key="p.name"
                  size="small"
                  :disabled="!canEdit"
                  :title="p.description"
                  @click="applyPreset(p.policy)"
                >{{ p.label }}</el-button>
              </span>
            </div>
          </template>
          <el-alert
            v-if="policy.draft_version"
            type="info"
            :closable="false"
            style="margin-bottom: 12px"
            :title="`存在未发布草稿 v${policy.draft_version.version_no}：表单已载入草稿值，保存将原地更新草稿；发布后才下发生效。`"
          />
          <el-form label-width="150px" :disabled="!canEdit || !formReady">
            <el-form-item label="运行模式" :error="fieldIssue('mode')?.message">
              <el-select v-model="form.mode" style="width: 260px" data-testid="runner-mode-select">
                <el-option v-for="(label, m) in RUNNER_MODE_LABELS" :key="m" :label="label" :value="m" />
              </el-select>
            </el-form-item>
            <el-form-item label="最大模型调用数" :error="fieldIssue('max_model_calls')?.message">
              <el-input-number v-model="form.max_model_calls" :min="1" :max="rangeMax('max_model_calls')" data-testid="runner-max-model-calls" />
              <span class="fa-muted" style="margin-left: 8px">1 ~ {{ rangeMax('max_model_calls') }}（§6.4 ∧ 组织上限）</span>
            </el-form-item>
            <el-form-item label="最大工具轮次" :error="fieldIssue('max_tool_rounds')?.message">
              <el-input-number v-model="form.max_tool_rounds" :min="0" :max="rangeMax('max_tool_rounds')" data-testid="runner-max-tool-rounds" />
              <span class="fa-muted" style="margin-left: 8px">0 ~ {{ rangeMax('max_tool_rounds') }}；direct 必须为 0</span>
            </el-form-item>
            <el-form-item label="最大可见工具数" :error="fieldIssue('max_visible_tools')?.message">
              <el-input-number v-model="form.max_visible_tools" :min="0" :max="rangeMax('max_visible_tools')" data-testid="runner-max-visible-tools" />
              <span class="fa-muted" style="margin-left: 8px">0 ~ {{ rangeMax('max_visible_tools') }}；0 = 不暴露工具</span>
            </el-form-item>
            <el-form-item label="超时（秒）" :error="fieldIssue('timeout_seconds')?.message">
              <el-input-number v-model="form.timeout_seconds" :min="1" :max="rangeMax('timeout_seconds')" data-testid="runner-timeout" />
              <span class="fa-muted" style="margin-left: 8px">1 ~ {{ rangeMax('timeout_seconds') }}（隔离测试另受 300 秒上限）</span>
            </el-form-item>
            <el-form-item label="变更说明">
              <el-input v-model="changeSummary" maxlength="200" placeholder="可选，≤200 字" style="width: 420px" />
            </el-form-item>
            <el-form-item>
              <el-button type="primary" :disabled="!canSave" :loading="saving" data-testid="runner-save-draft" @click="saveDraft">
                保存草稿{{ changedFields.length ? `（${changedFields.length} 项变更）` : '' }}
              </el-button>
              <el-button
                v-if="canPublish"
                type="success"
                :disabled="!canPublishNow"
                :loading="publishing"
                data-testid="runner-publish"
                @click="publishDraft"
              >
发布草稿
</el-button>
              <el-button
                v-if="canTest"
                :loading="testing"
                :disabled="!formReady"
                data-testid="runner-test"
                @click="runTest"
              >
隔离测试（候选策略）
</el-button>
              <span v-if="!canEdit" class="fa-muted">当前角色无 configs:write 权限，表单只读</span>
            </el-form-item>
            <el-form-item v-if="canTest" label="测试提示词">
              <el-input v-model="testPrompt" maxlength="500" placeholder="请回复 pong" style="width: 420px" />
            </el-form-item>
          </el-form>
        </el-card>

        <el-card v-if="testId" class="fa-card" style="margin-top: 16px" data-testid="runner-test-result">
          <template #header>
            <div style="display: flex; justify-content: space-between; align-items: center">
              <span>隔离测试结果（L4 agent_e2e）</span>
              <span>
                <el-tag v-if="testRun" size="small" :type="TEST_DISPLAY[testRun.status as TestStatus]?.tag ?? 'info'">
                  {{ TEST_DISPLAY[testRun.status as TestStatus]?.label ?? testRun.status }}
                </el-tag>
                <el-tag v-else size="small" type="info">加载中</el-tag>
                <el-button v-if="testWatch.error.value && !testWatch.terminal.value" size="small" style="margin-left: 8px" @click="testWatch.renew()">续期轮询</el-button>
              </span>
            </div>
          </template>
          <div v-if="testWatch.error.value" class="fa-error" style="margin-bottom: 8px">{{ testWatch.error.value }}</div>
          <el-alert
            v-if="testTimeoutClamped"
            type="warning"
            :closable="false"
            style="margin-bottom: 8px"
            :title="`测试超时已夹取为 ${testMeta?.timeout_seconds} 秒（隔离测试上限 300 秒），策略发布后仍按表单值执行。`"
          />
          <template v-if="testMeta">
            <p class="fa-muted">
              试跑策略（{{ testMeta.policy_source === 'candidate' ? '候选值' : testMeta.policy_source }}）：
              mode={{ testMeta.policy.mode }}，模型调用 {{ testMeta.policy.max_model_calls }}，
              工具轮次 {{ testMeta.policy.max_tool_rounds }}，可见工具 {{ testMeta.policy.max_visible_tools }}，
              超时 {{ testMeta.timeout_seconds }}s
            </p>
          </template>
          <template v-if="testRun">
            <p v-if="testRun.metrics" class="fa-muted">
              模型调用 {{ testRun.metrics.model_calls ?? '—' }} 次 · 工具轮次 {{ testRun.metrics.tool_rounds ?? '—' }} ·
              耗时 {{ testRun.metrics.total_ms != null ? `${testRun.metrics.total_ms} ms` : '—' }}
            </p>
            <p v-if="testRun.result?.test_session_id" class="fa-muted">隔离会话：{{ testRun.result.test_session_id }}</p>
            <el-alert
              v-if="testRun.result?.summary"
              :type="testRun.result?.passed ? 'success' : 'info'"
              :closable="false"
              :title="testRun.result.summary"
              style="margin-bottom: 8px"
            />
            <div v-if="testRun.result?.errors?.length" class="fa-error">
              <div v-for="(err, i) in testRun.result.errors" :key="i">{{ err }}</div>
            </div>
          </template>
        </el-card>
      </template>
    </PageState>
  </div>
</template>

<style scoped lang="scss">
.policy-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 13px;

  th,
  td {
    text-align: left;
    padding: 6px 8px;
    border-bottom: 1px solid var(--el-border-color-lighter);
  }

  th {
    color: var(--el-text-color-secondary);
    font-weight: 500;
  }

  .policy-value {
    font-family: var(--fa-font-mono, monospace);
  }
}
</style>
