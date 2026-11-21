/**
 * RBAC 权限矩阵与守卫纯逻辑（需求 §3.1、§6.1；UI-17 服务端二次授权）。
 * 前端隐藏按钮 ≠ 服务端授权：本模块只决定 UI 呈现，Mock/真实后端仍会 403。
 *
 * 权限码与角色矩阵逐条镜像后端 shared/protocols/roles.py（Permission 枚举 +
 * ROLE_PERMISSIONS），不再使用前端自造的 runtimes:read/runtimes:read 等码。
 * 用户形状镜像后端 MeOut：roles 为角色码数组、grants 为作用域绑定、
 * permissions 为服务端展开的权威权限码列表（优先使用）。
 */
import type { AuthMe, Grant, RoleCode, RuntimeInfo } from '@/api/types'

/** 后端 Permission 枚举全集（26 项） */
export const PERMISSIONS = [
  'users:read',
  'users:write',
  'nodes:read',
  'nodes:write',
  'runtimes:read',
  'runtimes:write',
  'runtimes:operate',
  'configs:read',
  'configs:write',
  'configs:publish',
  'tests:read',
  'tests:write',
  'metrics:read',
  'audit:read',
  'backups:read',
  'backups:write',
  'secrets:read',
  'secrets:write',
  'providers:read',
  'providers:write',
  'profiles:read',
  'profiles:write',
  'mcp:read',
  'mcp:write',
  'channels:read',
  'channels:write',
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

/** 后端 _READ_ONLY 集合 */
const READ_ONLY: readonly Permission[] = [
  'nodes:read',
  'runtimes:read',
  'configs:read',
  'tests:read',
  'metrics:read',
  'providers:read',
  'profiles:read',
  'mcp:read',
  'channels:read',
]

/** 是否具备指定权限的**全局范围**授权（镜像后端 Principal.require_global /
 * has_global_permission：grant 必须 scope_type=global 且其角色含该权限）。
 * grants 为空视为全量授权（与 hasRuntimeScope 同约定）。
 * 写审批 approve 等全局能力用此判定，而非仅看角色权限码。 */
export function hasGlobalPermission(
  grants: readonly Grant[],
  permission: Permission,
): boolean {
  if (grants.length === 0) return true
  return grants.some((g) => {
    if (g.scope_type !== 'global') return false
    // GrantOut.role 契约为 string；仅已知角色码参与判定（与 hasPermission 回退同约定）
    if (!(g.role in ROLE_PERMISSIONS)) return false
    return ROLE_PERMISSIONS[g.role as RoleCode].includes(permission)
  })
}

/** 角色 → 权限码：逐条镜像后端 ROLE_PERMISSIONS（仅作服务端 permissions 缺失时的回退） */
export const ROLE_PERMISSIONS: Record<RoleCode, readonly Permission[]> = {
  system_admin: PERMISSIONS,
  runtime_admin: [
    'nodes:read',
    'nodes:write',
    'runtimes:read',
    'runtimes:write',
    'runtimes:operate',
    'configs:read',
    'configs:write',
    'configs:publish',
    'tests:read',
    'tests:write',
    'metrics:read',
    'audit:read',
    'providers:read',
    'profiles:read',
    'mcp:read',
    'channels:read',
  ],
  // 配置编辑者：只读全集 + 配置写 + 测试写（不能发布/重建容器/管密钥）
  config_editor: [...READ_ONLY, 'configs:write', 'tests:write'],
  tester: [
    'runtimes:read',
    'configs:read',
    'tests:read',
    'tests:write',
    'metrics:read',
    'providers:read',
    'profiles:read',
    'mcp:read',
  ],
  auditor: [...READ_ONLY, 'audit:read', 'backups:read'],
  // 观察者：只读全集去掉 configs:read（后端 VIEWER 矩阵）
  viewer: READ_ONLY.filter((p) => p !== 'configs:read'),
}

/** 由角色码数组展开权限（回退算法；正常路径直接用服务端 permissions） */
export function expandPermissions(roles: readonly RoleCode[]): Permission[] {
  const set = new Set<Permission>()
  for (const role of roles) {
    for (const p of ROLE_PERMISSIONS[role] ?? []) set.add(p)
  }
  return [...set]
}

/** 权限判定所需的最小用户形状：permissions（服务端展开，优先）+ roles（回退）。
 * 兼容 MeOut 与 MockUser（后者无 permissions 字段，走角色矩阵回退）。 */
type PermissionUser = { permissions?: readonly string[]; roles?: readonly string[] } | null

/** 用户是否拥有某权限：优先服务端展开的 permissions，回退角色矩阵 */
export function hasPermission(user: PermissionUser, permission: Permission): boolean {
  if (!user) return false
  if (Array.isArray(user.permissions) && user.permissions.length > 0) {
    return user.permissions.includes(permission)
  }
  // roles 契约为 string[]；仅保留已知角色码后回退展开（未知角色忽略）
  const roles = (user.roles ?? []).filter((r): r is RoleCode => r in ROLE_PERMISSIONS)
  return expandPermissions(roles).includes(permission)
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

/** 菜单过滤：与 RouteMeta.permission（单数，router/index.ts）声明一致（MINOR-1），
 * 避免复数 meta.permissions 误用致菜单泄露。 */
export function filterMenuByPermissions<T extends { meta?: { permission?: Permission } }>(
  user: PermissionUser,
  routes: readonly T[],
): T[] {
  return routes.filter((r) =>
    canAccessRoute(user, r.meta?.permission ? [r.meta.permission] : undefined),
  )
}