/**
 * MSW handler 公共工具：信封、鉴权、RBAC、分页、审计、错误。
 */
import { HttpResponse, type HttpResponseResolver } from 'msw'
import type { ApiErrorBody, Page, User } from '@/api/types'
import { hasPermission, type Permission } from '@/utils/permissions'
import { jsonStringifyExact } from '@/utils/configSchema'
import { appendAudit, nowIso, publicUser, sessions, users, uuid, type MockUser } from './db'

export const API = '/api/v1'

/**
 * MINOR-2（t_5743161e）：BigInt 安全的 JSON 响应。逐字镜像 MSW HttpResponse.json 的
 * 序列化/头逻辑（Content-Type 默认 application/json、Content-Length 按 UTF-8 字节数），
 * 唯一差异：JSON.stringify → jsonStringifyExact —— 归一内核 >2^53 的精确 BigInt 整数
 * 序列化为精确整数字面量（镜像后端 json.dumps），而非抛 TypeError / 舍入。
 * 无 BigInt 的响应与 HttpResponse.json 逐字节一致。
 */
function jsonResponse(body: unknown, init?: ResponseInit): Response {
  const text = jsonStringifyExact(body)
  const headers = new Headers(init?.headers)
  if (!headers.has('Content-Type')) headers.set('Content-Type', 'application/json')
  if (!headers.has('Content-Length')) headers.set('Content-Length', new Blob([text]).size.toString())
  return new HttpResponse(text, { ...init, headers })
}

export function ok<T>(data: T, requestId = uuid(), init?: ResponseInit): Response {
  return jsonResponse({ data, request_id: requestId }, init)
}

/**
 * R3-M1：列表端点专用平铺信封 —— 镜像真实后端 page() 的
 * {items, total, page, page_size, request_id}（B-01 契约）。
 * 单源：backend console/api/responses.py page()（全部列表路由直接 return page(...)，
 * 无 data 嵌套；INFO-02 复核确认 Mock 平铺与实机一致，2026-11-21 清账）。
 * 单资源端点继续用 ok() 的 {data, request_id}；apiList 在 Mock/真实两种模式下
 * 读同一平铺结构。此前列表误用 ok() 包成 {data:{items}}，导致 Mock 演示模式
 * 所有列表页静默为空（apiList 读顶层 items 读不到）。
 */
export function okPage<T>(page: Page<T>, requestId = uuid(), init?: ResponseInit): Response {
  return jsonResponse({ ...page, request_id: requestId }, init)
}

export function fail(
  status: number,
  code: string,
  message: string,
  details?: Record<string, unknown>,
): Response {
  const body: ApiErrorBody = { code, message, ...(details ? { details } : {}) }
  return jsonResponse({ error: body, request_id: uuid() }, { status })
}

export interface AuthContext {
  user: MockUser
  requestId: string
}

/** 从 Cookie（fa_session）或 Authorization: Bearer 解析会话 */
export function authenticate(request: Request): MockUser | null {
  let token: string | null = null
  const authHeader = request.headers.get('Authorization')
  if (authHeader?.startsWith('Bearer ')) token = authHeader.slice(7)
  if (!token) {
    // MSW SW 转发的 request 可能丢失 Cookie 头；handler 与页面同上下文，
    // 回退读取 document.cookie（仅 Mock 层；真实后端不受影响）
    const cookie =
      request.headers.get('Cookie') ?? (typeof document !== 'undefined' ? document.cookie : '')
    const m = /(?:^|;\s*)fa_session=([^;]+)/.exec(cookie)
    if (m) token = decodeURIComponent(m[1])
  }
  if (!token) return null
  const session = sessions.get(token)
  if (!session) return null
  if (new Date(session.expires_at).getTime() < Date.now()) {
    sessions.delete(token)
    return null
  }
  return users.find((u) => u.id === session.user_id && u.status === 'active') ?? null
}

type GuardedResolver = (
  ctx: AuthContext,
  ...args: Parameters<HttpResponseResolver>
) => ReturnType<HttpResponseResolver>

/** 包装 handler：要求登录 + 指定权限；拒绝时写审计（denied） */
export function guarded(permission: Permission | null, resolver: GuardedResolver): HttpResponseResolver {
  return async (args) => {
    const { request } = args
    const requestId = uuid()
    const user = authenticate(request)
    if (!user) {
      return fail(401, 'UNAUTHENTICATED', '未登录或会话已过期')
    }
    if (permission && !hasPermission(user, permission)) {
      appendAudit({
        actor_id: user.id,
        actor_name: user.display_name,
        actor_type: 'user',
        action: `${request.method.toLowerCase()} ${new URL(request.url).pathname}`,
        target_type: 'api',
        target_id: new URL(request.url).pathname,
        request_id: requestId,
        ip_address: '10.20.3.100',
        before_sha256: null,
        after_sha256: null,
        detail: { required_permission: permission },
        outcome: 'denied',
      })
      return fail(403, 'FORBIDDEN', `权限不足：需要 ${permission}`)
    }
    return resolver({ user, requestId }, args)
  }
}

