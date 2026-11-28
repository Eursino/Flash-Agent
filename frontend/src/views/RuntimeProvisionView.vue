<script setup lang="ts">
/**
 * v1.2 F1（W2-9）provisioning 向导（D5 两步 provisioning 的第二步入口）。
 *
 * 设计口径（docs/design/v1.2/01_node_provisioning.md §8.1/§8.2 + D5/D8）：
 *  - Node 选择面板：人工核对目标 Node 的容量/能力提示（nodeProvisionSupport 同源
 *    utils/provisioning.ts）。Node 在注册时绑定（D5 第一步），provision 请求体不含
 *    node_id（PROVISION_BODY_KEYS 仅 image/timeout_seconds/idempotency_key）——
 *    选择器用于人工核对与换 Node 引导，改绑需重新注册。
 *  - 阶段进度时间线：PROVISION_PHASE_ORDER 同源渲染（useJobWatch 轮询 + WS 事件）。
 *  - 失败人工出口：op.result.manual_fallback（parseManualFallback）→ ManualCommandPanel
 *    （command 空时只给 message 引导，不渲染复制按钮/复制空串，MAJOR-3）。
 *  - 降级 UI：仅缺 container_provision 能力（manualOnly）→ 人工部署命令回退引导，
 *    命令改用后端注册令牌签发的真实命令（enrollment deployment.command，MAJOR-1）；
 *    容量/状态/TLS 约束保留自动表单 + 独立分级 warning（MAJOR-2）。
 *  - SEC-007 D8-1：provision 与 recreate 同级二次确认（intent={params: 显式语义字段}）。
 */
