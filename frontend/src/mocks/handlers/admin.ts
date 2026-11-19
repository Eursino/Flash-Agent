/** 用户角色 / 审计 / 备份 / 总览 handlers（UI-02/17/18） */
import { http } from 'msw'
import type {
  AuditQuery,
  Backup,
  CreateUserRequest,
  PatchUserRequest,
  RoleCode,
  UserRoleBinding,
} from '@/api/types'
import type { OverviewData } from '@/api/modules/overview'
import { ROLE_LABELS, ROLE_PERMISSIONS } from '@/utils/permissions'
import { API, auditSuccess, fail, guarded, ok, paginate, publicUserSafe } from '../helpers'
import {
  auditEvents,
  backups,
  nodes,
  nowIso,
  operations,
  runtimes,
  sha256Hex,
  users,
  uuid,
} from '../db'
import { advanceOperation } from '../jobs'
import { applyOperationSideEffects } from './config'

const VALID_ROLES = Object.keys(ROLE_LABELS) as RoleCode[]

function validateBindings(bindings: UserRoleBinding[] | undefined): string | null {
  if (!bindings || bindings.length === 0) return '至少需要一个角色绑定'
  for (const b of bindings) {
    if (!VALID_ROLES.includes(b.role)) return `未知角色：${b.role}`
    if (!['global', 'runtime_group', 'runtime'].includes(b.scope_type)) return '作用域类型不合法'
    if (b.scope_type !== 'global' && !b.scope_id) return '非全局作用域必须指定 scope_id'
  }
  return null
}

