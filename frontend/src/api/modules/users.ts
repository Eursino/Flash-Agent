/** 用户与角色管理 API（§7.3；仅 system_admin）—— 负载镜像 UserCreate/UserPatch（B-07） */
import { apiList, apiPatch, apiPost } from '../client'
import type { CreateUserRequest, PageQuery, PatchUserRequest, User, UserStatus } from '../types'

export const usersApi = {
  /** GET /users 仅支持 page/page_size；keyword/status 为前端内存过滤（M-04） */
  list: (query: PageQuery & { keyword?: string; status?: UserStatus } = {}) => {
    const { page, page_size } = query
    return apiList<User>('/users', { page, page_size })
  },
  create: (body: CreateUserRequest) => apiPost<User>('/users', body),
  update: (id: string, body: PatchUserRequest) => apiPatch<User>(`/users/${id}`, body),
}