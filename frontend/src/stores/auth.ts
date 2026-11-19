/** 认证与权限 store：会话恢复（auth/me）、登录/退出、CSRF、401 处理 */
import { defineStore } from 'pinia'
import { authApi } from '@/api/modules/auth'
import { setCsrfToken, useMock } from '@/api/client'
import type { Permission } from '@/utils/permissions'
import type { ChangePasswordRequest, User } from '@/api/types'

interface AuthState {
  user: User | null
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
    roleLabel: (s) => s.user?.roles.map((r) => r.role).join(', ') ?? '',
  },
  actions: {
    hasPermission(p: Permission): boolean {
      return this.permissions.includes(p)
    },
    hasAny(ps: Permission[]): boolean {
      return ps.some((p) => this.permissions.includes(p))
    },
    /** 会话恢复：刷新页面后通过 auth/me 重建登录态 */
    async fetchMe(): Promise<void> {
      try {
        const me = await authApi.me()
        this.user = me.user
        this.permissions = me.permissions as Permission[]
        setCsrfToken(me.csrf_token ?? null)
      } catch {
        this.user = null
        this.permissions = []
        setCsrfToken(null)
      } finally {
        this.ready = true
      }
    },
    async login(username: string, password: string): Promise<void> {
      const res = await authApi.login({ username, password })
      this.user = res.user
      this.permissions = res.permissions as Permission[]
      this.expiresAt = res.expires_at
      setCsrfToken(res.csrf_token)
      this.ready = true
    },
    async logout(): Promise<void> {
      try {
        await authApi.logout()
      } finally {
        this.user = null
        this.permissions = []
        this.expiresAt = null
        setCsrfToken(null)
        const { default: router } = await import('@/router')
        await router.push('/login')
      }
    },
    async changePassword(body: ChangePasswordRequest): Promise<void> {
      await authApi.changePassword(body)
    },
    /** axios 拦截器在 401 时调用：清空会话并跳转登录 */
    async handleSessionExpired(): Promise<void> {
      if (!this.isAuthenticated) return
      this.user = null
      this.permissions = []
      setCsrfToken(null)
      const { default: router } = await import('@/router')
      if (router.currentRoute.value.path !== '/login') {
        await router.push({ path: '/login', query: { expired: '1' } })
      }
    },
    /** Mock 演示口令提示（仅 Mock 模式；来自环境变量，非硬编码） */
    demoPasswordHint(): string {
      return useMock() ? (import.meta.env.VITE_DEMO_PASSWORD ?? '') : ''
    },
  },
})