import { computed, onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import { runtimesApi } from '@/api/modules/runtimes'
import { nodesApi } from '@/api/modules/nodes'
import { provisioningApi } from '@/api/modules/provisioning'
import { operationsApi } from '@/api/modules/operations'
import { ApiError } from '@/api/client'
import { useAuthStore } from '@/stores/auth'
import { errorMessage } from '@/composables/useAsyncData'
import { useHighRiskConfirmation } from '@/composables/useHighRiskConfirmation'
import { useJobWatch } from '@/composables/useJobWatch'
import { isConfirmationCancelled } from '@/utils/confirmation'
import {
  CAPABILITY_CONTAINER_PROVISION,
  PROVISION_PHASE_LABELS,
  PROVISION_PHASE_ORDER,
  activeManagedCount,
  nodeProvisionSupport,
  parseManualFallback,
  provisionIntent,
  validateImageRef,
} from '@/utils/provisioning'
import PageState from '@/components/PageState.vue'
import StatusTag from '@/components/StatusTag.vue'
import ManualCommandPanel from '@/components/ManualCommandPanel.vue'
import HighRiskConfirmDialog from '@/components/HighRiskConfirmDialog.vue'
import { deviceStatusDisplay, operationDisplay } from '@/utils/stateMachine'
import type { DeploymentCommand, ManualFallback, NodeInfo, Operation, RuntimeInfo } from '@/api/types'

const route = useRoute()
const router = useRouter()
const auth = useAuthStore()
const runtimeId = computed(() => String(route.params.id ?? ''))
const canWrite = auth.hasPermission('runtimes:write')

// --- 数据加载 ---------------------------------------------------------------
const runtime = ref<RuntimeInfo | null>(null)
const nodes = ref<NodeInfo[]>([])
/** W4-FIX P3-1：活跃受管计数的事实源 = Runtime 行列表（非 NodeOut.runtime_count） */
const allRuntimes = ref<RuntimeInfo[]>([])
const loading = ref(false)
const loadError = ref<string | null>(null)
const loadErrorCode = ref<string | null>(null)

async function load(): Promise<void> {
  loading.value = true
  loadError.value = null
  loadErrorCode.value = null
  try {
    const [rt, nodePage, rtRows] = await Promise.all([
      runtimesApi.get(runtimeId.value),
      nodesApi.listAll(),
      runtimesApi.listAll(),
    ])
    runtime.value = rt
    nodes.value = nodePage
    allRuntimes.value = rtRows
    selectedNodeId.value = rt.node_id ?? ''
    // MAJOR-1：缺能力降级 → 签发后端真实人工部署命令（enrollment deployment.command）
    manualEnrollment.value = null
    if (manualOnly.value) void loadManualEnrollment()
  } catch (e) {
    loadError.value = errorMessage(e)
    loadErrorCode.value = e instanceof ApiError ? e.code : null
  } finally {
    loading.value = false
  }
}

// --- Node 选择面板（人工核对 + 容量/能力提示） --------------------------------
const selectedNodeId = ref('')
const boundNode = computed(() => nodes.value.find((n) => n.id === runtime.value?.node_id) ?? null)
const selectedNode = computed(() => nodes.value.find((n) => n.id === selectedNodeId.value) ?? null)

/** W4-FIX P3-1（镜像 45eb61d managed_runtime_count）：活跃受管 = 同 Node 非 revoked
 *  Runtime 行，排除待供给目标自身。不再读 NodeOut.runtime_count（全量行含已注销/历史）。 */
function managedOf(node: NodeInfo): number {
  return activeManagedCount(allRuntimes.value, node.id, runtimeId.value)
}
// 容量上限单一事实源 = utils/provisioning.nodeCapacity（MAJOR-2：不读契约外 runtime_slots）
const selectedSupport = computed(() =>
  selectedNode.value ? nodeProvisionSupport(selectedNode.value, managedOf(selectedNode.value)) : null,
)
const boundSupport = computed(() =>
  boundNode.value ? nodeProvisionSupport(boundNode.value, managedOf(boundNode.value)) : null,
)
/** MAJOR-2：仅「缺 container_provision 能力」才降级为纯人工部署（隐藏自动表单）。
 *  容量/状态/TLS 约束不在此列 —— 用独立 warning 提示且保留自动供给表单，由服务端最终裁决。 */
const manualOnly = computed(() =>
  Boolean(boundNode.value) && !(boundNode.value!.capabilities ?? []).includes(CAPABILITY_CONTAINER_PROVISION),
)
const manualOnlyReason = computed(() =>
  boundSupport.value?.reasons.find((r) => r.includes('container_provision')) ?? 'Node 未声明 container_provision 能力',
)
/** 非能力类约束（容量/状态/TLS）：manualOnly=false 时 boundSupport.reasons 仅含这些原因。 */
const nodeWarnings = computed(() => (!manualOnly.value && boundSupport.value ? boundSupport.value.reasons : []))
const nodeMismatch = computed(() => selectedNodeId.value !== '' && selectedNodeId.value !== runtime.value?.node_id)

/** MAJOR-1：人工部署命令改用后端注册令牌签发的真实命令（enrollment deployment.command），
 *  不再手写 docker run（与后端同源：3 Label + 7 env + /data /workspace + chown）。 */
const manualEnrollment = ref<DeploymentCommand | null>(null)
const manualEnrollmentLoading = ref(false)
const manualEnrollmentError = ref('')
async function loadManualEnrollment(): Promise<void> {
  if (!runtimeId.value) return
  manualEnrollmentLoading.value = true
  manualEnrollmentError.value = ''
  try {
    const res = await runtimesApi.createEnrollment(runtimeId.value)
    manualEnrollment.value = res.deployment ?? null
  } catch (e) {
    manualEnrollment.value = null
    manualEnrollmentError.value = errorMessage(e)
  } finally {
    manualEnrollmentLoading.value = false
  }
}

// --- 表单（image 可选；白名单/固定 tag 校验同源 validateImageRef） -------------
const image = ref('')
const timeoutSeconds = ref<number | null>(null)
const imageError = computed(() => (image.value.trim() ? validateImageRef(image.value.trim()) : null))
const submitting = ref(false)
const hr = useHighRiskConfirmation()

// --- 阶段进度时间线（提交成功后启动 Job 跟踪） --------------------------------
const opId = ref<string | null>(null)
const watch = useJobWatch<Operation>(
  opId,
  (id) => operationsApi.get(id),
  (s) => ['succeeded', 'failed', 'timed_out', 'unknown', 'reconcile_required', 'cancelled'].includes(s),
  'operation_progress',
  // R2-MAJOR-1：终态须取到完整 result（manual_fallback）再停轮询，不以 status 早退丢失败出口
  (op) => op.result != null,
)
const op = computed(() => watch.data.value)
const currentPhaseIdx = computed(() => {
  const phase = op.value?.phase ?? ''
  const idx = (PROVISION_PHASE_ORDER as readonly string[]).indexOf(phase)
  return idx
})
const failed = computed(() =>
  op.value !== null && ['failed', 'timed_out', 'unknown', 'reconcile_required'].includes(op.value.status),
)
const manualFallback = computed(() => parseManualFallback(op.value?.result))
/** W4-FIX P2-1：受理前被拒（容量 409 等）的 details.manual_fallback 人工出口
 *  （与终态 result.manual_fallback 同形状；容量预检先于确认闸，无 op 可跟踪）。 */
const submitFallback = ref<ManualFallback | null>(null)

async function submit(): Promise<void> {
  if (!runtime.value || submitting.value) return
  if (imageError.value) {
    ElMessage.error(`镜像引用被拒绝: ${imageError.value}`)
    return
  }
  const body: { image?: string; timeout_seconds?: number } = {}
  if (image.value.trim()) body.image = image.value.trim()
  if (timeoutSeconds.value != null) body.timeout_seconds = timeoutSeconds.value
  submitting.value = true
  submitFallback.value = null
  try {
    const created = await hr.run(
      {
        action: 'runtime.provision',
        targetType: 'runtime',
        targetId: runtimeId.value,
        targetName: runtime.value.name,
        intent: { params: provisionIntent(body) },
      },
      (cred) =>
        provisioningApi.provision(runtimeId.value, body, {
          idempotencyKey: `prov-${runtimeId.value}-${Date.now()}`,
          confirmation: cred,
        }),
    )
    opId.value = created.id
    ElMessage.success('provisioning 任务已创建')
  } catch (e) {
    if (!isConfirmationCancelled(e)) {
      ElMessage.error(errorMessage(e))
      // W4-FIX P2-1：被拒响应携带 details.manual_fallback（如容量 409）→ 渲染人工出口
      if (e instanceof ApiError) {
        submitFallback.value = parseManualFallback(e.details as Record<string, unknown> | null)
      }
    }
  } finally {
    submitting.value = false
  }
}

onMounted(load)
</script>

<template>
  <div class="fa-page">
    <div class="fa-page-header">
      <div>
        <h2 class="fa-page-title">
          <el-button link @click="router.push({ name: 'runtime-detail', params: { id: runtimeId } })">←</el-button>
          供给容器（provision）
        </h2>
        <p class="fa-page-desc fa-mono">{{ runtimeId }}</p>
      </div>
      <StatusTag v-if="runtime" :display="deviceStatusDisplay(runtime.status)" />
    </div>

    <PageState :loading="loading" :error="loadError" :error-code="loadErrorCode" @retry="load">
      <template v-if="runtime">
        <!-- Node 选择面板：人工核对容量/能力（D5：Node 注册时绑定） -->
        <h3 class="prov-section-title">目标 Node（人工核对）</h3>
        <el-select
          v-model="selectedNodeId"
          placeholder="选择 Node"
          style="width: 360px"
          data-test="provision-node-select"
        >
          <el-option
            v-for="n in nodes"
            :key="n.id"
            :label="`${n.name}（${n.id} · ${n.status}）`"
            :value="n.id"
          />
        </el-select>
        <div v-if="selectedNode && selectedSupport" class="prov-node-hint" data-test="provision-node-hint">
          <el-tag size="small" :type="selectedSupport.supported ? 'success' : 'warning'" effect="plain">
            {{ selectedSupport.supported ? '支持自动 provisioning' : '存在约束（详见下方提示）' }}
          </el-tag>
          <span class="fa-mono">受管 Runtime {{ managedOf(selectedNode) }} · 上限服务端配置（默认 {{ selectedSupport.capacity }}）</span>
          <span v-if="!selectedSupport.supported" class="prov-hint-reason">{{ selectedSupport.reasons.join('；') }}</span>
          <div class="prov-caps">
            <el-tag v-for="c in selectedNode.capabilities" :key="c" size="small" type="info" effect="plain">{{ c }}</el-tag>
          </div>
        </div>
        <el-alert
          v-if="nodeMismatch"
          type="warning"
          :closable="false"
          title="Node 在注册时绑定（D5 第一步）"
          description="provision 将在注册绑定的 Node 上执行；如需更换 Node，请删除后重新注册。"
          data-test="provision-node-mismatch"
          style="margin-top: 8px"
        />

        <!-- MAJOR-2：缺 container_provision 能力 → 纯人工部署回退（隐藏自动表单） -->
        <el-alert
          v-if="manualOnly"
          type="error"
          :closable="false"
          title="该 Node 不支持自动 provisioning（NODE_PROVISION_UNSUPPORTED）"
          :description="manualOnlyReason"
          data-test="provision-degraded"
          style="margin-top: 12px"
        />
        <!-- MAJOR-1：人工部署命令 = 后端注册令牌签发的真实命令（ManualCommandPanel 一处实现） -->
        <div v-if="manualOnly" class="prov-manual" data-test="provision-manual-guidance">
          <p>回退路径：该 Node 不支持自动 provisioning，请在目标 Node 上人工执行控制台签发的部署命令（与后端同源）：</p>
          <ManualCommandPanel
            :command="manualEnrollment?.command ?? ''"
            :message="manualEnrollmentError || (manualEnrollmentLoading ? '正在签发人工部署命令…' : '人工部署命令尚未签发，请重试')"
            :endpoint="`POST /api/v1/runtimes/${runtimeId}/enrollment`"
            test-id="provision-manual"
          />
        </div>
        <!-- MAJOR-2：容量/状态/TLS 约束 → 独立分级 warning，保留自动供给表单（服务端最终裁决） -->
        <el-alert
          v-if="nodeWarnings.length"
          type="warning"
          :closable="false"
          title="目标 Node 存在约束（表单仍可提交，服务端将最终裁决）"
          :description="nodeWarnings.join('；')"
          data-test="provision-node-warnings"
          style="margin-top: 12px"
        />

        <!-- provisioning 表单（MAJOR-2：仅缺能力时隐藏；容量/状态/TLS 约束保留表单） -->
        <template v-if="!manualOnly">
          <h3 class="prov-section-title">供给参数</h3>
          <el-form label-width="140px" style="max-width: 640px">
            <el-form-item label="镜像（可选）">
              <el-input
                v-model="image"
                placeholder="留空使用平台默认镜像；固定 tag 或 digest，禁止 latest"
                data-test="provision-image-input"
              />
              <p v-if="imageError" class="prov-field-error" data-test="provision-image-error">镜像引用被拒绝: {{ imageError }}</p>
            </el-form-item>
            <el-form-item label="健康超时（秒）">
              <el-input-number v-model="timeoutSeconds" :min="1" :max="600" placeholder="默认 120" data-test="provision-timeout" />
            </el-form-item>
            <el-form-item>
              <el-button
                type="primary"
                :loading="submitting"
                :disabled="!canWrite || nodeMismatch || !!imageError || runtime.status === 'revoked'"
                data-test="provision-submit"
                @click="submit"
              >
                发起 provisioning（需二次确认）
              </el-button>
            </el-form-item>
          </el-form>
        </template>

        <!-- 阶段进度时间线（PHASE_ORDER 同源） -->
        <template v-if="op">
          <h3 class="prov-section-title">
            阶段进度
            <el-tag size="small" :type="operationDisplay(op.status).tag" data-test="provision-op-status">
              {{ operationDisplay(op.status).label }}
            </el-tag>
          </h3>
          <el-timeline data-test="provision-timeline">
            <el-timeline-item
              v-for="(phase, idx) in PROVISION_PHASE_ORDER"
              :key="phase"
              :type="failed && idx === Math.max(currentPhaseIdx, 0) ? 'danger' : idx < currentPhaseIdx ? 'success' : idx === currentPhaseIdx ? 'primary' : 'info'"
              :hollow="idx > currentPhaseIdx"
              :data-test="`provision-phase-${phase}`"
            >
              {{ PROVISION_PHASE_LABELS[phase] ?? phase }}
            </el-timeline-item>
          </el-timeline>
          <el-alert
            v-if="failed"
            type="error"
            :closable="false"
            :title="`provisioning 未成功（${op.error_code ?? op.status}）`"
            :description="op.error_message ?? '详见操作事件'"
            data-test="provision-failure"
          />
          <!-- MAJOR-3：失败人工出口 —— command 空（backend 刻意）→ message 引导，不渲染复制按钮 -->
          <div v-if="failed && manualFallback" class="prov-manual" data-test="provision-manual-fallback">
            <p>人工出口（容器已按失败语义回滚/保留，详见操作结果）：</p>
            <ManualCommandPanel
              :command="manualFallback.command"
              :message="manualFallback.message"
              :endpoint="manualFallback.endpoint"
              test-id="provision-fallback"
            />
          </div>
          <el-alert
            v-if="op.status === 'succeeded'"
            type="success"
            :closable="false"
            title="provisioning 完成，Runtime 已上线"
            data-test="provision-success"
          />
        </template>

        <!-- W4-FIX P2-1：受理前被拒（容量 409 等）的 details.manual_fallback 人工出口。
             独立于 op 时间线（被拒时无 op 可跟踪）；command="" 时 ManualCommandPanel
             只给 message 引导（MAJOR-3 同源）。 -->
        <div v-if="submitFallback" class="prov-manual" data-test="provision-reject-fallback">
          <p>人工出口（本次下发被服务端拒绝，未创建容器操作）：</p>
          <ManualCommandPanel
            :command="submitFallback.command"
            :message="submitFallback.message"
            :endpoint="submitFallback.endpoint"
            test-id="provision-reject-fallback"
          />
        </div>
      </template>
    </PageState>

    <!-- SEC-007 D8-1：provision 二次确认 -->
    <HighRiskConfirmDialog
      v-bind="hr.dialogProps.value"
      @confirm="hr.confirmAndExecute"
      @cancel="hr.cancel"
    />
  </div>
</template>

<style scoped lang="scss">
.prov-section-title {
  margin: 20px 0 12px;
  font-size: 15px;
}
.prov-node-hint {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
  margin-top: 8px;
  font-size: 13px;
}
.prov-hint-reason {
  color: var(--el-color-danger);
}
.prov-caps {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
  width: 100%;
}
.prov-manual {
  margin-top: 12px;
  padding: 12px;
  border: 1px solid var(--el-border-color);
  border-radius: 6px;
}
.prov-cmd {
  padding: 8px;
  overflow-x: auto;
  background: var(--el-fill-color-light);
  border-radius: 4px;
  font-size: 12px;
  white-space: pre-wrap;
}
.prov-field-error {
  margin: 4px 0 0;
  color: var(--el-color-danger);
  font-size: 12px;
}
</style>
