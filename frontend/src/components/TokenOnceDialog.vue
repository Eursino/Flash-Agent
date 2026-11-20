<script setup lang="ts">
/**
 * 一次性注册凭证对话框（CM-001 / UI-05 / UI-06）：
 * Token 仅本次展示，关闭后任何接口不再回显；限时有效。
 */
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import type { EnrollmentCreated } from '@/api/types'
import { formatDateTime } from '@/utils/format'

const props = defineProps<{
  modelValue: boolean
  enrollment: EnrollmentCreated | null
}>()
const emit = defineEmits<{
  'update:modelValue': [value: boolean]
  saved: []
}>()

const savedCheck = ref(false)
const remaining = ref('')
let timer: ReturnType<typeof setInterval> | null = null

const expired = computed(() => {
  if (!props.enrollment) return false
  return Date.parse(props.enrollment.expires_at) <= Date.now()
})

function tick(): void {
  if (!props.enrollment) return
  const ms = Date.parse(props.enrollment.expires_at) - Date.now()
  if (ms <= 0) {
    remaining.value = '已过期'
    if (timer) clearInterval(timer)
    return
  }
  const min = Math.floor(ms / 60000)
  const sec = Math.floor((ms % 60000) / 1000)
  remaining.value = `${min} 分 ${sec.toString().padStart(2, '0')} 秒`
}

watch(
  () => props.modelValue,
  (visible) => {
    if (visible) {
      savedCheck.value = false
      tick()
      timer = setInterval(tick, 1000)
    } else if (timer) {
      clearInterval(timer)
      timer = null
    }
  },
)
onBeforeUnmount(() => {
  if (timer) clearInterval(timer)
})

async function copy(text: string): Promise<void> {
  try {
    await navigator.clipboard.writeText(text)
    ElMessage.success('已复制到剪贴板')
  } catch {
    ElMessage.warning('浏览器不允许自动复制，请手动选择复制')
  }
}

function close(): void {
  if (!savedCheck.value) {
    ElMessage.warning('请先确认已安全保存 Token（关闭后无法再次查看）')
    return
  }
  emit('update:modelValue', false)
  emit('saved')
}
</script>

<template>
  <el-dialog
    :model-value="modelValue"
    title="一次性注册凭证"
    width="640px"
    :close-on-click-modal="false"
    :close-on-press-escape="false"
    :show-close="false"
  >
    <el-alert type="warning" :closable="false" show-icon class="token-alert">
      <template #title>Token 仅显示这一次</template>
      关闭本对话框后，控制台与任何接口都不会再返回该 Token。请立即复制并妥善保存；凭证
      <strong>{{ remaining }}</strong> 后过期（{{ formatDateTime(enrollment?.expires_at) }}）。
    </el-alert>

    <template v-if="enrollment">
      <div class="token-block">
        <div class="token-label">注册 Token</div>
        <div class="token-row">
          <code class="token-value" :class="{ 'token-expired': expired }">{{ enrollment.enrollment_token }}</code>
          <el-button size="small" type="primary" plain :disabled="expired" @click="copy(enrollment.enrollment_token)">
            <el-icon><CopyDocument /></el-icon>复制
          </el-button>
        </div>
      </div>
      <div class="token-block">
        <!-- EnrollmentOut 无 deployment_command（lean 契约）：不伪造命令，展示注册目标并提示部署文档 -->
        <div class="token-label">注册目标（后端未返回部署命令：请使用 Token 在目标主机完成接入，命令格式见部署文档）</div>
        <div class="token-row">
          <code class="token-value">{{ enrollment.device_type === 'node' ? 'Node' : 'Runtime' }} · {{ enrollment.target_id }}</code>
          <el-button size="small" plain @click="copy(enrollment.target_id)">
            <el-icon><CopyDocument /></el-icon>复制目标 ID
          </el-button>
        </div>
      </div>
      <el-checkbox v-model="savedCheck" class="token-check">
        我已将 Token 与注册目标信息保存到安全位置
      </el-checkbox>
    </template>

    <template #footer>
      <el-button type="primary" :disabled="!savedCheck" @click="close">我已保存，关闭</el-button>
    </template>
  </el-dialog>
</template>

<style scoped lang="scss">
.token-alert {
  margin-bottom: 14px;
}
.token-block {
  margin-bottom: 14px;
}
.token-label {
  font-size: 12px;
  color: var(--fa-text-secondary);
  margin-bottom: 6px;
}
.token-row {
  display: flex;
  gap: 8px;
  align-items: flex-start;
}
.token-value {
  flex: 1;
  background: #f8fafc;
  border: 1px dashed var(--fa-border);
  border-radius: 6px;
  padding: 8px 10px;
  font-size: 13px;
  word-break: break-all;
}
.token-expired {
  // BUG-002 同类修复：#94a3b8 白底仅 2.6:1；过期态仍由删除线表达
  color: #64748b;
  text-decoration: line-through;
}
.token-command {
  flex: 1;
  margin: 0;
  background: #0f172a;
  color: #e2e8f0;
  border-radius: 6px;
  padding: 10px;
  font-size: 12px;
  white-space: pre-wrap;
  word-break: break-all;
}
.token-check {
  margin-top: 4px;
}
</style>