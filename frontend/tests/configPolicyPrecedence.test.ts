// @vitest-environment jsdom
/**
 * MAJOR-2（t_00ba0de4）效果用例：mock 生效解析镜像后端策略层优先级。
 *
 * 后端单源 console/services/config_service.py：
 *  - is_policy_template = scope_type=='runtime' && name=='runner-policy'
 *  - template_layer_precedence：策略层 = POLICY_LAYER_PRECEDENCE(10)，其它 = 0
 *  - 桶内排序 (precedence, name, id) → 策略层永远最后合并（已发布策略必然生效）
 *  - _layer_body：策略层只对 runner 段有权威，其余段继续继承 global/group
 *
 * 旧 mock 用 `.find()` 只取同作用域第一份 runtime 模板：当存在第二份命名
 * （如 runtime-config，字典序在 runner-policy 之后）时策略层被静默覆盖——
 * publish 返回 200 但策略不生效。本用例构造该场景，断言修复后策略生效。
 *
 * 自包含 seed（不改共享 db.ts，并行卡在途）：vitest 按文件隔离模块实例。
 */
import { describe, it, expect, beforeAll, afterAll } from 'vitest'
import { setupServer } from 'msw/node'
import { apiGet, apiPost } from '@/api/client'
import { authHandlers } from '@/mocks/handlers/auth'
import { configHandlers, buildEffective } from '@/mocks/handlers/config'
import { canonicalJsonString } from '@/utils/configSchema'
import {
  DEMO_PASSWORD, configVersions, configTemplates, runtimes, initDb, sha256Hex,
} from '@/mocks/db'
import type { ConfigBody, ConfigTemplate } from '@/api/types'

const server = setupServer(...authHandlers, ...configHandlers)

/** 推一份已发布版本（镜像 runnerPolicyContract.test.ts 的自包含 seed 形状） */
async function seedPublished(id: string, templateId: string, body: ConfigBody, summary: string) {
  const hash = await sha256Hex(canonicalJsonString(body))
  const now = new Date().toISOString()
  configVersions.push({
    id, template_id: templateId, version_no: 1, status: 'published', apply_status: '',
    schema_version: '1.0', body, body_sha256: hash, etag: hash,
    change_summary: summary, created_by: 'usr-editor', created_at: now, published_at: now,
    applied_at: null, rolled_back_at: null,
  })
}

/** 推一份 runtime 作用域模板（形状 ≡ db.ts tpl-global 种子） */
function seedRuntimeTemplate(id: string, name: string, scopeId: string) {
  const now = new Date().toISOString()
  const tpl: ConfigTemplate = {
    id, name, scope_type: 'runtime', scope_id: scopeId, schema_version: '1.0',
    created_by: 'usr-editor', body: {} as ConfigBody, created_at: now, updated_at: now,
  }
  configTemplates.push(tpl)
}

beforeAll(async () => {
  await initDb()
  // 专用 runtime（group_ids=[] 隔离分组层），复用既有 RuntimeInfo 形状
  const base = runtimes[0]
  runtimes.push({
    ...base, id: 'rt-maj2', name: 'MAJOR-2 策略优先级用例', group_ids: [],
    desired_version_id: null, applied_version_id: null,
  })
  // 关键：runtime-config 先入数组（旧 .find() 会命中它），runner-policy 后入。
  // 字典序 'runner-policy' < 'runtime-config'，但策略层显式优先级 10 → 新实现最后合并。
  seedRuntimeTemplate('tpl-maj2-rc', 'runtime-config', 'rt-maj2')
  seedRuntimeTemplate('tpl-maj2-rp', 'runner-policy', 'rt-maj2')
  // runtime-config：整份 body（runner.timeout=999 + provider.temperature=0.9）
  await seedPublished('cv-maj2-rc', 'tpl-maj2-rc', {
    runner: { timeout_seconds: 999 }, provider: { temperature: 0.9 },
  } as unknown as ConfigBody, '第二份 runtime 模板（字典序在策略之后）')
  // runner-policy：策略 body（runner.timeout=42 + provider.temperature=0.5，后者应被裁剪）
  await seedPublished('cv-maj2-rp', 'tpl-maj2-rp', {
    runner: { timeout_seconds: 42 }, provider: { temperature: 0.5 },
  } as unknown as ConfigBody, '已发布 Runner 策略')

  // 对照 runtime：只有 runtime-config（无策略）→ timeout 应为 999，证明 42 非硬编码
  runtimes.push({
    ...base, id: 'rt-maj2-nopol', name: 'MAJOR-2 无策略对照', group_ids: [],
    desired_version_id: null, applied_version_id: null,
  })
  seedRuntimeTemplate('tpl-maj2-nopol-rc', 'runtime-config', 'rt-maj2-nopol')
  await seedPublished('cv-maj2-nopol-rc', 'tpl-maj2-nopol-rc', {
    runner: { timeout_seconds: 999 }, provider: { temperature: 0.9 },
  } as unknown as ConfigBody, '无策略对照')

  server.listen({ onUnhandledRequest: 'error' })
  await apiPost('/auth/login', { username: 'admin', password: DEMO_PASSWORD })
})
afterAll(() => server.close())

describe('MAJOR-2 策略层优先级（runner 策略层 > 全局/其它 runtime 模板）', () => {
  it('buildEffective：已发布策略最后合并，runner.timeout 取策略值 42（非 runtime-config 999）', () => {
    const { body, layers } = buildEffective('rt-maj2')
    const runner = body.runner as Record<string, unknown>
    expect(runner.timeout_seconds).toBe(42)
    // 层序：global → runtime-config（优先级 0）→ runner-policy（优先级 10，最后）
    expect(layers[layers.length - 1].name).toBe('runner-policy')
    const names = layers.map((l) => l.name)
    expect(names.indexOf('runtime-config')).toBeLessThan(names.indexOf('runner-policy'))
    expect(names[0]).toBe('公司默认配置') // global 基底仍在
  })

  it('buildEffective：策略层只对 runner 段有权威，provider 继续继承 runtime-config（0.9 非策略 0.5）', () => {
    const { body } = buildEffective('rt-maj2')
    const provider = body.provider as Record<string, unknown>
    expect(provider.temperature).toBe(0.9)
  })

  it('对照：无策略 runtime 的 runner.timeout 仍为 runtime-config 999（证明优先级真实生效）', () => {
    const { body } = buildEffective('rt-maj2-nopol')
    expect((body.runner as Record<string, unknown>).timeout_seconds).toBe(999)
  })

  it('wire：GET /runtimes/rt-maj2/config:effective 下发策略生效 body + 策略层置末', async () => {
    const res = await apiGet<{ body: Record<string, any>; layers: Array<{ name: string }> }>(
      '/runtimes/rt-maj2/config:effective',
    )
    expect(res.body.runner.timeout_seconds).toBe(42)
    expect(res.body.provider.temperature).toBe(0.9)
    expect(res.layers[res.layers.length - 1].name).toBe('runner-policy')
  })
})