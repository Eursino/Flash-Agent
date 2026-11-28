/**
 * v1.2 F1 provisioning handlers（W2-9-UI 补齐，镜像 backend t_67cac4db 路由顺序）：
 *  - POST /runtimes/{id}:provision（ops.py@242，201；幂等重放 200 先于确认闸；
 *    Node 前置闸先于确认闸——不可执行请求不占用凭据，且留 denied 审计）
 *  - POST /runtimes/{id}:deprovision（ops.py@429，201；D8 卷默认保留 → 默认路径
 *    零确认零凭据占用；仅 remove_volumes=true 才 enforce runtime.deprovision）
 * 错误码/文案/顺序逐字同源 provision_service.py / deprovision_service.py；
 * 纯逻辑校验复用 src/utils/provisioning.ts（基础层，禁重做）。
 */
import { http } from 'msw'
import type { Operation } from '@/api/types'
import { hasRuntimeScope } from '@/utils/permissions'
import { hasPermission } from '@/utils/permissions'
import {
  DEPROVISIONABLE_RUNTIME_STATUSES,
  OPEN_OPERATION_STATUSES,
  PROVISION_BODY_KEYS,
  deprovisionIntent,
  normalizeDeprovisionBody,
  provisionIntent,
  resolveIdempotencyKey,
  validateImageRef,
} from '@/utils/provisioning'
import { API, auditSuccess, fail, guarded, ok } from '../helpers'
import {
  confirmationAuditDetail,
  consumeConfirmation,
  enforceConfirmation,
  readConfirmationHeaders,
} from '../confirmationService'
import { appendAudit, nextId, nodes, nowIso, operations, runtimes } from '../db'
import { scheduleOperationPushes } from '../jobs'
import {
  containerStateFor,
  managedRuntimeCount,
  manualFallback,
  nodeCapacity,
  nodeGateForDeprovision,
  nodeGateForProvision,
} from '../provisioningState'

const idempotencyStore = new Map<string, string>()

/** [WIRE] provision_service.resolve_image：缺省用部署默认镜像（固定 tag，D14 预构建）。
 *  客户端显式 image 已在 normalize 阶段过 validateImageRef；默认镜像不受白名单校验。 */
const DEFAULT_PROVISION_IMAGE = 'flash-agent-runtime:1.2.0'
const DEFAULT_HEALTH_TIMEOUT_SECONDS = 120

/** [WIRE] provision_service.audit_denied：拒绝先留痕（写后即提交语义，mock 直接 append） */
function auditDenied(
  ctx: { user: { id: string; display_name: string } | null; requestId: string },
  action: string,
  runtimeId: string,
  runtimeName: string,
  code: string,
  message: string,
): void {
  appendAudit({
    actor_id: ctx.user?.id ?? '',
    actor_name: ctx.user?.display_name ?? '',
    actor_type: 'user',
    action,
    target_type: 'runtime',
    target_id: runtimeId,
    request_id: ctx.requestId,
    ip_address: '10.20.3.100',
    before_sha256: null,
    after_sha256: null,
    detail: { code, message: message.slice(0, 300), decision: 'denied' },
    outcome: 'denied',
  })
  void runtimeName
}

