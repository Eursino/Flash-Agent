/**
 * RBAC 权限矩阵单测（需求 §3.1 六角色、§6.1 菜单权限、UI-17 资源范围）。
 * 契约对齐（B-02）：用户形状镜像 MeOut —— roles 为扁平角色码 string[]，
 * grants 为 GrantOut[]（作用域绑定），permissions 为服务端展开的权威权限码（优先）。
 * 角色矩阵逐条镜像后端 shared/protocols/roles.py（utils/permissions.ts）。
 */
import { describe, expect, it } from 'vitest'
import type { AuthMe, Grant, RoleCode } from '@/api/types'
import {
  PERMISSIONS,
  ROLE_LABELS,
  ROLE_PERMISSIONS,
  canAccessRoute,
  canOperateRuntime,
  expandPermissions,
  filterMenuByPermissions,
  hasPermission,
  hasRuntimeScope,
} from '@/utils/permissions'

const ALL_ROLES: RoleCode[] = [
  'system_admin',
  'runtime_admin',
  'config_editor',
  'tester',
  'auditor',
  'viewer',
]

function grant(role: RoleCode, scope_type: Grant['scope_type'] = 'global', scope_id = ''): Grant {
  return { role, scope_type, scope_id }
}

/** 仅角色码（无服务端 permissions）→ 走角色矩阵回退 */
function userWith(...roles: RoleCode[]): Pick<AuthMe, 'roles' | 'grants'> {
  return { roles, grants: roles.map((r) => grant(r)) }
}

/** 带作用域绑定的用户（范围校验用） */
function userWithGrants(...grants: Grant[]): Pick<AuthMe, 'roles' | 'grants'> {
  return { roles: grants.map((g) => g.role as RoleCode), grants }
}

describe('角色权限矩阵（§3.1，镜像后端 roles.py）', () => {
  it('六个角色均有中文标签与权限定义', () => {
    for (const role of ALL_ROLES) {
      expect(ROLE_LABELS[role]).toBeTruthy()
      expect(ROLE_PERMISSIONS[role].length).toBeGreaterThan(0)
    }
  })

  it('system_admin 拥有全部权限码', () => {
    expect([...ROLE_PERMISSIONS.system_admin].sort()).toEqual([...PERMISSIONS].sort())
  })

  it('viewer 只有只读权限（:read），无任何写权限，且无 configs:read（后端 VIEWER 矩阵）', () => {
    const viewer = ROLE_PERMISSIONS.viewer
    for (const p of viewer) expect(p.endsWith(':read')).toBe(true)
    expect(viewer).not.toContain('configs:read')
    expect(viewer).not.toContain('configs:write')
    expect(viewer).not.toContain('runtimes:operate')
    expect(viewer).not.toContain('users:read')
  })

  it('auditor 可看审计/备份但不能管理用户或密钥', () => {
    expect(ROLE_PERMISSIONS.auditor).toContain('audit:read')
    expect(ROLE_PERMISSIONS.auditor).toContain('backups:read')
    expect(ROLE_PERMISSIONS.auditor).not.toContain('users:read')
    expect(ROLE_PERMISSIONS.auditor).not.toContain('secrets:read')
    expect(ROLE_PERMISSIONS.auditor).not.toContain('configs:write')
  })

  it('tester 可执行测试但不能发布配置', () => {
    expect(ROLE_PERMISSIONS.tester).toContain('tests:write')
    expect(ROLE_PERMISSIONS.tester).toContain('tests:read')
    expect(ROLE_PERMISSIONS.tester).not.toContain('configs:publish')
  })

  it('config_editor 可编辑/校验但不能发布（发布需 runtime_admin 以上）', () => {
    expect(ROLE_PERMISSIONS.config_editor).toContain('configs:write')
    expect(ROLE_PERMISSIONS.config_editor).not.toContain('configs:publish')
    expect(ROLE_PERMISSIONS.config_editor).not.toContain('secrets:read')
  })

  it('runtime_admin 可注册/操作 Runtime 与发布配置，但不管用户/密钥', () => {
    expect(ROLE_PERMISSIONS.runtime_admin).toContain('runtimes:write')
    expect(ROLE_PERMISSIONS.runtime_admin).toContain('runtimes:operate')
    expect(ROLE_PERMISSIONS.runtime_admin).toContain('configs:publish')
    expect(ROLE_PERMISSIONS.runtime_admin).toContain('audit:read')
    expect(ROLE_PERMISSIONS.runtime_admin).not.toContain('users:read')
    expect(ROLE_PERMISSIONS.runtime_admin).not.toContain('secrets:read')
  })
})

