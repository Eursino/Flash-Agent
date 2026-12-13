// @vitest-environment jsdom
/**
 * DEF-016 wire 级回归：真实 src/mocks handlers × 真实 api client。
 *
 * 缺陷复盘：密钥被 Provider/MCP/Channel 经 secret_ref_id 引用时，旧 UI 只看
 * SecretBinding，误报「无绑定，可安全删除」；后端删除守卫却返回 409。
 * 后端新增 GET /secrets/{id}/referrers（与删除守卫同源 secret_referrers()）。
 * 本文件断言 mock 逐字镜像该契约：
 *  1. 信封/键形与后端 OpenAPI 一致（DataEnvelope{data,request_id}，
 *     data={secret_id,references,references_count}，item={resource_type,resource_id,name}）；
 *  2. 引用判定：sec-wecom 无显式绑定但有 channel 配置引用（人类实测场景）；
 *  3. 排序镜像 list_referrers()：(类型序 provider→mcp→channel, name, resource_id)；
 *  4. 404 SECRET_NOT_FOUND / 403 FORBIDDEN（viewer 无 secrets:read）；
 *  5. 删除守卫同源：409 SECRET_IN_USE 的 details.references 与 GET referrers 逐条一致，
 *     文案逐字镜像后端；旧码 IN_USE/NOT_FOUND 不得再出现。
 */
import { setActivePinia, createPinia } from 'pinia'
import { afterAll, beforeAll, describe, expect, it, vi } from 'vitest'
import { setupServer } from 'msw/node'
import { apiDelete, apiGet, apiList, apiPost, http, ApiError } from '@/api/client'
import { authHandlers } from '@/mocks/handlers/auth'
import { resourceHandlers } from '@/mocks/handlers/resources'
import { configHandlers } from '@/mocks/handlers/config'
import { opsHandlers } from '@/mocks/handlers/ops'
import { adminHandlers } from '@/mocks/handlers/admin'
import { deviceHandlers } from '@/mocks/handlers/device'
import { confirmationHandlers } from '@/mocks/handlers/confirmations'
import { confirmationsApi } from '@/api/modules/confirmations'
import { DEMO_PASSWORD, initDb } from '@/mocks/db'
import type { SecretReferrers, ConfirmationCredential } from '@/api/types'

vi.mock('@/views/LoginView.vue', () => ({ default: { render: () => null } }))

const server = setupServer(
  ...authHandlers,
  ...resourceHandlers,
  ...configHandlers,
  ...opsHandlers,
  ...adminHandlers,
  ...deviceHandlers,
  ...confirmationHandlers,
)

beforeAll(async () => {
  await initDb()
  server.listen({ onUnhandledRequest: 'error' })
  setActivePinia(createPinia())
  await apiPost('/auth/login', { username: 'admin', password: DEMO_PASSWORD })
})
afterAll(() => server.close())

/** 原始 wire 响应（未经 client 解包），用于信封/键形断言。
 * http 为 axios 实例（baseURL 已含 /api/v1）；validateStatus 放行非 2xx 以读取错误信封。 */
async function rawJson(path: string): Promise<{ status: number; body: Record<string, unknown> }> {
  const res = await http.get(path, { validateStatus: () => true })
  return { status: res.status, body: res.data as Record<string, unknown> }
}

