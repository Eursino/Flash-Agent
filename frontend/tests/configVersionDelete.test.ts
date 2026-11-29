// @vitest-environment jsdom
/**
 * D10（v1.1.2）wire 级证伪用例：DELETE /api/v1/config-versions/{id}。
 *
 * 后端单源 console/services/config_service.py::version_delete_blockers（backend main c16d9bc）：
 *  - 可删态 = draft/validated/retired（VERSION_DELETEABLE_STATUSES）；
 *  - 保护 = published/applying/applied 生命周期（审计与回滚锚点）、活跃灰度目标、
 *    历史灰度引用、Runtime desired/applied/last_good 引用；
 *  - 409 VERSION_DELETE_PROTECTED details = {version_id, template_id, version_no, status,
 *    blockers:[{code,message,guidance,...}], guidance:[...]}；成功 204 + 审计 config.version.delete。
 *
 * MSW 镜像文案逐字同源；数据模型差异（无配置分配表、灰度状态词表）在 handler 注释明示。
 * 自包含 seed（不改共享 db.ts）：vitest 按文件隔离模块实例。
 */
import { describe, it, expect, beforeAll, afterAll } from 'vitest'
import { setupServer } from 'msw/node'
import { apiDelete, apiList, apiPost, ApiError } from '@/api/client'
import { configApi } from '@/api/modules/config'
import { authHandlers } from '@/mocks/handlers/auth'
import { configHandlers } from '@/mocks/handlers/config'
import { CONTRACT_ROUTES } from '@/api/generated/contract-routes'
import {
  DEMO_PASSWORD, auditEvents, canaries, configTemplates, configVersions, runtimes, initDb, sha256Hex,
} from '@/mocks/db'
import type { Canary, ConfigBody, ConfigVersion } from '@/api/types'

const server = setupServer(...authHandlers, ...configHandlers)
const NOW = new Date().toISOString()

async function seedVersion(
  id: string, status: ConfigVersion['status'], applyStatus: ConfigVersion['apply_status'] = '',
): Promise<void> {
  const body = { runner: { timeout_seconds: 60 } } as unknown as ConfigBody
  const hash = await sha256Hex(JSON.stringify(body))
  configVersions.push({
    id, template_id: 'tpl-d10', version_no: configVersions.filter((v) => v.template_id === 'tpl-d10').length + 1,
    status, apply_status: applyStatus, schema_version: '1.0', body, body_sha256: hash, etag: hash,
    change_summary: `D10 用例 ${id}`, created_by: 'usr-editor', created_at: NOW,
    published_at: status === 'published' ? NOW : null, applied_at: applyStatus === 'applied' ? NOW : null,
    rolled_back_at: null,
  })
}

function seedCanary(id: string, versionId: string, status: string, phase: string): void {
  const c: Canary = {
    id, group_id: 'grp-finance', config_version_id: versionId, status, phase,
    applied_count: status === 'succeeded' ? 2 : 0, batch_size: 1, member_count: 2,
    members: ['rt-fin-01', 'rt-fin-02'], results: {}, created_at: NOW, updated_at: NOW,
  }
  canaries.push(c)
}

beforeAll(async () => {
  await initDb()
  configTemplates.push({
    id: 'tpl-d10', name: 'D10 删除用例模板', scope_type: 'global', scope_id: '', schema_version: '1.0',
    created_by: 'usr-editor', body: {} as ConfigBody, created_at: NOW, updated_at: NOW,
  })
  // 可删态（无引用）
  await seedVersion('cv-d10-draft', 'draft')
  await seedVersion('cv-d10-validated', 'validated')
  await seedVersion('cv-d10-retired', 'retired')
  // 生命周期保护
  await seedVersion('cv-d10-published', 'published')
  await seedVersion('cv-d10-applied', 'published', 'applied')
  // 可删态但被引用（证伪「可删态一定能删」）
  await seedVersion('cv-d10-canary-active', 'draft')
  await seedVersion('cv-d10-canary-done', 'validated')
  await seedVersion('cv-d10-lastgood', 'retired')
  // Runtime 引用：applied → cv-d10-applied；last_good → cv-d10-lastgood
  const base = runtimes[0]
  runtimes.push({
    ...base, id: 'rt-d10', name: 'D10 引用用例', group_ids: [],
    desired_version_id: 'cv-d10-applied', applied_version_id: 'cv-d10-applied',
    last_good_version_id: 'cv-d10-lastgood',
  })
  seedCanary('cn-d10-active', 'cv-d10-canary-active', 'in_progress', 'pilot')
  seedCanary('cn-d10-done', 'cv-d10-canary-done', 'succeeded', 'done')
  server.listen({ onUnhandledRequest: 'error' })
  await apiPost('/auth/login', { username: 'admin', password: DEMO_PASSWORD })
})
afterAll(() => server.close())

