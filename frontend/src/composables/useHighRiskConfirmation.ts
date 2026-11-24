/**
 * SEC-007 高风险操作二次确认流（执行者优先 + 三段式凭据）。
 *
 * 用法：
 *   const hr = useHighRiskConfirmation()
 *   await hr.run(
 *     { action: 'secret.rotate', targetType: 'secret', targetId: id, targetName: name,
 *       intent: { value } },                       // intent 必须与执行请求体同形
 *     (cred) => secretsApi.rotate(id, { value }, cred),
 *   )
 *   // 模板挂载 <HighRiskConfirmDialog v-bind="hr.dialogProps.value" @confirm="hr.confirmAndExecute" @cancel="hr.cancel" />
 *
 * 语义：
 *  - 先不带凭据执行原请求；后端判定高风险 → 403 CONFIRMATION_REQUIRED → 打开确认弹窗
 *    （**不是**权限不足）；非闸门错误原样抛给调用方。
 *  - 弹窗确认 → ① POST /confirmations 发起（拿一次性 token）→ ② POST /confirmations/{id}/confirm
 *    本人确认 → ③ 原请求附 X-Confirmation-Id / X-Confirm-Token 重放。
 *  - 凭据类错误（过期/已用/摘要不符/未确认…）→ 提示并自动重新发起一次；再失败留在弹窗可手动重试。
 *  - 取消 → reject(ConfirmationCancelledError)，**原请求绝不发送**（幂等约束）。
 *  - confirm_token 为一次性敏感值：仅内存短暂持有，成功/取消/失败即清空，不落日志。
 */
import { computed, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { confirmationsApi } from '@/api/modules/confirmations'
import type {
  ConfirmationAction,
  ConfirmationCreated,
  ConfirmationCredential,
  ConfirmationTargetType,
} from '@/api/types'
import {
  CONFIRMATION_ACTION_LABELS,
  CONFIRMATION_TARGET_LABELS,
  ConfirmationCancelledError,
  confirmationRetry,
  isConfirmationRequired,
  type ConfirmationPhase,
} from '@/utils/confirmation'

export type { ConfirmationPhase }

export interface HighRiskActionSpec {
  action: ConfirmationAction
  targetType: ConfirmationTargetType
  targetId: string
  /** 人类可读目标名（弹窗展示用，如密钥 name / MCP name / runtime id） */
  targetName?: string
  /** 与执行请求体同形的变更内容（后端只存 sha256，执行时重算比对） */
  intent: Record<string, unknown>
}

export function useHighRiskConfirmation() {
  const visible = ref(false)
  const spec = ref<HighRiskActionSpec | null>(null)
  /** 创建响应（含一次性 token）—— 仅内存持有，流程结束即清空 */
  const created = ref<ConfirmationCreated | null>(null)
  const phase = ref<ConfirmationPhase>(null)
  const flowError = ref<string | null>(null)

  let pendingExecute: ((cred?: ConfirmationCredential) => Promise<unknown>) | null = null
  let settle: { resolve: (v: unknown) => void; reject: (e: unknown) => void } | null = null
  /** 每次弹窗会话最多自动重发一次，避免凭据错误死循环 */
  let autoRetried = false

  const busy = computed(() => phase.value !== null)

  const dialogProps = computed(() => ({
    visible: visible.value,
    actionLabel: spec.value ? CONFIRMATION_ACTION_LABELS[spec.value.action] : '',
    targetLabel: spec.value
      ? `${CONFIRMATION_TARGET_LABELS[spec.value.targetType]}：${spec.value.targetName ?? spec.value.targetId}`
      : '',
    busy: busy.value,
    phase: phase.value,
    error: flowError.value,
    expiresAt: created.value?.expires_at ?? null,
  }))

  function reset(): void {
    visible.value = false
    created.value = null
    spec.value = null
    pendingExecute = null
    settle = null
    phase.value = null
    flowError.value = null
  }

  /** 执行者优先：无凭据先打原请求，403 CONFIRMATION_REQUIRED 才进入确认流 */
  async function run<T>(
    action: HighRiskActionSpec,
    execute: (cred?: ConfirmationCredential) => Promise<T>,
  ): Promise<T> {
    try {
      return await execute()
    } catch (e) {
      if (!isConfirmationRequired(e)) throw e
    }
    spec.value = action
    created.value = null
    flowError.value = null
    autoRetried = false
    pendingExecute = execute as (cred?: ConfirmationCredential) => Promise<unknown>
    visible.value = true
    return new Promise<T>((resolve, reject) => {
      settle = { resolve: resolve as (v: unknown) => void, reject }
    })
  }

  /** 弹窗「确认并执行」：发起 → 本人确认 → 带凭据重放原请求 */
  async function confirmAndExecute(reason: string): Promise<void> {
    if (!spec.value || !pendingExecute || busy.value) return
    const execute = pendingExecute
    flowError.value = null
    try {
      if (!created.value) {
        phase.value = 'issue'
        created.value = await confirmationsApi.create({
          action: spec.value.action,
          target_type: spec.value.targetType,
          target_id: spec.value.targetId,
          intent: spec.value.intent,
          reason,
        })
      }
      phase.value = 'confirm'
      const token = created.value.confirm_token
      await confirmationsApi.confirm(created.value.id, { token })
      phase.value = 'execute'
      const result = await execute({
        confirmationId: created.value.id,
        confirmToken: token,
      })
      const s = settle
      reset()
      s?.resolve(result)
    } catch (e) {
      const retry = confirmationRetry(e)
      if (retry) {
        // 凭据失效：提示 + 作废当前凭据，重新发起（自动一次，之后手动）
        ElMessage.warning(retry.message)
        created.value = null
        if (!autoRetried) {
          autoRetried = true
          phase.value = null
          await confirmAndExecute(reason)
          return
        }
        flowError.value = retry.message
      } else {
        // 业务拒绝 / 权限不足等：关闭弹窗，交回调用方原错误路径展示
        const s = settle
        reset()
        s?.reject(e)
      }
    } finally {
      phase.value = null
    }
  }

  /** 取消（含 ESC / 遮罩关闭）：原请求不得发送 */
  function cancel(): void {
    const s = settle
    reset()
    s?.reject(new ConfirmationCancelledError())
  }

  return { visible, busy, dialogProps, run, confirmAndExecute, cancel }
}