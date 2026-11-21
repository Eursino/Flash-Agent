// @vitest-environment jsdom
/**
 * 通道写入侧契约再对齐（t_ac432fa3，后端企微 3 MAJOR 修复后）：
 *  - MAJOR-02 runtime 归属：0/1/多 Runtime 自动归属规则、显式 id 404 RUNTIME_NOT_FOUND、
 *    多 Runtime 未显式选择 400 CHANNEL_RUNTIME_REQUIRED；PATCH 仅含 runtime_id 时重解析。
 *  - MAJOR-03 上限 16：第 17 条 400 CHANNEL_LIMIT_EXCEEDED（与 channels.maxItems 同源）。
 *  - bot_id strip 后跨通道唯一：409 CHANNEL_BOT_CONFLICT（排除自身）。
 *  - 未知 settings 键仍 400 INVALID_CHANNEL_SETTING（降级不回归）。
 *  - GET /config:effective channels 按归属过滤；历史 NULL 归属由最早创建 Runtime 兜底；
 *    模板残留 channels 被资源表覆盖/剔除（DEF-008）。
 * 单元层直测 channelContract 镜像函数；集成层走真实 MSW handlers × 真实 api client。
 */
import { setActivePinia, createPinia } from 'pinia'
import { afterAll, beforeAll, beforeEach, afterEach, describe, expect, it, vi } from 'vitest'
import { setupServer } from 'msw/node'
import { apiGet, apiPatch, apiPost, apiDelete, ApiError } from '@/api/client'
import { authHandlers } from '@/mocks/handlers/auth'
import { resourceHandlers } from '@/mocks/handlers/resources'
import { configHandlers } from '@/mocks/handlers/config'
import { opsHandlers } from '@/mocks/handlers/ops'
import { adminHandlers } from '@/mocks/handlers/admin'
import { deviceHandlers } from '@/mocks/handlers/device'
import { channels, DEMO_PASSWORD, initDb, runtimes } from '@/mocks/db'
import type { Channel, EffectiveConfig } from '@/api/types'
import {
  assertBotIdAvailable,
  assertChannelLimit,
  ChannelWriteError,
  channelsSectionForRuntime,
  legacyChannelOwner,
  MAX_CHANNELS,
  resolveChannelRuntimeScope,
} from '@/utils/channelContract'

vi.mock('@/views/LoginView.vue', () => ({ default: { render: () => null } }))

const server = setupServer(
  ...authHandlers,
  ...resourceHandlers,
  ...configHandlers,
  ...opsHandlers,
  ...adminHandlers,
  ...deviceHandlers,
)

/** 种子通道深快照：handler 会原地修改/增删，用例间必须还原 */
let channelsSnapshot: Channel[] = []

beforeAll(async () => {
  await initDb()
  server.listen({ onUnhandledRequest: 'error' })
  setActivePinia(createPinia())
  await apiPost('/auth/login', { username: 'admin', password: DEMO_PASSWORD })
})
afterAll(() => server.close())
beforeEach(() => {
  channelsSnapshot = JSON.parse(JSON.stringify(channels)) as Channel[]
})
afterEach(() => {
  channels.splice(0, channels.length, ...JSON.parse(JSON.stringify(channelsSnapshot)))
})

async function expectApiError(p: Promise<unknown>, status: number, code: string): Promise<ApiError> {
  const err = (await p.catch((e: unknown) => e)) as ApiError
  expect(err).toBeInstanceOf(ApiError)
  expect(err.status).toBe(status)
  expect(err.code).toBe(code)
  return err
}

/** 合法 wecom 创建体（settings 走契约键；bot_id 每次唯一避免 409） */
function wecomBody(name: string, botId: string, extra: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    name,
    channel_type: 'wecom',
    settings: { bot_id: botId, long_connection_url: 'wss://openws.work.weixin.qq.com' },
    ...extra,
  }
}

