<script setup lang="ts">
/**
 * 一次性注册凭证对话框（CM-001 / UI-05 / UI-06）：
 * Token 仅本次展示，关闭后任何接口不再回显；限时有效。
 * R6-P3-2：消费后端 EnrollmentOut.deployment（shared/protocols/enrollment.py 同源）——
 * 服务端签发的完整部署命令展示 + 复制（令牌内联在命令一处，不进日志/审计）；
 * 响应未携带 deployment（旧版 Console）时兜底指向部署文档，不伪造命令。
 */
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import type { EnrollmentCreated } from '@/api/types'
import { formatDateTime } from '@/utils/format'
import { copyText } from '@/utils/clipboard'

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

/** R6-P3-2：部署命令单一事实源 = 后端响应（deployment.command）；前端不拼命令模板 */
const deployment = computed(() => props.enrollment?.deployment ?? null)
const hasCommand = computed(() => Boolean(deployment.value?.command))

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

/** [FIX-FE2] D6：统一复制工具——非安全上下文（HTTP IP 部署）回退 execCommand，不再直接失败 */
async function copy(text: string): Promise<void> {
  if (await copyText(text)) {
    ElMessage.success('已复制到剪贴板')
  } else {
    ElMessage.warning('自动复制失败，请手动选择复制')
  }
}

/** 命令内含一次性令牌：只写剪贴板，不进 console/日志（与后端审计口径一致） */
async function copyCommand(): Promise<void> {
  const command = deployment.value?.command
  if (!command) return
  if (await copyText(command)) {
    ElMessage.success('部署命令已复制（内含一次性令牌，请勿泄露）')
  } else {
    ElMessage.warning('自动复制失败，请手动选择命令复制')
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
          <code class="token-value" data-test="enrollment-token" :class="{ 'token-expired': expired }">{{ enrollment.enrollment_token }}</code>
          <el-button size="small" type="primary" plain :disabled="expired" data-test="copy-token" @click="copy(enrollment.enrollment_token)">
            <el-icon><CopyDocument /></el-icon>复制
          </el-button>
        </div>
      </div>
      <!-- R6-P3-2：后端签发的部署命令（令牌已内联）；展示 + 复制，过期即禁用 -->
      <div v-if="hasCommand" class="token-block" data-test="deployment-block">
        <div class="token-label">
          部署命令（{{ enrollment.device_type === 'node' ? 'Node 宿主机' : 'Runtime 目标主机' }}执行；令牌已内联，仅本次展示）
        </div>
        <div class="token-row">
          <pre class="token-command" data-test="deployment-command">{{ deployment?.command }}</pre>
          <el-button size="small" type="primary" plain :disabled="expired" data-test="copy-command" @click="copyCommand">
            <el-icon><CopyDocument /></el-icon>复制命令
          </el-button>
        </div>
        <ul v-if="deployment?.notes?.length" class="token-notes" data-test="deployment-notes">
          <li v-for="(note, i) in deployment.notes" :key="i">{{ note }}</li>
        </ul>
      </div>
      <!-- 无命令兜底（旧版 Console 未返回 deployment 段）：不伪造命令，指向部署文档 -->
      <el-alert
        v-else
        type="info"
        :closable="false"
        show-icon
        class="token-alert"
        data-test="deployment-fallback"
        title="本次响应未携带部署命令"
        description="请使用上方 Token 按部署文档在目标主机完成接入（Runtime：docs/deployment/05_runtime.md §3.3；Node：docs/deployment/04_node_supervisor.md §3.3）。"
      />
      <div class="token-block">
        <div class="token-label">注册目标</div>
        <div class="token-row">
          <code class="token-value">{{ enrollment.device_type === 'node' ? 'Node' : 'Runtime' }} · {{ enrollment.target_id }}</code>
          <el-button size="small" plain @click="copy(enrollment.target_id)">
            <el-icon><CopyDocument /></el-icon>复制目标 ID
          </el-button>
        </div>
      </div>
      <el-checkbox v-model="savedCheck" class="token-check" data-test="saved-check">
        我已将 Token 与{{ hasCommand ? '部署命令' : '注册目标信息' }}保存到安全位置
      </el-checkbox>
    </template>

    <template #footer>
      <el-button type="primary" :disabled="!savedCheck" data-test="token-close" @click="close">我已保存，关闭</el-button>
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
  line-height: 1.6;
  white-space: pre-wrap;
  word-break: break-all;
  max-height: 260px;
  overflow-y: auto;
}
.token-notes {
  margin: 8px 0 0;
  padding-left: 18px;
  font-size: 12px;
  color: var(--fa-text-secondary);
  li {
    margin-bottom: 2px;
  }
}
.token-check {
  margin-top: 4px;
}
</style>