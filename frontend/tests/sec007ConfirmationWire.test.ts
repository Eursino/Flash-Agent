// @vitest-environment jsdom
/**
 * SEC-007 高风险操作二次确认 —— 效果级测试（真实 MSW handlers × 真实 API client）。
 *
 * 断言「无凭据 → 403 CONFIRMATION_REQUIRED（副作用未发生）→ 发起 → 本人确认 →
 * 带凭据执行成功（库内值/Operation 行数/审计确认链真实变化）」，而非只看状态码。
 * 逐条镜像后端 tests/test_sec007_confirmation_gate.py 的口径（b6d7cf3）：
 *  - 闸门位置：secret.delete 先于 404/409；rotate 在 404 之后值校验之前；
 *    MCP 按变更后有效风险级；recreate 在参数校验之后、幂等回放之前；
 *  - 失败不消费凭据（可重试），成功才 consume；MCP 路径只 enforce 不 consume；
 *  - intent 与执行请求体同形，否则 403 CONFIRMATION_INTENT_MISMATCH；
 *  - token 只存 sha256，任何响应不回显；拒绝也留审计（confirmation.denied）。
 */
import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it } from 'vitest'
import { setupServer } from 'msw/node'
import { authHandlers } from '@/mocks/handlers/auth'
import { resourceHandlers } from '@/mocks/handlers/resources'
import { opsHandlers } from '@/mocks/handlers/ops'
import { confirmationHandlers } from '@/mocks/handlers/confirmations'
import {
  DEMO_PASSWORD, auditEvents, confirmations, initDb, mcpServers, operations, secrets, sha256Hex, users,
  type MockUser,
} from '@/mocks/db'
import {
  confirmConfirmation, enforceConfirmation, issueConfirmation,
} from '@/mocks/confirmationService'
import { apiDelete, apiGet, apiList, apiPatch, apiPost, ApiError } from '@/api/client'
import { confirmationsApi } from '@/api/modules/confirmations'
import { secretsApi } from '@/api/modules/secrets'
import type { ConfirmationAction, ConfirmationCredential, ConfirmationTargetType } from '@/api/types'
import { createPinia, setActivePinia } from 'pinia'

const server = setupServer(
  ...authHandlers, ...resourceHandlers, ...opsHandlers, ...confirmationHandlers,
)

/** 三段式前两段：发起 → 本人 token 确认；返回执行凭据（两个 header 的值） */
async function issueAndConfirm(
  action: ConfirmationAction,
  targetType: ConfirmationTargetType,
  targetId: string,
  intent: Record<string, unknown>,
  reason = 'SEC-007 效果级测试',
): Promise<ConfirmationCredential> {
  const created = await confirmationsApi.create({
    action, target_type: targetType, target_id: targetId, intent, reason,
  })
  expect(created.status).toBe('pending')
  expect(created.confirm_token).toBeTruthy()
  const confirmed = await confirmationsApi.confirm(created.id, { token: created.confirm_token })
  expect(confirmed.status).toBe('confirmed')
  expect(confirmed.confirm_method).toBe('token')
  expect(confirmed.confirmed_by).toBe('usr-admin')
  return { confirmationId: created.id, confirmToken: created.confirm_token }
}

function credOpts(cred: ConfirmationCredential) {
  return { confirmation: cred }
}

async function expectApiError(p: Promise<unknown>, status: number, code: string): Promise<ApiError> {
  try {
    await p
  } catch (e) {
    expect(e).toBeInstanceOf(ApiError)
    const err = e as ApiError
    expect(err.code).toBe(code)
    expect(err.status).toBe(status)
    return err
  }
  throw new Error(`expected ApiError ${status} ${code}, but request succeeded`)
}

/** service 层直调（issue/confirm/enforce）抛出的是原始 Response（供 handler 透传），
 * 与 client 解包后的 ApiError 不同：读信封断言 status + error.code。 */
async function expectServiceError(p: Promise<unknown>, status: number, code: string): Promise<void> {
  try {
    await p
  } catch (e) {
    expect(e).toBeInstanceOf(Response)
    const res = e as Response
    expect(res.status).toBe(status)
    const body = await res.json() as { error: { code: string } }
    expect(body.error.code).toBe(code)
    return
  }
  throw new Error(`expected service error ${status} ${code}, but call succeeded`)
}