describe('expandPermissions / hasPermission（扁平角色码，B-02）', () => {
  it('多角色取并集且去重', () => {
    const perms = expandPermissions(['viewer', 'tester'])
    expect(perms).toContain('tests:write')
    expect(perms).toContain('runtimes:read')
    expect(new Set(perms).size).toBe(perms.length)
  })

  it('空角色列表 → 无权限', () => {
    expect(expandPermissions([])).toEqual([])
    expect(hasPermission(userWith(), 'runtimes:read')).toBe(false)
  })

  it('null 用户一律拒绝', () => {
    expect(hasPermission(null, 'runtimes:read')).toBe(false)
    expect(canAccessRoute(null, ['runtimes:read'])).toBe(false)
    expect(hasRuntimeScope(null, { id: 'r1' })).toBe(false)
  })

  it('任一角色命中即拥有权限', () => {
    const u = userWith('viewer', 'auditor')
    expect(hasPermission(u, 'audit:read')).toBe(true)
    expect(hasPermission(u, 'users:read')).toBe(false)
  })

  it('服务端 permissions 优先于角色矩阵回退', () => {
    const u = { roles: ['viewer'], permissions: ['users:read'] }
    expect(hasPermission(u, 'users:read')).toBe(true)
    expect(hasPermission(u, 'runtimes:read')).toBe(false) // 服务端未授予即拒绝
  })

  it('未知角色码忽略（不崩溃）', () => {
    expect(hasPermission({ roles: ['not_a_role'] }, 'runtimes:read')).toBe(false)
  })
})

describe('canAccessRoute（路由 meta 权限）', () => {
  it('无权限要求的路由登录即可访问', () => {
    expect(canAccessRoute(userWith('viewer'), undefined)).toBe(true)
    expect(canAccessRoute(userWith('viewer'), [])).toBe(true)
  })

  it('满足其一即可进入', () => {
    const u = userWith('tester')
    expect(canAccessRoute(u, ['tests:read', 'users:read'])).toBe(true)
    expect(canAccessRoute(u, ['users:read', 'secrets:read'])).toBe(false)
  })
})

describe('资源范围校验（grants：global / runtime / runtime_group）', () => {
  const runtime = { id: 'rt-1' }

  it('无 grants（全局用户）覆盖所有 Runtime', () => {
    expect(hasRuntimeScope(userWith('runtime_admin'), runtime)).toBe(true)
  })

  it('global 绑定覆盖所有 Runtime', () => {
    expect(hasRuntimeScope(userWithGrants(grant('runtime_admin', 'global')), runtime)).toBe(true)
  })

  it('runtime 绑定仅覆盖对应 Runtime', () => {
    const u = userWithGrants(grant('runtime_admin', 'runtime', 'rt-1'))
    expect(hasRuntimeScope(u, runtime)).toBe(true)
    expect(hasRuntimeScope(u, { id: 'rt-2' })).toBe(false)
  })

  it('runtime_group 绑定交由服务端权威校验（RuntimeOut 不含 group_ids，客户端放行）', () => {
    const u = userWithGrants(grant('config_editor', 'runtime_group', 'g-b'))
    expect(hasRuntimeScope(u, runtime)).toBe(true)
  })

  it('canOperateRuntime = 权限 ∧ 范围', () => {
    const scoped = userWithGrants(grant('runtime_admin', 'runtime', 'rt-1'))
    expect(canOperateRuntime(scoped, runtime, 'runtimes:operate')).toBe(true)
    expect(canOperateRuntime(scoped, { id: 'rt-9' }, 'runtimes:operate')).toBe(false)
    // 有范围但无权限（viewer 绑定到 Runtime）
    const readOnly = userWithGrants(grant('viewer', 'runtime', 'rt-1'))
    expect(canOperateRuntime(readOnly, runtime, 'runtimes:operate')).toBe(false)
    expect(canOperateRuntime(readOnly, runtime, 'runtimes:read')).toBe(true)
  })
})

describe('filterMenuByPermissions（菜单过滤）', () => {
  const routes = [
    { name: 'overview', meta: { permissions: ['runtimes:read'] as const } },
    { name: 'users', meta: { permissions: ['users:read'] as const } },
    { name: 'secrets', meta: { permissions: ['secrets:read'] as const } },
    { name: 'public-page' },
  ]

  it('system_admin 看到全部菜单', () => {
    const u = userWith('system_admin')
    expect(filterMenuByPermissions(u, routes).map((r) => r.name)).toEqual([
      'overview',
      'users',
      'secrets',
      'public-page',
    ])
  })

  it('auditor 看不到用户/密钥管理菜单', () => {
    const u = userWith('auditor')
    expect(filterMenuByPermissions(u, routes).map((r) => r.name)).toEqual(['overview', 'public-page'])
  })

  it('未登录只剩公开菜单', () => {
    expect(filterMenuByPermissions(null, routes).map((r) => r.name)).toEqual(['public-page'])
  })
})