/** 用户与角色管理 API（§7.3；仅 system_admin） */
import { apiGet, apiPatch, apiPost } from '../client'
import type { CreateUserRequest, Page, PageQuery, PatchUserRequest, User, UserStatus } from '../types'

export const usersApi = {
  list: (query: PageQuery & { keyword?: string; status?: UserStatus } = {}) =>
    apiGet<Page<User>>('/users', { ...query }),
  create: (body: CreateUserRequest) => apiPost<User>('/users', body),
  update: (id: string, body: PatchUserRequest) => apiPatch<User>(`/users/${id}`, body),
}