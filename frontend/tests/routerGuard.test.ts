// @vitest-environment jsdom
/**
 * 路由守卫集成单测（D-01：RBAC 守卫 + 菜单权限 + 懒加载）。
 * 使用真实 router + pinia，仅 mock authApi（不触网）。
 */
import { setActivePinia, createPinia } from 'pinia'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { RoleCode, User, UserRoleBinding } from '@/api/types'
import { expandPermissions } from '@/utils/permissions'

vi.mock('@/api/modules/auth', () => ({
  authApi: {
    me: vi.fn(),
    login: vi.fn(),
    logout: vi.fn(),
    changePassword: vi.fn(),
  },
}))

import router from '@/router'
import { useAuthStore } from '@/stores/auth'
import { authApi } from '@/api/modules/auth'

function binding(role: RoleCode): UserRoleBinding {
  return { role, scope_type: 'global', scope_id: '' }
}

function makeUser(roles: UserRoleBinding[]): User {
  return {
    id: 'u-test',
    username: 'test-user',
    display_name: '测试用户',
    status: 'active',
    roles,
    last_login_at: null,
    created_at: '2026-01-01T00:00:00Z',
    updated_at: '2026-01-01T00:00:00Z',
  }
}

/** 直接注入登录态（权限按后端同款算法展开） */
function loginAs(...roles: RoleCode[]): void {
  const auth = useAuthStore()
  const bindings = roles.map(binding)
  auth.user = makeUser(bindings)
  auth.permissions = expandPermissions(bindings)
  auth.ready = true
}

beforeEach(async () => {
  setActivePinia(createPinia())
  vi.mocked(authApi.me).mockReset()
  await router.push('/login')
})

describe('公开路由', () => {
  it('未登录可访问 /login、/403、任意 404 路径', async () => {
    await router.push('/login')
    expect(router.currentRoute.value.name).toBe('login')
    await router.push('/403')
    expect(router.currentRoute.value.name).toBe('forbidden')
    await router.push('/no-such-page')
    expect(router.currentRoute.value.name).toBe('not-found')
  })
})

describe('未登录重定向', () => {
  it('访问受保护页面 → /login 并携带 redirect', async () => {
    const auth = useAuthStore()
    auth.ready = true // 已尝试恢复会话但未登录
    await router.push('/runtimes')
    expect(router.currentRoute.value.path).toBe('/login')
    expect(router.currentRoute.value.query.redirect).toBe('/runtimes')
  })

  it('会话恢复：ready=false 时守卫调用 auth/me 重建登录态', async () => {
    const user = makeUser([binding('viewer')])
    vi.mocked(authApi.me).mockResolvedValue({
      user,
      permissions: expandPermissions(user.roles),
      csrf_token: 'csrf-test',
    })
    await router.push('/overview')
    expect(authApi.me).toHaveBeenCalledTimes(1)
    expect(router.currentRoute.value.name).toBe('overview')
    expect(useAuthStore().isAuthenticated).toBe(true)
  })

  it('auth/me 失败 → 视为未登录并跳登录页', async () => {
    vi.mocked(authApi.me).mockRejectedValue(new Error('401'))
    await router.push('/overview')
    expect(router.currentRoute.value.path).toBe('/login')
  })
})

describe('RBAC 权限拦截（六角色）', () => {
  it('system_admin 可进入用户/密钥/审计管理页', async () => {
    loginAs('system_admin')
    for (const path of ['/users', '/secrets', '/audit-backup']) {
      await router.push(path)
      expect(router.currentRoute.value.path).toBe(path)
    }
  })

  it('viewer 访问用户管理 → /403 并携带 from', async () => {
    loginAs('viewer')
    await router.push('/users')
    expect(router.currentRoute.value.path).toBe('/403')
    expect(router.currentRoute.value.query.from).toBe('/users')
  })

  it('auditor 可看审计备份，但不能进密钥管理', async () => {
    loginAs('auditor')
    await router.push('/audit-backup')
    expect(router.currentRoute.value.name).toBe('audit-backup')
    await router.push('/secrets')
    expect(router.currentRoute.value.path).toBe('/403')
  })

  it('tester 可进测试中心，不能注册 Runtime', async () => {
    loginAs('tester')
    await router.push('/tests')
    expect(router.currentRoute.value.name).toBe('tests')
    await router.push('/runtimes/register')
    expect(router.currentRoute.value.path).toBe('/403')
  })

  it('runtime_admin 可注册 Runtime', async () => {
    loginAs('runtime_admin')
    await router.push('/runtimes/register')
    expect(router.currentRoute.value.name).toBe('runtime-register')
  })

  it('config_editor 可进配置页但不能进用户管理', async () => {
    loginAs('config_editor')
    await router.push('/providers')
    expect(router.currentRoute.value.name).toBe('providers')
    await router.push('/users')
    expect(router.currentRoute.value.path).toBe('/403')
  })

  it('viewer 可看概览/Runtime/指标（只读页全放行）', async () => {
    loginAs('viewer')
    for (const path of ['/overview', '/runtimes', '/nodes', '/metrics-logs', '/operations']) {
      await router.push(path)
      expect(router.currentRoute.value.path).toBe(path)
    }
  })
})

describe('路由工程约束（§6.5）', () => {
  it('全部页面组件懒加载（component 为函数）', () => {
    for (const record of router.options.routes) {
      if (record.component) expect(typeof record.component).toBe('function')
      for (const child of record.children ?? []) {
        expect(typeof child.component).toBe('function')
      }
    }
  })

  it('18 个业务页面路由全部注册', () => {
    const names = router.getRoutes().map((r) => r.name)
    const required = [
      'login', 'overview', 'runtimes', 'runtime-register', 'runtime-detail',
      'runtime-groups', 'nodes', 'providers', 'profiles', 'mcp', 'channels',
      'memory-session', 'runner-policy', 'config-publish', 'tests',
      'operations', 'metrics-logs', 'users', 'secrets', 'audit-backup',
      'forbidden', 'not-found',
    ]
    for (const name of required) expect(names).toContain(name)
  })

  it('导航后更新 document.title', async () => {
    loginAs('system_admin')
    await router.push('/overview')
    expect(document.title).toContain('工作台概览')
    expect(document.title).toContain('FlashAgent Console')
  })
})