describe('DEF-016 GET /secrets/{id}/referrers —— 契约形状', () => {
  it('信封与键形逐字镜像 OpenAPI（DataEnvelope / SecretReferrersOut / SecretReferrerOut）', async () => {
    const { status, body } = await rawJson('/secrets/sec-wecom/referrers')
    expect(status).toBe(200)
    expect(Object.keys(body).sort()).toEqual(['data', 'request_id'])
    const data = body.data as Record<string, unknown>
    expect(Object.keys(data).sort()).toEqual(['references', 'references_count', 'secret_id'])
    expect(data.secret_id).toBe('sec-wecom')
    const refs = data.references as Array<Record<string, unknown>>
    expect(refs.length).toBe(data.references_count)
    for (const r of refs) expect(Object.keys(r).sort()).toEqual(['name', 'resource_id', 'resource_type'])
  })

  it('sec-wecom：无显式绑定，但经 secret_ref_id 被 chan-wecom 引用（人类实测缺陷场景）', async () => {
    const bindings = await apiList<{ id: string }>('/secret-bindings', { secret_id: 'sec-wecom' })
    expect(bindings.items).toHaveLength(0)
    const refs = await apiGet<SecretReferrers>('/secrets/sec-wecom/referrers')
    expect(refs.references_count).toBe(1)
    expect(refs.references).toEqual([
      { resource_type: 'channel', resource_id: 'chan-wecom', name: '企微财务机器人（Mock）' },
    ])
  })

  it('sec-provider：2 条 provider 引用，按 name 升序（镜像 list_referrers 排序）', async () => {
    const refs = await apiGet<SecretReferrers>('/secrets/sec-provider/referrers')
    expect(refs.references_count).toBe(2)
    expect(refs.references.map((r) => r.resource_id)).toEqual(['prov-mock-gpt', 'prov-mock-qwen'])
    expect(refs.references.every((r) => r.resource_type === 'provider')).toBe(true)
  })

  it('sec-mcp：1 条 mcp 引用；sec-unused：两来源皆空（可安全删除分支）', async () => {
    const mcp = await apiGet<SecretReferrers>('/secrets/sec-mcp/referrers')
    expect(mcp.references).toEqual([
      { resource_type: 'mcp', resource_id: 'mcp-crm', name: 'CRM 工单 MCP（Mock，含写工具）' },
    ])
    const unused = await apiGet<SecretReferrers>('/secrets/sec-unused/referrers')
    expect(unused.references).toEqual([])
    expect(unused.references_count).toBe(0)
    const bindings = await apiList<{ id: string }>('/secret-bindings', { secret_id: 'sec-unused' })
    expect(bindings.items).toHaveLength(0)
  })

  it('类型序优先于 name：provider 排在 mcp 之前（即使 mcp 名称字典序更前）', async () => {
    const secret = await apiPost<{ id: string }>('/secrets', { name: 'def016-order-secret', value: 'order-probe-value' })
    // mcp 名称刻意取 AAA 前缀（字典序在前），provider 取 ZZZ 前缀
    await apiPost('/mcp-servers', {
      name: 'AAA-order-mcp', transport: 'http', endpoint: 'http://127.0.0.1:9300/mcp',
      risk_level: 'read_only', secret_ref_id: secret.id,
      settings: { connect_timeout_ms: 5000, call_timeout_ms: 15000, allowed_tools: ['probe_tool'] },
    })
    await apiPost('/provider-presets', {
      name: 'ZZZ-order-prov', provider_kind: 'openai_compatible',
      base_url: 'http://127.0.0.1:9301/v1', model_id: 'mock-order',
      secret_ref_id: secret.id,
      options: { timeout_ms: 60000, max_tokens: 4096, temperature: 0.3, context_window_tokens: 32768, stream: true, enable_thinking: false, reasoning_effort: 'none', extra_params: {} },
    })
    const refs = await apiGet<SecretReferrers>(`/secrets/${secret.id}/referrers`)
    expect(refs.references.map((r) => r.resource_type)).toEqual(['provider', 'mcp'])
    expect(refs.references_count).toBe(2)
  })

  it('未知密钥 → 404 SECRET_NOT_FOUND「密钥不存在」（逐字镜像后端）', async () => {
    const { status, body } = await rawJson('/secrets/sec-not-exist/referrers')
    expect(status).toBe(404)
    expect((body.error as Record<string, unknown>).code).toBe('SECRET_NOT_FOUND')
    expect((body.error as Record<string, unknown>).message).toBe('密钥不存在')
  })
})

