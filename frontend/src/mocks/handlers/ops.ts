/** 操作 / 测试 / 指标 / 日志 handlers。
 * [CONTRACT] 镜像后端真实契约：OperationDetailOut（params/result/events，无 *_name/request）、
 * TestOut（mode 必有，无 runtime_name/created_by_name）、MetricOut（含 runtime_id，平铺信封）、
 * RuntimeLogOut（ts/level/message/runtime_id/source/operation_id，平铺信封）。
 * 后端缺口（不假装实现）：POST /nodes/{id}/operations、全局 GET /tests、POST /tests/{id}:cancel。
 */
import { http } from 'msw'
import type {
  CreateOperationRequest,
  CreateTestRequest,
  LogEntry,
  MetricSample,
  Operation,
  TestRun,
} from '@/api/types'
import { hasRuntimeScope } from '@/utils/permissions'
import { ALLOWED_OPERATION_PARAMS, HIGH_RISK_OPERATIONS, OPERATION_TYPES } from '@/utils/stateMachine'
import { validateTestTimeout } from '@/utils/validation'
import { API, auditSuccess, fail, guarded, ok, okPage, paginate } from '../helpers'
import { confirmationAuditDetail, consumeConfirmation, enforceConfirmation, readConfirmationHeaders } from '../confirmationService'
import { configVersions, nextId, nowIso, operations, runtimes, seededRandom, tests } from '../db'
import { advanceOperation, advanceTest, scheduleOperationPushes, scheduleTestPushes } from '../jobs'
import { projectTestOut, validateExecutionProfile } from '../testContract'
import { applyOperationSideEffects } from './config'

const idempotencyStore = new Map<string, string>()