describe('resolveChannelRuntimeScope（镜像 _resolve_channel_runtime_scope）', () => {
  const rt = (id: string, created_at: string) => ({ id, created_at })
  it('0 个 Runtime：省略/null → null（合法历史形态）', () => {
    expect(resolveChannelRuntimeScope(null, [])).toBeNull()
    expect(resolveChannelRuntimeScope(undefined, [])).toBeNull()
  })
  it('恰好 1 个 Runtime：省略/null → 自动归属', () => {
    expect(resolveChannelRuntimeScope(null, [rt('rt-a', '2026-01-01T00:00:00Z')])).toBe('rt-a')
  })
  it('多个 Runtime：省略/null → 400 CHANNEL_RUNTIME_REQUIRED', () => {
    const list = [rt('rt-a', '2026-01-01T00:00:00Z'), rt('rt-b', '2026-01-02T00:00:00Z')]
    try {
      resolveChannelRuntimeScope(null, list)
      throw new Error('should have thrown')
    } catch (e) {
      expect(e).toBeInstanceOf(ChannelWriteError)
      expect((e as ChannelWriteError).status).toBe(400)
      expect((e as ChannelWriteError).code).toBe('CHANNEL_RUNTIME_REQUIRED')
    }
  })
  it('显式 id：存在 → 原样返回；不存在 → 404 RUNTIME_NOT_FOUND', () => {
    const list = [rt('rt-a', '2026-01-01T00:00:00Z'), rt('rt-b', '2026-01-02T00:00:00Z')]
    expect(resolveChannelRuntimeScope('rt-b', list)).toBe('rt-b')
    try {
      resolveChannelRuntimeScope('rt-nope', list)
      throw new Error('should have thrown')
    } catch (e) {
      expect((e as ChannelWriteError).status).toBe(404)
      expect((e as ChannelWriteError).code).toBe('RUNTIME_NOT_FOUND')
    }
  })
})