export const provisioningHandlers = [
  http.post(`${API}/runtimes/:id\\:provision`, guarded('runtimes:write', async (ctx, { request, params }) => {
    const rt = runtimes.find((r) => r.id === params.id)
    if (!rt) return fail(404, 'RUNTIME_NOT_FOUND', 'Runtime 不存在')
    if (!hasRuntimeScope(ctx.user, rt)) return fail(403, 'FORBIDDEN', '超出角色资源范围')
    if (rt.status === 'revoked') return fail(409, 'RUNTIME_REVOKED', 'Runtime 已注销；重新接入需重新授权注册')

    // --- normalize_body（未知键 / 类型 / 镜像 / 超时）---
    const body = ((await request.json().catch(() => ({}))) ?? {}) as Record<string, unknown>
    const unknown = Object.keys(body).filter((k) => !(PROVISION_BODY_KEYS as readonly string[]).includes(k)).sort()
    if (unknown.length > 0) {
      return fail(400, 'PROVISION_PARAMS_INVALID', 'provision 请求含未授权字段', {
        unknown,
        allowed: [...PROVISION_BODY_KEYS].sort(),
      })
    }
    let image: string | null = null
    if (body.image != null) {
      if (typeof body.image !== 'string') return fail(400, 'PROVISION_PARAMS_INVALID', 'image 必须是字符串')
      image = body.image.trim()
    }
    let timeout: number | null = null
    if (body.timeout_seconds != null) {
      if (typeof body.timeout_seconds !== 'number' || !Number.isInteger(body.timeout_seconds)) {
        return fail(400, 'PROVISION_PARAMS_INVALID', 'timeout_seconds 必须是整数')
      }
      if (body.timeout_seconds < 1 || body.timeout_seconds > 600) {
        return fail(400, 'PROVISION_PARAMS_INVALID', 'timeout_seconds 必须在 1~600 之间')
      }
      timeout = body.timeout_seconds
    }
    if (body.idempotency_key != null && typeof body.idempotency_key !== 'string') {
      return fail(400, 'PROVISION_PARAMS_INVALID', 'idempotency_key 必须是字符串')
    }
    const keyResult = resolveIdempotencyKey(
      request.headers.get('Idempotency-Key'),
      body.idempotency_key as string | null | undefined,
    )
    if ('code' in keyResult) return fail(400, keyResult.code, keyResult.message)

    // --- 幂等重放先于确认闸（重放凭据已 consume，否则 403 让幂等失效）---
    const cached = idempotencyStore.get(keyResult.key)
    if (cached) {
      const existing = operations.find((o) => o.id === cached)
      if (existing) return ok(existing, ctx.requestId)
    }

    // --- Node 前置闸先于确认闸（不可执行请求不占用凭据，且留 denied 审计）---
    const deny = (status: number, code: string, message: string, details?: Record<string, unknown>) => {
      auditDenied(ctx, 'runtime.provision', rt.id, rt.name, code, message)
      return fail(status, code, message, details)
    }
    const node = nodes.find((n) => n.id === rt.node_id)
    const gate = nodeGateForProvision(node)
    if (gate) return deny(gate.status, gate.code, gate.message, gate.details)
    if (!hasPermission(ctx.user, 'nodes:write')) return deny(403, 'FORBIDDEN', '超出角色资源范围（需要 nodes:write）')
    const capacity = nodeCapacity(node!)
    const managed = managedRuntimeCount(node!.id, rt.id)
    if (managed >= capacity) {
      // W4-FIX P2-1：镜像 backend ensure_capacity —— 容量 409 的 details 携带结构化
      // manual_fallback（provision 引导，command=""），供前端渲染人工出口而非只 toast。
      const reason = `Node 受管 Runtime 已达上限 ${managed}/${capacity}`
      return deny(
        409,
        'PROVISION_CAPACITY_EXCEEDED',
        `${reason}：请换 Node 或先 deprovision 旧 Runtime`,
        {
          node_id: node!.id,
          managed_runtimes: managed,
          max_runtimes: capacity,
          manual_fallback: manualFallback(rt.id, 'provision', 'PROVISION_CAPACITY_EXCEEDED', reason),
        },
      )
    }

    // --- resolve_image（Node 闸/容量之后，镜像 ops.py:336；默认镜像不受白名单校验）---
    if (image != null) {
      const imageErr = validateImageRef(image)
      if (imageErr) return deny(400, 'PROVISION_IMAGE_REJECTED', `镜像引用被拒绝: ${imageErr}`)
    }

    // --- SEC-007 D8-1：provision 与 recreate 同级；intent={"params": 显式语义字段} ---
    const confirmation = await enforceConfirmation({
      user: ctx.user,
      requestId: ctx.requestId,
      action: 'runtime.provision',
      targetType: 'runtime',
      targetId: rt.id,
      intent: { params: provisionIntent(body as { image?: string | null; timeout_seconds?: number | null }) },
      ...readConfirmationHeaders(request),
    })

    // --- assert_no_open_provision（reconcile_required 是人工对账出口，不阻塞重发）---
    const openProvision = operations.find(
      (o) =>
        o.runtime_id === rt.id &&
        o.operation_type === 'provision' &&
        (OPEN_OPERATION_STATUSES as readonly string[]).includes(o.status),
    )
    if (openProvision) {
      return fail(409, 'OPERATION_IN_PROGRESS', '该 Runtime 已有在途 provisioning，待终态后再发起', {
        operation_id: openProvision.id,
      })
    }

    const opParams: Record<string, unknown> = {
      image: image ?? DEFAULT_PROVISION_IMAGE,
      timeout_seconds: timeout ?? DEFAULT_HEALTH_TIMEOUT_SECONDS,
    }
    const op: Operation = {
      id: nextId('op'),
      runtime_id: rt.id,
      node_id: rt.node_id,
      operation_type: 'provision',
      status: 'queued',
      phase: '',
      requested_by: ctx.user.id,
      // [WIRE] 令牌只进内存下发段，不进 params/审计（FA_ENROLLMENT_TOKEN 口径）
      params: opParams,
      result: null,
      error_code: null,
      error_message: null,
      created_at: nowIso(),
      started_at: null,
      finished_at: null,
      events: [],
    }
    operations.unshift(op)
    idempotencyStore.set(keyResult.key, op.id)
    scheduleOperationPushes(op)
    consumeConfirmation(ctx.user, ctx.requestId, confirmation)
    auditSuccess(ctx, 'runtime.provision', 'runtime', rt.id, {
      operation_id: op.id,
      node_id: rt.node_id,
      image: opParams.image,
      timeout_seconds: opParams.timeout_seconds,
      confirmation: confirmationAuditDetail(confirmation),
    }, rt.name)
    return ok(op, ctx.requestId, { status: 201 })
  })),

  http.post(`${API}/runtimes/:id\\:deprovision`, guarded('runtimes:write', async (ctx, { request, params }) => {
    const rt = runtimes.find((r) => r.id === params.id)
    if (!rt) return fail(404, 'RUNTIME_NOT_FOUND', 'Runtime 不存在')
    if (!hasRuntimeScope(ctx.user, rt)) return fail(403, 'FORBIDDEN', '超出角色资源范围')

    // --- normalize_body（D8：未知键 / 类型 / 删卷显式 / 卷归属）---
    const body = ((await request.json().catch(() => ({}))) ?? {}) as Record<string, unknown>
    const normalized = normalizeDeprovisionBody(rt.id, body)
    if (!normalized.ok) return fail(400, normalized.code, normalized.message, normalized.details)
    const keyResult = resolveIdempotencyKey(
      request.headers.get('Idempotency-Key'),
      body.idempotency_key as string | null | undefined,
    )
    if ('code' in keyResult) return fail(400, keyResult.code, keyResult.message)
    const cached = idempotencyStore.get(keyResult.key)
    if (cached) {
      const existing = operations.find((o) => o.id === cached)
      if (existing) return ok(existing, ctx.requestId)
    }

    // --- 生命周期闸：online/degraded 须先软注销（DELETE /runtimes/{id}）---
    if (!(DEPROVISIONABLE_RUNTIME_STATUSES as readonly string[]).includes(rt.status)) {
      return fail(
        409,
        'RUNTIME_NOT_REVOKED',
        `Runtime 当前状态 ${rt.status} 不可 deprovision：仅 pending/revoked/offline 可执行，运行中的机器请先注销`,
        { status: rt.status, allowed: [...DEPROVISIONABLE_RUNTIME_STATUSES] },
      )
    }

    // --- Node 前置闸（拒绝带 manual_command，人工回退不依赖 Node 在线）---
    const deny = (status: number, code: string, message: string, details?: Record<string, unknown>) => {
      auditDenied(ctx, 'runtime.deprovision', rt.id, rt.name, code, message)
      return fail(status, code, message, details)
    }
    const node = nodes.find((n) => n.id === rt.node_id)
    const gate = nodeGateForDeprovision(node, rt.id, normalized.value.remove_volumes, normalized.value.volume_names)
    if (gate) return deny(gate.status, gate.code, gate.message, gate.details)
    if (!hasPermission(ctx.user, 'nodes:write')) return deny(403, 'FORBIDDEN', '超出角色资源范围（需要 nodes:write）')

    const state = containerStateFor(rt.id)
    // --- D8：卷默认保留 → 默认路径零确认零凭据占用；仅删卷才 enforce ---
    let confirmation: Awaited<ReturnType<typeof enforceConfirmation>> | null = null
    if (normalized.value.remove_volumes) {
      confirmation = await enforceConfirmation({
        user: ctx.user,
        requestId: ctx.requestId,
        action: 'runtime.deprovision',
        targetType: 'runtime',
        targetId: rt.id,
        intent: deprovisionIntent({
          remove_volumes: normalized.value.remove_volumes,
          volume_names: normalized.value.volume_names,
        }),
        ...readConfirmationHeaders(request),
      })
    }

    const openOp = operations.find(
      (o) => o.runtime_id === rt.id && (OPEN_OPERATION_STATUSES as readonly string[]).includes(o.status),
    )
    if (openOp) {
      return fail(409, 'OPERATION_IN_PROGRESS', '该 Runtime 已有在途操作，待终态后再发起', {
        operation_id: openOp.id,
      })
    }

    const op: Operation = {
      id: nextId('op'),
      runtime_id: rt.id,
      node_id: rt.node_id,
      operation_type: 'deprovision',
      status: 'queued',
      phase: '',
      requested_by: ctx.user.id,
      params: {
        remove_volumes: normalized.value.remove_volumes,
        volume_names: normalized.value.volume_names,
        // container_name 只在有 provisioning 证据时下发（人工部署容器由 Node 寻址）
        ...(state.presence === 'provisioned' ? { container_name: state.container_name } : {}),
      },
      result: null,
      error_code: null,
      error_message: null,
      created_at: nowIso(),
      started_at: null,
      finished_at: null,
      events: [],
    }
    operations.unshift(op)
    idempotencyStore.set(keyResult.key, op.id)
    scheduleOperationPushes(op)
    if (confirmation) consumeConfirmation(ctx.user, ctx.requestId, confirmation)
    auditSuccess(ctx, 'runtime.deprovision', 'runtime', rt.id, {
      operation_id: op.id,
      node_id: rt.node_id,
      remove_volumes: normalized.value.remove_volumes,
      volume_names: normalized.value.volume_names,
      container_presence: state.presence,
      ...(confirmation ? { confirmation: confirmationAuditDetail(confirmation) } : {}),
    }, rt.name)
    return ok(op, ctx.requestId, { status: 201 })
  })),
]