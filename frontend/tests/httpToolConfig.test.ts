// @vitest-environment jsdom
// t_59fa6533（v1.2 F2 W1-6）HTTP 工具前端配置 — 证伪用例（三层）
//
// 1. schema 单元证伪：tools.http_request 值域/类型/主机名语义逐字对齐后端
//    shared/protocols/config_schema.py（backend main d13db76）——含「缺键=关闭」、
//    「denied 永远优先」的数据面、「partial=True 也做语义校验」（config_service 口径）。
// 2. 快照镜像证伪：前端 HTTP_REQUEST_SCHEMA × tests/contract-snapshot/config_schema.py
//    键集/值域对拍（防手抄漂移）。
// 3. MSW 全链路证伪：建版/validate 走 http_request 语义错误；GET /audit-events
//    按 action/runtime/工具/时间过滤 + INVALID_TIME + 脱敏指纹（设计包 §12 grep 0 命中口径）。
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { setActivePinia, createPinia } from 'pinia'
import { afterAll, beforeAll, describe, expect, it, vi } from 'vitest'
import { setupServer } from 'msw/node'
import { configHandlers } from '@/mocks/handlers/config'
import { authHandlers } from '@/mocks/handlers/auth'
import { adminHandlers } from '@/mocks/handlers/admin'
import { resourceHandlers } from '@/mocks/handlers/resources'
import { DEMO_PASSWORD, initDb } from '@/mocks/db'
import { apiGet, apiList, apiPost } from '@/api/client'
import {
  CONFIG_BODY_GUIDE,
  HTTP_REQUEST_HOSTS_MAX_ITEMS,
  HTTP_REQUEST_HOST_MAX_LENGTH,
  HTTP_REQUEST_PER_RUN_MAX,
  HTTP_REQUEST_PER_RUN_MIN,
  HTTP_REQUEST_PORTS_DEFAULT,
  HTTP_REQUEST_PORTS_MAX_ITEMS,
  HTTP_REQUEST_REDIRECTS_MAX,
  HTTP_REQUEST_REDIRECTS_MIN,
  HTTP_REQUEST_RESPONSE_BYTES_MAX,
  HTTP_REQUEST_RESPONSE_BYTES_MIN,
  HTTP_REQUEST_SCHEMA,
  HTTP_REQUEST_TIMEOUT_MAX,
  HTTP_REQUEST_TIMEOUT_MIN,
  defaultRuntimeConfig,
  hostEntryError,
  httpRequestConfigErrors,
  normalizedHostKey,
  pyRepr,
  validateConfigBody,
} from '@/utils/configSchema'

/** 最小合法配置 + http_request 片段 */
function bodyWith(http: Record<string, unknown>): Record<string, unknown> {
  const body = defaultRuntimeConfig()
  body.tools = { ...(body.tools as Record<string, unknown>), http_request: http }
  return body
}

function errorsOf(http: Record<string, unknown>, partial = true): string[] {
  return validateConfigBody(bodyWith(http), partial).errors
}

