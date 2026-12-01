<script setup lang="ts">
/**
 * D8 审批决策框（v1.1.1 FIX-D8）—— 替代操作列预设立场的「批准/拒绝」双按钮。
 *
 * 交互：点「审批」→ 本框展示审批详情（来源 / 操作 / 风险级 / 参数键名摘要 / 目标 /
 * 发起人 / 时间）→ 用户先选「同意 / 拒绝」→ 点「确认决策」才发起请求。
 *
 * 安全：参数**值**与凭据明文永不展示 —— 确认单 intent 后端只存 sha256（键名摘要
 * 来自 CONFIRMATION_INTENT_KEYS 静态形状）；通道审批 result 执行结果明细不渲染。
 *
 * 决策路径：
 *  - 通道写审批 → POST /channels/{id}/approve {approval_id, approved}（WC-006）；
 *  - 确认单同意 → POST /confirmations/{id}/confirm 空 body（approver 通道，SEC-007）；
 *  - 确认单拒绝 → 无服务端拒绝接口：仅表示「不批准」，不改服务端状态，凭据到期自动失效
 *    （框内明示该语义，不做假拒绝）。
 *
 * 回执：decided=成功（父视图原位保留记录）；stale=409/404（父视图刷新）；
 * failed=503 等来源错误（父视图明示）；其余错误框内明示并保留可重试。
 */
