// @vitest-environment jsdom
/**
 * CR-003（PV-005）回归：discover-models mock 必须与真实后端同构。
 *
 * 镜像对象（backend console/api/routes/resources.py::discover_provider_models
 * + services/provider_discovery.py，契约 docs/contracts/openapi.json）：
 *  1. 三模式成功：inline（base_url ± api_key）/ secret_ref / preset_id；
 *     auth_mode 判定 none/inline/secret_ref/preset_secret_ref；
 *  2. 互斥与解析错误码：DISCOVERY_TARGET_CONFLICT / DISCOVERY_TARGET_REQUIRED /
 *     DISCOVERY_CREDENTIAL_CONFLICT / PROVIDER_NOT_FOUND / SECRET_NOT_FOUND；
 *  3. URL 校验 INVALID_URL（scheme/内嵌凭据）与 pydantic 级 VALIDATION_ERROR；
 *  4. 上游错误分类：401→400 UNAUTHORIZED、超时→504 TIMEOUT、网络→502 NETWORK_ERROR、
 *     非兼容/空列表→502 INCOMPATIBLE、上游 5xx→502 UPSTREAM_ERROR；
 *  5. 权限镜像 require_any(providers:write, configs:write)：config_editor 放行、viewer 403；
 *  6. 成功/失败均审计 provider.preset.discover_models，detail 无密钥材料。
 *
 * MSW 无法真实外呼：上游结果按 hostname 场景标记模拟（与 Mock LLM ?scenario= 同名），
 * 真实 HTTP 链路由实机验证脚本覆盖（docs/evidence）。
 */
import { setActivePinia, createPinia } from 'pinia'
import { afterAll, beforeAll, describe, expect, it, vi } from 'vitest'
import { setupServer } from 'msw/node'
import { ApiError, apiList, apiPost, http } from '@/api/client'
import { providersApi } from '@/api/modules/providers'
import { authHandlers } from '@/mocks/handlers/auth'
import { resourceHandlers } from '@/mocks/handlers/resources'
import { configHandlers } from '@/mocks/handlers/config'
import { opsHandlers } from '@/mocks/handlers/ops'
import { adminHandlers } from '@/mocks/handlers/admin'
import { deviceHandlers } from '@/mocks/handlers/device'
import { DEMO_PASSWORD, initDb } from '@/mocks/db'
import type { AuditEvent, ProviderDiscoverModelsInput, ProviderModelsResult } from '@/api/types'

vi.mock('@/views/LoginView.vue', () => ({ default: { render: () => null } }))

const server = setupServer(
  ...authHandlers,
  ...resourceHandlers,
  ...configHandlers,
  ...opsHandlers,
  ...adminHandlers,
  ...deviceHandlers,
)

const INLINE_KEY = 'sk-unit-inline-9f3e7a2b' // 特征值：用于断言审计无密钥材料泄漏

beforeAll(async () => {
  await initDb()
  server.listen({ onUnhandledRequest: 'error' })
  setActivePinia(createPinia())
  await apiPost('/auth/login', { username: 'admin', password: DEMO_PASSWORD })
})
afterAll(() => server.close())

const login = (username: string) => apiPost('/auth/login', { username, password: DEMO_PASSWORD })

async function expectDiscoverError(
  body: ProviderDiscoverModelsInput,
  status: number,
  code: string,
): Promise<ApiError> {
  try {
    await providersApi.discoverModels(body)
  } catch (e) {
    expect(e).toBeInstanceOf(ApiError)
    const err = e as ApiError
    expect(err.status, `expected ${code}, got ${err.code}: ${err.message}`).toBe(status)
    expect(err.code).toBe(code)
    return err
  }
  throw new Error(`expected ${status} ${code} but discover succeeded`)
}

