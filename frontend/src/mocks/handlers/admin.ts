/** 用户角色 / 审计 / 备份 handlers（UI-17/18）。
 * [CONTRACT] 镜像后端真实契约：UserOut 精简（无 roles/grants，角色经授权端点管理）、
 * AuditQuery 仅 action/outcome、BackupOut 用 started_at/file_path。
 * 后端缺口（不假装实现）：/overview 聚合（B-08，前端组合真实端点）、/backups/{id}:restore（M-12）。
 */
import { http, HttpResponse } from 'msw'
import type {
  AuditQuery,
  Backup,
  CreateUserRequest,
  Grant,
  PatchUserRequest,
  RoleCode,
} from '@/api/types'
import { ROLE_LABELS, ROLE_PERMISSIONS } from '@/utils/permissions'
import { API, auditSuccess, fail, guarded, ok, paginate, publicUserSafe } from '../helpers'
import { auditEvents, backups, nowIso, sha256Hex, users, uuid } from '../db'

const VALID_ROLES = Object.keys(ROLE_LABELS) as RoleCode[]
const VALID_SCOPES = ['global', 'runtime_group', 'runtime']

/** 校验 UserCreate 的角色码 + 作用域（契约 roles 为 string[]，scope_type/scope_id 顶层） */
function validateRolePayload(
  roles: string[] | undefined,
  scopeType: string | undefined,
  scopeId: string | null | undefined,
): string | null {
  if (!roles || roles.length === 0) return '至少需要一个角色'
  for (const r of roles) {
    if (!VALID_ROLES.includes(r as RoleCode)) return `未知角色：${r}`
  }
  const st = scopeType ?? 'global'
  if (!VALID_SCOPES.includes(st)) return '作用域类型不合法'
  if (st !== 'global' && !scopeId) return '非全局作用域必须指定 scope_id'
  return null
}