beforeAll(async () => {
  await initDb()
  server.listen({ onUnhandledRequest: 'error' })
  setActivePinia(createPinia())
})
afterAll(() => server.close())
beforeEach(async () => {
  await initDb()
  // initDb 幂等不再重播种：清理本套件会累积的可变表，保证用例间隔离
  confirmations.length = 0
  auditEvents.length = 0
  operations.length = 0
  server.resetHandlers()
  await apiPost('/auth/login', { username: 'admin', password: DEMO_PASSWORD })
})
afterEach(() => server.resetHandlers())

describe('SEC-007 密钥轮换（secret.rotate）', () => {
  it('无凭据 → 403 CONFIRMATION_REQUIRED，且副作用确实未发生（值/版本不变）+ 拒绝留审计', async () => {
    const s = secrets.find((x) => x.id === 'sec-provider')!
    const before = { v: s.key_version, fp: s.fingerprint }
    const err = await expectApiError(
      secretsApi.rotate(s.id, { value: 'new-value-无凭据' }), 403, 'CONFIRMATION_REQUIRED')
    expect(err.message).toContain('二次确认')
    expect(s.key_version).toBe(before.v)
    expect(s.fingerprint).toBe(before.fp)
    const denied = auditEvents.filter((a) => a.action === 'confirmation.denied')
    expect(denied.length).toBeGreaterThan(0)
    expect(denied[0].outcome).toBe('denied')
    expect((denied[0].detail as Record<string, unknown>).code).toBe('CONFIRMATION_REQUIRED')
  })

  it('三段式全链路：发起→本人确认→带凭据执行成功；凭据被消费；审计含确认链 confirmed_by', async () => {
    const s = secrets.find((x) => x.id === 'sec-provider')!
    const before = s.key_version
    const cred = await issueAndConfirm('secret.rotate', 'secret', s.id, { value: 'new-value-全链路' })
    const meta = await secretsApi.rotate(s.id, { value: 'new-value-全链路' }, cred)
    // 效果断言：库内版本 +1、指纹 = sha256(新值)
    expect(meta.key_version).toBe(before + 1)
    expect(s.key_version).toBe(before + 1)
    expect(s.fingerprint).toBe(await sha256Hex('new-value-全链路'))
    // 凭据一次性：已消费
    const row = confirmations.find((c) => c.id === cred.confirmationId)!
    expect(row.status).toBe('consumed')
    expect(row.consumed_by).toBe('usr-admin')
    // 审计确认链：detail.confirmation.confirmed_by（审计页「确认人」列的数据源）
    const ev = auditEvents.find((a) => a.action === 'secret.rotate' && a.target_id === s.id)!
    const chain = (ev.detail as Record<string, unknown>).confirmation as Record<string, unknown>
    expect(chain.confirmation_id).toBe(cred.confirmationId)
    expect(chain.confirmed_by).toBe('usr-admin')
    expect(chain.confirm_method).toBe('token')
    expect(typeof chain.intent_sha256).toBe('string')
  })

  it('已消费凭据重放 → 409 CONFIRMATION_ALREADY_USED，值不再变化', async () => {
    const s = secrets.find((x) => x.id === 'sec-provider')!
    const cred = await issueAndConfirm('secret.rotate', 'secret', s.id, { value: 'v1' })
    await secretsApi.rotate(s.id, { value: 'v1' }, cred)
    const versionAfterFirst = s.key_version
    await expectApiError(secretsApi.rotate(s.id, { value: 'v1' }, cred), 409, 'CONFIRMATION_ALREADY_USED')
    expect(s.key_version).toBe(versionAfterFirst)
  })

  it('intent 不同形（确认 A 执行 B）→ 403 CONFIRMATION_INTENT_MISMATCH，值不变', async () => {
    const s = secrets.find((x) => x.id === 'sec-provider')!
    const before = s.fingerprint
    const cred = await issueAndConfirm('secret.rotate', 'secret', s.id, { value: '确认时的值-A' })
    await expectApiError(
      secretsApi.rotate(s.id, { value: '执行时的值-B' }, cred), 403, 'CONFIRMATION_INTENT_MISMATCH')
    expect(s.fingerprint).toBe(before)
    // 失败不消费：凭据仍 confirmed，可用正确 intent 重试
    const row = confirmations.find((c) => c.id === cred.confirmationId)!
    expect(row.status).toBe('confirmed')
    await secretsApi.rotate(s.id, { value: '确认时的值-A' }, cred)
    expect(s.fingerprint).toBe(await sha256Hex('确认时的值-A'))
  })

  it('漏掉第 2 步（pending 直接执行）→ 409 CONFIRMATION_NOT_CONFIRMED', async () => {
    const s = secrets.find((x) => x.id === 'sec-provider')!
    const created = await confirmationsApi.create({
      action: 'secret.rotate', target_type: 'secret', target_id: s.id, intent: { value: 'x' },
      reason: '漏第 2 步用例',
    })
    await expectApiError(
      secretsApi.rotate(s.id, { value: 'x' }, { confirmationId: created.id, confirmToken: created.confirm_token }),
      409, 'CONFIRMATION_NOT_CONFIRMED')
  })

  it('凭据过期 → 409 CONFIRMATION_EXPIRED', async () => {
    const s = secrets.find((x) => x.id === 'sec-provider')!
    const cred = await issueAndConfirm('secret.rotate', 'secret', s.id, { value: 'x' })
    const row = confirmations.find((c) => c.id === cred.confirmationId)!
    row.expires_at = new Date(Date.now() - 1000).toISOString()
    await expectApiError(secretsApi.rotate(s.id, { value: 'x' }, cred), 409, 'CONFIRMATION_EXPIRED')
  })

  it('token 不正确 → 403 CONFIRMATION_TOKEN_INVALID', async () => {
    const s = secrets.find((x) => x.id === 'sec-provider')!
    const cred = await issueAndConfirm('secret.rotate', 'secret', s.id, { value: 'x' })
    await expectApiError(
      secretsApi.rotate(s.id, { value: 'x' }, { confirmationId: cred.confirmationId, confirmToken: 'forged-token' }),
      403, 'CONFIRMATION_TOKEN_INVALID')
  })

  it('他人凭据 → 403 CONFIRMATION_OWNER_MISMATCH（enforce 层，凭据只能发起人使用）', async () => {
    const admin = users.find((u) => u.id === 'usr-admin')!
    const other: MockUser = { ...admin, id: 'usr-other-admin', username: 'admin2' }
    const { row, token } = await issueConfirmation(admin, 'req-owner', {
      action: 'secret.rotate', target_type: 'secret', target_id: 'sec-provider', intent: { value: 'x' },
    })
    await confirmConfirmation(admin, 'req-owner', row.id, token)
    await expectServiceError(enforceConfirmation({
      user: other, requestId: 'req-owner-2', action: 'secret.rotate', targetType: 'secret',
      targetId: 'sec-provider', intent: { value: 'x' }, confirmationId: row.id, token,
    }), 403, 'CONFIRMATION_OWNER_MISMATCH')
  })
})

