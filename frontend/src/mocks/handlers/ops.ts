/** 操作 / 测试 / 指标 / 日志 handlers */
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
import { HIGH_RISK_OPERATIONS } from '@/utils/stateMachine'
import { validateTestTimeout } from '@/utils/validation'
import { API, auditSuccess, fail, guarded, ok, paginate } from '../helpers'
import { nextId, nodes, nowIso, operations, runtimes, seededRandom, tests, uuid } from '../db'
import { advanceOperation, advanceTest, scheduleOperationPushes, scheduleTestPushes } from '../jobs'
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
        (!runtimeId ||
          o.runtime_id === runtimeId ||
          ((o.request.target_runtime_ids as string[] | undefined)?.includes(runtimeId) ?? false)) &&
        (!status || o.status === status) &&
        (!opType || o.operation_type === opType),
      sortFields: { created_at: (o) => o.created_at },
      defaultSort: 'created_at',
    })
    return ok(page, requestId)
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
    const body = (await request.json()) as CreateOperationRequest & { simulate?: string }
    if (!body.reason?.trim()) return fail(422, 'VALIDATION_ERROR', '操作必须填写原因（审计要求）')
    if (rt.status === 'revoked') return fail(409, 'STATE', '已注销 Runtime 不可操作')
    const idem = request.headers.get('Idempotency-Key')
    if (!idem) return fail(422, 'IDEMPOTENCY_KEY_REQUIRED', '写操作必须携带 Idempotency-Key')
    const cached = idempotencyStore.get(idem)
    if (cached) {
      const existing = operations.find((o) => o.id === cached)
      if (existing) return ok(existing, ctx.requestId)
    }
    const op: Operation = {
      id: nextId('op'),
      runtime_id: rt.id,
      runtime_name: rt.name,
      node_id: rt.node_id,
      node_name: rt.node_name,
      operation_type: body.type,
      idempotency_key: idem,
      status: 'queued',
      phase: '',
      requested_by: ctx.user.id,
      requested_by_name: ctx.user.display_name,
      request: { ...body, in_flight_tasks_at_request: rt.in_flight_tasks },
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
    auditSuccess(ctx, `runtime.${body.type}`, 'runtime', rt.id, {
      operation_id: op.id,
      reason: body.reason,
      high_risk: HIGH_RISK_OPERATIONS.includes(body.type),
      in_flight_tasks: rt.in_flight_tasks,
    }, rt.name)
    return ok(op, ctx.requestId)
  })),

  http.post(`${API}/nodes/:id/operations`, guarded('runtimes:operate', async (ctx, { request, params }) => {
    const node = nodes.find((n) => n.id === params.id)
    if (!node) return fail(404, 'NOT_FOUND', 'Node 不存在')
    const body = (await request.json()) as CreateOperationRequest
    if (!body.reason?.trim()) return fail(422, 'VALIDATION_ERROR', '操作必须填写原因')
    const idem = request.headers.get('Idempotency-Key')
    if (!idem) return fail(422, 'IDEMPOTENCY_KEY_REQUIRED', '写操作必须携带 Idempotency-Key')
    const cached = idempotencyStore.get(idem)
    if (cached) {
      const existing = operations.find((o) => o.id === cached)
      if (existing) return ok(existing, ctx.requestId)
    }
    const op: Operation = {
      id: nextId('op'),
      runtime_id: null,
      runtime_name: null,
      node_id: node.id,
      node_name: node.name,
      operation_type: body.type,
      idempotency_key: idem,
      status: 'queued',
      phase: '',
      requested_by: ctx.user.id,
      requested_by_name: ctx.user.display_name,
      request: { ...body },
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
    auditSuccess(ctx, `node.${body.type}`, 'node', node.id, { operation_id: op.id, reason: body.reason }, node.name)
    return ok(op, ctx.requestId)
  })),

  // --- Tests --------------------------------------------------------------------
  http.get(`${API}/tests`, guarded('tests:read', async ({ requestId }, { request }) => {
    const url = new URL(request.url)
    for (const t of tests) advanceTest(t)
    const runtimeId = url.searchParams.get('runtime_id')
    const level = url.searchParams.get('level')
    const status = url.searchParams.get('status')
    const page = paginate(tests, url, {
      filter: (t) =>
        (!runtimeId || t.runtime_id === runtimeId) &&
        (!level || t.level === level) &&
        (!status || t.status === status),
      sortFields: { created_at: (t) => t.created_at },
      defaultSort: 'created_at',
    })
    return ok(page, requestId)
  })),

  http.get(`${API}/tests/:id`, guarded('tests:read', async ({ requestId }, { params }) => {
    const t = tests.find((x) => x.id === params.id)
    if (!t) return fail(404, 'NOT_FOUND', '测试不存在')
    advanceTest(t)
    return ok(t, requestId)
  })),

  http.post(`${API}/runtimes/:id/tests`, guarded('tests:write', async (ctx, { request, params }) => {
    const rt = runtimes.find((r) => r.id === params.id)
    if (!rt) return fail(404, 'NOT_FOUND', 'Runtime 不存在')
    if (!hasRuntimeScope(ctx.user, rt)) return fail(403, 'FORBIDDEN', '超出角色资源范围')
    if (rt.status !== 'online' && rt.status !== 'degraded')
      return fail(409, 'STATE', 'Runtime 不在线，无法执行测试')
    const body = (await request.json()) as CreateTestRequest & { simulate?: string }
    const timeoutErr = validateTestTimeout(body.timeout_seconds)
    if (timeoutErr) return fail(422, 'VALIDATION_ERROR', timeoutErr)
    if ((body.level === 'agent_e2e' || body.level === 'release_smoke') && !body.prompt?.trim())
      return fail(422, 'VALIDATION_ERROR', 'E2E/冒烟测试必须提供测试提示词')
    if (body.level === 'mcp' && !body.mcp_server_id)
      return fail(422, 'VALIDATION_ERROR', 'L3 测试必须选择 MCP Server')
    const test: TestRun = {
      id: nextId('test'),
      runtime_id: rt.id,
      runtime_name: rt.name,
      level: body.level,
      mode: body.mode,
      status: 'queued',
      request: body,
      metrics: {
        model_calls: null, tool_rounds: null, ttft_ms: null, ttfv_ms: null, total_ms: null,
        prompt_tokens: null, completion_tokens: null, tokens_estimated: false,
        tool_exec_ms: null, gateway_ack_ms: null, runner_overhead_ms: null,
      },
      result: { passed: null, finish_reason: null, final_answer: '', errors: [], checks: [], tools: [], trace: [], baseline_diff: null },
      created_by: ctx.user.id,
      created_by_name: ctx.user.display_name,
      created_at: nowIso(),
      finished_at: null,
    }
    tests.unshift(test)
    scheduleTestPushes(test)
    auditSuccess(ctx, 'test.create', 'runtime', rt.id, { test_id: test.id, level: body.level, tool_policy: body.tool_policy }, rt.name)
    return ok(test, ctx.requestId)
  })),

  http.post(`${API}/tests/:id\\:cancel`, guarded('tests:write', async (ctx, { params }) => {
    const t = tests.find((x) => x.id === params.id)
    if (!t) return fail(404, 'NOT_FOUND', '测试不存在')
    if (t.status !== 'queued' && t.status !== 'running')
      return fail(409, 'STATE', '仅排队/进行中的测试可取消')
    t.status = 'cancelled'
    t.finished_at = nowIso()
    t.result.finish_reason = 'cancelled'
    auditSuccess(ctx, 'test.cancel', 'test', t.id, {}, t.runtime_name)
    return ok(t, ctx.requestId)
  })),

  // --- Metrics ---------------------------------------------------------------------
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
    return ok({
      runtime_id: rt.id,
      bucket_minutes: bucketMinutes,
      sampling_note: `Mock 采样：${bucketMinutes} 分钟桶，P95 按桶内样本计算；TTFT=首 Token，TTFV=首个可见内容；Token 数来自 Provider usage，缺失时标记估算。`,
      samples,
    }, requestId)
  })),

  // --- Logs（纯文本、已脱敏） -----------------------------------------------------------
  http.get(`${API}/runtimes/:id/logs`, guarded('metrics:read', async ({ requestId }, { request, params }) => {
    const rt = runtimes.find((r) => r.id === params.id)
    if (!rt) return fail(404, 'NOT_FOUND', 'Runtime 不存在')
    const url = new URL(request.url)
    const rand = seededRandom(`${rt.id}:logs`)
    const components = ['runner', 'provider', 'mcp', 'channel', 'gateway']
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
        ts: new Date(now - i * 45_000 - Math.floor(rand() * 20_000)).toISOString(),
        level: levels[Math.floor(rand() * levels.length)],
        component: components[Math.floor(rand() * components.length)],
        message: messages[Math.floor(rand() * messages.length)],
        trace_id: rand() > 0.5 ? uuid() : null,
        request_id: rand() > 0.5 ? uuid() : null,
      })
    }
    const level = url.searchParams.get('level')
    const component = url.searchParams.get('component')
    const keyword = url.searchParams.get('keyword')?.toLowerCase()
    const filtered = all.filter(
      (l) =>
        (!level || l.level === level) &&
        (!component || l.component === component) &&
        (!keyword || l.message.toLowerCase().includes(keyword)),
    )
    const page = Math.max(1, Number(url.searchParams.get('page') ?? 1))
    const pageSize = Math.min(200, Math.max(1, Number(url.searchParams.get('page_size') ?? 50)))
    return ok({
      runtime_id: rt.id,
      redacted: true,
      items: filtered.slice((page - 1) * pageSize, page * pageSize),
      total: filtered.length,
      page,
      page_size: pageSize,
    }, requestId)
  })),
]