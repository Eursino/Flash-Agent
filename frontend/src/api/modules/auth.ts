/** 认证 API（§7.3） */
import { apiGet, apiPost } from '../client'
import type { AuthMe, ChangePasswordRequest, LoginRequest, LoginResult } from '../types'

export const authApi = {
  login: (body: LoginRequest) => apiPost<LoginResult>('/auth/login', body),
  logout: () => apiPost<{ ok: boolean }>('/auth/logout'),
  me: () => apiGet<AuthMe>('/auth/me'),
  changePassword: (body: ChangePasswordRequest) =>
    apiPost<{ ok: boolean }>('/auth/change-password', body),
}