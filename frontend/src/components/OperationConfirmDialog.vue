<script setup lang="ts">
/**
 * 危险操作确认对话框（§6.3 / OPS-004）：
 * 展示 Runtime / Node / 在途任务数与影响说明；必须填写原因。
 * 确认后由调用方创建 Job 并跳转 Job 状态页。
 */
import { computed, reactive, ref, watch } from 'vue'
import type { NodeInfo, OperationType, RuntimeInfo } from '@/api/types'
import { HIGH_RISK_OPERATIONS, OPERATION_TYPE_LABELS } from '@/utils/stateMachine'

const props = defineProps<{
  modelValue: boolean
  operationType: OperationType
  runtime: RuntimeInfo | null
  node: NodeInfo | null
}>()
const emit = defineEmits<{
  'update:modelValue': [value: boolean]
  confirm: [payload: { reason: string; grace_period_seconds: number }]
}>()

const form = reactive({ reason: '', grace_period_seconds: 30 })
const submitting = ref(false)

const highRisk = computed(() => HIGH_RISK_OPERATIONS.includes(props.operationType))
const typeLabel = computed(() => OPERATION_TYPE_LABELS[props.operationType] ?? props.operationType)
// C-02：在途任务数取 RuntimeOut.in_flight_tasks 真实值；未上报（null/缺失）
// 显式展示「未知」，禁止恒 0 误导操作者。
const inFlight = computed<number | null>(() => {
  const n = props.runtime?.in_flight_tasks
  return typeof n === 'number' ? n : null
})

const impactText = computed(() => {
  switch (props.operationType)
    {
    case 'restart':
      return '重启会中断该 Runtime 上所有在途会话与任务；健康检查通过后才标记成功。'
    case 'stop':
      return '停止后 Runtime 将不可用，直到再次启动；在途任务会失败。'
    case 'recreate':
      return '容器重建会先排空在途任务，再销毁当前容器并按原配置重建（保留数据卷）；本地未持久化状态将丢失，健康检查失败时自动回滚原容器。'
    case 'upgrade':
      return '升级会拉取新镜像并重建容器，期间服务中断；失败时可能需要镜像回滚。'
    case 'rollback':
      return '镜像回滚会重建容器到旧版本，期间服务中断。'
    case 'config_apply':
      return '配置应用按变更类型可能触发热加载 / 组件重启 / 容器重建。'
    case 'config_rollback':
      return '配置回滚将把期望配置恢复到目标版本并重新应用。'
    default:
      return '操作将被记录审计。'
  }
})

watch(
  () => props.modelValue,
  (v) => {
    if (v) {
      form.reason = ''
      form.grace_period_seconds = 30
      submitting.value = false
    }
  },
)

function submit(): void {
  if (!form.reason.trim()) return
  submitting.value = true
  emit('confirm', { reason: form.reason.trim(), grace_period_seconds: form.grace_period_seconds })
}

defineExpose({
  finish: () => {
    submitting.value = false
  },
})
</script>

<template>
  <el-dialog
    :model-value="modelValue"
    :title="`确认执行：${typeLabel}`"
    width="560px"
    :close-on-click-modal="false"
    @update:model-value="$emit('update:modelValue', $event)"
  >
    <el-alert v-if="highRisk" type="error" :closable="false" show-icon class="op-alert">
      <template #title>高风险操作 · 不可逆影响</template>
      {{ impactText }}
    </el-alert>
    <el-alert v-else type="warning" :closable="false" show-icon class="op-alert">
      {{ impactText }}
    </el-alert>

    <el-descriptions :column="1" border size="small" class="op-desc">
      <el-descriptions-item v-if="runtime" label="Runtime">
        {{ runtime.name }}（{{ runtime.id }}）
      </el-descriptions-item>
      <el-descriptions-item v-if="node" label="Node">
        {{ node.name }}（{{ node.host_label }}）
      </el-descriptions-item>
      <el-descriptions-item v-if="runtime" label="在途任务数">
        <el-tag v-if="inFlight !== null && inFlight > 0" type="warning" size="small">{{ inFlight }} 个在途任务将被中断</el-tag>
        <el-tag v-else-if="inFlight === 0" type="success" size="small">0（无在途任务）</el-tag>
        <el-tag v-else type="info" size="small">未知（后端未上报，请谨慎评估影响）</el-tag>
      </el-descriptions-item>
      <el-descriptions-item v-if="runtime" label="当前状态">
        {{ runtime.status }}
      </el-descriptions-item>
    </el-descriptions>

    <el-form label-width="110px" class="op-form">
      <el-form-item label="操作原因" required>
        <el-input
          v-model="form.reason"
          type="textarea"
          :rows="2"
          maxlength="200"
          show-word-limit
          placeholder="必填：将写入审计日志"
        />
      </el-form-item>
      <!-- BUG-R4-004：recreate 同样有 draining 排空阶段（Node _recreate 按节点配置 drain_seconds 排空；
           grace_period_seconds 为契约允许参数，随载荷转发 Node，白名单同源 ALLOWED_OPERATION_PARAMS） -->
      <el-form-item v-if="operationType === 'restart' || operationType === 'stop' || operationType === 'recreate'" label="优雅等待(秒)">
        <el-input-number v-model="form.grace_period_seconds" :min="0" :max="600" />
      </el-form-item>
    </el-form>

    <template #footer>
      <el-button @click="$emit('update:modelValue', false)">取消</el-button>
      <el-button
        :type="highRisk ? 'danger' : 'primary'"
        :disabled="!form.reason.trim()"
        :loading="submitting"
        @click="submit"
      >
        确认执行{{ typeLabel }}
      </el-button>
    </template>
  </el-dialog>
</template>

<style scoped lang="scss">
.op-alert {
  margin-bottom: 12px;
}
.op-desc {
  margin-bottom: 12px;
}
.op-form {
  margin-top: 4px;
}
</style>