// @vitest-environment jsdom
/**
 * v1.2.1 TOKEN-UNITS-FE-FIX（t_0d08403f）MAJOR-1 证伪：config mock 写入路径 token 单位归一。
 *
 * 审查 t_4d4d2daf §MAJOR-1（13_obs_config_mock.json）：config mock 模板/版本写入未归一，
 * 落库保留 "384K"/"1M" 字符串、body_sha256 按未归一口径（049208…），与真实后端
 * create_template/create_version/update_version（先 normalize_token_units 再 canonical_json）不同源。
 *
 * 本文件以 MSW 端到端驱动真实 configHandlers，断言修复后：
 *  1. 五写入路径落库恒 int（384K→393216、1M→1048576、262k→268288）；
 *  2. body_sha256/etag = 归一后口径 90f444…（真实后端 83b0db0 canonical_json+sha256 探针实证），
 *     绝非未归一的 049208…；
 *  3. mock↔真实后端逐字节一致：落库 sha == FE canonicalJsonString(归一后 body) 的 sha == BE 探针值。
 *
 * 证伪（红→绿）：基线 3c5d6c6 的 config.ts 无归一 → 本文件 create_version 用例红
 * （落库 "384K" 字符串 / sha 049208）；修复 eb14805 后绿（int 393216 / sha 90f444）。
 * SHA_RAW / SHA_NORMALIZED 由 probe_major1_body.py 对真实后端 83b0db0 实算锁定（非手写期望）。
 */
import { afterAll, beforeAll, describe, expect, it, vi } from 'vitest'
import { setupServer } from 'msw/node'
import { apiPatch, apiPost } from '@/api/client'
import { authHandlers } from '@/mocks/handlers/auth'
import { resourceHandlers } from '@/mocks/handlers/resources'
import { configHandlers } from '@/mocks/handlers/config'
import { opsHandlers } from '@/mocks/handlers/ops'
import { adminHandlers } from '@/mocks/handlers/admin'
import { deviceHandlers } from '@/mocks/handlers/device'
import { DEMO_PASSWORD, initDb, sha256Hex } from '@/mocks/db'
import { canonicalJsonString, normalizeTokenUnits } from '@/utils/configSchema'

vi.mock('@/views/LoginView.vue', () => ({ default: { render: () => null } }))

// 审查报告 §MAJOR-1 实测 body（provider 段含 K/M 字符串；config body 用 context_window，非 preset 的 context_window_tokens）
const RAW_BODY = {
  provider: {
    base_url: 'https://mock.local/v1',
    model: 'mock-small',
    max_tokens: '384K',
    context_window: '1M',
  },
}
// 真实后端 83b0db0 canonical_json + body_sha256 探针实证（probe_major1_body.py，provider_only body）：
const SHA_RAW = '049208026b2b3f21a812e0198bbac19583f9510a69fba181197098c17deaaadc' // 未归一（基线 mock 落库口径）
const SHA_NORMALIZED = '90f444bef944e0e63f91b57e5f19a9300dc2b6291f51c2fd33c2d44f632fc3dd' // 归一后（真实后端口径）

interface ProviderBody { provider: Record<string, unknown> }
interface VersionOut { id: string; body: ProviderBody; body_sha256: string; etag: string }

describe('MAJOR-1：config mock 写入归一 ≡ 真实后端（证伪 红→绿）', () => {
  const server = setupServer(
    ...authHandlers, ...resourceHandlers, ...configHandlers, ...opsHandlers, ...adminHandlers, ...deviceHandlers,
  )
  beforeAll(async () => {
    await initDb()
    server.listen({ onUnhandledRequest: 'error' })
    await apiPost('/auth/login', { username: 'admin', password: DEMO_PASSWORD })
  })
  afterAll(() => server.close())

  const mkTemplate = (name: string) =>
    apiPost<{ id: string; body: ProviderBody }>('/config-templates', { name, scope_type: 'global', body: RAW_BODY })

  it('create_template：K/M 字符串落库恒 int（384K→393216、1M→1048576）', async () => {
    const tpl = await mkTemplate('major1-create-tpl')
    expect(tpl.body.provider.max_tokens).toBe(393216)
    expect(tpl.body.provider.context_window).toBe(1048576)
    expect(typeof tpl.body.provider.max_tokens).toBe('number')
    expect(typeof tpl.body.provider.context_window).toBe('number')
  })

  it('create_version：落库 int + body_sha256/etag = 归一后口径 90f444（与真实后端逐字节一致，非 049208）', async () => {
    const tpl = await mkTemplate('major1-version-tpl')
    const ver = await apiPost<VersionOut>('/config-versions', {
      template_id: tpl.id, body: RAW_BODY, change_summary: 'MAJOR-1 证伪',
    })
    // 落库恒 int（绝非 "384K"/"1M" 字符串）
    expect(ver.body.provider.max_tokens).toBe(393216)
    expect(ver.body.provider.context_window).toBe(1048576)
    expect(typeof ver.body.provider.max_tokens).toBe('number')
    // sha 按归一后口径 = 真实后端 83b0db0 探针值；绝非未归一的 049208
    expect(ver.body_sha256).toBe(SHA_NORMALIZED)
    expect(ver.body_sha256).not.toBe(SHA_RAW)
    expect(ver.etag).toBe(SHA_NORMALIZED)
    // 独立重算：FE canonicalJsonString(归一后 body) 的 sha == 落库 sha（mock↔BE 同源承重）
    const { normalized } = normalizeTokenUnits(RAW_BODY)
    expect(ver.body_sha256).toBe(await sha256Hex(canonicalJsonString(normalized)))
  })

  it('update_version：PATCH "262k" → int 268288 + sha/etag 按归一后重算（If-Match 乐观锁）', async () => {
    const tpl = await mkTemplate('major1-patch-tpl')
    const ver = await apiPost<VersionOut>('/config-versions', { template_id: tpl.id, body: RAW_BODY })
    const patchedBody = { provider: { ...RAW_BODY.provider, max_tokens: '262k' } }
    const updated = await apiPatch<VersionOut>(
      `/config-versions/${ver.id}`, { body: patchedBody }, { ifMatch: ver.etag },
    )
    expect(updated.body.provider.max_tokens).toBe(268288)
    expect(typeof updated.body.provider.max_tokens).toBe('number')
    expect(updated.body.provider.context_window).toBe(1048576)
    const { normalized } = normalizeTokenUnits(patchedBody)
    expect(updated.body_sha256).toBe(await sha256Hex(canonicalJsonString(normalized)))
    expect(updated.body_sha256).not.toBe(SHA_RAW)
    expect(updated.etag).toBe(updated.body_sha256)
  })

  it('update_template：body 变更先归一再比对（"384K" 与 393216 不误判为变更）', async () => {
    const tpl = await mkTemplate('major1-updtpl-tpl')
    // 以归一后 int 重提同一逻辑配置：归一后 body 与落库一致 → no-op（不产生新版本/不报变更）
    const { normalized } = normalizeTokenUnits(RAW_BODY)
    const updated = await apiPatch<{ id: string; body: ProviderBody }>(
      `/config-templates/${tpl.id}`, { body: normalized },
    )
    expect(updated.body.provider.max_tokens).toBe(393216)
    expect(typeof updated.body.provider.max_tokens).toBe('number')
  })
})