export const adminHandlers = [
  // ---- 用户与角色（UI-17，仅 system_admin） ----
  http.get(
    `${API}/users`,
    guarded('user:manage', async (ctx, { request }) => {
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
    guarded('user:manage', async (ctx, { request }) => {
      const body = (await request.json()) as CreateUserRequest
      if (!body.username || body.username.trim().length < 3) {
        return fail(422, 'VALIDATION_ERROR', '用户名至少 3 个字符')
      }
      if (users.some((u) => u.username === body.username.trim())) {
        return fail(409, 'DUPLICATE', '用户名已存在')
      }
      const bindErr = validateBindings(body.roles)
      if (bindErr) return fail(422, 'VALIDATION_ERROR', bindErr)
      const user = {
        id: uuid(),
        username: body.username.trim(),
        display_name: body.display_name?.trim() || body.username.trim(),
        status: 'active' as const,
        roles: body.roles,
        last_login_at: null,
        created_at: nowIso(),
        updated_at: nowIso(),
        password_sha256: '',
      }
      // Mock：初始口令经安全渠道线下分发；此处不落库任何明文
      users.push(user)
      auditSuccess(ctx, 'user.create', 'user', user.id, { roles: body.roles }, user.username)
      return ok(publicUserSafe(user), ctx.requestId, { status: 201 })
    }),
  ),
  http.patch(
    `${API}/users/:id`,
    guarded('user:manage', async (ctx, { params, request }) => {
      const user = users.find((u) => u.id === params.id)
      if (!user) return fail(404, 'NOT_FOUND', '用户不存在')
      const body = (await request.json()) as PatchUserRequest
      if (body.status && !['active', 'disabled'].includes(body.status)) {
        return fail(422, 'VALIDATION_ERROR', '状态不合法')
      }
      if (body.roles) {
        const bindErr = validateBindings(body.roles)
        if (bindErr) return fail(422, 'VALIDATION_ERROR', bindErr)
      }
      // 安全约束：不允许停用/降级最后一个系统管理员
      const isAdmin = (u: { roles: UserRoleBinding[]; status: string }) =>
        u.status === 'active' && u.roles.some((b) => b.role === 'system_admin')
      const wouldLoseAdmin =
        isAdmin(user) &&
        ((body.status === 'disabled') ||
          (body.roles && !body.roles.some((b) => b.role === 'system_admin')))
      if (wouldLoseAdmin && users.filter(isAdmin).length <= 1) {
        return fail(422, 'LAST_ADMIN', '不能停用或降级最后一个系统管理员')
      }
      if (body.status) user.status = body.status
      if (body.display_name !== undefined) user.display_name = body.display_name
      if (body.roles) user.roles = body.roles
      user.updated_at = nowIso()
      auditSuccess(ctx, 'user.update', 'user', user.id, { ...body }, user.username)
      return ok(publicUserSafe(user), ctx.requestId)
    }),
  ),

  // ---- 审计（UI-18；SEC-005：无删除/修改接口） ----
  http.get(
    `${API}/audit-events`,
    guarded('audit:view', async (ctx, { request }) => {
      const url = new URL(request.url)
      const q: AuditQuery = {
        actor_id: url.searchParams.get('actor_id') ?? undefined,
        action: url.searchParams.get('action') ?? undefined,
        target_type: url.searchParams.get('target_type') ?? undefined,
        outcome: (url.searchParams.get('outcome') as AuditQuery['outcome']) ?? undefined,
        since: url.searchParams.get('since') ?? undefined,
        until: url.searchParams.get('until') ?? undefined,
      }
      const keyword = url.searchParams.get('keyword') ?? ''
      const page = paginate(auditEvents, url, {
        sortFields: { created_at: (e) => e.created_at },
        defaultSort: 'created_at',
        filter: (e) => {
          if (q.actor_id && e.actor_id !== q.actor_id) return false
          if (q.action && !e.action.includes(q.action)) return false
          if (q.target_type && e.target_type !== q.target_type) return false
          if (q.outcome && e.outcome !== q.outcome) return false
          if (q.since && e.created_at < q.since) return false
          if (q.until && e.created_at > q.until) return false
          if (keyword) {
            const hay = `${e.action} ${e.target_name ?? ''} ${e.target_id}`.toLowerCase()
            if (!hay.includes(keyword.toLowerCase())) return false
          }
          return true
        },
      })
      return ok(page, ctx.requestId)
    }),
  ),

  // ---- 备份（UI-18；创建仅 system_admin，查看 auditor+） ----
  http.get(
    `${API}/backups`,
    guarded('backup:view', async (ctx, { request }) => {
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
    guarded('backup:create', async (ctx) => {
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
  http.post(
    `${API}/backups/:id\\:restore`,
    guarded('backup:create', async (ctx, { params }) => {
      const backup = backups.find((b) => b.id === params.id)
      if (!backup) return fail(404, 'NOT_FOUND', '备份不存在')
      if (backup.status !== 'succeeded' && backup.status !== 'restored') {
        return fail(422, 'INVALID_STATE', '只能恢复成功的备份')
      }
      // Mock：恢复演练仅标记状态并写审计；真实实现需停机窗口与二次确认（§8.6）
      backup.status = 'restored'
      backup.completed_at = nowIso()
      auditSuccess(ctx, 'backup.restore', 'backup', backup.id, {
        message: '备份恢复演练（Mock）',
      })
      return ok(backup, ctx.requestId)
    }),
  ),

  // ---- 总览（UI-02）[EXT]：聚合端点，数值全部派生自同一 Mock 状态 ----
  http.get(
    `${API}/overview`,
    guarded('overview:view', async (ctx) => {
      operations.forEach((o) => {
        advanceOperation(o)
        applyOperationSideEffects(o)
      })
      const since = Date.now() - 24 * 3600_000
      const recent = operations.filter(
        (o) => o.finished_at && Date.parse(o.finished_at) >= since,
      )
      const failed = recent.filter(
        (o) => o.status === 'failed' || o.status === 'timed_out',
      ).length
      const succeeded = recent.filter((o) => o.status === 'succeeded').length
      const byStatus: OverviewData['runtime_by_status'] = {
        pending: 0,
        online: 0,
        degraded: 0,
        offline: 0,
        revoked: 0,
      }
      for (const r of runtimes) byStatus[r.status] += 1
      const data: OverviewData = {
        node_total: nodes.length,
        node_online: nodes.filter((n) => n.status === 'online').length,
        runtime_total: runtimes.filter((r) => r.status !== 'revoked').length,
        runtime_by_status: byStatus,
        running_tasks: operations.filter(
          (o) => o.status === 'accepted' || o.status === 'running',
        ).length,
        failed_operations_24h: failed,
        success_rate_24h: recent.length > 0 ? succeeded / recent.length : null,
        pending_publishes: operations.filter(
          (o) =>
            o.operation_type === 'config_apply' &&
            (o.status === 'accepted' || o.status === 'running'),
        ).length,
        recent_audit_count_24h: auditEvents.filter((e) => Date.parse(e.created_at) >= since)
          .length,
        generated_at: nowIso(),
      }
      return ok(data, ctx.requestId)
    }),
  ),

  // ---- 角色权限矩阵（UI-17 展示用）[EXT]：只读元数据 ----
  http.get(
    `${API}/demo/roles`,
    guarded('user:manage', async (ctx) => {
      const roles = VALID_ROLES.map((role) => ({
        role,
        label: ROLE_LABELS[role],
        permissions: ROLE_PERMISSIONS[role],
      }))
      return ok({ roles, demo_username: 'admin / ops / editor / tester / auditor / viewer' }, ctx.requestId)
    }),
  ),
]