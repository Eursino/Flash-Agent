/** 认证 API（§7.3）—— 镜像后端 /auth/login、/auth/logout、/auth/me。
 * login → LoginOut{user:MeOut, csrf_token, expires_at}；me → MeOut（扁平）。 */
import { apiGet, apiPost } from '../client'
import type { AuthMe, LoginRequest, LoginResult } from '../types'

export const authApi = {
  login: (body: LoginRequest) => apiPost<LoginResult>('/auth/login', body),
  logout: () => apiPost<{ ok: boolean }>('/auth/logout'),
  me: () => apiGet<AuthMe>('/auth/me'),
}