describe('v1.2 F2 schema：tools.http_request 值域证伪（逐字对齐后端 config_schema）', () => {
  it('缺键=关闭：默认配置不带 http_request 且整体合法', () => {
    const body = defaultRuntimeConfig()
    expect((body.tools as Record<string, unknown>).http_request).toBeUndefined()
    expect(validateConfigBody(body, false).valid).toBe(true)
    // 空对象也合法（全字段可选；enabled 缺省 = false）
    expect(errorsOf({})).toEqual([])
    expect(errorsOf({ enabled: true })).toEqual([])
    expect(errorsOf({ enabled: false, allow_write: true })).toEqual([]) // 闸门是运行期语义，schema 不拦
  })

  it('enabled / allow_write 严格 boolean（字符串 "true" 拒绝）', () => {
    expect(errorsOf({ enabled: 'true' })).toContain("tools/http_request/enabled: 'true' is not of type 'boolean'")
    expect(errorsOf({ allow_write: 1 })).toContain("tools/http_request/allow_write: 1 is not of type 'boolean'")
  })

  it('timeout_seconds 1–30（number）：越界拒绝、边界接受、小数接受', () => {
    expect(errorsOf({ timeout_seconds: 0 })).toContain('tools/http_request/timeout_seconds: 0 is less than the minimum of 1')
    expect(errorsOf({ timeout_seconds: 31 })).toContain('tools/http_request/timeout_seconds: 31 is greater than the maximum of 30')
    expect(errorsOf({ timeout_seconds: 1 })).toEqual([])
    expect(errorsOf({ timeout_seconds: 30 })).toEqual([])
    expect(errorsOf({ timeout_seconds: 2.5 })).toEqual([]) // 后端 type=number
    expect(errorsOf({ timeout_seconds: '10' })).toContain("tools/http_request/timeout_seconds: '10' is not of type 'number'")
  })

  it('max_response_bytes 1024–262144（integer）', () => {
    expect(errorsOf({ max_response_bytes: 1023 })).toContain('tools/http_request/max_response_bytes: 1023 is less than the minimum of 1024')
    expect(errorsOf({ max_response_bytes: 262145 })).toContain('tools/http_request/max_response_bytes: 262145 is greater than the maximum of 262144')
    expect(errorsOf({ max_response_bytes: 1024 })).toEqual([])
    expect(errorsOf({ max_response_bytes: 262144 })).toEqual([])
    expect(errorsOf({ max_response_bytes: 1024.5 })).toContain("tools/http_request/max_response_bytes: 1024.5 is not of type 'integer'")
  })

  it('max_redirects 0–3 / max_requests_per_run 1–16', () => {
    expect(errorsOf({ max_redirects: -1 })).toContain('tools/http_request/max_redirects: -1 is less than the minimum of 0')
    expect(errorsOf({ max_redirects: 4 })).toContain('tools/http_request/max_redirects: 4 is greater than the maximum of 3')
    expect(errorsOf({ max_redirects: 0 })).toEqual([])
    expect(errorsOf({ max_redirects: 3 })).toEqual([])
    expect(errorsOf({ max_requests_per_run: 0 })).toContain('tools/http_request/max_requests_per_run: 0 is less than the minimum of 1')
    expect(errorsOf({ max_requests_per_run: 17 })).toContain('tools/http_request/max_requests_per_run: 17 is greater than the maximum of 16')
    expect(errorsOf({ max_requests_per_run: 1 })).toEqual([])
    expect(errorsOf({ max_requests_per_run: 16 })).toEqual([])
  })

  it('allowed_ports：默认 80/443 合法；空列表/越界/重复/超 16 项/非整数拒绝', () => {
    expect(errorsOf({ allowed_ports: [...HTTP_REQUEST_PORTS_DEFAULT] })).toEqual([])
    expect(errorsOf({ allowed_ports: [] })).toContain('tools/http_request/allowed_ports: [] should be non-empty')
    expect(errorsOf({ allowed_ports: [0] })).toContain('tools/http_request/allowed_ports/0: 0 is less than the minimum of 1')
    expect(errorsOf({ allowed_ports: [65536] })).toContain('tools/http_request/allowed_ports/0: 65536 is greater than the maximum of 65535')
    expect(errorsOf({ allowed_ports: [80, 80] })).toContain('tools/http_request/allowed_ports: [80, 80] has non-unique elements')
    const tooMany = Array.from({ length: HTTP_REQUEST_PORTS_MAX_ITEMS + 1 }, (_, i) => 1000 + i)
    expect(errorsOf({ allowed_ports: tooMany }).some((e) => e.startsWith('tools/http_request/allowed_ports:') && e.endsWith('is too long'))).toBe(true)
    expect(errorsOf({ allowed_ports: [80.5] })).toContain("tools/http_request/allowed_ports/0: 80.5 is not of type 'integer'")
  })

  it('主机列表：超 64 项 / 超 253 字符 / 非字符串拒绝（结构层）', () => {
    const tooMany = Array.from({ length: HTTP_REQUEST_HOSTS_MAX_ITEMS + 1 }, (_, i) => `h${i}.example.com`)
    expect(errorsOf({ allowed_hosts: tooMany }).some((e) => e.startsWith('tools/http_request/allowed_hosts:') && e.endsWith('is too long'))).toBe(true)
    const longHost = `${'a'.repeat(HTTP_REQUEST_HOST_MAX_LENGTH - 11)}.example.com` // 254 字符
    expect(longHost.length).toBe(HTTP_REQUEST_HOST_MAX_LENGTH + 1)
    expect(errorsOf({ denied_hosts: [longHost] }).some((e) => e.includes('is too long'))).toBe(true)
    expect(errorsOf({ allowed_hosts: [42] })).toContain("tools/http_request/allowed_hosts/0: 42 is not of type 'string'")
  })

  it('additionalProperties=false：未知键拒绝', () => {
    expect(errorsOf({ enabled: true, proxy: 'http://127.0.0.1:8080' })).toContain(
      "tools/http_request: Additional properties are not allowed ('proxy' was unexpected)",
    )
  })
})