async function expectProtected(id: string): Promise<ApiError> {
  try {
    await apiDelete<void>(`/config-versions/${id}`)
  } catch (e) {
    expect(e).toBeInstanceOf(ApiError)
    const err = e as ApiError
    expect(err.status).toBe(409)
    expect(err.code).toBe('VERSION_DELETE_PROTECTED')
    return err
  }
  throw new Error(`版本 ${id} 应被保护拒删（409），实际删除成功`)
}

describe('D10 契约对齐', () => {
  it('CONTRACT_ROUTES 含 DELETE /api/v1/config-versions/{version_id}（与后端 c16d9bc 同步）', () => {
    expect(CONTRACT_ROUTES).toContainEqual({ method: 'delete', path: '/api/v1/config-versions/{version_id}' })
  })
})

describe('D10 删除成功（可删态且无引用 → 204 + 列表刷新 + 审计）', () => {
  it.each(['cv-d10-draft', 'cv-d10-validated', 'cv-d10-retired'])('%s 删除 → 204，列表不再含该版本', async (id) => {
    await apiDelete<void>(`/config-versions/${id}`)
    const page = await apiList<ConfigVersion>('/config-versions', { page_size: 100 })
    expect(page.items.map((v) => v.id)).not.toContain(id)
    const ev = auditEvents.find((a) => a.action === 'config.version.delete' && a.target_id === id)
    expect(ev, '应落审计 config.version.delete').toBeTruthy()
    const details = (ev as unknown as { detail: { before: { version_id: string }; after: { exists: boolean } } }).detail
    expect(details.before.version_id).toBe(id)
    expect(details.after.exists).toBe(false) // SEC-005：after 显式「已不存在」快照
  })
})

describe('D10 受保护拒删（409 VERSION_DELETE_PROTECTED + blockers/guidance 同源）', () => {
  it('published → VERSION_STATUS_PROTECTED（审计与回滚依赖该版本）', async () => {
    const err = await expectProtected('cv-d10-published')
    const d = err.details as { status: string; blockers: Array<{ code: string; message: string; guidance: string }>; guidance: string[] }
    expect(d.status).toBe('published')
    expect(d.blockers[0].code).toBe('VERSION_STATUS_PROTECTED')
    expect(d.blockers[0].message).toContain('已进入发布/下发链，不能直接删除（审计与回滚依赖该版本）')
    expect(d.blockers[0].guidance).toBe('先退役（POST /config-versions/{id}/retire）停用该版本，再删除')
    expect(d.guidance.length).toBeGreaterThan(0)
    expect(err.message).toContain('配置版本 v')
  })

  it('applied（published+apply_status）且被 Runtime applied 引用 → 双 blocker（状态保护 + RUNTIME_REFERENCED）', async () => {
    const err = await expectProtected('cv-d10-applied')
    const d = err.details as { status: string; blockers: Array<{ code: string; runtime_ids?: string[]; runtime_count?: number }> }
    expect(d.status).toBe('applied')
    const codes = d.blockers.map((b) => b.code)
    expect(codes).toContain('VERSION_STATUS_PROTECTED')
    expect(codes).toContain('RUNTIME_REFERENCED')
    const rt = d.blockers.find((b) => b.code === 'RUNTIME_REFERENCED')!
    expect(rt.runtime_ids).toContain('rt-d10')
    expect(rt.runtime_count).toBe(1)
  })

  it('draft 但为活跃灰度目标 → CANARY_ACTIVE（证伪：可删态 ≠ 一定能删）', async () => {
    const err = await expectProtected('cv-d10-canary-active')
    const d = err.details as { blockers: Array<{ code: string; canary_ids?: string[]; canary_statuses?: string[]; guidance: string }> }
    expect(d.blockers.map((b) => b.code)).toEqual(['CANARY_ACTIVE'])
    expect(d.blockers[0].canary_ids).toEqual(['cn-d10-active'])
    expect(d.blockers[0].canary_statuses).toEqual(['in_progress'])
    expect(d.blockers[0].guidance).toBe('先在灰度页推进完成或取消该灰度，再继续')
    // 版本仍在（拒删无副作用）
    expect(configVersions.some((v) => v.id === 'cv-d10-canary-active')).toBe(true)
  })

  it('validated 且仅被历史灰度引用 → v1.3 方案甲可删（CANARY_HISTORY 守卫废除）', async () => {
    // 历史灰度（终态）不再阻塞删除（FK ON DELETE SET NULL + config_version_no 快照留痕，见 v13 A2）
    await configApi.versions.remove('cv-d10-canary-done')
    expect(configVersions.some((x) => x.id === 'cv-d10-canary-done')).toBe(false)
  })

  it('retired 但被 Runtime last_good 引用 → RUNTIME_REFERENCED（证伪：retired ≠ 一定能删）', async () => {
    const err = await expectProtected('cv-d10-lastgood')
    const d = err.details as { blockers: Array<{ code: string; runtime_ids?: string[]; guidance: string }> }
    expect(d.blockers.map((b) => b.code)).toEqual(['RUNTIME_REFERENCED'])
    expect(d.blockers[0].runtime_ids).toEqual(['rt-d10'])
    expect(d.blockers[0].guidance).toContain('先把这些 Runtime 切到其他版本')
  })

  it('不存在的版本 → 404 VERSION_NOT_FOUND', async () => {
    try {
      await apiDelete<void>('/config-versions/cv-d10-nope')
      throw new Error('应 404')
    } catch (e) {
      expect((e as ApiError).status).toBe(404)
      expect((e as ApiError).code).toBe('VERSION_NOT_FOUND')
    }
  })
})

