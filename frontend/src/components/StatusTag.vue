<script setup lang="ts">
/** 通用状态标签：状态机展示映射（utils/stateMachine） */
import type { StatusDisplay } from '@/utils/stateMachine'

defineProps<{
  display: StatusDisplay | null | undefined
}>()
</script>

<template>
  <el-tag v-if="display" :type="display.tag" size="small" effect="light">
    {{ display.label }}
  </el-tag>
  <el-tag v-else type="info" size="small" effect="plain">未知</el-tag>
</template>