describe('v1.2 F2 主机名语义证伪（_host_entry_error 逐字镜像）', () => {
  it('通配语义：只允许精确主机或 *. 前缀', () => {
    expect(hostEntryError('example.com')).toBeNull()
    expect(hostEntryError('*.example.com')).toBeNull()
    expect(hostEntryError('*')).toBe('不允许裸 * 通配（只允许精确主机或 *.example.com）')
    expect(hostEntryError('a*b.example.com')).toBe('只允许 *. 前缀通配（不接受 a*b / example.*）')
    expect(hostEntryError('example.*')).toBe('只允许 *. 前缀通配（不接受 a*b / example.*）')
    expect(hostEntryError('*.')).toBe('*. 前缀后必须有主机名')
  })

  it('scheme/路径/端口/空白/空串/点边界拒绝（错误文本逐字）', () => {
    expect(hostEntryError('https://a.com/x')).toBe('只写主机名，不要带 scheme/路径/端口/方括号（如 https://a.com/x、a.com:443）')
    expect(hostEntryError('a.com:443')).toBe('只写主机名，不要带 scheme/路径/端口/方括号（如 https://a.com/x、a.com:443）')
    expect(hostEntryError(' a.com')).toBe('不允许首尾空白')
    expect(hostEntryError('')).toBe('不能为空')
    expect(hostEntryError('.a.com')).toBe('主机名不能以 . 开头/结尾，也不能出现连续点')
    expect(hostEntryError('a..com')).toBe('主机名不能以 . 开头/结尾，也不能出现连续点')
    expect(hostEntryError('-a.com')).toBe("标签 '-a' 不能以 - 开头或结尾")
    expect(hostEntryError('a-.com')).toBe("标签 'a-' 不能以 - 开头或结尾")
    expect(hostEntryError(42)).toBe('必须是字符串')
  })

  it('归一后重复：大小写/尾点等价（denied 与 allowed 同规则）', () => {
    expect(normalizedHostKey('Example.com')).toBe('example.com')
    expect(normalizedHostKey('example.com.')).toBe('example.com')
    const errs = httpRequestConfigErrors(bodyWith({ allowed_hosts: ['Example.com', 'example.com'] }))
    expect(errs).toEqual(["tools/http_request/allowed_hosts/1: 'example.com' 与第 0 项归一后重复（HTTP_HOST_DUPLICATE）"])
    // 尾点主机名先被结构校验拒绝（后端 _host_entry_error 逐字：suffix.endswith('.')，d13db76 实测）；
    // normalizedHostKey 的 rstrip('.') 只用于归一化键，不放宽发布期结构校验
    const errs2 = httpRequestConfigErrors(bodyWith({ denied_hosts: ['example.com.', 'example.com'] }))
    expect(errs2).toEqual([
      'tools/http_request/denied_hosts/0: 主机名不能以 . 开头/结尾，也不能出现连续点（HTTP_HOST_FORMAT_INVALID）',
    ])
    // denied 与 allowed 同规则：大小写归一后重复
    const errs3 = httpRequestConfigErrors(bodyWith({ denied_hosts: ['Example.com', 'example.com'] }))
    expect(errs3).toEqual(["tools/http_request/denied_hosts/1: 'example.com' 与第 0 项归一后重复（HTTP_HOST_DUPLICATE）"])
    // 裸 * 的语义错误带 HTTP_HOST_FORMAT_INVALID 码
    expect(httpRequestConfigErrors(bodyWith({ allowed_hosts: ['*'] }))).toEqual([
      'tools/http_request/allowed_hosts/0: 不允许裸 * 通配（只允许精确主机或 *.example.com）（HTTP_HOST_FORMAT_INVALID）',
    ])
  })

  it('partial=True 也做语义校验（镜像 config_service.validate_config_body）；partial=False 合并不重叠', () => {
    const partial = validateConfigBody(bodyWith({ allowed_hosts: ['*'] }), true)
    expect(partial.valid).toBe(false)
    expect(partial.errors.some((e) => e.includes('HTTP_HOST_FORMAT_INVALID'))).toBe(true)
    const full = validateConfigBody(bodyWith({ allowed_hosts: ['*'] }), false)
    expect(full.valid).toBe(false)
    // schema 错误与语义错误互补不重叠（同一处错误不出现两种说法）
    expect(new Set(full.errors).size).toBe(full.errors.length)
    expect(full.errors.filter((e) => e.includes('HTTP_HOST_FORMAT_INVALID'))).toHaveLength(1)
  })
})

