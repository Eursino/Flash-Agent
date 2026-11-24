<script setup lang="ts">
/**
 * SEC-007 高风险操作统一二次确认弹窗。
 * 展示：动作中文名、目标、reason 必填输入、凭据 expires_at 倒计时。
 * 确认 → 父级 composable 走「发起 → 本人确认 → 带凭据重放」三段式；
 * 取消 → 原请求绝不发送。凭据明文 token 不在本组件展示/记录。
 */
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { CONFIRMATION_DEFAULT_TTL_SECONDS, type ConfirmationPhase } from '@/utils/confirmation'

const props = defineProps<{
  visible: boolean
  actionLabel: string
  targetLabel: string
  busy: boolean
  phase: ConfirmationPhase
  error: string | null
  /** 凭据过期时间（ISO）；发起前为 null */
  expiresAt: string | null
}>()

const emit = defineEmits<{
  (e: 'confirm', reason: string): void
  (e: 'cancel'): void
}>()

const reason = ref('')
const remaining = ref<number | null>(null)
let timer: ReturnType<typeof setInterval> | null = null

function stopTimer(): void {
  if (timer !== null) {
    clearInterval(timer)
    timer = null
  }
}

function tick(): void {
  if (!props.expiresAt) {
    remaining.value = null
    return
  }
  const ms = new Date(props.expiresAt).getTime() - Date.now()
  remaining.value = Math.max(0, Math.ceil(ms / 1000))
}

watch(
  () => props.visible,
  (v) => {
    if (v) {
      reason.value = ''
      tick()
    } else {
      stopTimer()
      remaining.value = null
    }
  },
)

watch(
  () => props.expiresAt,
  (v) => {
    stopTimer()
    if (v && props.visible) {
      tick()
      timer = setInterval(tick, 1000)
    } else {
      remaining.value = null
    }
  },
)

onBeforeUnmount(stopTimer)

const expired = computed(() => props.expiresAt !== null && remaining.value === 0)

const countdownText = computed(() => {
  if (remaining.value === null) return `确认后凭据有效期 ${Math.round(CONFIRMATION_DEFAULT_TTL_SECONDS / 60)} 分钟`
  const m = Math.floor(remaining.value / 60)
  const s = remaining.value % 60
  return `${m}:${String(s).padStart(2, '0')}`
})

const phaseText = computed(() => {
  switch (props.phase) {
    case 'issue':
      return '正在发起确认凭据…'
    case 'confirm':
      return '正在二次确认…'
    case 'execute':
      return '正在执行操作…'
    default:
      return ''
  }
})

const canSubmit = computed(() => reason.value.trim().length > 0 && !props.busy)

function onVisibleChange(v: boolean): void {
  if (!v) emit('cancel')
}

function submit(): void {
  if (!canSubmit.value) return
  emit('confirm', reason.value.trim())
}
</script>

<template>
  <el-dialog
    :model-value="visible"
    title="高风险操作二次确认"
    width="520px"
    :close-on-click-modal="false"
    destroy-on-close
    data-test="high-risk-confirm-dialog"
    @update:model-value="onVisibleChange"
  >
    <el-alert
      type="warning"
      :closable="false"
      title="该操作被服务端判定为高风险，需二次确认后立即执行；确认凭据一次性有效，执行后不可撤销。"
      style="margin-bottom: 12px"
    />
    <el-descriptions :column="1" border size="small" style="margin-bottom: 12px">
      <el-descriptions-item label="操作">{{ actionLabel }}</el-descriptions-item>
      <el-descriptions-item label="目标">{{ targetLabel }}</el-descriptions-item>
      <el-descriptions-item label="凭据有效期">
        <span data-test="confirmation-countdown" :class="{ 'fa-danger-text': expired }">
          {{ expired ? '已过期（确认时将重新发起）' : countdownText }}
        </span>
      </el-descriptions-item>
    </el-descriptions>
    <el-form label-width="80px" @submit.prevent>
      <el-form-item label="原因" required>
        <el-input
          v-model="reason"
          type="textarea"
          :rows="2"
          maxlength="500"
          show-word-limit
          placeholder="请填写执行该高风险操作的原因（审计留痕，必填）"
          data-test="confirmation-reason"
          :disabled="busy"
        />
      </el-form-item>
    </el-form>
    <el-alert v-if="error" type="error" :title="error" :closable="false" data-test="confirmation-flow-error" />
    <template #footer>
      <span v-if="busy" class="fa-muted" style="margin-right: 12px">{{ phaseText }}</span>
      <el-button :disabled="busy" data-test="confirmation-cancel" @click="emit('cancel')">取消</el-button>
      <el-button
        type="danger"
        :loading="busy"
        :disabled="!canSubmit"
        data-test="confirmation-submit"
        @click="submit"
      >
        确认并执行
      </el-button>
    </template>
  </el-dialog>
</template>

<style scoped lang="scss">
.fa-danger-text {
  color: var(--el-color-danger);
}
</style>