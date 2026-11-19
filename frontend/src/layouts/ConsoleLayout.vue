<script setup lang="ts">
/**
 * 控制台布局（§6.1 信息架构）：侧边菜单按权限过滤 + 顶栏用户区。
 * 桌面优先，最小 1280×720（全局样式约束）。
 */
import { computed, reactive, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import { useAuthStore } from '@/stores/auth'
import { authApi } from '@/api/modules/auth'
import { ROLE_LABELS } from '@/utils/permissions'
import { errorMessage } from '@/composables/useAsyncData'
import type { Permission } from '@/utils/permissions'

const auth = useAuthStore()
const route = useRoute()
const router = useRouter()

interface MenuItem {
  path: string
  title: string
  permission: Permission
  icon: string
}
interface MenuGroup {
  title: string
  icon: string
  items: MenuItem[]
}

const groups: MenuGroup[] = [
  {
    title: '运行时管理',
    icon: 'Monitor',
    items: [
      { path: '/runtimes', title: 'Runtime 列表', permission: 'runtimes:read', icon: 'Cpu' },
      { path: '/runtime-groups', title: 'Runtime 分组', permission: 'runtimes:read', icon: 'Collection' },
      { path: '/nodes', title: 'Node / Supervisor', permission: 'nodes:read', icon: 'Box' },
    ],
  },
  {
    title: '配置中心',
    icon: 'Setting',
    items: [
      { path: '/providers', title: '模型 Provider', permission: 'configs:read', icon: 'Connection' },
      { path: '/profiles', title: 'Profile / SOUL / Skill', permission: 'configs:read', icon: 'Document' },
      { path: '/mcp', title: 'MCP 管理', permission: 'configs:read', icon: 'Tools' },
      { path: '/channels', title: '企微 Channel', permission: 'configs:read', icon: 'ChatDotRound' },
      { path: '/memory-session', title: 'Session / Memory', permission: 'configs:read', icon: 'Notebook' },
      { path: '/runner-policy', title: 'Flash Runner 策略', permission: 'configs:read', icon: 'Odometer' },
      { path: '/config-publish', title: '配置发布中心', permission: 'configs:read', icon: 'Upload' },
    ],
  },
  {
    title: '测试中心',
    icon: 'Aim',
    items: [{ path: '/tests', title: 'Agent 测试（L1～L5）', permission: 'tests:read', icon: 'VideoPlay' }],
  },
  {
    title: '运维中心',
    icon: 'Operation',
    items: [
      { path: '/operations', title: '运维操作中心', permission: 'runtimes:read', icon: 'List' },
      { path: '/metrics-logs', title: '指标与日志', permission: 'metrics:read', icon: 'TrendCharts' },
    ],
  },
  {
    title: '系统管理',
    icon: 'Lock',
    items: [
      { path: '/users', title: '用户与角色', permission: 'users:read', icon: 'User' },
      { path: '/secrets', title: '密钥管理', permission: 'secrets:read', icon: 'Key' },
      { path: '/audit-backup', title: '审计与备份', permission: 'audit:read', icon: 'Tickets' },
    ],
  },
]

const visibleGroups = computed(() =>
  groups
    .map((g) => ({ ...g, items: g.items.filter((i) => auth.hasPermission(i.permission)) }))
    .filter((g) => g.items.length > 0),
)

const activeMenu = computed(() => {
  if (route.path.startsWith('/runtimes')) return '/runtimes'
  return route.path
})

const roleText = computed(() =>
  auth.user ? auth.user.roles.map((r) => ROLE_LABELS[r.role] ?? r.role).join(' / ') : '',
)

// --- 修改密码（UI-01） ---
const pwdVisible = ref(false)
const pwdForm = reactive({ old_password: '', new_password: '', confirm: '' })
const pwdSaving = ref(false)

function openPwd(): void {
  pwdForm.old_password = ''
  pwdForm.new_password = ''
  pwdForm.confirm = ''
  pwdVisible.value = true
}

async function submitPwd(): Promise<void> {
  if (!pwdForm.old_password || !pwdForm.new_password) {
    ElMessage.warning('请填写完整密码信息')
    return
  }
  if (pwdForm.new_password.length < 8) {
    ElMessage.warning('新密码至少 8 位')
    return
  }
  if (pwdForm.new_password !== pwdForm.confirm) {
    ElMessage.warning('两次输入的新密码不一致')
    return
  }
  pwdSaving.value = true
  try {
    await authApi.changePassword({
      old_password: pwdForm.old_password,
      new_password: pwdForm.new_password,
    })
    ElMessage.success('密码已更新')
    pwdVisible.value = false
  } catch (e) {
    ElMessage.error(errorMessage(e))
  } finally {
    pwdSaving.value = false
  }
}

async function logout(): Promise<void> {
  try {
    await ElMessageBox.confirm('确认退出当前会话？', '退出登录', { type: 'warning' })
  } catch {
    return
  }
  await auth.logout()
  void router.push('/login')
}
</script>

<template>
  <el-container class="console-layout">
    <el-aside width="230px" class="console-aside">
      <div class="console-brand">
        <el-icon :size="22"><Promotion /></el-icon>
        <span>FlashAgent Console</span>
      </div>
      <el-scrollbar>
        <el-menu
          :default-active="activeMenu"
          router
          background-color="transparent"
          text-color="#cbd5e1"
          active-text-color="#ffffff"
          class="console-menu"
        >
          <el-menu-item index="/overview" v-if="auth.hasPermission('runtimes:read')">
            <el-icon><DataBoard /></el-icon>
            <span>工作台概览</span>
          </el-menu-item>
          <el-sub-menu v-for="g in visibleGroups" :key="g.title" :index="g.title">
            <template #title>
              <el-icon><component :is="g.icon" /></el-icon>
              <span>{{ g.title }}</span>
            </template>
            <el-menu-item v-for="item in g.items" :key="item.path" :index="item.path">
              <el-icon><component :is="item.icon" /></el-icon>
              <span>{{ item.title }}</span>
            </el-menu-item>
          </el-sub-menu>
        </el-menu>
      </el-scrollbar>
    </el-aside>
    <el-container>
      <el-header class="console-header" height="56px">
        <div class="console-header-title">{{ route.meta.title ?? '' }}</div>
        <div class="console-header-right">
          <el-tag size="small" type="info" effect="plain">{{ roleText }}</el-tag>
          <el-dropdown trigger="click">
            <span class="console-user">
              <el-icon><UserFilled /></el-icon>
              {{ auth.displayName }}
              <el-icon><ArrowDown /></el-icon>
            </span>
            <template #dropdown>
              <el-dropdown-menu>
                <el-dropdown-item @click="openPwd">
                  <el-icon><EditPen /></el-icon>修改密码
                </el-dropdown-item>
                <el-dropdown-item divided @click="logout">
                  <el-icon><SwitchButton /></el-icon>退出登录
                </el-dropdown-item>
              </el-dropdown-menu>
            </template>
          </el-dropdown>
        </div>
      </el-header>
      <el-main class="console-main">
        <router-view />
      </el-main>
    </el-container>

    <el-dialog v-model="pwdVisible" title="修改密码" width="420px" destroy-on-close>
      <el-form label-width="90px">
        <el-form-item label="当前密码" required>
          <el-input v-model="pwdForm.old_password" type="password" show-password autocomplete="current-password" />
        </el-form-item>
        <el-form-item label="新密码" required>
          <el-input v-model="pwdForm.new_password" type="password" show-password autocomplete="new-password" placeholder="至少 8 位" />
        </el-form-item>
        <el-form-item label="确认新密码" required>
          <el-input v-model="pwdForm.confirm" type="password" show-password autocomplete="new-password" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="pwdVisible = false">取消</el-button>
        <el-button type="primary" :loading="pwdSaving" @click="submitPwd">确认修改</el-button>
      </template>
    </el-dialog>
  </el-container>
</template>

<style scoped lang="scss">
.console-layout {
  height: 100vh;
}
.console-aside {
  background: var(--fa-sidebar-bg);
  display: flex;
  flex-direction: column;
  overflow: hidden;
}
.console-brand {
  display: flex;
  align-items: center;
  gap: 8px;
  color: #fff;
  font-weight: 600;
  font-size: 15px;
  padding: 16px 18px;
  border-bottom: 1px solid rgba(255, 255, 255, 0.08);
}
.console-menu {
  border-right: none;

  :deep(.el-menu-item.is-active) {
    background: var(--fa-sidebar-active);
    border-radius: 6px;
  }
  :deep(.el-menu-item:hover),
  :deep(.el-sub-menu__title:hover) {
    background: rgba(255, 255, 255, 0.06);
  }
}
.console-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  background: #fff;
  border-bottom: 1px solid var(--fa-border);
}
.console-header-title {
  font-size: 16px;
  font-weight: 600;
}
.console-header-right {
  display: flex;
  align-items: center;
  gap: 14px;
}
.console-user {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  cursor: pointer;
  color: var(--fa-text);
}
.console-main {
  background: var(--fa-page-bg);
  overflow: auto;
}
</style>