describe('v1.2 F2 快照镜像：前端 HTTP_REQUEST_SCHEMA × 后端 config_schema.py', () => {
  const py = readFileSync(resolve(__dirname, 'contract-snapshot/config_schema.py'), 'utf-8')

  it('http_request 属性键集逐字一致（9 键）', () => {
    const block = py.slice(py.indexOf('_HTTP_REQUEST_SCHEMA: dict'), py.indexOf('RUNTIME_CONFIG_SCHEMA: dict'))
    const backendKeys = [...block.matchAll(/^ {8}"(\w+)":/gm)].map((m) => m[1]).sort()
    const feKeys = Object.keys(HTTP_REQUEST_SCHEMA.properties ?? {}).sort()
    expect(feKeys).toEqual([
      'allow_write', 'allowed_hosts', 'allowed_ports', 'denied_hosts', 'enabled',
      'max_redirects', 'max_requests_per_run', 'max_response_bytes', 'timeout_seconds',
    ])
    expect(feKeys).toEqual(backendKeys)
    expect(block).toContain('"additionalProperties": False')
    expect(HTTP_REQUEST_SCHEMA.additionalProperties).toBe(false)
  })

  it('值域常量逐字一致（从快照解析，防手抄漂移）', () => {
    const num = (name: string): number => {
      const m = py.match(new RegExp(`^${name} = (\\d+)$`, 'm'))
      expect(m, `快照缺少常量 ${name}`).not.toBeNull()
      return Number(m![1])
    }
    expect(num('HTTP_REQUEST_HOSTS_MAX_ITEMS')).toBe(HTTP_REQUEST_HOSTS_MAX_ITEMS)
    expect(num('HTTP_REQUEST_HOST_MAX_LENGTH')).toBe(HTTP_REQUEST_HOST_MAX_LENGTH)
    expect(num('HTTP_REQUEST_PORTS_MAX_ITEMS')).toBe(HTTP_REQUEST_PORTS_MAX_ITEMS)
    expect(num('HTTP_REQUEST_TIMEOUT_MIN')).toBe(HTTP_REQUEST_TIMEOUT_MIN)
    expect(num('HTTP_REQUEST_TIMEOUT_MAX')).toBe(HTTP_REQUEST_TIMEOUT_MAX)
    expect(num('HTTP_REQUEST_RESPONSE_BYTES_MIN')).toBe(HTTP_REQUEST_RESPONSE_BYTES_MIN)
    expect(num('HTTP_REQUEST_RESPONSE_BYTES_MAX')).toBe(HTTP_REQUEST_RESPONSE_BYTES_MAX)
    expect(num('HTTP_REQUEST_REDIRECTS_MIN')).toBe(HTTP_REQUEST_REDIRECTS_MIN)
    expect(num('HTTP_REQUEST_REDIRECTS_MAX')).toBe(HTTP_REQUEST_REDIRECTS_MAX)
    expect(num('HTTP_REQUEST_PER_RUN_MIN')).toBe(HTTP_REQUEST_PER_RUN_MIN)
    expect(num('HTTP_REQUEST_PER_RUN_MAX')).toBe(HTTP_REQUEST_PER_RUN_MAX)
    expect(py).toContain('HTTP_REQUEST_PORTS_DEFAULT: tuple[int, ...] = (80, 443)')
    expect([...HTTP_REQUEST_PORTS_DEFAULT]).toEqual([80, 443])
    // timeout_seconds 后端 type=number（允许小数），不是 integer
    expect(py).toContain('"timeout_seconds": {\n            "type": "number"')
    expect((HTTP_REQUEST_SCHEMA.properties!.timeout_seconds as { type: string }).type).toBe('number')
  })
})