describe('CR-003 discover-models：成功路径（三模式 + auth_mode）', () => {
  it('inline 无密钥：信封同构、尾斜杠归一、models/count 一致', async () => {
    const res = await http.post('/provider-presets/discover-models', {
      base_url: 'http://mock-llm.local/v1/',
    })
    expect(res.status).toBe(200)
    // 单资源信封同构：{data, request_id}（与 GET /provider-presets/{id} 一致）
    expect(Object.keys(res.data).sort()).toEqual(['data', 'request_id'])
    expect(typeof res.data.request_id).toBe('string')
    const data = res.data.data as ProviderModelsResult
    expect(data.base_url).toBe('http://mock-llm.local/v1')
    expect(data.auth_mode).toBe('none')
    expect(data.preset_id).toBeNull()
    expect(data.upstream_status).toBe(200)
    expect(data.models?.length).toBeGreaterThan(0)
    expect(data.count).toBe(data.models?.length)
    for (const m of data.models ?? []) {
      expect(typeof m.id).toBe('string')
      expect(m.id.length).toBeGreaterThan(0)
    }
  })

  it('inline 携带 api_key → auth_mode=inline', async () => {
    const data = await providersApi.discoverModels({
      base_url: 'http://mock-llm.local/v1',
      api_key: INLINE_KEY,
    })
    expect(data.auth_mode).toBe('inline')
    expect(data.count).toBeGreaterThan(0)
  })

  it('secret_ref_id 引用已存 Secret → auth_mode=secret_ref', async () => {
    const data = await providersApi.discoverModels({
      base_url: 'http://mock-llm.local/v1',
      secret_ref_id: 'sec-provider',
    })
    expect(data.auth_mode).toBe('secret_ref')
  })

  it('preset_id 复用已存预设（含 Secret）→ auth_mode=preset_secret_ref', async () => {
    const data = await providersApi.discoverModels({ preset_id: 'prov-mock-qwen' })
    expect(data.auth_mode).toBe('preset_secret_ref')
    expect(data.preset_id).toBe('prov-mock-qwen')
    expect(data.base_url).toBeTruthy()
  })

  it('无密钥预设（CR-001）：创建不带 secret_ref_id → discover auth_mode=none', async () => {
    const created = await providersApi.create({
      name: 'unit-no-key-local',
      provider_kind: 'openai_compatible',
      base_url: 'http://localhost:8000/v1',
      model_id: 'qwen2.5-7b',
      options: { context_window_tokens: 32768, timeout_ms: 120000, max_tokens: 1024, stream: true, temperature: 0.2 },
    })
    expect(created.secret_configured).toBe(false)
    const data = await providersApi.discoverModels({ preset_id: created.id })
    expect(data.auth_mode).toBe('none')
    expect(data.preset_id).toBe(created.id)
  })
})

describe('CR-003 discover-models：互斥/解析/校验错误码', () => {
  it('preset_id 与 base_url 同传 → 400 DISCOVERY_TARGET_CONFLICT', async () => {
    await expectDiscoverError(
      { preset_id: 'prov-mock-qwen', base_url: 'http://mock-llm.local/v1' },
      400, 'DISCOVERY_TARGET_CONFLICT',
    )
  })

  it('两者皆空 → 400 DISCOVERY_TARGET_REQUIRED', async () => {
    await expectDiscoverError({}, 400, 'DISCOVERY_TARGET_REQUIRED')
  })

  it('api_key 与 secret_ref_id 同传 → 400 DISCOVERY_CREDENTIAL_CONFLICT', async () => {
    await expectDiscoverError(
      { base_url: 'http://mock-llm.local/v1', api_key: INLINE_KEY, secret_ref_id: 'sec-provider' },
      400, 'DISCOVERY_CREDENTIAL_CONFLICT',
    )
  })

  it('preset 不存在 → 404 PROVIDER_NOT_FOUND；secret 不存在 → 400 SECRET_NOT_FOUND', async () => {
    await expectDiscoverError({ preset_id: 'prov-nope' }, 404, 'PROVIDER_NOT_FOUND')
    await expectDiscoverError(
      { base_url: 'http://mock-llm.local/v1', secret_ref_id: 'sec-nope' },
      400, 'SECRET_NOT_FOUND',
    )
  })

  it('非 http(s) / 内嵌凭据 → 400 INVALID_URL', async () => {
    await expectDiscoverError({ base_url: 'ftp://mock-llm.local/v1' }, 400, 'INVALID_URL')
    await expectDiscoverError({ base_url: 'http://user:pass@mock-llm.local/v1' }, 400, 'INVALID_URL')
  })

  it('timeout_ms 越界/非整数、base_url 超长 → 400 VALIDATION_ERROR（pydantic 镜像）', async () => {
    const err = await expectDiscoverError(
      { base_url: 'http://mock-llm.local/v1', timeout_ms: 100 },
      400, 'VALIDATION_ERROR',
    )
    const fields = err.details.fields as Array<{ loc: string[] }>
    expect(fields.some((f) => f.loc.join('.') === 'body.timeout_ms')).toBe(true)
    await expectDiscoverError(
      { base_url: 'http://mock-llm.local/v1', timeout_ms: 'abc' as unknown as number },
      400, 'VALIDATION_ERROR',
    )
    await expectDiscoverError(
      { base_url: `http://mock-llm.local/${'a'.repeat(501)}` },
      400, 'VALIDATION_ERROR',
    )
  })
})

