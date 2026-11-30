<script setup lang="ts">
/**
 * v1.3.1 F3 P1（t_25c04358）：企微长连接断开醒目标识（取证约束4）。
 *
 * card_attention=offline/kicked → error 级横幅「企微离线，卡片点击可能丢失」
 * （文案逐字镜像 utils/wecomConnection）；重连恢复后刷新即消失。
 * 状态端点失败（503 Runtime 离线等）→ warning 明示「状态未知」，不臆造卡片告警。
 * ok/disabled/outbound_only 不弹横幅（通道页以标签展示）。
 */
import { onMounted, watch } from 'vue'
import { useWecomConnection } from '@/composables/useWecomConnection'

const props = defineProps<{ channelId: string | null }>()
const { state, attention, error, errorCode, loading, refresh } =
  useWecomConnection(() => props.channelId)

onMounted(() => { void refresh() })
watch(() => props.channelId, () => { void refresh() })

defineExpose({ refresh, state, attention })
</script>

<template>
  <div v-if="channelId" data-test="wecom-connection-banner">
    <el-alert
      v-if="attention?.alert"
      data-test="wecom-offline-alert"
      type="error"
      :closable="false"
      show-icon
      style="margin-bottom: 12px"
      :title="attention.label"
    >
      <p style="margin: 0">{{ attention.detail }}</p>
      <el-button
        size="small"
        style="margin-top: 8px"
        :loading="loading"
        data-test="wecom-connection-refresh"
        @click="void refresh()"
      >
        刷新连接状态
      </el-button>
    </el-alert>
    <el-alert
      v-else-if="error"
      data-test="wecom-status-error"
      type="warning"
      :closable="false"
      show-icon
      style="margin-bottom: 12px"
      :title="`[${errorCode}] ${error}`"
    >
      <p style="margin: 0">无法获取企微长连接状态（Runtime 可能离线），卡片点击可用性未知；请优先使用 Console 审批。</p>
      <el-button
        size="small"
        style="margin-top: 8px"
        :loading="loading"
        data-test="wecom-connection-refresh"
        @click="void refresh()"
      >
        重试
      </el-button>
    </el-alert>
  </div>
</template>