// ---------------------------------------------------------------------------
// MSW 全链路
// ---------------------------------------------------------------------------
vi.mock('@/views/LoginView.vue', () => ({ default: { render: () => null } }))

const server = setupServer(...authHandlers, ...configHandlers, ...resourceHandlers, ...adminHandlers)
beforeAll(async () => {
  await initDb()
  server.listen({ onUnhandledRequest: 'error' })
  setActivePinia(createPinia())
  await apiPost('/auth/login', { username: 'admin', password: DEMO_PASSWORD })
})
afterAll(() => server.close())

interface AuditEventRow {
  id: string; action: string; outcome: string; actor_type: string
  runtime_id?: string | null; target_type: string; target_id: string
  created_at: string; detail: Record<string, unknown>
}

describe('v1.2 F2 MSW 全链路：http_request 建版/validate', () => {
  it('合法 http_request 配置 → validate valid:true', async () => {
    const body = bodyWith({
      enabled: true,
      allowed_hosts: ['api.example.com', '*.corp.example.com'],
      denied_hosts: ['internal.corp.example.com'],
      allowed_ports: [80, 443],
      timeout_seconds: 10,
      max_response_bytes: 65536,
      max_redirects: 2,
      max_requests_per_run: 8,
    })
    const created = await apiPost<{ id: string }>('/config-versions', {
      template_id: 'tpl-global', body, change_summary: 'F2：HTTP 工具配置',
    })
    const v = await apiPost<{ valid: boolean; errors: string[] }>(`/config-versions/${created.id}/validate`, {})
    expect(v.valid).toBe(true)
    expect(v.errors).toEqual([])
  })

  it('非法主机名（裸 *）→ validate valid:false 且错误文本逐字（partial 也拦）', async () => {
    const body = bodyWith({ enabled: true, allowed_hosts: ['*'] })
    const created = await apiPost<{ id: string }>('/config-versions', {
      template_id: 'tpl-global', body, change_summary: 'F2：非法主机名',
    })
    const v = await apiPost<{ valid: boolean; errors: string[] }>(`/config-versions/${created.id}/validate`, {})
    expect(v.valid).toBe(false)
    expect(v.errors).toContain('tools/http_request/allowed_hosts/0: 不允许裸 * 通配（只允许精确主机或 *.example.com）（HTTP_HOST_FORMAT_INVALID）')
  })

  it('越界数值 → validate valid:false（timeout 31 / bytes 1023）', async () => {
    const body = bodyWith({ enabled: true, timeout_seconds: 31, max_response_bytes: 1023 })
    const created = await apiPost<{ id: string }>('/config-versions', {
      template_id: 'tpl-global', body, change_summary: 'F2：越界数值',
    })
    const v = await apiPost<{ valid: boolean; errors: string[] }>(`/config-versions/${created.id}/validate`, {})
    expect(v.valid).toBe(false)
    expect(v.errors).toContain('tools/http_request/timeout_seconds: 31 is greater than the maximum of 30')
    expect(v.errors).toContain('tools/http_request/max_response_bytes: 1023 is less than the minimum of 1024')
  })
})

