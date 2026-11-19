/** 认证 handlers：login / logout / me / change-password */
import { http, HttpResponse } from 'msw'
import type { ChangePasswordRequest, LoginRequest } from '@/api/types'
import { validatePassword, validateUsername } from '@/utils/validation'
import { API, auditSuccess, fail, guarded, ok, publicUserSafe, sessionCookie } from '../helpers'
import { DEMO_PASSWORD, nowIso, sessions, sha256Hex, users, uuid } from '../db'

const SESSION_HOURS = 12

export const authHandlers = [
  http.post(`${API}/auth/login`, async ({ request }) => {
    const body = (await request.json()) as LoginRequest
    const usernameErr = validateUsername(body.username ?? '')
    const passwordErr = validatePassword(body.password ?? '')
    if (usernameErr || passwordErr) {
      return fail(422, 'VALIDATION_ERROR', usernameErr ?? passwordErr ?? '参数错误')
    }
    const user = users.find((u) => u.username === body.username.trim())
    if (!user || user.status !== 'active') {
      return fail(401, 'INVALID_CREDENTIALS', '用户名或密码错误')
    }
    const hash = await sha256Hex(`${body.password}:${user.username}`)
    if (hash !== user.password_sha256) {
      return fail(401, 'INVALID_CREDENTIALS', '用户名或密码错误')
    }
    const token = uuid()
    const csrf = uuid()
    const expiresAt = new Date(Date.now() + SESSION_HOURS * 3600_000).toISOString()
    sessions.set(token, { token, csrf, user_id: user.id, expires_at: expiresAt })
    // MSW Service Worker 合成响应的 Set-Cookie 不会被浏览器持久化（已知限制）；
    // handler 运行在页面上下文，这里补写 document.cookie 保证 Mock 演示会话可用。
    // 仅 Mock 层行为，真实后端仍走标准 HttpOnly Set-Cookie。
    if (typeof document !== 'undefined') {
      document.cookie = `fa_session=${token}; Path=/; SameSite=Lax; Expires=${new Date(expiresAt).toUTCString()}`
    }
    user.last_login_at = nowIso()
    const requestId = uuid()
    auditSuccess(
      { user, requestId },
      'user.login',
      'user',
      user.id,
      { message: '登录成功（Mock 会话）' },
      user.display_name,
    )
    return HttpResponse.json(
      {
        data: {
          user: publicUserSafe(user),
          permissions: (await import('@/utils/permissions')).expandPermissions(user.roles),
          expires_at: expiresAt,
          csrf_token: csrf,
        },
        request_id: requestId,
      },
      { headers: { 'Set-Cookie': sessionCookie(token, expiresAt), 'X-CSRF-Token': csrf } },
    )
  }),

  http.post(
    `${API}/auth/logout`,
    guarded(null, async ({ user, requestId }, { request }) => {
      const cookie = request.headers.get('Cookie') ?? ''
      const m = /(?:^|;\s*)fa_session=([^;]+)/.exec(cookie)
      const bearer = request.headers.get('Authorization')?.slice(7)
      const token = bearer ?? (m ? decodeURIComponent(m[1]) : null)
      if (token) sessions.delete(token)
      if (typeof document !== 'undefined') {
        document.cookie = 'fa_session=; Path=/; Max-Age=0'
      }
      auditSuccess({ user, requestId }, 'user.logout', 'user', user.id)
      return HttpResponse.json(
        { data: { ok: true }, request_id: requestId },
        { headers: { 'Set-Cookie': 'fa_session=; Path=/; HttpOnly; Max-Age=0' } },
      )
    }),
  ),

  http.get(
    `${API}/auth/me`,
    guarded(null, async ({ user, requestId }, { request }) => {
      const cookie = request.headers.get('Cookie') ?? ''
      const m = /(?:^|;\s*)fa_session=([^;]+)/.exec(cookie)
      const bearer = request.headers.get('Authorization')?.slice(7)
      const token = bearer ?? (m ? decodeURIComponent(m[1]) : null)
      const csrf = token ? sessions.get(token)?.csrf : undefined
      const { expandPermissions } = await import('@/utils/permissions')
      return ok(
        { user: publicUserSafe(user), permissions: expandPermissions(user.roles), csrf_token: csrf },
        requestId,
      )
    }),
  ),

  http.post(
    `${API}/auth/change-password`,
    guarded(null, async ({ user, requestId }, { request }) => {
      const body = (await request.json()) as ChangePasswordRequest
      const err = validatePassword(body.new_password ?? '')
      if (err) return fail(422, 'VALIDATION_ERROR', err)
      const oldHash = await sha256Hex(`${body.old_password}:${user.username}`)
      if (oldHash !== user.password_sha256) {
        return fail(422, 'INVALID_CREDENTIALS', '原密码错误')
      }
      user.password_sha256 = await sha256Hex(`${body.new_password}:${user.username}`)
      auditSuccess({ user, requestId }, 'user.change_password', 'user', user.id)
      return ok({ ok: true }, requestId)
    }),
  ),
]

export { DEMO_PASSWORD }