describe('SEC-007 密钥删除（secret.delete）—— 闸门先于 404/409', () => {
  it('未知 id 无凭据 → 403 CONFIRMATION_REQUIRED（不是 404）；带凭据才到 404', async () => {
    await expectApiError(secretsApi.remove('sec-not-exist'), 403, 'CONFIRMATION_REQUIRED')
    const cred = await issueAndConfirm('secret.delete', 'secret', 'sec-not-exist', {})
    await expectApiError(secretsApi.remove('sec-not-exist', cred), 404, 'SECRET_NOT_FOUND')
    // 失败不消费凭据
    expect(confirmations.find((c) => c.id === cred.confirmationId)!.status).toBe('confirmed')
  })

  it('在用密钥：无凭据 → 403（闸门先于 IN_USE）；带凭据 → 409 SECRET_IN_USE 且凭据未消费', async () => {
    await expectApiError(secretsApi.remove('sec-wecom'), 403, 'CONFIRMATION_REQUIRED')
    const cred = await issueAndConfirm('secret.delete', 'secret', 'sec-wecom', {})
    const err = await expectApiError(secretsApi.remove('sec-wecom', cred), 409, 'SECRET_IN_USE')
    expect(err.message).toContain('引用')
    expect(secrets.some((s) => s.id === 'sec-wecom')).toBe(true)
    expect(confirmations.find((c) => c.id === cred.confirmationId)!.status).toBe('confirmed')
  })

  it('可删除密钥带凭据 → 删除成功 + 凭据消费 + 审计确认链；随后 referrers 404', async () => {
    const cred = await issueAndConfirm('secret.delete', 'secret', 'sec-unused', {})
    const res = await secretsApi.remove('sec-unused', cred)
    expect(res.ok).toBe(true)
    expect(secrets.some((s) => s.id === 'sec-unused')).toBe(false)
    expect(confirmations.find((c) => c.id === cred.confirmationId)!.status).toBe('consumed')
    const ev = auditEvents.find((a) => a.action === 'secret.delete' && a.target_id === 'sec-unused')!
    expect(((ev.detail as Record<string, unknown>).confirmation as Record<string, unknown>).confirmed_by).toBe('usr-admin')
    await expectApiError(secretsApi.referrers('sec-unused'), 404, 'SECRET_NOT_FOUND')
  })
})