describe('v1.2 F2 MSW 全链路：GET /audit-events 过滤 + 脱敏', () => {
  it('action=tool.http_request → 4 条工具审计（target_type=tool）', async () => {
    const page = await apiList<AuditEventRow>('/audit-events', { action: 'tool.http_request', page_size: 100 })
    expect(page.total).toBe(4)
    expect(page.items.every((e) => e.target_type === 'tool')).toBe(true)
    expect(page.items.map((e) => e.target_id).sort()).toEqual([
      'http_request', 'http_request', 'http_request', 'http_request_write',
    ])
  })

  it('runtime_id 过滤 → rt-fin-01 两条；与工具过滤组合 → 写工具一条', async () => {
    const byRuntime = await apiList<AuditEventRow>('/audit-events', { action: 'tool.http_request', runtime_id: 'rt-fin-01' })
    expect(byRuntime.total).toBe(2)
    expect(byRuntime.items.every((e) => e.runtime_id === 'rt-fin-01')).toBe(true)
    const write = await apiList<AuditEventRow>('/audit-events', {
      action: 'tool.http_request', target_type: 'tool', target_id: 'http_request_write',
    })
    expect(write.total).toBe(1)
    expect(write.items[0].detail.approval_id).toBe('apr-http-0001') // privileged 写必须带审批凭据
    expect(write.items[0].detail.risk_level).toBe('privileged')
  })

  it('时间范围过滤（服务端）：start/end 收窄到 0 条；非法时间 → 400 INVALID_TIME 逐字文案', async () => {
    const future = await apiList<AuditEventRow>('/audit-events', {
      action: 'tool.http_request', start: '2099-01-01T00:00:00Z',
    })
    expect(future.total).toBe(0)
    const wide = await apiList<AuditEventRow>('/audit-events', {
      action: 'tool.http_request', start: '2020-01-01T00:00:00Z', end: '2099-01-01T00:00:00Z',
    })
    expect(wide.total).toBe(4)
    await expect(apiGet('/audit-events', { start: '昨天' })).rejects.toMatchObject({
      status: 400,
      code: 'INVALID_TIME',
      message: '时间必须是 RFC3339（如 2026-11-27T03:40:00Z）',
    })
  })

  it('脱敏证伪（设计包 §12）：敏感头仅 sha256:16hex 指纹，明文 token/Authorization 零出现', async () => {
    const page = await apiList<AuditEventRow>('/audit-events', { action: 'tool.http_request', page_size: 100 })
    const serialized = JSON.stringify(page.items)
    // 明文凭证零出现（grep 0 命中口径）
    expect(serialized).not.toContain('Bearer ')
    expect(serialized).not.toContain('sk-live-')
    expect(serialized.toLowerCase()).not.toContain('"authorization": "bearer')
    for (const e of page.items) {
      const headers = (e.detail.sensitive_headers ?? {}) as Record<string, string>
      for (const fp of Object.values(headers)) {
        expect(fp).toMatch(/^sha256:[0-9a-f]{16}$/)
      }
      // TOOL_AUDIT 21 字段键集（shared/protocols/tool_audit.py EVENT_FIELDS）
      expect(Object.keys(e.detail).sort()).toEqual([
        'approval_id', 'blocked_reason', 'budget', 'bytes_read', 'call_id', 'duration_ms',
        'error_code', 'host', 'method', 'outcome', 'port', 'redirects', 'risk_level',
        'runtime_id', 'sensitive_headers', 'session_key', 'status', 'tool', 'truncated',
        'ts', 'url',
      ].sort())
      expect(e.actor_type).toBe('runtime') // 工具审计是 Runtime 行为，不伪装用户
    }
    // denied 永远优先的拦截记录可见（denied_hosts 命中 → HTTP_HOST_DENIED）
    const denied = page.items.find((e) => e.detail.error_code === 'HTTP_HOST_DENIED')
    expect(denied).toBeTruthy()
    expect(denied!.outcome).toBe('failure')
    expect(denied!.detail.status).toBeNull() // 未发出
    // 预算超限记录（max_requests_per_run=8 → 第 9 次被拦）
    const budget = page.items.find((e) => e.detail.error_code === 'HTTP_BUDGET_EXCEEDED')
    expect(budget).toBeTruthy()
    expect(budget!.detail.budget).toEqual({ sequence: 9, used: 8, limit: 8 })
  })
})

