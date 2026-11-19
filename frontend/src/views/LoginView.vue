<script setup lang="ts">
/** UI-01 登录：错误反馈不泄漏账号是否存在（统一文案由服务端给出） */
import { reactive, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import { useAuthStore } from '@/stores/auth'
import { useMock } from '@/api/client'
import { errorMessage } from '@/composables/useAsyncData'

const auth = useAuthStore()
const router = useRouter()
const route = useRoute()

const form = reactive({ username: '', password: '' })
const loading = ref(false)
// MINOR-4：演示口令提示仅在 DEV 且 Mock 模式下渲染，绝不进入生产 UI
const isDevMock = import.meta.env.DEV && useMock()

async function submit(): Promise<void> {
  if (loading.value) return
  if (!form.username.trim() || !form.password) {
    ElMessage.warning('请输入用户名和密码')
    return
  }
  loading.value = true
  try {
    await auth.login(form.username.trim(), form.password)
    const redirect = typeof route.query.redirect === 'string' ? route.query.redirect : '/overview'
    void router.push(redirect)
  } catch (e) {
    ElMessage.error(errorMessage(e))
  } finally {
    loading.value = false
  }
}
</script>

<template>
  <div class="login-page">
    <div class="login-card">
      <div class="login-brand">
        <el-icon :size="30" color="#2563eb"><Promotion /></el-icon>
        <h1>FlashAgent Console</h1>
        <p>运行时 · 配置 · 测试 · 运维 一体化管理控制台</p>
      </div>
      <el-form label-position="top" @submit.prevent="submit">
        <el-form-item label="用户名">
          <el-input
            v-model="form.username"
            placeholder="请输入用户名"
            autocomplete="username"
            :prefix-icon="'User'"
          />
        </el-form-item>
        <el-form-item label="密码">
          <el-input
            v-model="form.password"
            type="password"
            show-password
            placeholder="请输入密码"
            autocomplete="current-password"
            :prefix-icon="'Lock'"
          />
        </el-form-item>
        <el-button type="primary" class="login-btn" :loading="loading" native-type="submit">
          登录
        </el-button>
      </el-form>
      <el-alert v-if="isDevMock" type="info" :closable="false" class="login-mock">
        <template #title>Mock 演示模式</template>
        演示账号：admin / ops / editor / tester / auditor / viewer（口令见 .env 的
        VITE_DEMO_PASSWORD）。配置 VITE_API_BASE_URL 可一键切换真实后端。
      </el-alert>
      <p class="login-tip">会话有效期 12 小时；退出或过期后需重新登录。</p>
    </div>
  </div>
</template>

<style scoped lang="scss">
.login-page {
  min-height: 100vh;
  display: flex;
  align-items: center;
  justify-content: center;
  background: linear-gradient(135deg, #0f172a 0%, #1e3a8a 100%);
}
.login-card {
  width: 420px;
  background: #fff;
  border-radius: 12px;
  padding: 36px 40px;
  box-shadow: 0 20px 60px rgba(0, 0, 0, 0.35);
}
.login-brand {
  text-align: center;
  margin-bottom: 24px;

  h1 {
    font-size: 20px;
    margin: 8px 0 4px;
  }
  p {
    color: var(--fa-text-secondary);
    font-size: 12px;
    margin: 0;
  }
}
.login-btn {
  width: 100%;
  margin-top: 4px;
}
.login-mock {
  margin-top: 16px;
}
.login-tip {
  margin-top: 14px;
  text-align: center;
  color: var(--fa-text-secondary);
  font-size: 12px;
}
</style>