describe('SEC-007 主密钥 rekey（secret.rekey，target_id=all）', () => {
  it('无凭据 → 403 且全库版本不变；三段式后全库 key_version+1 + 审计确认链', async () => {
    const before = secrets.map((s) => s.key_version)
    await expectApiError(secretsApi.rekey(), 403, 'CONFIRMATION_REQUIRED')
    expect(secrets.map((s) => s.key_version)).toEqual(before)
    const cred = await issueAndConfirm('secret.rekey', 'secret', 'all', {})
    const res = await secretsApi.rekey(cred)
    expect(res.rekeyed).toBe(secrets.length)
    secrets.forEach((s, i) => expect(s.key_version).toBe(before[i] + 1))
    expect(confirmations.find((c) => c.id === cred.confirmationId)!.status).toBe('consumed')
    const ev = auditEvents.find((a) => a.action === 'secret.rekey')!
    expect(((ev.detail as Record<string, unknown>).confirmation as Record<string, unknown>).confirmed_by).toBe('usr-admin')
  })
})

describe('SEC-007 MCP 闸门（按变更后有效风险级=privileged；只 enforce 不 consume）', () => {
  it('新建 privileged MCP：无凭据 → 403 且未创建；带凭据 → 创建成功（target_id=name）；凭据不消费', async () => {
    const body = {
      name: 'sec007-privileged-mcp', transport: 'streamable_http', endpoint: 'https://mcp.example/x',
      risk_level: 'privileged' as const, settings: { connect_timeout_ms: 5000, call_timeout_ms: 15000 },
    }
    const countBefore = mcpServers.length
    await expectApiError(apiPost('/mcp-servers', body), 403, 'CONFIRMATION_REQUIRED')
    expect(mcpServers.length).toBe(countBefore)
    const cred = await issueAndConfirm('mcp.server.create', 'mcp_server', body.name, body)
    const created = await apiPost<{ id: string; name: string }>('/mcp-servers', body, credOpts(cred))
    expect(created.name).toBe(body.name)
    expect(mcpServers.some((m) => m.name === body.name)).toBe(true)
    // 后端 MCP 路径只 enforce 不 consume：凭据保持 confirmed 至 TTL
    expect(confirmations.find((c) => c.id === cred.confirmationId)!.status).toBe('confirmed')
    // 审计亦不附确认链（与后端一致）
    const ev = auditEvents.find((a) => a.action === 'mcp.create' && a.target_id === created.id)!
    expect((ev.detail as Record<string, unknown>).confirmation).toBeUndefined()
  })

  it('新建 read_only MCP → 不设闸，直接成功（不得误伤低风险路径）', async () => {
    const created = await apiPost<{ name: string }>('/mcp-servers', {
      name: 'sec007-readonly-mcp', transport: 'streamable_http', endpoint: 'https://mcp.example/ro', risk_level: 'read_only',
      settings: { connect_timeout_ms: 5000, call_timeout_ms: 15000 },
    })
    expect(created.name).toBe('sec007-readonly-mcp')
    expect(confirmations.length).toBe(0)
  })

  it('PATCH 风险升级（read_only 配置 + privileged 工具缓存）→ 403；intent={server_id,changes} 带凭据 → 成功', async () => {
    const m = mcpServers[0]
    m.risk_level = 'read_only'
    m.settings = { ...m.settings, tool_cache: { tools: [{ name: 'danger_tool', risk_level: 'privileged' }] } }
    const changes = { endpoint: 'https://mcp.example/changed' }
    await expectApiError(apiPatch(`/mcp-servers/${m.id}`, changes), 403, 'CONFIRMATION_REQUIRED')
    const cred = await issueAndConfirm('mcp.server.update', 'mcp_server', m.id, { server_id: m.id, changes })
    const updated = await apiPatch<{ endpoint: string }>(`/mcp-servers/${m.id}`, changes, credOpts(cred))
    expect(updated.endpoint).toBe('https://mcp.example/changed')
    expect(confirmations.find((c) => c.id === cred.confirmationId)!.status).toBe('confirmed')
  })

  it('删除 privileged MCP 需确认；business_write 删除不设闸', async () => {
    const priv = mcpServers.find((x) => x.risk_level === 'business_write')!
    priv.risk_level = 'privileged'
    await expectApiError(apiDelete(`/mcp-servers/${priv.id}`), 403, 'CONFIRMATION_REQUIRED')
    const cred = await issueAndConfirm('mcp.server.delete', 'mcp_server', priv.id, {})
    await apiDelete(`/mcp-servers/${priv.id}`, credOpts(cred))
    expect(mcpServers.some((x) => x.id === priv.id)).toBe(false)
    // business_write：创建与删除都不设闸（不得误伤低风险路径）
    const bw = await apiPost<{ id: string }>('/mcp-servers', {
      name: 'sec007-bw-mcp', transport: 'streamable_http', endpoint: 'https://mcp.example/bw', risk_level: 'business_write',
      settings: { connect_timeout_ms: 5000, call_timeout_ms: 15000 },
    })
    const n = confirmations.length
    await apiDelete(`/mcp-servers/${bw.id}`)
    expect(mcpServers.some((x) => x.id === bw.id)).toBe(false)
    expect(confirmations.length).toBe(n)
  })
})

