/**
 * SEC-007 确认凭据 handlers（契约 /confirmations 四端点，镜像 console/api/routes/confirmations.py）。
 * - POST /confirmations：任意登录用户可发起，动作权限在 issue 内校验；201 唯一回显 confirm_token；
 * - POST /confirmations/{id}/confirm：带 token=本人确认；空 body=另一位管理员审批；
 * - GET 列表/单查：audit:read；响应永不回显 token。
 */
import { http } from 'msw'
import type { ConfirmationCreate } from '@/api/types'
import { API, fail, guarded, ok, okPage, paginate } from '../helpers'
import { confirmations } from '../db'
import {
  confirmConfirmation,
  issueConfirmation,
  serializeConfirmation,
} from '../confirmationService'

export const confirmationHandlers = [
  http.post(`${API}/confirmations`, guarded(null, async (ctx, { request }) => {
    const body = (await request.json()) as Partial<ConfirmationCreate>
    if (!body || typeof body !== 'object' || !body.action || !body.target_type || !body.target_id) {
      return fail(400, 'VALIDATION_ERROR', '请求参数校验失败：action/target_type/target_id 必填')
    }
    const { row, token } = await issueConfirmation(ctx.user, ctx.requestId, {
      action: body.action,
      target_type: body.target_type,
      target_id: body.target_id,
      intent: body.intent,
      reason: body.reason ?? '',
      ttl_seconds: body.ttl_seconds ?? undefined,
    })
    // 201：唯一一次回显一次性 token（前端只在内存短暂持有）
    return ok({ ...serializeConfirmation(row), confirm_token: token }, ctx.requestId, { status: 201 })
  })),

  http.post(`${API}/confirmations/:id/confirm`, guarded(null, async (ctx, { request, params }) => {
    let token: string | null = null
    try {
      const body = (await request.json()) as { token?: string | null }
      token = body?.token ?? null
    } catch {
      token = null // 空 body = approver 通道
    }
    const row = await confirmConfirmation(ctx.user, ctx.requestId, String(params.id), token)
    return ok(serializeConfirmation(row), ctx.requestId)
  })),

  http.get(`${API}/confirmations`, guarded('audit:read', async ({ requestId }, { request }) => {
    const url = new URL(request.url)
    const status = url.searchParams.get('status')
    const action = url.searchParams.get('action')
    const page = paginate(confirmations, url, {
      filter: (c) => (!status || c.status === status) && (!action || c.action === action),
      sortFields: { requested_at: (c) => c.requested_at },
      defaultSort: 'requested_at',
    })
    return okPage({ ...page, items: page.items.map(serializeConfirmation) }, requestId)
  })),

  http.get(`${API}/confirmations/:id`, guarded('audit:read', async ({ requestId }, { params }) => {
    const row = confirmations.find((c) => c.id === params.id)
    if (!row) return fail(404, 'CONFIRMATION_NOT_FOUND', '确认记录不存在')
    return ok(serializeConfirmation(row), requestId)
  })),
]