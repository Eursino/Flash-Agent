/**
 * RBAC 权限矩阵单测（需求 §3.1 六角色、§6.1 菜单权限、UI-17 资源范围）。
 */
import { describe, expect, it } from 'vitest'
import type { RoleCode, User, UserRoleBinding } from '@/api/types'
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

function binding(role: RoleCode, scope_type: UserRoleBinding['scope_type'] = 'global', scope_id = ''): UserRoleBinding {
  return { role, scope_type, scope_id }
}

function userWith(...roles: UserRoleBinding[]): Pick<User, 'roles'> {
  return { roles }
}

describe('角色权限矩阵（§3.1）', () => {
  it('六个角色均有中文标签与权限定义', () => {
    for (const role of ALL_ROLES) {
      expect(ROLE_LABELS[role]).toBeTruthy()
      expect(ROLE_PERMISSIONS[role].length).toBeGreaterThan(0)
    }
  })

  it('system_admin 拥有全部权限码', () => {
    expect([...ROLE_PERMISSIONS.system_admin].sort()).toEqual([...PERMISSIONS].sort())
  })

  it('viewer 只有只读权限，无任何写权限', () => {
    const viewer = ROLE_PERMISSIONS.viewer
    for (const p of viewer) expect(p.endsWith(':view')).toBe(true)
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
    expect(ROLE_PERMISSIONS.config_editor).toContain('configs:write')
    expect(ROLE_PERMISSIONS.config_editor).not.toContain('configs:publish')
  })

  it('runtime_admin 可注册/操作 Runtime 与发布配置，但不管用户/密钥/审计', () => {
    expect(ROLE_PERMISSIONS.runtime_admin).toContain('runtimes:write')
    expect(ROLE_PERMISSIONS.runtime_admin).toContain('runtimes:operate')
    expect(ROLE_PERMISSIONS.runtime_admin).toContain('configs:publish')
    expect(ROLE_PERMISSIONS.runtime_admin).not.toContain('users:read')
    expect(ROLE_PERMISSIONS.runtime_admin).not.toContain('secrets:read')
    expect(ROLE_PERMISSIONS.runtime_admin).not.toContain('audit:read')
  })
})

describe('expandPermissions / hasPermission', () => {
  it('多角色绑定取并集且去重', () => {
    const perms = expandPermissions([binding('viewer'), binding('tester')])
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
    expect(hasRuntimeScope(null, { id: 'r1', group_ids: [] })).toBe(false)
  })

  it('任一角色绑定命中即拥有权限', () => {
    const u = userWith(binding('viewer'), binding('auditor'))
    expect(hasPermission(u, 'audit:read')).toBe(true)
    expect(hasPermission(u, 'users:read')).toBe(false)
  })
})

describe('canAccessRoute（路由 meta 权限）', () => {
  it('无权限要求的路由登录即可访问', () => {
    expect(canAccessRoute(userWith(binding('viewer')), undefined)).toBe(true)
    expect(canAccessRoute(userWith(binding('viewer')), [])).toBe(true)
  })

  it('满足其一即可进入', () => {
    const u = userWith(binding('tester'))
    expect(canAccessRoute(u, ['tests:read', 'users:read'])).toBe(true)
    expect(canAccessRoute(u, ['users:read', 'secrets:read'])).toBe(false)
  })
})

describe('资源范围校验（global / runtime_group / runtime）', () => {
  const runtime = { id: 'rt-1', group_ids: ['g-a', 'g-b'] }

  it('global 绑定覆盖所有 Runtime', () => {
    expect(hasRuntimeScope(userWith(binding('runtime_admin', 'global')), runtime)).toBe(true)
  })

  it('runtime 绑定仅覆盖对应 Runtime', () => {
    const u = userWith(binding('runtime_admin', 'runtime', 'rt-1'))
    expect(hasRuntimeScope(u, runtime)).toBe(true)
    expect(hasRuntimeScope(u, { id: 'rt-2', group_ids: ['g-a'] })).toBe(false)
  })

  it('runtime_group 绑定仅覆盖组内 Runtime', () => {
    const u = userWith(binding('config_editor', 'runtime_group', 'g-b'))
    expect(hasRuntimeScope(u, runtime)).toBe(true)
    expect(hasRuntimeScope(u, { id: 'rt-3', group_ids: ['g-x'] })).toBe(false)
  })

  it('canOperateRuntime = 权限 ∧ 范围', () => {
    const scoped = userWith(binding('runtime_admin', 'runtime_group', 'g-a'))
    expect(canOperateRuntime(scoped, runtime, 'runtimes:operate')).toBe(true)
    expect(canOperateRuntime(scoped, { id: 'rt-9', group_ids: [] }, 'runtimes:operate')).toBe(false)
    // 有范围但无权限（viewer 绑定到组）
    const readOnly = userWith(binding('viewer', 'runtime_group', 'g-a'))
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
    const u = userWith(binding('system_admin'))
    expect(filterMenuByPermissions(u, routes).map((r) => r.name)).toEqual([
      'overview',
      'users',
      'secrets',
      'public-page',
    ])
  })

  it('auditor 看不到用户/密钥管理菜单', () => {
    const u = userWith(binding('auditor'))
    expect(filterMenuByPermissions(u, routes).map((r) => r.name)).toEqual(['overview', 'public-page'])
  })

  it('未登录只剩公开菜单', () => {
    expect(filterMenuByPermissions(null, routes).map((r) => r.name)).toEqual(['public-page'])
  })
})