describe('assertChannelLimit / assertBotIdAvailable / legacyChannelOwner', () => {
  it('上限 16：15 放行、16 抛 400 CHANNEL_LIMIT_EXCEEDED', () => {
    expect(MAX_CHANNELS).toBe(16)
    expect(() => assertChannelLimit(15)).not.toThrow()
    try {
      assertChannelLimit(16)
      throw new Error('should have thrown')
    } catch (e) {
      expect((e as ChannelWriteError).status).toBe(400)
      expect((e as ChannelWriteError).code).toBe('CHANNEL_LIMIT_EXCEEDED')
    }
  })
  it('bot_id：strip 后冲突 409；排除自身；非 wecom / 空 bot_id 不检查', () => {
    const existing = [
      { id: 'c1', name: '占用者', channel_type: 'wecom', runtime_id: 'rt-a', settings: { bot_id: ' bot-x ' } },
    ]
    expect(() => assertBotIdAvailable({
      channelType: 'wecom', settings: { bot_id: 'bot-x' }, runtimeId: 'rt-b', channels: existing,
    })).toThrowError(/CHANNEL_BOT_CONFLICT|占用/)
    try {
      assertBotIdAvailable({ channelType: 'wecom', settings: { bot_id: 'bot-x' }, runtimeId: 'rt-b', channels: existing })
      throw new Error('should have thrown')
    } catch (e) {
      expect((e as ChannelWriteError).status).toBe(409)
      expect((e as ChannelWriteError).code).toBe('CHANNEL_BOT_CONFLICT')
    }
    // 排除自身（编辑场景）
    expect(() => assertBotIdAvailable({
      channelType: 'wecom', settings: { bot_id: 'bot-x' }, runtimeId: 'rt-a', excludeId: 'c1', channels: existing,
    })).not.toThrow()
    // 非 wecom 不检查
    expect(() => assertBotIdAvailable({
      channelType: 'cli', settings: { bot_id: 'bot-x' }, runtimeId: 'rt-b', channels: existing,
    })).not.toThrow()
    // 空 bot_id 不检查
    expect(() => assertBotIdAvailable({
      channelType: 'wecom', settings: { bot_id: '  ' }, runtimeId: 'rt-b', channels: existing,
    })).not.toThrow()
  })
  it('legacyChannelOwner：(created_at, id) 排序取最早', () => {
    const list = [
      { id: 'rt-b', created_at: '2026-01-01T00:00:00Z' },
      { id: 'rt-a', created_at: '2026-01-01T00:00:00Z' },
      { id: 'rt-c', created_at: '2025-12-31T00:00:00Z' },
    ]
    expect(legacyChannelOwner(list)).toBe('rt-c')
    expect(legacyChannelOwner(list.slice(0, 2))).toBe('rt-a')
    expect(legacyChannelOwner([])).toBeNull()
  })
  it('channelsSectionForRuntime：命中项 + 兜底承接者的 NULL 归属项；secret_ref 未绑定整键省略', () => {
    const rts = [{ id: 'rt-a', created_at: '2026-01-01T00:00:00Z' }, { id: 'rt-b', created_at: '2026-01-02T00:00:00Z' }]
    const chs = [
      { id: 'c1', name: 'A 的', channel_type: 'wecom', runtime_id: 'rt-a', settings: {}, created_at: '2026-01-01T00:00:00Z', secret_ref_id: 'sec-1' },
      { id: 'c2', name: 'B 的', channel_type: 'wecom', runtime_id: 'rt-b', settings: {}, created_at: '2026-01-02T00:00:00Z', secret_ref_id: null },
      { id: 'c3', name: '历史', channel_type: 'cli', runtime_id: null, settings: {}, created_at: '2026-01-03T00:00:00Z', secret_ref_id: null },
    ]
    const a = channelsSectionForRuntime('rt-a', chs, rts, { 'sec-1': '密钥一' })
    expect(a.map((c) => c.id)).toEqual(['c1', 'c3'])
    expect(a[0].secret_ref).toBe('sec-1')
    expect(a[0].secret_ref_name).toBe('密钥一')
    expect(a[1]).not.toHaveProperty('secret_ref')
    const b = channelsSectionForRuntime('rt-b', chs, rts)
    expect(b.map((c) => c.id)).toEqual(['c2'])
    expect(b[0]).not.toHaveProperty('secret_ref')
  })
})

