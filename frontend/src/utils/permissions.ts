/**
 * RBAC 权限矩阵与守卫纯逻辑（需求 §3.1、§6.1；UI-17 服务端二次授权）。
 * 前端隐藏按钮 ≠ 服务端授权：本模块只决定 UI 呈现，Mock/真实后端仍会 403。
 */
import type { RoleCode, RuntimeInfo, User, UserRoleBinding } from '@/api/types'

export const PERMISSIONS = [
  'overview:view',
  'runtime:view',
  'runtime:register',
  'runtime:delete',
  'runtime:operate',
  'node:view',
  'node:register',
  'config:view',
  'config:edit',
  'config:validate',
  'config:publish',
  'provider:test',
  'test:run',
  'test:view',
  'operation:view',
  'metrics:view',
  'audit:view',
  'backup:view',
  'backup:create',
  'user:manage',
  'secret:manage',
] as const

export type Permission = (typeof PERMISSIONS)[number]

export const ROLE_LABELS: Record<RoleCode, string> = {
  system_admin: '系统管理员',
  runtime_admin: '运行时管理员',
  config_editor: '配置编辑者',
  tester: '测试人员',
  auditor: '审计员',
  viewer: '观察者',
}

/** 角色 → 权限码（需求 §3.1 逐条映射） */
export const ROLE_PERMISSIONS: Record<RoleCode, readonly Permission[]> = {
  system_admin: PERMISSIONS,
  runtime_admin: [
    'overview:view',
    'runtime:view',
    'runtime:register',
    'runtime:delete',
    'runtime:operate',
    'node:view',
    'node:register',
    'config:view',
    'config:edit',
    'config:validate',
    'config:publish',
    'provider:test',
    'test:run',
    'test:view',
    'operation:view',
    'metrics:view',
  ],
  config_editor: [
    'overview:view',
    'runtime:view',
    'node:view',
    'config:view',
    'config:edit',
    'config:validate',
    'provider:test',
    'operation:view',
    'metrics:view',
  ],
  tester: [
    'overview:view',
    'runtime:view',
    'node:view',
    'config:view',
    'test:run',
    'test:view',
    'operation:view',
    'metrics:view',
  ],
  auditor: [
    'overview:view',
    'runtime:view',
    'node:view',
    'config:view',
    'operation:view',
    'metrics:view',
    'audit:view',
    'backup:view',
  ],
  viewer: [
    'overview:view',
    'runtime:view',
    'node:view',
    'config:view',
    'operation:view',
    'metrics:view',
  ],
}

/** 展开用户全部权限码（与后端 /auth/me 返回一致的算法） */
export function expandPermissions(roles: UserRoleBinding[]): Permission[] {
  const set = new Set<Permission>()
  for (const binding of roles) {
    for (const p of ROLE_PERMISSIONS[binding.role] ?? []) set.add(p)
  }
  return [...set]
}

/** 用户是否拥有某权限（任一角色绑定即可；资源范围另行校验） */
export function hasPermission(user: Pick<User, 'roles'> | null, permission: Permission): boolean {
  if (!user) return false
  return user.roles.some((b) => (ROLE_PERMISSIONS[b.role] ?? []).includes(permission))
}

/** 路由 meta 权限要求：满足其一即可进入 */
export function canAccessRoute(
  user: Pick<User, 'roles'> | null,
  required: readonly Permission[] | undefined,
): boolean {
  if (!required || required.length === 0) return true
  if (!user) return false
  return required.some((p) => hasPermission(user, p))
}

/** 资源范围校验：global 绑定覆盖全部；group/runtime 绑定只覆盖对应资源 */
export function hasRuntimeScope(
  user: Pick<User, 'roles'> | null,
  runtime: Pick<RuntimeInfo, 'id' | 'group_ids'>,
): boolean {
  if (!user) return false
  return user.roles.some((b) => {
    if (b.scope_type === 'global') return true
    if (b.scope_type === 'runtime') return b.scope_id === runtime.id
    return runtime.group_ids.includes(b.scope_id)
  })
}

/** 对某 Runtime 执行写操作的综合判断（权限 + 范围） */
export function canOperateRuntime(
  user: Pick<User, 'roles'> | null,
  runtime: Pick<RuntimeInfo, 'id' | 'group_ids'>,
  permission: Permission,
): boolean {
  return hasPermission(user, permission) && hasRuntimeScope(user, runtime)
}

/** 菜单过滤：返回用户可见的路由权限集合 */
export function filterMenuByPermissions<T extends { meta?: { permissions?: readonly Permission[] } }>(
  user: Pick<User, 'roles'> | null,
  routes: readonly T[],
): T[] {
  return routes.filter((r) => canAccessRoute(user, r.meta?.permissions))
}