describe('D10 权限（configs:write）', () => {
  it('viewer（无 configs:write）→ 403，版本不受影响', async () => {
    await apiPost('/auth/login', { username: 'viewer', password: DEMO_PASSWORD })
    try {
      await apiDelete<void>('/config-versions/cv-d10-published')
      throw new Error('应 403')
    } catch (e) {
      expect((e as ApiError).status).toBe(403)
    }
    expect(configVersions.some((v) => v.id === 'cv-d10-published')).toBe(true)
  })
})

// ---------------------------------------------------------------------------
// v1.3 MINOR-4（t_d7910fb5）：CANARY_ACTIVE 文案 / retire blocker 顺序与后端
// v1.3/retire-delete-fix@bd6bc94（_version_active_canary_blocker /
// _version_runtime_reference_blocker / version_retire_blockers）逐字同源。
// ---------------------------------------------------------------------------
describe('v1.3 MINOR-4：CANARY_ACTIVE 文案与 retire blocker 顺序镜像后端 bd6bc94', () => {
  beforeAll(async () => {
    initDb()
    await apiPost('/auth/login', { username: 'admin', password: DEMO_PASSWORD })
  })

  it('删除路径：CANARY_ACTIVE message 逐字「该版本是活跃灰度的目标版本」（不再自数灰度条数）', async () => {
    const err = await expectProtected('cv-d10-canary-active')
    const d = err.details as { blockers: Array<{ code: string; message: string; guidance: string }> }
    const canary = d.blockers.find((b) => b.code === 'CANARY_ACTIVE')!
    expect(canary.message).toBe('该版本是活跃灰度的目标版本')
    expect(canary.guidance).toBe('先在灰度页推进完成或取消该灰度，再继续')
  })

  it('retire 路径：活跃灰度目标的 published 版本 → 409 VERSION_RETIRE_PROTECTED + 文案逐字', async () => {
    await seedVersion('cv-d10-retire-canary', 'published')
    seedCanary('cn-d10-retire-canary', 'cv-d10-retire-canary', 'in_progress', 'pilot')
    let err: ApiError | null = null
    try { await apiPost('/config-versions/cv-d10-retire-canary/retire') } catch (e) { err = e as ApiError }
    expect(err, '活跃灰度目标应拒退役').not.toBeNull()
    expect(err!.status).toBe(409)
    expect(err!.code).toBe('VERSION_RETIRE_PROTECTED')
    const d = err!.details as { blockers: Array<{ code: string; message: string; guidance: string }> }
    expect(d.blockers[0].code).toBe('CANARY_ACTIVE')
    expect(d.blockers[0].message).toBe('该版本是活跃灰度的目标版本')
    expect(d.blockers[0].guidance).toBe('先在灰度页推进完成或取消该灰度，再继续')
    expect(err!.message).toContain('该版本是活跃灰度的目标版本')
  })

  it('retire blocker 顺序镜像后端 version_retire_blockers：先 Runtime 引用，后活跃灰度', async () => {
    await seedVersion('cv-d10-retire-both', 'published')
    seedCanary('cn-d10-retire-both', 'cv-d10-retire-both', 'in_progress', 'pilot')
    const base = runtimes[0]
    runtimes.push({
      ...base, id: 'rt-d10-both', name: 'D10 双引用', group_ids: [],
      desired_version_id: 'cv-d10-retire-both', applied_version_id: null, last_good_version_id: null,
    })
    let err: ApiError | null = null
    try { await apiPost('/config-versions/cv-d10-retire-both/retire') } catch (e) { err = e as ApiError }
    expect(err).not.toBeNull()
    expect(err!.code).toBe('VERSION_RETIRE_PROTECTED')
    const d = err!.details as { blockers: Array<{ code: string; message: string }> }
    expect(d.blockers.map((b) => b.code)).toEqual(['RUNTIME_REFERENCED', 'CANARY_ACTIVE'])
    // 首 blocker 文案 = 后端 _version_runtime_reference_blocker.message 逐字
    expect(err!.message).toContain('该版本仍被 Runtime 的 desired/applied/last_good 引用')
  })
})