export const opsHandlers = [
  // --- Operations -------------------------------------------------------------
  http.get(`${API}/operations`, guarded('runtimes:read', async ({ requestId }, { request }) => {
    const url = new URL(request.url)
    for (const op of operations) {
      advanceOperation(op)
      applyOperationSideEffects(op)
    }
    const runtimeId = url.searchParams.get('runtime_id')
    const status = url.searchParams.get('status')
    const opType = url.searchParams.get('operation_type')
    const page = paginate(operations, url, {
      filter: (o) =>
        (!runtimeId || o.runtime_id === runtimeId) &&
        (!status || o.status === status) &&
        (!opType || o.operation_type === opType),
      sortFields: { created_at: (o) => o.created_at },
      defaultSort: 'created_at',
    })
    return okPage(page, requestId)
  })),

  http.get(`${API}/operations/:id`, guarded('runtimes:read', async ({ requestId }, { params }) => {
    const op = operations.find((o) => o.id === params.id)
    if (!op) return fail(404, 'NOT_FOUND', '操作不存在')
    advanceOperation(op)
    applyOperationSideEffects(op)
    return ok(op, requestId)
  })),

  http.post(`${API}/runtimes/:id/operations`, guarded('runtimes:operate', async (ctx, { request, params }) => {
    const rt = runtimes.find((r) => r.id === params.id)
    if (!rt) return fail(404, 'NOT_FOUND', 'Runtime 不存在')
    if (!hasRuntimeScope(ctx.user, rt)) return fail(403, 'FORBIDDEN', '超出角色资源范围')
    const body = (await request.json()) as CreateOperationRequest
    // [WIRE] 镜像 operation_service.create_operation：类型白名单 + 参数白名单 + 镜像类操作 target_image 必填
    if (!OPERATION_TYPES.includes(body.operation_type))
      return fail(400, 'INVALID_OPERATION_TYPE', '不支持的操作类型')
    const rawParams = (body.params ?? {}) as Record<string, unknown>
    const unknownKeys = Object.keys(rawParams).filter((k) => !ALLOWED_OPERATION_PARAMS.includes(k))
    if (unknownKeys.length)
      return fail(400, 'INVALID_OPERATION_PARAMS', '包含未授权的操作参数')
    if ((body.operation_type === 'upgrade' || body.operation_type === 'rollback') && !rawParams.target_image)
      return fail(400, 'TARGET_IMAGE_REQUIRED', `${body.operation_type} 必须提供固定版本镜像（target_image）`)
    // 契约 OperationCreate 仅 operation_type + params；reason 经 params 携带（审计要求）
    const reason = (rawParams.reason as string | undefined) ?? ''
    if (!reason.trim()) return fail(400, 'VALIDATION_ERROR', '操作必须填写原因（审计要求）')
    if (rt.status === 'revoked') return fail(409, 'STATE', '已注销 Runtime 不可操作')
    const idem = request.headers.get('Idempotency-Key')
    if (!idem) return fail(400, 'IDEMPOTENCY_KEY_REQUIRED', '写操作必须携带 Idempotency-Key 头')
    // SEC-007 闸门（镜像 create_runtime_operation）：recreate 在参数校验之后、
    // 幂等回放/建 Operation 之前设闸；intent={"params": 规范化后参数}（白名单过滤后与提交同形）。
    // restart/start/stop/upgrade/rollback 不受影响。幂等回放同样先过闸，但回放不消费凭据。
    let confirmation: Awaited<ReturnType<typeof enforceConfirmation>> | null = null
    if (body.operation_type === 'recreate') {
      confirmation = await enforceConfirmation({
        user: ctx.user,
        requestId: ctx.requestId,
        action: 'runtime.recreate',
        targetType: 'runtime',
        targetId: rt.id,
        intent: { params: rawParams },
        ...readConfirmationHeaders(request),
      })
    }
    const cached = idempotencyStore.get(idem)
    if (cached) {
      const existing = operations.find((o) => o.id === cached)
      if (existing) return ok(existing, ctx.requestId)
    }
    const op: Operation = {
      id: nextId('op'),
      runtime_id: rt.id,
      node_id: rt.node_id,
      operation_type: body.operation_type,
      status: 'queued',
      phase: '',
      requested_by: ctx.user.id,
      params: { ...(body.params ?? {}), in_flight_tasks_at_request: rt.in_flight_tasks ?? 0 },
      result: null,
      error_code: null,
      error_message: null,
      created_at: nowIso(),
      started_at: null,
      finished_at: null,
      events: [],
    }
    operations.unshift(op)
    idempotencyStore.set(idem, op.id)
    scheduleOperationPushes(op)
    // SEC-007：成功才消费凭据（上方幂等回放已提前返回，回放不消费）；审计附确认链
    if (confirmation) {
      consumeConfirmation(ctx.user, ctx.requestId, confirmation)
    }
    auditSuccess(ctx, `runtime.${body.operation_type}`, 'runtime', rt.id, {
      operation_id: op.id,
      reason,
      high_risk: HIGH_RISK_OPERATIONS.includes(body.operation_type),
      in_flight_tasks: rt.in_flight_tasks ?? 0,
      ...(confirmation ? { confirmation: confirmationAuditDetail(confirmation) } : {}),
    }, rt.name)
    return ok(op, ctx.requestId)
  })),

  // --- Tests（per-runtime 列表 + 发起 + 单查；全局列表 / 取消为后端缺口） ---------
  http.get(`${API}/runtimes/:id/tests`, guarded('tests:read', async ({ requestId }, { request, params }) => {
    const rt = runtimes.find((r) => r.id === params.id)
    if (!rt) return fail(404, 'NOT_FOUND', 'Runtime 不存在')
    const url = new URL(request.url)
    for (const t of tests) if (t.runtime_id === rt.id) advanceTest(t)
    const page = paginate(tests, url, {
      filter: (t) => t.runtime_id === rt.id,
      sortFields: { created_at: (t) => t.created_at },
      defaultSort: 'created_at',
    })
    // 镜像后端 serialize()：业务字段投影（缺字段 → unknown/not_evaluated/unverified/[]）
    return okPage({ ...page, items: page.items.map(projectTestOut) }, requestId)
  })),

  http.get(`${API}/tests/:id`, guarded('tests:read', async ({ requestId }, { params }) => {
    const t = tests.find((x) => x.id === params.id)
    if (!t) return fail(404, 'NOT_FOUND', '测试不存在')
    advanceTest(t)
    return ok(projectTestOut(t), requestId)
  })),

  http.post(`${API}/runtimes/:id/tests`, guarded('tests:write', async (ctx, { request, params }) => {
    const rt = runtimes.find((r) => r.id === params.id)
    if (!rt) return fail(404, 'NOT_FOUND', 'Runtime 不存在')
    if (!hasRuntimeScope(ctx.user, rt)) return fail(403, 'FORBIDDEN', '超出角色资源范围')
    if (rt.status !== 'online' && rt.status !== 'degraded')
      return fail(409, 'STATE', 'Runtime 不在线，无法执行测试')
    const body = (await request.json()) as CreateTestRequest
    const timeoutErr = validateTestTimeout(body.timeout_seconds)
    // N-M1：契约 timeout_seconds le=300；后端 RequestValidationError → 400（实机验证），镜像之。
    if (timeoutErr) return fail(400, 'VALIDATION_ERROR', timeoutErr)
    // R2-MINOR + D1-INFO-1：后端 prompt 有默认值且无空串规则（schemas.py:667）→ 缺字段在后端不可达；
    // 空白串（''/'   '）后端会原样接受，mock 用 !prompt?.trim() 统一判 400 属「前端更严」（不放行脏数据）；
    // 状态码按实机口径取 400（errors.py:151-161 全局 RequestValidationError → 400）。
    if ((body.level === 'agent_e2e' || body.level === 'release_smoke') && !body.prompt?.trim())
      return fail(400, 'VALIDATION_ERROR', 'E2E/冒烟测试必须提供测试提示词')
    // FA-03：execution_profile 校验镜像后端（枚举 400 VALIDATION_ERROR / capability 409 /
    // explicit+profile 400 / 已发布应用体 409 / 非 L4 400）
    // R1-MINOR-2：jobs.py:88-99 的前置条件不止 applied_version_id，还要求版本存在、
    // status=='published' 且 applied_body 非空 → 传入 mock 的已应用版本事实。
    const applied = rt.applied_version_id
      ? configVersions.find((v) => v.id === rt.applied_version_id) ?? null
      : null
    const profileErr = validateExecutionProfile(
      body,
      rt,
      applied ? { status: applied.status, body: applied.body as Record<string, unknown> | null } : null,
    )
    if (profileErr) return fail(profileErr.status, profileErr.code, profileErr.message)
    const test: TestRun = {
      id: nextId('test'),
      runtime_id: rt.id,
      level: body.level,
      level_label: body.level,
      mode: body.mode ?? 'direct',
      status: 'queued',
      request: { ...body },
      metrics: {
        model_calls: null, tool_rounds: null, ttft_ms: null, ttfv_ms: null, total_ms: null,
        recovery_calls: null, prompt_tokens: null, completion_tokens: null,
      },
      result: null,
      created_by: ctx.user.id,
      created_at: nowIso(),
      finished_at: null,
    }
    tests.unshift(test)
    scheduleTestPushes(test)
    auditSuccess(ctx, 'test.create', 'runtime', rt.id, { test_id: test.id, level: body.level, tool_policy: body.tool_policy }, rt.name)
    return ok(test, ctx.requestId)
  })),

  // --- Metrics（MetricOut 平铺信封；含 runtime_id） -------------------------------
  http.get(`${API}/runtimes/:id/metrics`, guarded('metrics:read', async ({ requestId }, { request, params }) => {
    const rt = runtimes.find((r) => r.id === params.id)
    if (!rt) return fail(404, 'NOT_FOUND', 'Runtime 不存在')
    const url = new URL(request.url)
    const bucketMinutes = Math.max(5, Number(url.searchParams.get('bucket_minutes') ?? 60))
    const hours = Math.min(72, Math.max(1, Number(url.searchParams.get('hours') ?? 24)))
    const count = Math.floor((hours * 60) / bucketMinutes)
    const rand = seededRandom(`${rt.id}:${bucketMinutes}`)
    const samples: MetricSample[] = []
    const now = Date.now()
    for (let i = count - 1; i >= 0; i--) {
      const bucketStart = new Date(now - i * bucketMinutes * 60_000).toISOString()
      const sampleCount = Math.floor(rand() * 40)
      const base = 300 + rand() * 200
      samples.push({
        runtime_id: rt.id,
        bucket_start: bucketStart,
        sample_count: sampleCount,
        ttft_p95_ms: sampleCount ? Math.round(base) : null,
        ttfv_p95_ms: sampleCount ? Math.round(base * 1.25) : null,
        total_p95_ms: sampleCount ? Math.round(base * 6 + rand() * 800) : null,
        model_calls_avg: sampleCount ? Number((1.5 + rand() * 2).toFixed(2)) : null,
        success_count: sampleCount ? Math.floor(sampleCount * (0.9 + rand() * 0.1)) : 0,
        error_count: sampleCount ? Math.floor(sampleCount * rand() * 0.08) : 0,
      })
    }
    return okPage(
      paginate(samples, url, {
        sortFields: { bucket_start: (s) => s.bucket_start },
        defaultSort: 'bucket_start',
      }),
      requestId,
    )
  })),

  // --- Logs（RuntimeLogOut 平铺信封；纯文本、已脱敏） ------------------------------
  http.get(`${API}/runtimes/:id/logs`, guarded('metrics:read', async ({ requestId }, { request, params }) => {
    const rt = runtimes.find((r) => r.id === params.id)
    if (!rt) return fail(404, 'NOT_FOUND', 'Runtime 不存在')
    const url = new URL(request.url)
    const rand = seededRandom(`${rt.id}:logs`)
    const sources = ['runner', 'provider', 'mcp', 'channel', 'gateway']
    const levels: LogEntry['level'][] = ['info', 'info', 'info', 'debug', 'warn', 'error']
    const messages = [
      'message received from wecom channel, session isolated per user',
      'model call finished, usage: prompt=1850 completion=240',
      'tool query_invoice executed in 320ms',
      'heartbeat ok, applied_config_sha256 verified',
      'provider retry 1/3 after transient 502',
      'secret reference resolved: [REDACTED]',
      'channel recv payload: <script>alert("xss")</script> —— 已按纯文本记录，禁止 HTML 渲染',
      'config reconcile: desired=v2 applied=v2 in_sync',
      'memory consolidation scheduled (workspace only)',
      'authorization header: Bearer [REDACTED]',
    ]
    const all: LogEntry[] = []
    const now = Date.now()
    for (let i = 0; i < 240; i++) {
      all.push({
        runtime_id: rt.id,
        ts: new Date(now - i * 45_000 - Math.floor(rand() * 20_000)).toISOString(),
        level: levels[Math.floor(rand() * levels.length)],
        source: sources[Math.floor(rand() * sources.length)],
        message: messages[Math.floor(rand() * messages.length)],
        operation_id: null,
      })
    }
    const level = url.searchParams.get('level')
    const keyword = url.searchParams.get('keyword')?.toLowerCase()
    const filtered = all.filter(
      (l) =>
        (!level || l.level === level) &&
        (!keyword || l.message.toLowerCase().includes(keyword)),
    )
    return okPage(
      paginate(filtered, url, {
        sortFields: { ts: (l) => l.ts },
        defaultSort: 'ts',
      }),
      requestId,
    )
  })),
]