/** 分页 + 排序 + 过滤 */
export function paginate<T>(
  items: readonly T[],
  url: URL,
  opts: {
    filter?: (item: T) => boolean
    sortFields?: Record<string, (item: T) => string | number>
    defaultSort?: string
  } = {},
): Page<T> {
  const rawPage = Number(url.searchParams.get('page') ?? 1)
  const rawPageSize = Number(url.searchParams.get('page_size') ?? 20)
  // B-12：镜像契约 page ge=1 / page_size ge=1 le=100 —— 超限与真实后端一致返回
  // 400 VALIDATION_ERROR（此前 mock 自身上限 200 掩盖了前端超限问题）。
  // MSW v2 支持在 resolver 内 throw Response 直接作为响应。
  if (!Number.isInteger(rawPage) || rawPage < 1) {
    throw fail(400, 'VALIDATION_ERROR', '请求参数校验失败', {
      fields: [
        {
          loc: ['query', 'page'],
          type: Number.isInteger(rawPage) ? 'greater_than_equal' : 'int_parsing',
          msg: Number.isInteger(rawPage)
            ? 'Input should be greater than or equal to 1'
            : 'Input should be a valid integer, unable to parse string as an integer',
        },
      ],
    })
  }
  if (!Number.isInteger(rawPageSize) || rawPageSize < 1 || rawPageSize > 100) {
    const type = !Number.isInteger(rawPageSize)
      ? 'int_parsing'
      : rawPageSize > 100
        ? 'less_than_equal'
        : 'greater_than_equal'
    const msg = !Number.isInteger(rawPageSize)
      ? 'Input should be a valid integer, unable to parse string as an integer'
      : rawPageSize > 100
        ? 'Input should be less than or equal to 100'
        : 'Input should be greater than or equal to 1'
    throw fail(400, 'VALIDATION_ERROR', '请求参数校验失败', {
      fields: [{ loc: ['query', 'page_size'], type, msg }],
    })
  }
  const page = rawPage
  const pageSize = rawPageSize
  let filtered = opts.filter ? items.filter(opts.filter) : [...items]
  const sortBy = url.searchParams.get('sort_by') ?? opts.defaultSort
  const sortOrder = url.searchParams.get('sort_order') === 'asc' ? 1 : -1
  if (sortBy && opts.sortFields?.[sortBy]) {
    const getter = opts.sortFields[sortBy]
    filtered = [...filtered].sort((a, b) => {
      const va = getter(a)
      const vb = getter(b)
      if (va < vb) return -1 * sortOrder
      if (va > vb) return 1 * sortOrder
      return 0
    })
  }
  const total = filtered.length
  const start = (page - 1) * pageSize
  return { items: filtered.slice(start, start + pageSize), total, page, page_size: pageSize }
}

export function auditSuccess(
  ctx: AuthContext,
  action: string,
  targetType: string,
  targetId: string,
  detail: Record<string, unknown> = {},
  targetName: string | null = null,
): void {
  appendAudit({
    actor_id: ctx.user.id,
    actor_name: ctx.user.display_name,
    actor_type: 'user',
    action,
    target_type: targetType,
    target_id: targetId,
    request_id: ctx.requestId,
    ip_address: '10.20.3.100',
    before_sha256: (detail.before_sha256 as string | undefined) ?? null,
    after_sha256: (detail.after_sha256 as string | undefined) ?? null,
    detail: targetName ? { ...detail, target_name: targetName } : detail,
    outcome: 'success',
  })
}

/** 失败审计（PV-005 discover-models 成功/失败均留痕；detail 只放错误码，不放密钥材料）。
 * 字段形状与 guarded() 的 denied 审计一致（镜像 AuditEventOut）。 */
export function auditFailure(
  ctx: AuthContext,
  action: string,
  targetType: string,
  targetId: string,
  detail: Record<string, unknown> = {},
): void {
  appendAudit({
    actor_id: ctx.user.id,
    actor_name: ctx.user.display_name,
    actor_type: 'user',
    action,
    target_type: targetType,
    target_id: targetId,
    request_id: ctx.requestId,
    ip_address: '10.20.3.100',
    before_sha256: null,
    after_sha256: null,
    detail,
    outcome: 'failure',
  })
}

/** 公开用户视图（UserOut，剥离口令与角色/授权；B-07） */
export function publicUserSafe(u: MockUser): User {
  return publicUser(u)
}

export function sessionCookie(token: string, expiresAt: string): string {
  const expires = new Date(expiresAt).toUTCString()
  return `fa_session=${token}; Path=/; HttpOnly; SameSite=Lax; Expires=${expires}`
}

export function csrfForToken(token: string): string | null {
  return sessions.get(token)?.csrf ?? null
}

export { nowIso }