describe('MSW 集成：POST/PATCH /channels 写入侧契约', () => {
  it('创建：显式归属 → 201 且读回 runtime_id 一致', async () => {
    const created = await apiPost<Channel>('/channels', wecomBody('契约对齐-归属', 'bot-align-1', { runtime_id: 'rt-fin-02' }))
    expect(created.runtime_id).toBe('rt-fin-02')
    const readBack = await apiGet<Channel>(`/channels/${created.id}`)
    expect(readBack.runtime_id).toBe('rt-fin-02')
    expect(readBack.settings.bot_id).toBe('bot-align-1')
  })
  it('创建：多 Runtime 未显式选择 → 400 CHANNEL_RUNTIME_REQUIRED', async () => {
    expect(runtimes.length).toBeGreaterThan(1)
    await expectApiError(apiPost('/channels', wecomBody('契约对齐-缺归属', 'bot-align-2')), 400, 'CHANNEL_RUNTIME_REQUIRED')
  })
  it('创建：未知 runtime_id → 404 RUNTIME_NOT_FOUND', async () => {
    await expectApiError(
      apiPost('/channels', wecomBody('契约对齐-坏归属', 'bot-align-3', { runtime_id: 'rt-nonexistent' })),
      404, 'RUNTIME_NOT_FOUND',
    )
  })
  it('创建：runtime_id 超 64 字符 → 400 VALIDATION_ERROR（pydantic 层实机口径，非 422）', async () => {
    const err = await expectApiError(
      apiPost('/channels', wecomBody('契约对齐-超长归属', 'bot-align-4', { runtime_id: 'x'.repeat(65) })),
      400, 'VALIDATION_ERROR',
    )
    expect(err.message).toBe('请求参数校验失败')
  })
  it('创建：同 bot_id（strip 后）→ 409 CHANNEL_BOT_CONFLICT', async () => {
    // 种子 chan-wecom 的 bot_id = mock-bot-finance
    const err = await expectApiError(
      apiPost('/channels', wecomBody('契约对齐-撞bot', '  mock-bot-finance  ', { runtime_id: 'rt-fin-02' })),
      409, 'CHANNEL_BOT_CONFLICT',
    )
    expect(err.message).toContain('企微财务机器人（Mock）')
  })
  it('创建：第 17 条 → 400 CHANNEL_LIMIT_EXCEEDED（MAJOR-03）', async () => {
    // 种子 2 条，补到 16 条（直接入数组，绕过 handler 以构造前置状态）
    while (channels.length < MAX_CHANNELS) {
      channels.push({
        id: `chan-fill-${channels.length}`, name: `填充通道-${channels.length}`, channel_type: 'cli',
        settings: {}, secret_ref_id: null, secret_configured: false, runtime_id: 'rt-fin-01',
        created_at: new Date().toISOString(), updated_at: new Date().toISOString(),
      })
    }
    expect(channels.length).toBe(16)
    const err = await expectApiError(
      apiPost('/channels', wecomBody('契约对齐-超限', 'bot-align-5', { runtime_id: 'rt-fin-01' })),
      400, 'CHANNEL_LIMIT_EXCEEDED',
    )
    expect(err.message).toContain('16')
    expect(channels.length).toBe(16) // 未落库
  })
  it('创建：未知 settings 键仍 400 INVALID_CHANNEL_SETTING（降级不回归）', async () => {
    await expectApiError(
      apiPost('/channels', {
        name: '契约对齐-未知键', channel_type: 'wecom',
        settings: { bot_id: 'bot-align-6', allow_from: ['old-key'] },
        runtime_id: 'rt-fin-01',
      }),
      400, 'INVALID_CHANNEL_SETTING',
    )
  })
  it('编辑：改归属 → 200 读回新值；未含 runtime_id → 保持原值', async () => {
    const created = await apiPost<Channel>('/channels', wecomBody('契约对齐-编辑', 'bot-align-7', { runtime_id: 'rt-fin-01' }))
    const moved = await apiPatch<Channel>(`/channels/${created.id}`, { runtime_id: 'rt-sup-01' })
    expect(moved.runtime_id).toBe('rt-sup-01')
    // 仅改名：不带 runtime_id，归属保持
    const renamed = await apiPatch<Channel>(`/channels/${created.id}`, { name: '契约对齐-编辑2' })
    expect(renamed.runtime_id).toBe('rt-sup-01')
    expect(renamed.name).toBe('契约对齐-编辑2')
  })
  it('编辑：显式 null 在多 Runtime 下重新触发自动归属 → 400 CHANNEL_RUNTIME_REQUIRED', async () => {
    const created = await apiPost<Channel>('/channels', wecomBody('契约对齐-置空', 'bot-align-8', { runtime_id: 'rt-fin-01' }))
    await expectApiError(apiPatch(`/channels/${created.id}`, { runtime_id: null }), 400, 'CHANNEL_RUNTIME_REQUIRED')
  })
  it('编辑：bot_id 撞其它通道 → 409；撞自身（排除）→ 200', async () => {
    const created = await apiPost<Channel>('/channels', wecomBody('契约对齐-编辑bot', 'bot-align-9', { runtime_id: 'rt-fin-01' }))
    await expectApiError(
      apiPatch(`/channels/${created.id}`, { settings: { bot_id: 'mock-bot-finance' } }),
      409, 'CHANNEL_BOT_CONFLICT',
    )
    const same = await apiPatch<Channel>(`/channels/${created.id}`, { settings: { bot_id: 'bot-align-9' } })
    expect(same.settings.bot_id).toBe('bot-align-9')
  })
  it('编辑：改名撞已存在名称 → 409 CHANNEL_NAME_TAKEN；同名/新名不查重（MINOR-02）', async () => {
    const created = await apiPost<Channel>('/channels', wecomBody('契约对齐-改名', 'bot-align-10', { runtime_id: 'rt-fin-01' }))
    // 种子 chan-wecom 的名称为「企微财务机器人（Mock）」
    const err = await expectApiError(
      apiPatch(`/channels/${created.id}`, { name: '企微财务机器人（Mock）' }),
      409, 'CHANNEL_NAME_TAKEN',
    )
    expect(err.message).toBe('Channel 名称已存在')
    const readBack = await apiGet<Channel>(`/channels/${created.id}`)
    expect(readBack.name).toBe('契约对齐-改名') // 409 未落库
    // 同名提交（未改名）不触发查重
    const same = await apiPatch<Channel>(`/channels/${created.id}`, { name: '契约对齐-改名' })
    expect(same.name).toBe('契约对齐-改名')
    // 改为全新名称成功
    const renamed = await apiPatch<Channel>(`/channels/${created.id}`, { name: '契约对齐-改名2' })
    expect(renamed.name).toBe('契约对齐-改名2')
  })
  it('GET/PATCH/DELETE 未知通道 → 404 CHANNEL_NOT_FOUND（MINOR-03：实机错误码，非 NOT_FOUND）', async () => {
    const errGet = await expectApiError(apiGet('/channels/chan-does-not-exist'), 404, 'CHANNEL_NOT_FOUND')
    expect(errGet.message).toBe('Channel 不存在')
    const errPatch = await expectApiError(apiPatch('/channels/chan-does-not-exist', { name: 'x' }), 404, 'CHANNEL_NOT_FOUND')
    expect(errPatch.message).toBe('Channel 不存在')
    const errDel = await expectApiError(apiDelete('/channels/chan-does-not-exist'), 404, 'CHANNEL_NOT_FOUND')
    expect(errDel.message).toBe('Channel 不存在')
  })
})