describe('DEF-016 删除守卫 —— 与 referrers 查询同源', () => {
  /** SEC-007（后端 b6d7cf3）：secret.delete 一律设闸且先于 404/409 守卫——
   * 删除类用例必须先走三段式取得一次性凭据，再断言删除守卫本身的语义。 */
  async function deleteCred(targetId: string): Promise<ConfirmationCredential> {
    const created = await confirmationsApi.create({
      action: 'secret.delete', target_type: 'secret', target_id: targetId,
      intent: {}, reason: 'DEF-016 回归：删除守卫测试',
    })
    await confirmationsApi.confirm(created.id, { token: created.confirm_token })
    return { confirmationId: created.id, confirmToken: created.confirm_token }
  }

  it('仅有配置引用（无绑定）→ 409 SECRET_IN_USE，details.references 与 GET 逐条一致', async () => {
    const refs = await apiGet<SecretReferrers>('/secrets/sec-wecom/referrers')
    // 删除前密钥仍在列表
    const before = await apiList<{ id: string }>('/secrets')
    expect(before.items.some((s) => s.id === 'sec-wecom')).toBe(true)
    let caught: ApiError | null = null
    try {
      await apiDelete('/secrets/sec-wecom', { confirmation: await deleteCred('sec-wecom') })
    } catch (e) {
      caught = e as ApiError
    }
    expect(caught).toBeInstanceOf(ApiError)
    expect(caught!.status).toBe(409)
    expect(caught!.code).toBe('SECRET_IN_USE')
    expect(caught!.message).toBe('密钥仍被 Provider / MCP / 通道引用，先解除引用再删除')
    const details = caught!.details as { references: unknown[]; references_count: number }
    expect(details.references).toEqual(refs.references)
    expect(details.references_count).toBe(refs.references_count)
    // 密钥未被删除
    const page = await apiList<{ id: string }>('/secrets')
    expect(page.items.some((s) => s.id === 'sec-wecom')).toBe(true)
  })

  it('有显式绑定 → 绑定分支优先：409「密钥仍被资源绑定，先解除绑定再删除」details.bindings=2', async () => {
    let caught: ApiError | null = null
    try {
      await apiDelete('/secrets/sec-provider', { confirmation: await deleteCred('sec-provider') })
    } catch (e) {
      caught = e as ApiError
    }
    expect(caught).toBeInstanceOf(ApiError)
    expect(caught!.status).toBe(409)
    expect(caught!.code).toBe('SECRET_IN_USE')
    expect(caught!.message).toBe('密钥仍被资源绑定，先解除绑定再删除')
    expect((caught!.details as { bindings: number }).bindings).toBe(2)
  })

  it('两来源皆空 → 删除成功；随后 referrers 查询 404', async () => {
    const res = await apiDelete<{ ok: boolean }>('/secrets/sec-unused', { confirmation: await deleteCred('sec-unused') })
    expect(res.ok).toBe(true)
    const page = await apiList<{ id: string }>('/secrets')
    expect(page.items.some((s) => s.id === 'sec-unused')).toBe(false)
    let caught: ApiError | null = null
    try {
      await apiGet('/secrets/sec-unused/referrers')
    } catch (e) {
      caught = e as ApiError
    }
    expect(caught!.status).toBe(404)
    expect(caught!.code).toBe('SECRET_NOT_FOUND')
  })

  it('删除未知密钥 → 404 SECRET_NOT_FOUND（旧 mock 的 NOT_FOUND 码不得再现）', async () => {
    let caught: ApiError | null = null
    try {
      await apiDelete('/secrets/sec-not-exist', { confirmation: await deleteCred('sec-not-exist') })
    } catch (e) {
      caught = e as ApiError
    }
    expect(caught!.status).toBe(404)
    expect(caught!.code).toBe('SECRET_NOT_FOUND')
    expect(caught!.message).toBe('密钥不存在')
  })
})

describe('DEF-016 权限 —— secrets:read（镜像后端端点守卫）', () => {
  it('viewer 无 secrets:read → GET referrers 403 FORBIDDEN', async () => {
    await apiPost('/auth/login', { username: 'viewer', password: DEMO_PASSWORD })
    let caught: ApiError | null = null
    try {
      await apiGet('/secrets/sec-wecom/referrers')
    } catch (e) {
      caught = e as ApiError
    }
    expect(caught).toBeInstanceOf(ApiError)
    expect(caught!.status).toBe(403)
    expect(caught!.code).toBe('FORBIDDEN')
    // 恢复 admin 会话（本文件后续无用例，保持卫生）
    await apiPost('/auth/login', { username: 'admin', password: DEMO_PASSWORD })
  })
})

describe('D2-INFO-2 POST /secret-bindings —— 绑定目标密钥不存在', () => {
  /** 后端 secret_service.py:259-263 bind_secret：db.get(Secret, secret_id) is None
   *  → ApiError(404, "SECRET_NOT_FOUND", "密钥不存在")。旧 mock 归 400 VALIDATION_ERROR。 */
  it('未知 secret_id → 404 SECRET_NOT_FOUND（实机口径，非 400 VALIDATION_ERROR）', async () => {
    let caught: ApiError | null = null
    try {
      await apiPost('/secret-bindings', {
        secret_id: 'sec-not-exist',
        resource_type: 'runtime',
        resource_id: 'rt-fin-01',
        purpose: 'D2-INFO-2 守卫',
      })
    } catch (e) {
      caught = e as ApiError
    }
    expect(caught).toBeInstanceOf(ApiError)
    expect(caught!.status).toBe(404)
    expect(caught!.code).toBe('SECRET_NOT_FOUND')
  })

  it('对照：已存在密钥 → 绑定成功（证明上一条非全局失败）', async () => {
    const secret = await apiPost<{ id: string }>('/secrets', {
      name: 'd2-info2-guard-secret', value: 'd2-info2-guard-value',
    })
    const binding = await apiPost<{ id: string; secret_id: string }>('/secret-bindings', {
      secret_id: secret.id,
      resource_type: 'runtime',
      resource_id: 'rt-fin-01',
      purpose: 'D2-INFO-2 对照',
    })
    expect(binding.secret_id).toBe(secret.id)
    const bindings = await apiList<{ id: string }>('/secret-bindings', { secret_id: secret.id })
    expect(bindings.items.some((b) => b.id === binding.id)).toBe(true)
  })
})