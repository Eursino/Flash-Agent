/**
 * RBAC 权限矩阵与守卫纯逻辑（需求 §3.1、§6.1；UI-17 服务端二次授权）。
 * 前端隐藏按钮 ≠ 服务端授权：本模块只决定 UI 呈现，Mock/真实后端仍会 403。
 *
 * 用户形状镜像后端 MeOut：roles 为角色码数组、grants 为作用域绑定、
 * permissions 为服务端展开的权威权限码列表（优先使用）。
 */
import type { AuthMe, RoleCode, RuntimeInfo } from '@/api/types'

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

/** 角色 → 权限码（需求 §3.1 逐条映射；仅作服务端 permissions 缺失时的回退） */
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

/** 由角色码数组展开权限（回退算法；正常路径直接用服务端 permissions） */
export function expandPermissions(roles: readonly RoleCode[]): Permission[] {
  const set = new Set<Permission>()
  for (const role of roles) {
    for (const p of ROLE_PERMISSIONS[role] ?? []) set.add(p)
  }
  return [...set]
}

type PermissionUser = Pick<AuthMe, 'permissions' | 'roles'> | null

/** 用户是否拥有某权限：优先服务端展开的 permissions，回退角色矩阵 */
export function hasPermission(user: PermissionUser, permission: Permission): boolean {
  if (!user) return false
  if (Array.isArray(user.permissions) && user.permissions.length > 0) {
    return user.permissions.includes(permission)
  }
  return expandPermissions(user.roles ?? []).includes(permission)
}

/** 路由 meta 权限要求：满足其一即可进入 */
export function canAccessRoute(
  user: PermissionUser,
  required: readonly Permission[] | undefined,
): boolean {
  if (!required || required.length === 0) return true
  if (!user) return false
  return required.some((p) => hasPermission(user, p))
}

/** 资源范围校验：global 覆盖全部；runtime 绑定匹配 id；
 * runtime_group 绑定无法在客户端解析成员（RuntimeOut 不含 group_ids），交由服务端权威校验。 */
export function hasRuntimeScope(
  user: Pick<AuthMe, 'grants'> | null,
  runtime: Pick<RuntimeInfo, 'id'>,
): boolean {
  if (!user) return false
  const grants = user.grants ?? []
  if (grants.length === 0) return true
  return grants.some((g) => {
    if (g.scope_type === 'global') return true
    if (g.scope_type === 'runtime') return g.scope_id === runtime.id
    return true // runtime_group：服务端校验成员归属
  })
}

/** 对某 Runtime 执行写操作的综合判断（权限 + 范围） */
export function canOperateRuntime(
  user: PermissionUser & Pick<AuthMe, 'grants'>,
  runtime: Pick<RuntimeInfo, 'id'>,
  permission: Permission,
): boolean {
  return hasPermission(user, permission) && hasRuntimeScope(user, runtime)
}

/** 菜单过滤：返回用户可见的路由权限集合 */
export function filterMenuByPermissions<T extends { meta?: { permissions?: readonly Permission[] } }>(
  user: PermissionUser,
  routes: readonly T[],
): T[] {
  return routes.filter((r) => canAccessRoute(user, r.meta?.permissions))
}