/** 认证与权限 store：会话恢复（auth/me）、登录/退出、CSRF、401 处理。
 * 用户形状镜像后端 MeOut（扁平：roles 为角色码数组，permissions 为服务端展开）。 */
import { defineStore } from 'pinia'
import { authApi } from '@/api/modules/auth'
import { clearCsrfToken, setCsrfToken, setSessionExpiredHandler, useMock } from '@/api/client'
import type { Permission } from '@/utils/permissions'
import type { AuthMe } from '@/api/types'

/**
 * N-m5：路由适配器由 router/index.ts 注入（替代 stores → router 的动态 import）。
 * 配合 client.ts 的 setSessionExpiredHandler 回调注入，
 * 解除 client → stores → router 的动态导入三角（rollup 循环警告归零）。
 */
interface AuthRouterAdapter {
  push(to: { path: string; query?: Record<string, string> }): Promise<unknown>
  currentPath(): string
}
let routerAdapter: AuthRouterAdapter | null = null
export function bindAuthRouter(adapter: AuthRouterAdapter): void {
  routerAdapter = adapter
}

interface AuthState {
  user: AuthMe | null
  permissions: Permission[]
  ready: boolean
  expiresAt: string | null
}

export const useAuthStore = defineStore('auth', {
  state: (): AuthState => ({
    user: null,
    permissions: [],
    ready: false,
    expiresAt: null,
  }),
  getters: {
    isAuthenticated: (s) => s.user !== null,
    displayName: (s) => s.user?.display_name ?? '',
    roleLabel: (s) => (s.user?.roles ?? []).join(', '),
  },
  actions: {
    hasPermission(p: Permission): boolean {
      return this.permissions.includes(p)
    },
    hasAny(ps: Permission[]): boolean {
      return ps.some((p) => this.permissions.includes(p))
    },
    /** 角色判定（MINOR：force purge 仅 system_admin 前置隐藏；镜像后端角色码数组） */
    hasRole(role: string): boolean {
      return (this.user?.roles ?? []).includes(role)
    },
    /** 会话恢复：刷新页面后通过 auth/me 重建登录态。
     * CSRF token 经 fa_csrf Cookie 持久化（client.getCsrfToken 自动读取），无需 me 下发。 */
    async fetchMe(): Promise<void> {
      try {
        const me = await authApi.me()
        this.user = me
        this.permissions = (me.permissions ?? []) as Permission[]
      } catch {
        this.user = null
        this.permissions = []
      } finally {
        this.ready = true
      }
    },
    async login(username: string, password: string): Promise<void> {
      const res = await authApi.login({ username, password })
      this.user = res.user
      this.permissions = (res.user.permissions ?? []) as Permission[]
      this.expiresAt = res.expires_at
      setCsrfToken(res.csrf_token)
      this.ready = true
    },
    async logout(): Promise<void> {
      try {
        await authApi.logout()
      } catch {
        // 退出接口失败也清理本地态
      }
      this.user = null
      this.permissions = []
      this.expiresAt = null
      clearCsrfToken()
      // N-m5：经注入的路由适配器跳转（无动态 import）
      await routerAdapter?.push({ path: '/login' })
    },
    /** 401 会话过期：清理本地态并跳转登录（携带 expired 提示） */
    async handleSessionExpired(): Promise<void> {
      if (!this.isAuthenticated) return
      this.user = null
      this.permissions = []
      this.expiresAt = null
      clearCsrfToken()
      // N-m5：经注入的路由适配器跳转（无动态 import）
      if (routerAdapter && routerAdapter.currentPath() !== '/login') {
        await routerAdapter.push({ path: '/login', query: { expired: '1' } })
      }
    },
    /** Mock 演示口令提示（仅 Mock 模式；来自环境变量，非硬编码） */
    demoPasswordHint(): string {
      return useMock() ? (import.meta.env.VITE_DEMO_PASSWORD ?? '') : ''
    },
  },
})

// N-m5：注册 401 会话过期处理器（client 回调注入）。
// 延迟到调用时才取 store，确保此时 pinia 已激活；模块被 import 即完成注册。
setSessionExpiredHandler(() => {
  void useAuthStore().handleSessionExpired()
})