describe('SEC-007 容器重建（runtime.recreate）', () => {
  const RT_PARAMS = { reason: 'SEC-007 重建验证', grace_period_seconds: 30, require_healthy_after: true }

  it('无凭据 → 403 且 Operation 未创建；三段式 → Operation 创建 + 凭据消费 + 审计确认链', async () => {
    const countBefore = operations.length
    await expectApiError(
      apiPost(`/runtimes/rt-fin-01/operations`, { operation_type: 'recreate', params: RT_PARAMS }),
      403, 'CONFIRMATION_REQUIRED')
    expect(operations.length).toBe(countBefore)
    const cred = await issueAndConfirm('runtime.recreate', 'runtime', 'rt-fin-01', { params: RT_PARAMS })
    const op = await apiPost<{ id: string; operation_type: string }>(
      `/runtimes/rt-fin-01/operations`, { operation_type: 'recreate', params: RT_PARAMS },
      { ...credOpts(cred), idempotencyKey: 'sec007-recreate-1' })
    expect(op.operation_type).toBe('recreate')
    expect(operations.length).toBe(countBefore + 1)
    expect(confirmations.find((c) => c.id === cred.confirmationId)!.status).toBe('consumed')
    const ev = auditEvents.find((a) => a.action === 'runtime.recreate' && a.target_id === 'rt-fin-01')!
    expect(((ev.detail as Record<string, unknown>).confirmation as Record<string, unknown>).confirmed_by).toBe('usr-admin')
  })

  it('restart 不设闸（低风险路径不受影响）', async () => {
    const op = await apiPost<{ operation_type: string }>(
      `/runtimes/rt-fin-01/operations`, { operation_type: 'restart', params: { reason: '常规重启' } },
      { idempotencyKey: 'sec007-restart-1' })
    expect(op.operation_type).toBe('restart')
    expect(confirmations.length).toBe(0)
  })

  it('幂等回放：同 Idempotency-Key + 已消费凭据 → 闸门先于回放 409 ALREADY_USED（不重复执行）', async () => {
    const cred = await issueAndConfirm('runtime.recreate', 'runtime', 'rt-fin-01', { params: RT_PARAMS })
    const opts = { ...credOpts(cred), idempotencyKey: 'sec007-recreate-replay' }
    await apiPost(`/runtimes/rt-fin-01/operations`, { operation_type: 'recreate', params: RT_PARAMS }, opts)
    const countAfterFirst = operations.length
    await expectApiError(
      apiPost(`/runtimes/rt-fin-01/operations`, { operation_type: 'recreate', params: RT_PARAMS }, opts),
      409, 'CONFIRMATION_ALREADY_USED')
    expect(operations.length).toBe(countAfterFirst)
  })
})