describe('CR-003 discover-models：上游错误分类（hostname 场景标记）', () => {
  it('401 → 400 PROVIDER_DISCOVERY_UNAUTHORIZED', async () => {
    await expectDiscoverError(
      { base_url: 'http://error-401.mock/v1', api_key: INLINE_KEY },
      400, 'PROVIDER_DISCOVERY_UNAUTHORIZED',
    )
  })

  it('超时 → 504 PROVIDER_DISCOVERY_TIMEOUT（文案含超时毫秒数）', async () => {
    const err = await expectDiscoverError(
      { base_url: 'http://timeout.mock/v1', timeout_ms: 3000 },
      504, 'PROVIDER_DISCOVERY_TIMEOUT',
    )
    expect(err.message).toContain('3000')
  })

  it('网络不可达 → 502 PROVIDER_DISCOVERY_NETWORK_ERROR', async () => {
    await expectDiscoverError(
      { base_url: 'http://unreachable.mock/v1' },
      502, 'PROVIDER_DISCOVERY_NETWORK_ERROR',
    )
  })

  it('非兼容/空列表 → 502 PROVIDER_DISCOVERY_INCOMPATIBLE（空列表文案明示）', async () => {
    await expectDiscoverError(
      { base_url: 'http://incompatible.mock/v1' },
      502, 'PROVIDER_DISCOVERY_INCOMPATIBLE',
    )
    const err = await expectDiscoverError(
      { base_url: 'http://empty.mock/v1' },
      502, 'PROVIDER_DISCOVERY_INCOMPATIBLE',
    )
    expect(err.message).toContain('未返回任何可用')
  })

  it('上游 5xx → 502 PROVIDER_DISCOVERY_UPSTREAM_ERROR；404 → INCOMPATIBLE', async () => {
    await expectDiscoverError(
      { base_url: 'http://error-500.mock/v1' },
      502, 'PROVIDER_DISCOVERY_UPSTREAM_ERROR',
    )
    await expectDiscoverError(
      { base_url: 'http://error-404.mock/v1' },
      502, 'PROVIDER_DISCOVERY_INCOMPATIBLE',
    )
  })
})

describe('CR-003 discover-models：RBAC 与审计', () => {
  it('viewer 无 configs:write/providers:write → 403 FORBIDDEN（镜像后端 errors.py）', async () => {
    await login('viewer')
    await expectDiscoverError(
      { base_url: 'http://mock-llm.local/v1' },
      403, 'FORBIDDEN',
    )
  })

  it('config_editor 有 configs:write → 放行（require_any 镜像）', async () => {
    await login('editor')
    const data = await providersApi.discoverModels({ base_url: 'http://mock-llm.local/v1' })
    expect(data.count).toBeGreaterThan(0)
    await login('admin')
  })

  it('成功/失败均留痕 provider.preset.discover_models，detail 无密钥材料', async () => {
    // 制造一次成功 + 一次失败（此前用例已产生，这里再补一对确保覆盖）
    await providersApi.discoverModels({ base_url: 'http://mock-llm.local/v1' })
    await expectDiscoverError({ base_url: 'http://unreachable.mock/v1' }, 502, 'PROVIDER_DISCOVERY_NETWORK_ERROR')

    const events = await apiList<AuditEvent>('/audit-events', {
      action: 'provider.preset.discover_models',
      page_size: 100,
    })
    expect(events.items.length).toBeGreaterThanOrEqual(2)
    const outcomes = new Set(events.items.map((e) => e.outcome))
    expect(outcomes.has('success')).toBe(true)
    expect(outcomes.has('failure')).toBe(true)
    for (const e of events.items) {
      expect(e.action).toBe('provider.preset.discover_models')
      expect(e.target_type).toBe('provider_preset')
      if (e.outcome === 'failure') {
        expect(typeof e.detail?.error_code).toBe('string')
      }
    }
    // 密钥材料零泄漏：内联 key 特征值与演示口令不得出现在任何审计记录中
    const dump = JSON.stringify(events.items)
    expect(dump).not.toContain(INLINE_KEY)
    expect(dump).not.toContain(DEMO_PASSWORD)
    expect(dump).not.toContain('"api_key"')
  })
})