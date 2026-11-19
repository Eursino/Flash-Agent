<script setup lang="ts">
/** 403：权限不足（可操作错误信息，§6.5） */
import { useRoute, useRouter } from 'vue-router'

const route = useRoute()
const router = useRouter()
const from = typeof route.query.from === 'string' ? route.query.from : ''
</script>

<template>
  <div class="forbidden-page">
    <el-result icon="warning" title="权限不足" sub-title="当前角色无权访问该页面。如需权限，请联系系统管理员调整角色绑定。">
      <template #extra>
        <p v-if="from" class="forbidden-from">目标页面：{{ from }}</p>
        <el-button type="primary" @click="router.push('/overview')">返回概览</el-button>
        <el-button @click="router.back()">返回上一页</el-button>
      </template>
    </el-result>
  </div>
</template>

<style scoped lang="scss">
.forbidden-page {
  min-height: 100vh;
  display: flex;
  align-items: center;
  justify-content: center;
  background: var(--fa-page-bg);
}
.forbidden-from {
  color: var(--fa-text-secondary);
  font-size: 12px;
  margin-bottom: 12px;
}
</style>