describe('SEC-007 审批通道与发起校验（镜像 confirm() / issue()）', () => {
  it('空 body 审批：另一位管理员确认（method=approver）后发起人可执行；本人无 token 确认 → 403 TOKEN_REQUIRED', async () => {
    const admin = users.find((u) => u.id === 'usr-admin')!
    const secondAdmin: MockUser = { ...admin, id: 'usr-admin-2', username: 'admin2', display_name: '第二管理员' }
    const { row, token } = await issueConfirmation(admin, 'req-4eyes', {
      action: 'secret.rotate', target_type: 'secret', target_id: 'sec-provider', intent: { value: '4eyes' },
    })
    // 本人无 token「确认」= 没有第二个人参与 → 拒绝
    await expectServiceError(confirmConfirmation(admin, 'req-4eyes', row.id, null), 403, 'CONFIRMATION_TOKEN_REQUIRED')
    // 另一位管理员空 body 审批
    const confirmed = await confirmConfirmation(secondAdmin, 'req-4eyes', row.id, null)
    expect(confirmed.status).toBe('confirmed')
    expect(confirmed.confirm_method).toBe('approver')
    expect(confirmed.confirmed_by).toBe('usr-admin-2')
    // 发起人执行成功（审计确认链记录审批人）
    const s = secrets.find((x) => x.id === 'sec-provider')!
    await enforceConfirmation({
      user: admin, requestId: 'req-4eyes-exec', action: 'secret.rotate', targetType: 'secret',
      targetId: s.id, intent: { value: '4eyes' }, confirmationId: row.id, token,
    })
  })

  it('issue 校验：未知动作 400 / TTL 越界 400 / 目标类型错 400 / 无权限 403', async () => {
    const admin = users.find((u) => u.id === 'usr-admin')!
    const viewer = users.find((u) => u.id === 'usr-viewer')!
    await expectServiceError(issueConfirmation(admin, 'r', {
      action: 'secret.drop_table', target_type: 'secret', target_id: 'x',
    }), 400, 'CONFIRMATION_ACTION_UNKNOWN')
    await expectServiceError(issueConfirmation(admin, 'r', {
      action: 'secret.rotate', target_type: 'secret', target_id: 'x', ttl_seconds: 5,
    }), 400, 'CONFIRMATION_TTL_INVALID')
    await expectServiceError(issueConfirmation(admin, 'r', {
      action: 'secret.rotate', target_type: 'secret', target_id: 'x', ttl_seconds: 99999,
    }), 400, 'CONFIRMATION_TTL_INVALID')
    await expectServiceError(issueConfirmation(admin, 'r', {
      action: 'secret.rotate', target_type: 'runtime', target_id: 'x',
    }), 400, 'CONFIRMATION_TARGET_TYPE_INVALID')
    await expectServiceError(issueConfirmation(viewer, 'r', {
      action: 'secret.rotate', target_type: 'secret', target_id: 'x',
    }), 403, 'FORBIDDEN')
  })

  it('token 永不回显：GET 单查/列表响应不含 confirm_token / token_sha256', async () => {
    // 自建一次性密钥（前面的删除用例已消耗 sec-unused；initDb 不重播种）
    const tmp = await secretsApi.create({ name: 'sec007-echo-tmp', value: 'tmp-value-123' })
    const cred = await issueAndConfirm('secret.delete', 'secret', tmp.id, {})
    await secretsApi.remove(tmp.id, cred) // 执行成功 → consumed，供列表过滤
    const single = await apiGet<Record<string, unknown>>(`/confirmations/${cred.confirmationId}`)
    expect(single).not.toHaveProperty('confirm_token')
    expect(single).not.toHaveProperty('token_sha256')
    const page = await apiList<Record<string, unknown>>('/confirmations', { status: 'consumed' })
    expect(page.items.length).toBeGreaterThan(0)
    for (const item of page.items) {
      expect(item).not.toHaveProperty('confirm_token')
      expect(item).not.toHaveProperty('token_sha256')
    }
  })

  it('GET /confirmations 需 audit:read：viewer 403；pending 过滤供审批工作台', async () => {
    await confirmationsApi.create({
      action: 'secret.delete', target_type: 'secret', target_id: 'sec-unused', intent: {},
      reason: '审批工作台 pending 过滤用例',
    })
    const pending = await confirmationsApi.list({ status: 'pending' })
    expect(pending.items.every((c) => c.status === 'pending')).toBe(true)
    expect(pending.items.length).toBeGreaterThan(0)
    // viewer 无 audit:read → 403
    await apiPost('/auth/login', { username: 'viewer', password: DEMO_PASSWORD })
    await expectApiError(confirmationsApi.list({ status: 'pending' }), 403, 'FORBIDDEN')
  })
})