export const adminHandlers = [
  // ---- 用户（UI-17，仅 system_admin） ----
  http.get(
    `${API}/users`,
    guarded('users:read', async (ctx, { request }) => {
      const url = new URL(request.url)
      const keyword = (url.searchParams.get('keyword') ?? '').toLowerCase()
      const status = url.searchParams.get('status') ?? ''
      const page = paginate(users, url, {
        sortFields: { username: (u) => u.username, created_at: (u) => u.created_at },
        defaultSort: 'username',
        filter: (u) =>
          (!status || u.status === status) &&
          (!keyword ||
            u.username.toLowerCase().includes(keyword) ||
            u.display_name.toLowerCase().includes(keyword)),
      })
      return ok({ ...page, items: page.items.map(publicUserSafe) }, ctx.requestId)
    }),
  ),
  http.post(
    `${API}/users`,
    guarded('users:read', async (ctx, { request }) => {
      const body = (await request.json()) as CreateUserRequest
      if (!body.username || body.username.trim().length < 3) {
        return fail(422, 'VALIDATION_ERROR', '用户名至少 3 个字符')
      }
      if (!body.password || body.password.length < 8) {
        return fail(422, 'VALIDATION_ERROR', '初始口令至少 8 个字符')
      }
      if (users.some((u) => u.username === body.username.trim())) {
        return fail(409, 'DUPLICATE', '用户名已存在')
      }
      const bindErr = validateRolePayload(body.roles, body.scope_type, body.scope_id)
      if (bindErr) return fail(422, 'VALIDATION_ERROR', bindErr)
      const scopeType = (body.scope_type ?? 'global') as Grant['scope_type']
      const grants: Grant[] = (body.roles ?? []).map((role) => ({
        role: role as RoleCode,
        scope_type: scopeType,
        scope_id: body.scope_id ?? '',
      }))
      const user = {
        id: uuid(),
        username: body.username.trim(),
        display_name: body.display_name?.trim() || body.username.trim(),
        status: 'active' as const,
        roles: (body.roles ?? []) as RoleCode[],
        grants,
        last_login_at: null,
        created_at: nowIso(),
        updated_at: nowIso(),
        password_sha256: await sha256Hex(body.password),
      }
      users.push(user)
      auditSuccess(ctx, 'user.create', 'user', user.id, { roles: body.roles }, user.username)
      return ok(publicUserSafe(user), ctx.requestId, { status: 201 })
    }),
  ),
  http.patch(
    `${API}/users/:id`,
    guarded('users:read', async (ctx, { params, request }) => {
      const user = users.find((u) => u.id === params.id)
      if (!user) return fail(404, 'NOT_FOUND', '用户不存在')
      const body = (await request.json()) as PatchUserRequest
      if (body.status && !['active', 'disabled'].includes(body.status)) {
        return fail(422, 'VALIDATION_ERROR', '状态不合法')
      }
      // 安全约束：不允许停用最后一个系统管理员（UserPatch 不含 roles，角色不在此变更）
      const isAdmin = (u: { roles: RoleCode[]; status: string }) =>
        u.status === 'active' && u.roles.includes('system_admin')
      if (isAdmin(user) && body.status === 'disabled' && users.filter(isAdmin).length <= 1) {
        return fail(422, 'LAST_ADMIN', '不能停用最后一个系统管理员')
      }
      if (body.status) user.status = body.status
      if (body.display_name != null) user.display_name = body.display_name
      if (body.password) user.password_sha256 = await sha256Hex(body.password)
      user.updated_at = nowIso()
      auditSuccess(ctx, 'user.update', 'user', user.id, { status: body.status }, user.username)
      return ok(publicUserSafe(user), ctx.requestId)
    }),
  ),

  // ---- 审计（UI-18；SEC-005：无删除/修改接口；契约查询仅 action/outcome） ----
  http.get(
    `${API}/audit-events`,
    guarded('audit:read', async (ctx, { request }) => {
      const url = new URL(request.url)
      const q: AuditQuery = {
        action: url.searchParams.get('action') ?? undefined,
        outcome: (url.searchParams.get('outcome') as AuditQuery['outcome']) ?? undefined,
      }
      const keyword = url.searchParams.get('keyword') ?? ''
      const page = paginate(auditEvents, url, {
        sortFields: { created_at: (e) => e.created_at },
        defaultSort: 'created_at',
        filter: (e) => {
          if (q.action && !e.action.includes(q.action)) return false
          if (q.outcome && e.outcome !== q.outcome) return false
          if (keyword) {
            const targetName = (e.detail?.target_name as string | undefined) ?? ''
            const hay = `${e.action} ${targetName} ${e.target_id ?? ''}`.toLowerCase()
            if (!hay.includes(keyword.toLowerCase())) return false
          }
          return true
        },
      })
      return ok(page, ctx.requestId)
    }),
  ),
  http.get(
    `${API}/audit-events/export`,
    guarded('audit:read', async (ctx, { request }) => {
      // [CONTRACT] 镜像 governance.py export_audit_events：
      // format=csv → 裸 CSV 文本（text/csv）；format=json（默认）→ ok({items,count,masked,chain_version})。
      // 服务端脱敏 + 哈希链版本；列序与后端 _EXPORT_COLUMNS 一致。
      const url = new URL(request.url)
      const outcome = url.searchParams.get('outcome')
      let items = [...auditEvents]
      if (outcome) items = items.filter((e) => e.outcome === outcome)
      const columns = [
        'id', 'created_at', 'actor_id', 'actor_type', 'action', 'target_type',
        'target_id', 'outcome', 'request_id', 'ip_address', 'detail', 'chain_hash',
      ]
      const rowOf = (e: (typeof auditEvents)[number]): Record<string, unknown> => ({
        ...(e as Record<string, unknown>),
        actor_type: 'user',
        chain_hash: (e as Record<string, unknown>).chain_hash ?? '',
      })
      if (url.searchParams.get('format') === 'csv') {
        const esc = (v: unknown): string => {
          const s = v === null || v === undefined ? '' : typeof v === 'object' ? JSON.stringify(v) : String(v)
          return /[",\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s
        }
        const lines = [
          columns.join(','),
          ...items.map((e) => columns.map((c) => esc(rowOf(e)[c])).join(',')),
        ]
        return new HttpResponse(lines.join('\n'), {
          headers: { 'Content-Type': 'text/csv; charset=utf-8' },
        })
      }
      return ok(
        { items: items.map(rowOf), count: items.length, masked: true, chain_version: 'sha256_v1' },
        ctx.requestId,
      )
    }),
  ),

  // ---- 备份（UI-18；创建仅 system_admin，查看 auditor+；恢复为后端缺口 M-12） ----
  http.get(
    `${API}/backups`,
    guarded('backups:read', async (ctx, { request }) => {
      const url = new URL(request.url)
      return ok(
        paginate(backups, url, {
          sortFields: { started_at: (b) => b.started_at },
          defaultSort: 'started_at',
        }),
        ctx.requestId,
      )
    }),
  ),
  http.post(
    `${API}/backups`,
    guarded('backups:write', async (ctx) => {
      const started = nowIso()
      const checksum = await sha256Hex(`backup:${started}`)
      const backup: Backup = {
        id: uuid(),
        file_path: `/var/backups/flash-agent/fa-${started.slice(0, 10).replace(/-/g, '')}-${Date.now()}.db.gz`,
        status: 'succeeded',
        size_bytes: 4_500_000 + Math.floor(Math.random() * 800_000),
        checksum: `${checksum.slice(0, 16)}…`,
        started_at: started,
        completed_at: nowIso(),
        error_message: null,
      }
      backups.unshift(backup)
      auditSuccess(ctx, 'backup.create', 'backup', backup.id, { file_path: backup.file_path })
      return ok(backup, ctx.requestId, { status: 201 })
    }),
  ),
  http.get(
    `${API}/backups/:id/verify`,
    guarded('backups:read', async (ctx, { params }) => {
      const backup = backups.find((b) => b.id === params.id)
      if (!backup) return fail(404, 'NOT_FOUND', '备份不存在')
      return ok(
        { backup_id: backup.id, valid: backup.status === 'succeeded', checksum: backup.checksum },
        ctx.requestId,
      )
    }),
  ),

  // ---- 角色权限矩阵（UI-17 展示用）[EXT]：只读前端元数据，非后端能力 ----
  http.get(
    `${API}/demo/roles`,
    guarded('users:read', async (ctx) => {
      const roles = VALID_ROLES.map((role) => ({
        role,
        label: ROLE_LABELS[role],
        permissions: ROLE_PERMISSIONS[role],
      }))
      return ok({ roles, demo_username: 'admin / ops / editor / tester / auditor / viewer' }, ctx.requestId)
    }),
  ),
]
