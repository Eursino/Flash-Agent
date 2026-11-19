/** 认证与权限 store：会话恢复（auth/me）、登录/退出、CSRF、401 处理。
 * 用户形状镜像后端 MeOut（扁平：roles 为角色码数组，permissions 为服务端展开）。 */
import { defineStore } from 'pinia'
import { authApi } from '@/api/modules/auth'
import { clearCsrfToken, setCsrfToken, useMock } from '@/api/client'
import type { Permission } from '@/utils/permissions'
import type { AuthMe } from '@/api/types'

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
      } finally {
        this.user = null
        this.permissions = []
        this.expiresAt = null
        clearCsrfToken()
        const { default: router } = await import('@/router')
        await router.push('/login')
      }
    },
    /** axios 拦截器在 401 时调用：清空会话并跳转登录 */
    async handleSessionExpired(): Promise<void> {
      if (!this.isAuthenticated) return
      this.user = null
      this.permissions = []
      clearCsrfToken()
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