/**
 * DEF-009 契约漂移护栏：前端镜像必须与后端权威契约逐键一致。
 *
 * 权威来源：docs/contracts/openapi.json
 *   paths['/api/v1/channels/settings-schema'].get['x-channel-settings-contract']
 * （≡ backend shared/protocols/channel_schema.py ≡ GET /channels/settings-schema）。
 *
 * 后端契约变更（键名/类型/默认值/范围）会让本文件失败，
 * 强制前端同步更新 channelContract.ts —— 防止 DEF-009 类漂移再犯。
 */
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { describe, expect, it } from 'vitest'
import {
  CHANNEL_SETTINGS_CONTRACT,
  CHANNEL_TYPES,
  ChannelSettingError,
  channelDefaults,
  channelSettingsSchemaPayload,
  MAX_CHANNELS,
  normalizeChannelSettings,
} from '@/utils/channelContract'

const OPENAPI_PATH = fileURLToPath(new URL('../../../docs/contracts/openapi.json', import.meta.url))
const openapi = JSON.parse(readFileSync(OPENAPI_PATH, 'utf8')) as Record<string, any>
const contract = openapi.paths['/api/v1/channels/settings-schema'].get['x-channel-settings-contract']

describe('channelContract ≡ OpenAPI x-channel-settings-contract（逐键漂移护栏）', () => {
  it('通道类型集合一致', () => {
    expect([...CHANNEL_TYPES].sort()).toEqual(Object.keys(contract.channel_types).sort())
  })
  it('每个类型的键集 / 类型 / 默认值 / 范围 / deprecated 标记一致', () => {
    for (const t of CHANNEL_TYPES) {
      const expected = contract.channel_types[t]
      const specs = CHANNEL_SETTINGS_CONTRACT[t]
      expect(Object.keys(specs).sort(), `${t} keys`).toEqual(Object.keys(expected.keys).sort())
      for (const [key, spec] of Object.entries(specs)) {
        const e = expected.keys[key]
        expect(spec.type, `${t}.${key}.type`).toBe(e.type)
        expect(spec.default, `${t}.${key}.default`).toEqual(e.default)
        expect(spec.description, `${t}.${key}.description`).toBe(e.description)
        for (const field of ['minimum', 'maximum', 'max_length', 'max_items', 'deprecated', 'secret'] as const) {
          const ev = field === 'secret' ? e.secret_reference : e[field]
          expect(spec[field], `${t}.${key}.${field}`).toEqual(ev)
        }
        if (spec.type === 'endpoint') {
          expect(spec.schemes, `${t}.${key}.schemes`).toEqual(e.schemes)
        }
      }
      expect(channelDefaults(t), `${t} defaults`).toEqual(expected.defaults)
    }
  })
  it('settings-schema 响应镜像与内联契约深度相等（含 JSON Schema 片段）', () => {
    expect(channelSettingsSchemaPayload()).toEqual(contract)
  })
  it('未知键行为声明一致（400 INVALID_CHANNEL_SETTING）', () => {
    expect(contract.unknown_key_behavior.status).toBe(400)
    expect(contract.unknown_key_behavior.code).toBe('INVALID_CHANNEL_SETTING')
  })
})

/**
 * MINOR-04 漂移护栏：MAX_CHANNELS 不再只断言字面量 16，而是从后端单源
 * shared/protocols/config_schema.py 派生比对（channels.maxItems ≡ MAX_CHANNELS）。
 * openapi.json 未内联生效配置 channels.maxItems，故直接读后端常量文件
 * （与上方 openapi.json 护栏同为 monorepo 相对路径约定）。
 * 后端调高/调低上限时本用例失败，强制前端同步 channelContract.ts。
 */
const CONFIG_SCHEMA_PATH = fileURLToPath(
  new URL('../../../backend/flash-agent-backend/shared/protocols/config_schema.py', import.meta.url),
)

