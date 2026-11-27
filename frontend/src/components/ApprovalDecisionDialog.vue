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

const props = defineProps<{ item: ApprovalInboxItem | null }>()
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
    title="审批决策"
    width="640px"
    :close-on-click-modal="false"
    @update:model-value="(v: boolean) => { if (!v) emit('close') }"
  >
    <div v-if="item" data-test="approval-decision-dialog">
      <el-alert
        type="info"
        :closable="false"
        style="margin-bottom: 12px"
        title="请核对审批详情后选择「同意 / 拒绝」并确认。参数值与凭据明文永不展示（防泄漏）。"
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
        <template v-if="item.source === 'confirmation'">
          <el-descriptions-item label="原因">{{ item.reason || '—' }}</el-descriptions-item>
          <el-descriptions-item label="凭据有效期至">{{ formatDateTime(item.expiresAt) }}</el-descriptions-item>
          <el-descriptions-item label="四眼要求">
            审批人必须不是发起人本人；确认后由发起人持凭据执行该高风险操作。
          </el-descriptions-item>
        </template>
      </el-descriptions>

      <div style="margin-top: 16px">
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
      <el-button data-test="decision-cancel" @click="emit('close')">取消</el-button>
      <el-button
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