<script setup lang="ts">
/**
 * 全站统一三层状态容器（需求 §6.3）：加载中 / 空 / 错误。
 * 错误态提供可操作的重试入口；权限不足等错误文案由 ApiError.userMessage 给出。
 */
withDefaults(
  defineProps<{
    loading: boolean
    error?: string | null
    empty?: boolean
    emptyText?: string
  }>(),
  { error: null, empty: false, emptyText: '暂无数据' },
)

defineEmits<{ retry: [] }>()
</script>

<template>
  <div class="page-state" v-loading="loading" element-loading-text="加载中…">
    <el-alert v-if="error && !loading" type="error" :closable="false" show-icon class="page-state-error">
      <template #title>请求失败</template>
      <div class="page-state-error-body">
        <span>{{ error }}</span>
        <el-button link type="primary" @click="$emit('retry')">重试</el-button>
      </div>
    </el-alert>
    <el-empty v-else-if="empty && !loading" :description="emptyText" />
    <slot v-else />
  </div>
</template>

<style scoped lang="scss">
.page-state {
  min-height: 120px;
}
.page-state-error {
  margin-bottom: 12px;
}
.page-state-error-body {
  display: flex;
  align-items: center;
  gap: 12px;
}
</style>