<script setup lang="ts">
/**
 * 控制台布局（§6.1 信息架构）：侧边菜单按权限过滤 + 顶栏用户区。
 * 桌面优先，最小 1280×720（全局样式约束）。
 */
import { computed, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessageBox } from 'element-plus'
import { useAuthStore } from '@/stores/auth'
import { ROLE_LABELS } from '@/utils/permissions'
import type { Permission } from '@/utils/permissions'
import type { RoleCode } from '@/api/types'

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
      { path: '/skills', title: '技能库', permission: 'profiles:read', icon: 'Collection' },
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
      { path: '/confirmations', title: '高风险审批工作台', permission: 'audit:read', icon: 'Stamp' },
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
  // MeOut.roles 为扁平角色码 string[]（B-02）；grants 才含作用域
  auth.user ? auth.user.roles.map((r) => ROLE_LABELS[r as RoleCode] ?? r).join(' / ') : '',
)

// --- 修改密码（UI-01）—— 显式降级：后端无自助改密端点（仅管理员 PATCH /users/{id} 可重置） ---
const pwdVisible = ref(false)

function openPwd(): void {
  pwdVisible.value = true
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
          text-color="#334155"
          active-text-color="#1d4ed8"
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
      <el-alert
        type="warning"
        :closable="false"
        title="后端能力未就绪：暂无自助修改密码端点。请联系系统管理员在「用户与角色」中重置口令。"
        style="margin-bottom: 12px"
      />
      <el-form label-width="90px" disabled>
        <el-form-item label="当前密码" required>
          <el-input type="password" show-password autocomplete="current-password" />
        </el-form-item>
        <el-form-item label="新密码" required>
          <el-input type="password" show-password autocomplete="new-password" placeholder="至少 8 位" />
        </el-form-item>
        <el-form-item label="确认新密码" required>
          <el-input type="password" show-password autocomplete="new-password" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="pwdVisible = false">关闭</el-button>
        <el-button type="primary" disabled>确认修改（后端能力未就绪）</el-button>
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
  border-right: 1px solid var(--fa-border);
  display: flex;
  flex-direction: column;
  overflow: hidden;
}
.console-brand {
  display: flex;
  align-items: center;
  gap: 8px;
  // BUG-002：白底侧边栏配深色品牌标题（原 #fff 在浅色底上不可读）
  color: var(--fa-text);
  font-weight: 600;
  font-size: 15px;
  padding: 16px 18px;
  border-bottom: 1px solid var(--fa-border);
}
.console-menu {
  border-right: none;
  // BUG-002：菜单文字/hover/选中统一走深色令牌（变量已在 index.scss :root 定义）
  --el-menu-text-color: var(--fa-sidebar-text);
  --el-menu-active-color: var(--fa-sidebar-active-text);
  --el-menu-hover-bg-color: var(--fa-sidebar-hover);
  --el-menu-bg-color: var(--fa-sidebar-bg);

  :deep(.el-menu-item.is-active) {
    background: var(--fa-sidebar-active);
    border-radius: 6px;
    font-weight: 600;
  }
  :deep(.el-menu-item:hover),
  :deep(.el-sub-menu__title:hover) {
    background: var(--fa-sidebar-hover);
  }
  // 展开的子菜单（inline）：浅灰底区分层级，文字保持深色；折叠态仅剩图标，
  // 颜色同样取自 --el-menu-text-color（深色），无浅色残留。
  :deep(.el-menu--inline) {
    background: var(--fa-sidebar-inline);

    .el-menu-item {
      background: transparent;
    }
    .el-menu-item:hover {
      background: var(--fa-sidebar-hover);
    }
    .el-menu-item.is-active {
      background: var(--fa-sidebar-active);
    }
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
  // DEF-010：flex 子项默认 min-width:auto 会被宽内容撑破；
  // 置 0 让主区在 1024 宽下收缩，宽表格走 el-table 内部横向滚动
  min-width: 0;
}
</style>