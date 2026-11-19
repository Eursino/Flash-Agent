<script setup lang="ts">
/** 404 */
import { useRouter } from 'vue-router'

const router = useRouter()
</script>

<template>
  <div class="notfound-page">
    <el-result icon="info" title="页面不存在" sub-title="您访问的地址不存在或已被移除。">
      <template #extra>
        <el-button type="primary" @click="router.push('/overview')">返回概览</el-button>
      </template>
    </el-result>
  </div>
</template>

<style scoped lang="scss">
.notfound-page {
  min-height: 100vh;
  display: flex;
  align-items: center;
  justify-content: center;
  background: var(--fa-page-bg);
}
</style>