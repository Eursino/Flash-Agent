<script setup lang="ts">
/**
 * v1.3.1 F3 P1（取证约束4）：企微长连接断开醒目标识 —— 纯展示组件。
 * R1 MINOR-4：状态端点单一数据源 —— 本组件不再自持 useWecomConnection
 * （此前与审批页各自的 composable 在挂载/刷新时各发一次
 * GET /channels/{id}/status，同一端点被消费两次）。
 * 现由页面唯一持有 composable，经 props 下发 attention/error，
 * 「刷新连接状态/重试」按钮 emit('refresh') 交回页面同一实例执行。
 * alert=true（offline/kicked）→ 页面级 error 横幅；请求失败 → 可重试提示。
 */
import type { CardAttentionInfo } from '@/utils/wecomConnection'

defineProps<{
  /** 页面 useWecomConnection 派生的卡片可用性（null = 未取到状态） */
  attention: CardAttentionInfo | null
  /** 状态请求错误文案（null = 无错误） */
  error: string | null
  errorCode: string | null
  loading: boolean
}>()

const emit = defineEmits<{ refresh: [] }>()

/** 刷新交回页面唯一 composable 执行（单一数据源，避免重复消费端点）。 */
function refresh(): void {
  emit('refresh')
}

defineExpose({ refresh })
</script>

<template>
  <div data-test="wecom-connection-banner">
    <el-alert
      v-if="attention?.alert"
      type="error"
      :closable="false"
      show-icon
      class="conn-banner"
      data-test="wecom-offline-alert"
    >
      <template #title>{{ attention.label }}</template>
      <div class="conn-banner-body">
        <span>{{ attention.detail }}</span>
        <el-button
          size="small"
          type="primary"
          plain
          :loading="loading"
          data-test="wecom-connection-refresh"
          @click="refresh"
        >
          刷新连接状态
        </el-button>
      </div>
    </el-alert>
    <el-alert
      v-else-if="error"
      type="warning"
      :closable="false"
      show-icon
      class="conn-banner"
      data-test="wecom-status-error"
    >
      <template #title>{{ errorCode ? `[${errorCode}] ` : '' }}{{ error }}</template>
      <div class="conn-banner-body">
        <span>连接状态暂不可用，卡片时效与离线提示可能不准确。</span>
        <el-button size="small" :loading="loading" data-test="wecom-status-retry" @click="refresh">
          重试
        </el-button>
      </div>
    </el-alert>
  </div>
</template>

<style scoped lang="scss">
.conn-banner {
  margin-bottom: 12px;
}
.conn-banner-body {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}
</style>
