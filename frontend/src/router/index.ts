/**
 * 路由与 RBAC 守卫（D-01；需求 §3.1 / §6.5）
 * - 页面全部懒加载
 * - meta.permission 声明页面所需权限码；服务端仍是权威，前端守卫仅做展示层拦截
 */
import { createRouter, createWebHistory, type RouteRecordRaw } from 'vue-router'
import { bindAuthRouter, useAuthStore } from '@/stores/auth'
import type { Permission } from '@/utils/permissions'

declare module 'vue-router' {
  interface RouteMeta {
    /** 页面所需权限码（缺省=登录即可） */
    permission?: Permission
    title?: string
    /** 公开页面（登录/403/404） */
    public?: boolean
  }
}

const routes: RouteRecordRaw[] = [
  {
    path: '/login',
    name: 'login',
    component: () => import('@/views/LoginView.vue'),
    meta: { public: true, title: '登录' },
  },
  {
    path: '/',
    component: () => import('@/layouts/ConsoleLayout.vue'),
    redirect: '/overview',
    children: [
      {
        path: 'overview',
        name: 'overview',
        component: () => import('@/views/OverviewView.vue'),
        meta: { permission: 'runtimes:read', title: '工作台概览' },
      },
      {
        path: 'runtimes',
        name: 'runtimes',
        component: () => import('@/views/RuntimeListView.vue'),
        meta: { permission: 'runtimes:read', title: 'Runtime 列表' },
      },
      {
        path: 'runtimes/register',
        name: 'runtime-register',
        component: () => import('@/views/RuntimeRegisterView.vue'),
        meta: { permission: 'runtimes:write', title: 'Runtime 注册向导' },
      },
      {
        path: 'runtimes/:id',
        name: 'runtime-detail',
        component: () => import('@/views/RuntimeDetailView.vue'),
        meta: { permission: 'runtimes:read', title: 'Runtime 详情' },
      },
      {
        path: 'runtimes/:id/provision',
        name: 'runtime-provision',
        component: () => import('@/views/RuntimeProvisionView.vue'),
        meta: { permission: 'runtimes:write', title: '供给容器（provision）' },
      },
      {
        path: 'runtime-groups',
        name: 'runtime-groups',
        component: () => import('@/views/RuntimeGroupsView.vue'),
        meta: { permission: 'runtimes:read', title: 'Runtime 分组' },
      },
      {
        path: 'nodes',
        name: 'nodes',
        component: () => import('@/views/NodeListView.vue'),
        meta: { permission: 'nodes:read', title: 'Node / Supervisor' },
      },
      {
        path: 'providers',
        name: 'providers',
        component: () => import('@/views/ProviderView.vue'),
        meta: { permission: 'configs:read', title: '模型 Provider' },
      },
      {
        path: 'profiles',
        name: 'profiles',
        component: () => import('@/views/ProfileEditorView.vue'),
        meta: { permission: 'configs:read', title: 'Profile / SOUL / Skill' },
      },
      {
        // [v1.1][W2-5] 技能库独立管理（SKILL-005）；权限口径 profiles:read/write
        path: 'skills',
        name: 'skills',
        component: () => import('@/views/SkillsView.vue'),
        meta: { permission: 'profiles:read', title: '技能库' },
      },
      {
        path: 'skills/:id',
        name: 'skill-detail',
        component: () => import('@/views/SkillDetailView.vue'),
        meta: { permission: 'profiles:read', title: '技能详情' },
      },
      {
        path: 'mcp',
        name: 'mcp',
        component: () => import('@/views/McpView.vue'),
        meta: { permission: 'configs:read', title: 'MCP 管理' },
      },
      {
        path: 'channels',
        name: 'channels',
        component: () => import('@/views/ChannelView.vue'),
        meta: { permission: 'configs:read', title: '企微 Channel' },
      },
      {
        // DEF-015 / WC-006：通道写审批独立入口（列表 channels:read；
        // 决策 channels:write 全局范围在视图内降级，服务端仍是权威）
        path: 'channels/:id/approvals',
        name: 'channel-approvals',
        component: () => import('@/views/ChannelApprovalsView.vue'),
        meta: { permission: 'channels:read', title: '写操作审批' },
      },
      {
        path: 'memory-session',
        name: 'memory-session',
        component: () => import('@/views/MemorySessionView.vue'),
        meta: { permission: 'configs:read', title: 'Session / Memory' },
      },
      {
        path: 'runner-policy',
        name: 'runner-policy',
        component: () => import('@/views/RunnerPolicyView.vue'),
        meta: { permission: 'configs:read', title: 'Flash Runner 策略' },
      },
      {
        path: 'config-publish',
        name: 'config-publish',
        component: () => import('@/views/ConfigPublishView.vue'),
        meta: { permission: 'configs:read', title: '配置发布中心' },
      },
      {
        path: 'tests',
        name: 'tests',
        component: () => import('@/views/TestCenterView.vue'),
        meta: { permission: 'tests:read', title: 'Agent 测试中心' },
      },
      {
        path: 'operations',
        name: 'operations',
        component: () => import('@/views/OperationsView.vue'),
        meta: { permission: 'runtimes:read', title: '运维操作中心' },
      },
      {
        path: 'metrics-logs',
        name: 'metrics-logs',
        component: () => import('@/views/MetricsLogsView.vue'),
        meta: { permission: 'metrics:read', title: '指标与日志' },
      },
      {
        path: 'users',
        name: 'users',
        component: () => import('@/views/UsersView.vue'),
        meta: { permission: 'users:read', title: '用户与角色' },
      },
      {
        path: 'secrets',
        name: 'secrets',
        component: () => import('@/views/SecretsView.vue'),
        meta: { permission: 'secrets:read', title: '密钥管理' },
      },
      {
        path: 'audit-backup',
        name: 'audit-backup',
        component: () => import('@/views/AuditBackupView.vue'),
        meta: { permission: 'audit:read', title: '审计与备份' },
      },
      {
        // SEC-007：高风险操作审批工作台（四眼原则；列表需 audit:read）
        path: 'confirmations',
        name: 'confirmations',
        component: () => import('@/views/ApprovalWorkbenchView.vue'),
        meta: { permission: 'audit:read', title: '高风险审批工作台' },
      },
    ],
  },
  {
    path: '/403',
    name: 'forbidden',
    component: () => import('@/views/ForbiddenView.vue'),
    meta: { public: true, title: '权限不足' },
  },
  {
    path: '/:pathMatch(.*)*',
    name: 'not-found',
    component: () => import('@/views/NotFoundView.vue'),
    meta: { public: true, title: '页面不存在' },
  },
]

const router = createRouter({
  history: createWebHistory(),
  routes,
})

// N-m5：向 auth store 注入路由适配器（替代其内部对 router 的动态 import）
bindAuthRouter({
  push: (to) => router.push(to),
  currentPath: () => router.currentRoute.value.path,
})

router.beforeEach(async (to) => {
  if (to.meta.public) return true
  const auth = useAuthStore()
  if (!auth.ready) await auth.fetchMe()
  if (!auth.isAuthenticated) {
    return { path: '/login', query: { redirect: to.fullPath } }
  }
  if (to.meta.permission && !auth.hasPermission(to.meta.permission)) {
    return { path: '/403', query: { from: to.fullPath } }
  }
  return true
})

router.afterEach((to) => {
  document.title = to.meta.title ? `${to.meta.title} · FlashAgent Console` : 'FlashAgent Console'
})

export default router