// ---------------------------------------------------------------------------
// R1（t_cf539f2f）MAJOR-1 / MINOR-2 回归（t_9fbfb83a）
// ---------------------------------------------------------------------------
describe('v1.2 F2 R1 MAJOR-1：方法枚举文案对齐后端 http_policy（读 GET/HEAD；写含 OPTIONS）', () => {
  it('CONFIG_BODY_GUIDE.tools.http_request：读工具 GET/HEAD；写工具 POST/PUT/PATCH/DELETE/OPTIONS', () => {
    const desc = CONFIG_BODY_GUIDE.find((g) => g.key === 'tools.http_request')!.desc
    expect(desc).toContain('http_request（GET/HEAD，read_only）')
    expect(desc).toContain('http_request_write（POST/PUT/PATCH/DELETE/OPTIONS，privileged）')
    // OPTIONS 只允许出现在写工具枚举（后端 READ_ONLY={GET,HEAD}；WRITE 含 OPTIONS，d13db76）
    expect(desc).not.toContain('GET/HEAD/OPTIONS')
    expect(desc.match(/OPTIONS/g)).toHaveLength(1)
    expect(desc).toContain('DELETE/OPTIONS')
    expect(desc).not.toContain('POST/PUT/PATCH/DELETE，')
  })
})

describe('v1.2 F2 R1 MINOR-2：pyRepr 控制字符转义逐字对齐 Python repr', () => {
  it('C0（\\t\\n\\r 除外）/DEL/C1 → \\xNN（backend repr 实测口径）', () => {
    expect(pyRepr('a\x1c')).toBe("'a\\x1c'")
    expect(pyRepr('a\x0b')).toBe("'a\\x0b'")
    expect(pyRepr('a\x7f')).toBe("'a\\x7f'")
    expect(pyRepr('a\x80')).toBe("'a\\x80'")
    expect(pyRepr('a\x9f')).toBe("'a\\x9f'")
    // 既有转义语义不变
    expect(pyRepr('a\tb')).toBe("'a\\tb'")
    expect(pyRepr('a\nb')).toBe("'a\\nb'")
    expect(pyRepr('a\rb')).toBe("'a\\rb'")
    expect(pyRepr("a'b")).toBe('"a\'b"')
  })
  it('主机名标签错误文案不再携带原样控制字符（_host_entry_error 逐字）', () => {
    expect(hostEntryError('a\x1c.com')).toBe("标签 'a\\x1c' 含非法字符（只允许字母/数字/-/_）")
    expect(hostEntryError('a\x0b.com')).toBe("标签 'a\\x0b' 含非法字符（只允许字母/数字/-/_）")
    expect(hostEntryError('a\x7f.com')).toBe("标签 'a\\x7f' 含非法字符（只允许字母/数字/-/_）")
    expect(httpRequestConfigErrors(bodyWith({ allowed_hosts: ['a\x1c.com'] }))).toEqual([
      "tools/http_request/allowed_hosts/0: 标签 'a\\x1c' 含非法字符（只允许字母/数字/-/_）（HTTP_HOST_FORMAT_INVALID）",
    ])
  })
})