import { computed, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { channelsApi } from '@/api/modules/channels'
import { confirmationsApi } from '@/api/modules/confirmations'
import { ApiError } from '@/api/client'
import { errorMessage } from '@/composables/useAsyncData'
import { formatDateTime } from '@/utils/format'
import {
  SOURCE_LABELS,
  type ApprovalDecisionFailure,
  type ApprovalDecisionPayload,
  type ApprovalInboxItem,
} from '@/utils/approvalInbox'
import type { ApprovalCardState } from '@/api/types'
import {
  CARD_STATUS_LINES,
  CONSOLE_DECIDED_CARD_LINE,
  WECOM_OFFLINE_TITLE,
  approvalTtlWindow,
  cardStateDisplay,
  cardStatusLine,
  consoleDecidedCardState,
  decisionActorLabel,
  decisionViaLabel,
} from '@/utils/wecomConnection'

const props = withDefaults(defineProps<{
  item: ApprovalInboxItem | null
  /** v1.3.1 F3 P1：企微长连接离线/被踢（父视图 /status 消费）→ 卡片点击可能丢失提示 */
  offline?: boolean
  /** R1 MINOR-5（t_84b0d9fa）：只读详情态 —— 终态行「详情」入口复用本框展示
   *  executed_at 等落库真值；不渲染决策区/确认按钮，不提供任何写路径。 */
  readonly?: boolean
}>(), { offline: false, readonly: false })
const emit = defineEmits<{
  close: []
  decided: [payload: ApprovalDecisionPayload]
  stale: [payload: { item: ApprovalInboxItem }]
  failed: [payload: ApprovalDecisionFailure]
}>()

/** 未选择决策前「确认决策」禁用 —— 不预设立场 */
const decision = ref<'approve' | 'reject' | undefined>(undefined)
const submitting = ref(false)

watch(() => props.item, () => {
  decision.value = undefined
  submitting.value = false
})

const approveLabel = computed(() => {
  const item = props.item
  if (!item) return '同意'
  if (item.source === 'confirmation') return '同意（批准确认凭据）'
  return item.approval?.status === 'failed' ? '同意（重试执行）' : '同意（批准执行）'
})

const rejectHint = computed(() => {
  const item = props.item
  if (!item) return ''
  if (item.source === 'confirmation') {
    return '确认单无服务端拒绝接口：拒绝=不批准，凭据到期自动失效'
  }
  return '仅待审批（pending）可拒绝；已决策/终态不可翻转（再拒绝将被服务端 409 拒绝）'
})

/** v1.3.1 F3 P1：通道审批的卡片运行态消费面（决策来源/卡片状态/时效/四眼） */
const channelCardState = computed<ApprovalCardState | null>(() =>
  (props.item?.approval?.card_state as ApprovalCardState | undefined) ?? null)
// v1.3.4 P3-2：Console 已决策 + 卡片态滞后 → 标注（企微卡片态以通道回帧为准，不伪造回帧）
const channelCardDisplay = computed(() => {
  const a = props.item?.approval
  return a ? cardStateDisplay(a) : null
})
const channelCardLine = computed(() => {
  const a = props.item?.approval
  if (!a) return ''
  return consoleDecidedCardState(a) ? CONSOLE_DECIDED_CARD_LINE : cardStatusLine(a.card_state, a.decided_actor ?? '')
})
const channelTtlText = computed(() => {
  const a = props.item?.approval
  if (!a) return ''
  return approvalTtlWindow(a)
})

async function submit(): Promise<void> {
  const item = props.item
  if (!item || decision.value === undefined || submitting.value) return
  const approved = decision.value === 'approve'
  submitting.value = true
  try {
    if (item.source === 'confirmation') {
      if (!approved) {
        // 诚实语义：确认单无服务端拒绝端点，不做假拒绝、不改服务端状态
        ElMessage.info(
          `已选择不批准：确认单无服务端拒绝接口，服务端状态不变，`
          + `凭据将于 ${formatDateTime(item.expiresAt)} 自动失效`,
        )
        emit('close')
        return
      }
      // 空 body = approver 通道（后端强制审批人 ≠ 发起人；错误文案原样展示）
      const updated = await confirmationsApi.confirm(item.id, {})
      ElMessage.success(
        `已批准（确认人 ${updated.confirmed_by ?? '—'}）：凭据已确认，待发起人执行`,
      )
      emit('decided', { item, approved: true, confirmation: updated, approveResult: null })
      emit('close')
      return
    }
    // 通道写审批：同意/拒绝都走既有 approve 端点
    const res = await channelsApi.approve(item.channelId ?? '', {
      approval_id: item.id,
      approved,
    })
    // 明确的结果反馈：已执行 / 已拒绝 / 幂等重放 / 执行失败
    const message = res.message ?? '决策完成'
    if (res.status === 'already_executed') ElMessage.info(message)
    else if (res.status === 'failed') ElMessage.warning(message)
    else ElMessage.success(message)
    emit('decided', { item, approved, confirmation: null, approveResult: res })
    emit('close')
  } catch (e) {
    if (item.source === 'channel' && e instanceof ApiError) {
      if (e.status === 409) {
        // ALREADY_DECIDED / APPROVAL_IN_PROGRESS：状态已被他处推进，明示并交父视图刷新
        ElMessage.warning(`[${e.code}] ${e.message}`)
        emit('stale', { item })
        emit('close')
        return
      }
      if (e.status === 404) {
        ElMessage.error(`[${e.code}] ${e.message}`)
        emit('stale', { item })
        emit('close')
        return
      }
      if (e.status === 503) {
        // CHANNEL_RUNTIME_OFFLINE / APPROVAL_RUNNER_UNAVAILABLE：离线明示
        ElMessage.error(`[${e.code}] ${e.message}`)
        emit('failed', { item, code: e.code, message: e.message, status: e.status })
        emit('close')
        return
      }
      // 403 权限不足 / 502 runner 异常等：明示错误码与文案，保留框可重试
      ElMessage.error(`[${e.code}] ${e.message}`)
    } else {
      // 确认单：SELF_APPROVAL_FORBIDDEN / TOKEN_REQUIRED / EXPIRED 等文案原样展示
      ElMessage.error(errorMessage(e))
    }
  } finally {
    submitting.value = false
  }
}
</script>

<template>
  <el-dialog
    :model-value="item !== null"
    :title="readonly ? '审批详情（只读）' : '审批决策'"
    width="640px"
    :close-on-click-modal="false"
    @update:model-value="(v: boolean) => { if (!v) emit('close') }"
  >
    <div v-if="item" data-test="approval-decision-dialog">
      <!-- v1.3.1 F3 P1：企微离线 → 卡片点击可能丢失（取证约束4），请在 Console 决策 -->
      <el-alert
        v-if="item.source === 'channel' && offline"
        data-test="decision-offline-hint"
        type="error"
        :closable="false"
        show-icon
        style="margin-bottom: 12px"
        :title="WECOM_OFFLINE_TITLE"
        description="离线期间的卡片点击不会补投；请在本决策框（Console）完成审批。"
      />
      <!-- v1.3.1 F3 P1：四眼自批拒绝态（SELF_APPROVAL_FORBIDDEN）——决策未落库，仍待审批 -->
      <el-alert
        v-if="item.source === 'channel' && channelCardState === 'self_forbidden'"
        data-test="decision-four-eyes"
        type="warning"
        :closable="false"
        show-icon
        style="margin-bottom: 12px"
        title="四眼原则：发起人不能审批自己发起的任务"
        :description="`${CARD_STATUS_LINES.self_forbidden}该审批单仍为待审批，需由其他审批人决策。`"
      />
      <el-alert
        v-if="!readonly"
        type="info"
        :closable="false"
        style="margin-bottom: 12px"
        title="请核对审批详情后选择「同意 / 拒绝」并确认。参数值与凭据明文永不展示（防泄漏）。"
      />
      <el-alert
        v-else
        type="info"
        :closable="false"
        style="margin-bottom: 12px"
        title="只读详情：该审批已终态，不可再决策。以下为落库真值（含执行时间）。参数值与凭据明文永不展示。"
      />
      <el-descriptions :column="1" border size="small">
        <el-descriptions-item label="来源">
          <el-tag
            size="small"
            :type="item.source === 'confirmation' ? 'danger' : 'warning'"
            data-test="decision-source"
          >
            {{ SOURCE_LABELS[item.source] }}（{{ item.source === 'confirmation' ? 'SEC-007' : 'WC-006' }}）
          </el-tag>
          <span v-if="item.channelName" class="fa-muted" style="margin-left: 8px">
            {{ item.channelName }}
          </span>
        </el-descriptions-item>
        <el-descriptions-item label="操作">
          <span data-test="decision-title">{{ item.title }}</span>
        </el-descriptions-item>
        <el-descriptions-item label="风险级">
          <el-tag size="small" :type="item.riskTag" data-test="decision-risk">{{ item.riskLabel }}</el-tag>
        </el-descriptions-item>
        <el-descriptions-item label="参数键名摘要">
          <span class="fa-mono" data-test="decision-param-keys">
            {{ item.paramKeys.length > 0 ? item.paramKeys.join('、') : '无结构化参数' }}
          </span>
          <div class="fa-muted">
            {{ item.source === 'confirmation'
              ? '仅展示键名（intent 摘要服务端存储）；参数值永不回显。'
              : '任务内容即上方文本；执行结果（result）明细不展示。' }}
          </div>
        </el-descriptions-item>
        <el-descriptions-item label="目标">{{ item.targetLabel }}</el-descriptions-item>
        <el-descriptions-item :label="item.source === 'confirmation' ? '发起人' : '用户'">
          <span class="fa-mono">{{ item.actor }}</span>
        </el-descriptions-item>
        <el-descriptions-item label="提交时间">{{ formatDateTime(item.createdAt) }}</el-descriptions-item>
        <template v-if="item.source === 'channel' && item.approval">
          <!-- v1.3.1 F3 P1：决策来源（wecom_card / wecom_command / Console）+ 决策人 userid。
               v1.3.1 fe-align（P3-2）：来源据落库真值展示；userid 仅企微来源展示 -->
          <el-descriptions-item label="决策来源">
            <span data-test="decision-via">{{ decisionViaLabel(item.approval.decided_via, item.approval.decided_at) }}</span>
            <span
              v-if="item.approval.decided_via === 'wecom_card' || item.approval.decided_via === 'wecom_command'"
              class="fa-muted fa-mono"
              style="margin-left: 8px"
              data-test="decision-actor"
            >
              {{ decisionActorLabel(item.approval) }}
            </span>
          </el-descriptions-item>
          <!-- v1.3.1 fe-align（契约 394b7223… +executed_at）：执行时间据真实落库值
               展示；未执行/拒绝/失败（executed_at=null）展示「—」 -->
          <el-descriptions-item label="执行时间">
            <span data-test="decision-executed-at">{{ item.approval.executed_at ? formatDateTime(item.approval.executed_at) : '—' }}</span>
          </el-descriptions-item>
          <el-descriptions-item v-if="channelCardState" label="卡片状态">
            <el-tag
              size="small"
              :type="channelCardDisplay?.tag ?? 'info'"
              data-test="decision-card-state"
            >
              {{ channelCardDisplay?.label ?? '' }}
            </el-tag>
            <div class="fa-muted" data-test="decision-card-line">
              {{ channelCardLine }}
            </div>
          </el-descriptions-item>
          <el-descriptions-item v-if="item.approval.status === 'pending'" label="卡片时效">
            <span data-test="decision-ttl">{{ channelTtlText }}</span>
            <span class="fa-muted" style="margin-left: 8px">
              过期后卡片点击不执行；Console 审批不受卡片时效限制。
            </span>
          </el-descriptions-item>
          <el-descriptions-item v-if="item.reason" label="原因">{{ item.reason }}</el-descriptions-item>
        </template>
        <template v-if="item.source === 'confirmation'">
          <el-descriptions-item label="原因">{{ item.reason || '—' }}</el-descriptions-item>
          <el-descriptions-item label="凭据有效期至">{{ formatDateTime(item.expiresAt) }}</el-descriptions-item>
          <el-descriptions-item label="四眼要求">
            审批人必须不是发起人本人；确认后由发起人持凭据执行该高风险操作。
          </el-descriptions-item>
        </template>
      </el-descriptions>

      <!-- R1 MINOR-5：只读详情态不渲染决策区（无任何写路径） -->
      <div v-if="!readonly" style="margin-top: 16px">
        <div class="fa-muted" style="margin-bottom: 8px">决策（必选，不预设立场）</div>
        <el-radio-group v-model="decision" data-test="decision-group">
          <el-radio value="approve" data-test="decision-approve">{{ approveLabel }}</el-radio>
          <el-tooltip :disabled="item.rejectable" :content="rejectHint" placement="top">
            <el-radio value="reject" :disabled="!item.rejectable" data-test="decision-reject">
              拒绝（不批准）
            </el-radio>
          </el-tooltip>
        </el-radio-group>
        <div
          v-if="item.source === 'confirmation' && decision === 'reject'"
          class="fa-muted"
          style="margin-top: 8px"
          data-test="decline-note"
        >
          确认单无服务端拒绝接口：选择拒绝仅表示本次不批准，服务端状态不变，
          凭据将于 {{ formatDateTime(item.expiresAt) }} 自动失效。
        </div>
        <div
          v-if="item.source === 'channel' && item.approval?.status === 'failed'"
          class="fa-muted"
          style="margin-top: 8px"
        >
          该项最近一次执行失败（领取权已释放）；同意将重试执行，仍只执行一次。
        </div>
      </div>
    </div>
    <template #footer>
      <el-button data-test="decision-cancel" @click="emit('close')">{{ readonly ? '关闭' : '取消' }}</el-button>
      <el-button
        v-if="!readonly"
        type="primary"
        data-test="decision-submit"
        :disabled="decision === undefined || item === null"
        :loading="submitting"
        @click="submit"
      >
        确认决策
      </el-button>
    </template>
  </el-dialog>
</template>