describe('MAX_CHANNELS ≡ 后端 config_schema.MAX_CHANNELS（MINOR-04 同源漂移护栏）', () => {
  const src = readFileSync(CONFIG_SCHEMA_PATH, 'utf8')
  it('前端常量与后端单源数值一致', () => {
    const m = /^MAX_CHANNELS\s*=\s*(\d+)\s*$/m.exec(src)
    expect(m, 'config_schema.py 必须定义 MAX_CHANNELS 常量').not.toBeNull()
    expect(MAX_CHANNELS).toBe(Number(m![1]))
  })
  it('生效配置 channels.maxItems 引用同一常量（非独立字面量）', () => {
    expect(src).toContain('"maxItems": MAX_CHANNELS')
    expect(src).toMatch(/"channels":\s*{\s*"type":\s*"array",\s*"maxItems":\s*MAX_CHANNELS/)
  })
})

describe('normalizeChannelSettings（镜像后端写入端语义）', () => {
  it('只归一化显式提交的键（不填默认值）', () => {
    expect(normalizeChannelSettings('wecom', { bot_id: 'b1' })).toEqual({ bot_id: 'b1' })
    expect(normalizeChannelSettings('wecom', {})).toEqual({})
    expect(normalizeChannelSettings('cli', null)).toEqual({})
  })
  it('未知键 → INVALID_CHANNEL_SETTING，文案与后端逐字一致', () => {
    try {
      normalizeChannelSettings('wecom', { allow_from: ['u'], retry_max: 3 })
      expect.unreachable('should throw')
    } catch (e) {
      expect(e).toBeInstanceOf(ChannelSettingError)
      expect((e as ChannelSettingError).code).toBe('INVALID_CHANNEL_SETTING')
      expect((e as ChannelSettingError).message).toBe("未知设置: ['allow_from', 'retry_max']")
    }
  })
  it('非法 channel_type → INVALID_CHANNEL_TYPE', () => {
    expect(() => normalizeChannelSettings('telegram', {})).toThrowError(ChannelSettingError)
    try {
      normalizeChannelSettings('telegram', {})
    } catch (e) {
      expect((e as ChannelSettingError).code).toBe('INVALID_CHANNEL_TYPE')
    }
  })
  it('宽松 coerce 镜像 Python：整数截断/整数字符串、bool(value)、str(value)', () => {
    expect(normalizeChannelSettings('wecom', { max_segment_chars: 1200.9 })).toEqual({ max_segment_chars: 1200 })
    expect(normalizeChannelSettings('wecom', { max_segment_chars: '1200' })).toEqual({ max_segment_chars: 1200 })
    expect(normalizeChannelSettings('wecom', { require_mention: 0 })).toEqual({ require_mention: false })
    expect(normalizeChannelSettings('wecom', { require_mention: 'yes' })).toEqual({ require_mention: true })
    expect(normalizeChannelSettings('wecom', { bot_id: 123 })).toEqual({ bot_id: '123' })
    expect(normalizeChannelSettings('wecom', { reconnect_max_seconds: '15.5' })).toEqual({ reconnect_max_seconds: 15.5 })
  })
  it('integer 拒 bool / 非整数字符串（镜像 Python int() 失败）', () => {
    expect(() => normalizeChannelSettings('wecom', { max_segment_chars: true })).toThrowError('max_segment_chars 必须是整数')
    expect(() => normalizeChannelSettings('wecom', { max_segment_chars: '12.5' })).toThrowError('max_segment_chars 必须是整数')
  })
  it('范围越界 → 后端原文案', () => {
    expect(() => normalizeChannelSettings('wecom', { reconnect_max_seconds: 31 }))
      .toThrowError('reconnect_max_seconds 必须在 1~30（需求硬上限 30 秒）')
    expect(() => normalizeChannelSettings('wecom', { max_segment_chars: 99 }))
      .toThrowError('max_segment_chars 必须在 100~4096')
    expect(() => normalizeChannelSettings('wecom', { dedupe_ttl_seconds: 29 }))
      .toThrowError('dedupe_ttl_seconds 超过范围')
  })
  it('白名单：空=不限制；条目不 trim、任意非空 ≤128 字符串', () => {
    expect(normalizeChannelSettings('wecom', { allowed_users: [] })).toEqual({ allowed_users: [] })
    expect(normalizeChannelSettings('wecom', { allowed_users: [' 张三 ', '*'] })).toEqual({ allowed_users: [' 张三 ', '*'] })
    expect(() => normalizeChannelSettings('wecom', { allowed_users: [''] })).toThrowError('allowed_users 含非法条目')
    expect(() => normalizeChannelSettings('wecom', { allowed_users: ['x'.repeat(129)] })).toThrowError('allowed_users 含非法条目')
    expect(() => normalizeChannelSettings('wecom', { allowed_users: 'not-a-list' })).toThrowError('allowed_users 必须是最多 500 项的数组')
  })
  it('endpoint：允许 query/fragment、拒非指定 scheme / 内嵌凭据 / 元数据地址', () => {
    expect(normalizeChannelSettings('wecom', { outbound_url: 'http://mock-wecom:8091/send?bot_id=b1#f' }))
      .toEqual({ outbound_url: 'http://mock-wecom:8091/send?bot_id=b1#f' })
    expect(normalizeChannelSettings('wecom', { long_connection_url: '  ws://mock-wecom:8091/ws  ' }))
      .toEqual({ long_connection_url: 'ws://mock-wecom:8091/ws' })
    expect(normalizeChannelSettings('wecom', { outbound_url: '' })).toEqual({ outbound_url: '' })
    expect(() => normalizeChannelSettings('wecom', { long_connection_url: 'http://x/ws' }))
      .toThrowError('long_connection_url 必须是 ws/wss URL')
    // MINOR-01：channel 端点按 spec schemes 拼装（http/https），区别于 Base URL 的 http(s)
    expect(() => normalizeChannelSettings('wecom', { outbound_url: 'ftp://host/x' }))
      .toThrowError('outbound_url 必须是 http/https URL')
    expect(() => normalizeChannelSettings('wecom', { outbound_url: 'http://u:***@host/x' }))
      .toThrowError('outbound_url 不允许内嵌用户名/密码')
    expect(() => normalizeChannelSettings('wecom', { outbound_url: 'http://169.254.169.254/x' }))
      .toThrowError('outbound_url 指向链路本地/云元数据地址（169.254.169.254），已拒绝')
    try {
      normalizeChannelSettings('wecom', { outbound_url: 'http://metadata.google.internal/x' })
      throw new Error('should have thrown')
    } catch (e) {
      expect((e as ChannelSettingError).code).toBe('INVALID_URL')
    }
  })
  it('deprecated 键（app_id/agent_id）仍可提交（兼容旧配置）', () => {
    expect(normalizeChannelSettings('wecom', { app_id: 'a', agent_id: 'g' })).toEqual({ app_id: 'a', agent_id: 'g' })
  })
})