describe('MSW 集成：GET /config:effective channels 按归属过滤（DEF-008 / MAJOR-02）', () => {
  it('rt-fin-01：只含归属自己的 chan-wecom（覆盖模板残留 channels）', async () => {
    const eff = await apiGet<EffectiveConfig>('/runtimes/rt-fin-01/config:effective')
    const section = eff.body.channels as Array<{ id: string }>
    expect(section.map((c) => c.id)).toEqual(['chan-wecom'])
    // 模板残留的 {ref:'chan-wecom'} 形态被资源表形态覆盖
    expect(section[0]).toHaveProperty('channel_type', 'wecom')
    expect(section[0]).toHaveProperty('enabled', true)
    expect(section[0]).toHaveProperty('secret_ref', 'sec-wecom')
  })
  it('rt-dev-01（最早创建，兜底承接者）：含历史 NULL 归属的 chan-cli', async () => {
    // 种子 Runtime created_at 相同 → (created_at,id) 排序取最小 id = rt-dev-01
    expect(legacyChannelOwner(runtimes)).toBe('rt-dev-01')
    const eff = await apiGet<EffectiveConfig>('/runtimes/rt-dev-01/config:effective')
    const section = eff.body.channels as Array<{ id: string }>
    expect(section.map((c) => c.id)).toEqual(['chan-cli'])
  })
  it('rt-fin-02：无归属通道 → channels 键被显式剔除（模板残留不下发）', async () => {
    const eff = await apiGet<EffectiveConfig>('/runtimes/rt-fin-02/config:effective')
    expect(eff.body).not.toHaveProperty('channels')
  })
})