// @vitest-environment jsdom
/**
 * v1.3 FE-RETIRE-DELETE —— A 退役/删除入口 + B1/B2/B3/B4 证伪与承重套件。
 *
 * 镜像后端 v1.3/retire-delete-fix@bd6bc94（契约 md5 9ac54d25cb1dde8aaa26be6beb2fe98d，
 * 4MINOR 修复后仅 description/guidance 文案变，retire/publish 结构不变）：
 *  - WIRE（MSW 真实 fetch）：retire 端点守卫/文案、删除文案 v1.3 口径、CANARY_HISTORY 废除、
 *    B3 发布下发口径（direct/canary）—— 与后端 tests/test_v13_retire_delete.py 同场景。
 *  - VIEW（jsdom createApp harness，同 configPublishDef017）：退役入口/受保护对话框、
 *    B1 二次确认期间主按钮可用性（悬挂 promise 证伪）、B2 试点完成提示、B3 成功文案、模板删除置灰。
 *  - UNIT：B4 humanizeTokenLimit 与后端 providers.humanize_token_limit 逐字同源。
 *
 * 基线 2303c15（CONT2 恢复锚点）上：WIRE retire/删除/B4 已入库绿；
 * 视图接线（A1/A2）、B1 悬挂、B2 提示、B3 文案消费、WIRE publish 四字段预期红。
 */
import { describe, it, expect, vi, beforeAll, afterAll, beforeEach, afterEach } from 'vitest'
import { createApp, nextTick, type App } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { createRouter, createMemoryHistory, type Router } from 'vue-router'
import ElementPlus, { ElMessageBox } from 'element-plus'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import * as ElementPlusIconsVue from '@element-plus/icons-vue'
import { setupServer } from 'msw/node'
import ConfigPublishView from '@/views/ConfigPublishView.vue'
import { authHandlers } from '@/mocks/handlers/auth'
import { configHandlers } from '@/mocks/handlers/config'
import { resourceHandlers } from '@/mocks/handlers/resources'
import {
  DEMO_PASSWORD, initDb, configTemplates, configVersions, canaries, runtimes,
} from '@/mocks/db'
import { configApi } from '@/api/modules/config'
import { runtimesApi } from '@/api/modules/runtimes'
import { providersApi } from '@/api/modules/providers'
import { profilesApi } from '@/api/modules/profiles'
import { ApiError } from '@/api/client'
import { useAuthStore } from '@/stores/auth'
import { isDeletableVersion, isRetirableVersion, RETIRABLE_VERSION_STATUSES } from '@/utils/stateMachine'
import { validateContextWindow, validateMaxTokens } from '@/utils/validation'
import { validateConfigBody } from '@/utils/configSchema'
import * as configSchemaUtils from '@/utils/configSchema'
import type { ConfigTemplate, ConfigVersion, PublishResult } from '@/api/types'

// 基线尚无 humanizeTokenLimit —— 命名空间取，缺失时 B4 用例逐条红而非整文件 import 炸
const humanizeTokenLimit = (configSchemaUtils as Record<string, unknown>).humanizeTokenLimit as (n: number) => string

// ---------------------------------------------------------------------------
// WIRE：mock handlers ↔ 后端 v1.3/retire-delete-fix@bd6bc94 同源（MSW node，真实 fetch）
// ---------------------------------------------------------------------------
const server = setupServer(...authHandlers, ...configHandlers, ...resourceHandlers)

async function apiPostWire(path: string, body?: unknown): Promise<Record<string, unknown>> {
  const res = await fetch(`/api/v1${path}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
  })
  const json = await res.json() as Record<string, unknown>
  if (res.status >= 400) throw new ApiError(res.status, json.error as never, '')
  return (json.data ?? {}) as Record<string, unknown>
}
async function apiDeleteWire(path: string): Promise<{ status: number; error?: { code: string; message: string; details?: Record<string, unknown> } }> {
  const res = await fetch(`/api/v1${path}`, { method: 'DELETE' })
  if (res.status === 204) return { status: 204 }
  const json = await res.json() as { error: { code: string; message: string; details?: Record<string, unknown> } }
  return { status: res.status, error: json.error }
}

const V13_BODY = { schema_version: '1.0', runner: { mode: 'direct', max_model_calls: 1, max_tool_calls: 0 } }

/** 建模板+草稿版本（真实 API 链），返回版本 db 对象（可直接摆状态） */
async function seedTemplateVersion(scopeType: 'runtime' | 'runtime_group', scopeId: string): Promise<ConfigVersion> {
  const tpl = await apiPostWire('/config-templates', {
    name: `v13-${scopeType}-${scopeId}`, scope_type: scopeType, scope_id: scopeId, body: V13_BODY,
  })
  const ver = await apiPostWire('/config-versions', {
    template_id: tpl.id as string, body: V13_BODY, change_summary: 'v13-wire',
  })
  return configVersions.find((v) => v.id === ver.id)!
}

describe('WIRE v1.3 A：retire 端点 + 删除口径（镜像后端 bd6bc94）', () => {
  beforeAll(async () => {
    await initDb()
    server.listen({ onUnhandledRequest: 'error' })
    setActivePinia(createPinia())
  })
  afterAll(() => server.close())
  beforeEach(async () => {
    await initDb()
    configVersions.length = 0
    configTemplates.length = 0
    canaries.length = 0
    server.resetHandlers()
    await apiPostWire('/auth/login', { username: 'admin', password: DEMO_PASSWORD })
  })
  afterEach(() => server.resetHandlers())

  it('A1 全旅程：published（无引用）→ retire 200 retired → 删除 204 → 模板删除 204', async () => {
    const rt = runtimes[0]
    const v = await seedTemplateVersion('runtime', rt.id)
    v.status = 'published'
    const retired = await apiPostWire(`/config-versions/${v.id}/retire`)
    expect(retired.status).toBe('retired')
    expect(configVersions.find((x) => x.id === v.id)!.status).toBe('retired')
    expect((await apiDeleteWire(`/config-versions/${v.id}`)).status).toBe(204)
    expect((await apiDeleteWire(`/config-templates/${v.template_id}`)).status).toBe(204)
  })

  it('A1 状态门槛：draft 退役 → 409 VERSION_STATE_INVALID（草稿请直接删除）', async () => {
    const v = await seedTemplateVersion('runtime', runtimes[0].id)
    const res = await fetch(`/api/v1/config-versions/${v.id}/retire`, { method: 'POST' })
    expect(res.status).toBe(409)
    const body = await res.json() as { error: { code: string; message: string } }
    expect(body.error.code).toBe('VERSION_STATE_INVALID')
    expect(body.error.message).toContain('配置版本状态不允许 draft → retired')
    expect(body.error.message).toContain('草稿请直接删除')
  })

  it('A1 重复退役：retired → retired 409 VERSION_STATE_INVALID（不静默成功）', async () => {
    const v = await seedTemplateVersion('runtime', runtimes[0].id)
    v.status = 'published'
    await apiPostWire(`/config-versions/${v.id}/retire`)
    const res = await fetch(`/api/v1/config-versions/${v.id}/retire`, { method: 'POST' })
    expect(res.status).toBe(409)
    const body = await res.json() as { error: { code: string; message: string } }
    expect(body.error.code).toBe('VERSION_STATE_INVALID')
    expect(body.error.message).toContain('retired → retired')
  })

  it('A1 受保护：Runtime desired 引用 → 409 VERSION_RETIRE_PROTECTED + blockers/guidance 逐字', async () => {
    const rt = runtimes[0]
    const v = await seedTemplateVersion('runtime', rt.id)
    v.status = 'published'
    rt.desired_version_id = v.id
    try {
      const res = await fetch(`/api/v1/config-versions/${v.id}/retire`, { method: 'POST' })
      expect(res.status).toBe(409)
      const body = await res.json() as { error: { code: string; message: string; details: { blockers: Array<{ code: string; message: string; guidance: string }>; guidance: string[] } } }
      expect(body.error.code).toBe('VERSION_RETIRE_PROTECTED')
      expect(body.error.message).toBe(`配置版本 v${v.version_no} 不能退役：该版本仍被 Runtime 的 desired/applied/last_good 引用`)
      expect(body.error.details.blockers[0].code).toBe('RUNTIME_REFERENCED')
      expect(body.error.details.blockers[0].guidance).toBe('先把这些 Runtime 切到其他版本（发布/回滚）并确认应用完成，再继续')
      expect(body.error.details.guidance).toContain('先把这些 Runtime 切到其他版本（发布/回滚）并确认应用完成，再继续')
    } finally {
      rt.desired_version_id = null
    }
  })

  it('A2 删除文案 v1.3：published 直删 → VERSION_STATUS_PROTECTED「不能直接删除」+ guidance 指向 retire', async () => {
    const v = await seedTemplateVersion('runtime', runtimes[0].id)
    v.status = 'published'
    const res = await apiDeleteWire(`/config-versions/${v.id}`)
    expect(res.status).toBe(409)
    expect(res.error!.code).toBe('VERSION_DELETE_PROTECTED')
    const blockers = res.error!.details!.blockers as Array<{ code: string; message: string; guidance: string }>
    const statusBlocker = blockers.find((b) => b.code === 'VERSION_STATUS_PROTECTED')!
    expect(statusBlocker.message).toBe('版本当前状态为 published，已进入发布/下发链，不能直接删除（审计与回滚依赖该版本）')
    expect(statusBlocker.guidance).toBe('先退役（POST /config-versions/{id}/retire）停用该版本，再删除')
  })

  it('A2 CANARY_HISTORY 废除：retired + 终态灰度历史 → 可删；灰度 FK SET NULL + version_no 快照保留', async () => {
    const v = await seedTemplateVersion('runtime', runtimes[0].id)
    v.status = 'retired'
    canaries.push({
      id: 'can-v13-hist', group_id: 'grp-x', config_version_id: v.id, config_version_no: v.version_no,
      pilot_runtime_id: runtimes[0].id, batch_size: 1, phase: 'done', status: 'succeeded',
      member_count: 1, applied_count: 1, results: {}, created_by: 'admin',
      created_at: '2026-11-29T00:00:00Z', updated_at: '2026-11-29T00:00:00Z',
    } as never)
    expect((await apiDeleteWire(`/config-versions/${v.id}`)).status).toBe(204)
    const c = canaries.find((x) => x.id === 'can-v13-hist')!
    expect(c.config_version_id).toBeNull()
    expect(c.config_version_no).toBe(v.version_no)
  })

  it('B3 直发：publish 出参 distribution_mode=direct + 「影响 1 个 Runtime」', async () => {
    const v = await seedTemplateVersion('runtime', runtimes[0].id)
    v.status = 'validated'
    const out = await apiPostWire(`/config-versions/${v.id}/publish`) as unknown as PublishResult
    expect(out.distribution_mode).toBe('direct')
    expect(out.confirmed_runtime_count).toBe(1)
    expect(out.pending_runtime_count).toBe(0)
    expect(out.affected_summary).toBe('发布成功，影响 1 个 Runtime')
    expect(out.affected_summary).not.toContain('灰度')
  })

  it('B3 灰度门控：活跃灰度目标版本再下发 → mode=canary + 「待灰度批次下发」（试点已确认，其余待推进）', async () => {
    // 分组作用域 2 台 Runtime；活跃灰度只确认了试点 1 台（镜像后端
    // test_group_publish_during_canary_reports_pending_canary_delivery：confirmed=1/pending=1）
    const rtA = runtimes[0]
    const rtB = { ...rtA, id: 'rt-v13-b', name: 'v13-b', desired_version_id: null, applied_version_id: null, last_good_version_id: null }
    runtimes.push(rtB as never)
    rtA.group_ids = ['grp-v13']
    ;(rtB as { group_ids?: string[] }).group_ids = ['grp-v13']
    try {
      const v = await seedTemplateVersion('runtime_group', 'grp-v13')
      v.status = 'validated'
      canaries.push({
        id: 'can-v13-active', group_id: 'grp-v13', config_version_id: v.id, config_version_no: v.version_no,
        pilot_runtime_id: rtA.id, members: [rtA.id, rtB.id], batch_size: 1, phase: 'pilot', status: 'in_progress',
        member_count: 2, applied_count: 1, results: { [rtA.id]: { status: 'applied' } }, created_by: 'admin',
        created_at: '2026-11-29T00:00:00Z', updated_at: '2026-11-29T00:00:00Z',
      } as never)
      const out = await apiPostWire(`/config-versions/${v.id}/publish`) as unknown as PublishResult
      expect(out.distribution_mode).toBe('canary')
      expect(out.confirmed_runtime_count).toBe(1)
      expect(out.pending_runtime_count).toBe(1)
      expect(out.affected_summary).toBe('发布成功，该配置走灰度下发：已确认下发 1 个 Runtime，其余 1 个待灰度批次下发（不是未生效，是等灰度推进）')
      expect(out.affected_summary).not.toContain('影响 2 个 Runtime')
    } finally {
      runtimes.splice(runtimes.indexOf(rtB as never), 1)
      rtA.group_ids = (rtA.group_ids ?? []).filter((g) => g !== 'grp-v13')
    }
  })

  // R2 MINOR-1（t_5b3b5688）：模板删除 409 message/guidance 与后端 bd6bc94 delete_template 逐字同源
  const BE_TEMPLATE_INUSE_MESSAGE = '模板仍被配置版本引用，不能删除：先把可退役的版本退役（POST /config-versions/{id}/retire），再删除这些版本（DELETE /config-versions/{id}），版本删尽后即可删除本模板'
  const BE_TEMPLATE_INUSE_GUIDANCE = '先退役可退役的版本（POST /config-versions/{id}/retire），再逐个删除（DELETE /config-versions/{id}），版本删尽后即可删除模板'

  it('R2 MINOR-1 WIRE：删模板 409 message === 后端逐字（退役→删除→删尽后删模板，v1.2 旧口径废除）', async () => {
    const v = await seedTemplateVersion('runtime', runtimes[0].id)
    const res = await apiDeleteWire(`/config-templates/${v.template_id}`)
    expect(res.status).toBe(409)
    expect(res.error!.code).toBe('TEMPLATE_IN_USE')
    expect(res.error!.message).toBe(BE_TEMPLATE_INUSE_MESSAGE)
    expect(res.error!.message).not.toContain('配置审计链')
    expect(res.error!.message).not.toContain('改用其他模板')
  })

  it('R2 MINOR-1 WIRE：details.guidance === 后端逐字 + versions/versions_count 同源清单', async () => {
    const v = await seedTemplateVersion('runtime', runtimes[0].id)
    const res = await apiDeleteWire(`/config-templates/${v.template_id}`)
    expect(res.status).toBe(409)
    const d = res.error!.details!
    expect(d.guidance).toBe(BE_TEMPLATE_INUSE_GUIDANCE)
    expect(d.versions_count).toBe(1)
    expect((d.versions as Array<{ version_id: string }>)[0].version_id).toBe(v.id)
  })
})

// ---------------------------------------------------------------------------
// VIEW：createApp harness（同 configPublishDef017.test.ts）
// ---------------------------------------------------------------------------
class ResizeObserverStub { observe() {} unobserve() {} disconnect() {} }
vi.stubGlobal('ResizeObserver', ResizeObserverStub)

const TS = '2026-11-29T00:00:00Z'
function tpl(): ConfigTemplate {
  return {
    id: 'tpl-a', name: '模板A', scope_type: 'runtime', scope_id: 'rt-1',
    body: V13_BODY, schema_version: '1.0', created_by: 'admin', created_at: TS, updated_at: TS,
  } as unknown as ConfigTemplate
}
function ver(status: string, extra: Partial<ConfigVersion> = {}): ConfigVersion {
  return {
    id: 'cv-1', template_id: 'tpl-a', version_no: 1, status,
    body: V13_BODY, body_sha256: 'a'.repeat(64), change_summary: 'v13', created_by: 'admin',
    created_at: TS, updated_at: TS, ...extra,
  } as unknown as ConfigVersion
}
const RUNTIME_ROW = {
  id: 'rt-1', name: '运行时一', status: 'online', group_ids: ['grp-1'],
  desired_version_id: null, applied_version_id: null, last_good_version_id: null,
}

let app: App<Element> | null = null
let host: HTMLDivElement
let router: Router

async function flush(): Promise<void> {
  for (let i = 0; i < 3; i++) {
    await nextTick()
    await new Promise((r) => setTimeout(r, 0))
  }
  await nextTick()
}
function page<T>(items: T[]) {
  return { items, total: items.length, page: 1, page_size: 100, request_id: 'req-v13' }
}
async function mountView(rows: ConfigVersion[], tplRow: ConfigTemplate = tpl()): Promise<void> {
  const pinia = createPinia()
  setActivePinia(pinia)
  useAuthStore().permissions = ['configs:read', 'configs:write', 'configs:publish', 'runtimes:read', 'runtimes:operate']
  router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/config-publish', name: 'config-publish', component: { render: () => null } }],
  })
  await router.push('/config-publish')
  await router.isReady()
  vi.spyOn(configApi.templates, 'list').mockImplementation(async () => page([tplRow]))
  vi.spyOn(configApi.versions, 'list').mockImplementation(async () => page([...rows]))
  vi.spyOn(runtimesApi, 'listAll').mockResolvedValue([{ ...RUNTIME_ROW }] as never)
  vi.spyOn(runtimesApi.groups, 'list').mockImplementation(async () => page([{ id: 'grp-1', name: '组一', description: '', member_count: 1, member_ids: ['rt-1'], created_at: TS }]))
  vi.spyOn(providersApi, 'list').mockImplementation(async () => page([]))
  vi.spyOn(profilesApi, 'list').mockImplementation(async () => page([]))
  host = document.createElement('div')
  document.body.appendChild(host)
  app = createApp(ConfigPublishView)
  app.use(pinia)
  app.use(router)
  app.use(ElementPlus, { locale: zhCn })
  for (const [name, component] of Object.entries(ElementPlusIconsVue)) app.component(name, component)
  app.mount(host)
  await flush()
}
function cleanup(): void {
  app?.unmount()
  app = null
  document.body.innerHTML = ''
}
/** 行内/对话框按钮按可见文本精确匹配（EP 按钮文本即内容） */
function buttonByText(text: string): HTMLButtonElement | null {
  const btns = [...document.querySelectorAll('button')]
  return (btns.find((b) => b.textContent?.trim() === text) ?? null) as HTMLButtonElement | null
}
function messageTexts(): string[] {
  return [...document.querySelectorAll('.el-message')].map((m) => m.textContent ?? '')
}

describe('VIEW v1.3 A：退役入口 + 受保护展示 + 模板删除置灰', () => {
  beforeEach(() => { vi.restoreAllMocks(); document.body.innerHTML = '' })
  afterEach(() => { cleanup(); vi.restoreAllMocks() })

  it('A1 版本行「退役」入口：published 可退役 → 二次确认 → POST retire → 成功提示', async () => {
    const confirmSpy = vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
    const retireSpy = vi.spyOn(configApi.versions, 'retire').mockResolvedValue(ver('retired'))
    await mountView([ver('published')])
    const btn = buttonByText('退役')
    expect(btn).not.toBeNull()
    btn!.click()
    await flush()
    expect(confirmSpy).toHaveBeenCalled()
    expect(retireSpy).toHaveBeenCalledWith('cv-1')
    expect(messageTexts().join('|')).toContain('已退役')
  })

  it('A1 受保护退役：409 VERSION_RETIRE_PROTECTED → blockers/guidance 对话框如实展示', async () => {
    vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
    vi.spyOn(configApi.versions, 'retire').mockRejectedValue(new ApiError(409, {
      code: 'VERSION_RETIRE_PROTECTED',
      message: '配置版本 v1 不能退役：该版本仍被 Runtime 的 desired/applied/last_good 引用',
      details: {
        blockers: [{ code: 'RUNTIME_REFERENCED', runtime_ids: ['rt-1'], runtime_count: 1, message: '该版本仍被 Runtime 的 desired/applied/last_good 引用', guidance: '先把这些 Runtime 切到其他版本（发布/回滚）并确认应用完成，再继续' }],
        guidance: ['先把这些 Runtime 切到其他版本（发布/回滚）并确认应用完成，再继续'],
      },
    } as never, ''))
    await mountView([ver('published')])
    buttonByText('退役')!.click()
    await flush()
    const msg = document.querySelector('[data-test="version-retire-protected-message"]')
    expect(msg).not.toBeNull()
    expect(msg!.textContent).toContain('不能退役')
    expect(document.body.textContent).toContain('先把这些 Runtime 切到其他版本（发布/回滚）并确认应用完成，再继续')
  })

  it('A1 状态门槛：draft/validated/retired 不显示退役按钮（草稿直接删；retired 已退役）', async () => {
    for (const status of ['draft', 'validated', 'retired']) {
      await mountView([ver(status)])
      expect(buttonByText('退役')).toBeNull()
      cleanup()
    }
    // retired 可删（D10 入口承接）
    expect(isDeletableVersion('retired')).toBe(true)
  })

  it('A2 模板删除置灰：被版本引用 → 删除按钮 disabled；删尽版本后可删', async () => {
    await mountView([ver('draft')])
    const tplDeleteBtn = buttonByText('删除')
    expect(tplDeleteBtn).not.toBeNull()
    expect(tplDeleteBtn!.disabled).toBe(true)
    cleanup()
    // 无版本引用 → 可删
    await mountView([])
    const btn2 = buttonByText('删除')
    expect(btn2).not.toBeNull()
    expect(btn2!.disabled).toBe(false)
  })
})

describe('VIEW v1.3 B1/B2/B3 体验', () => {
  beforeEach(() => { vi.restoreAllMocks(); document.body.innerHTML = '' })
  afterEach(() => { cleanup(); vi.restoreAllMocks() })

  async function openPublishDialog(): Promise<void> {
    buttonByText('发布')!.click()
    await flush()
  }
  function publishConfirmBtn(): HTMLButtonElement {
    return document.querySelector('[data-test="publish-confirm"]') as HTMLButtonElement
  }
  const PRIVILEGED_409 = new ApiError(409, {
    code: 'SKILL_PRIVILEGED_ACK_REQUIRED',
    message: '配置挂载了 privileged 技能，需二次确认',
    details: { skills: [{ slug: 'danger-skill', version: 1, risk_level: 'privileged' }] },
  } as never, '')

  it('B1 证伪：二次确认 promise 悬挂（用户未操作）期间，主「确认发布」必须可用（不得 loading）', async () => {
    vi.spyOn(configApi.versions, 'publish').mockRejectedValue(PRIVILEGED_409)
    // 悬挂 promise：模拟确认窗口打开后用户长时间未操作 —— 主按钮不得被锁死
    vi.spyOn(ElMessageBox, 'confirm').mockImplementation(() => new Promise(() => {}) as never)
    await mountView([ver('validated')])
    await openPublishDialog()
    publishConfirmBtn().click()
    await flush()
    const btn = publishConfirmBtn()
    expect(btn.disabled).toBe(false)
    expect(btn.classList.contains('is-loading')).toBe(false)
  })

  it('B1 回归：二次确认取消后主「确认发布」可用，无需重开窗口', async () => {
    const publishSpy = vi.spyOn(configApi.versions, 'publish').mockRejectedValue(PRIVILEGED_409)
    vi.spyOn(ElMessageBox, 'confirm').mockRejectedValue('cancel' as never)
    await mountView([ver('validated')])
    await openPublishDialog()
    publishConfirmBtn().click()
    await flush()
    const btn = publishConfirmBtn()
    expect(btn.disabled).toBe(false)
    expect(btn.classList.contains('is-loading')).toBe(false)
    // 直接再点一次即可重新发起（无需重开窗口）
    publishSpy.mockClear()
    btn.click()
    await flush()
    expect(publishSpy).toHaveBeenCalledTimes(1)
  })

  it('B1 回归：确认 privileged → 带 acknowledge_privileged_skills=true 重发，完成后主按钮复位', async () => {
    const publishSpy = vi.spyOn(configApi.versions, 'publish')
      .mockRejectedValueOnce(PRIVILEGED_409)
      .mockResolvedValue({
        affected_runtime_ids: ['rt-1'], version: ver('published'),
        distribution_mode: 'direct', affected_summary: '发布成功，影响 1 个 Runtime',
        confirmed_runtime_count: 1, pending_runtime_count: 0,
      } as unknown as PublishResult)
    vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
    await mountView([ver('validated')])
    await openPublishDialog()
    publishConfirmBtn().click()
    await flush()
    expect(publishSpy).toHaveBeenCalledTimes(2)
    expect(publishSpy).toHaveBeenNthCalledWith(2, 'cv-1', { acknowledge_privileged_skills: true })
    const btn = publishConfirmBtn()
    // B1 核心回归：publishing 已复位（不卡 loading）。成功后 disabled 来自基线既有
    // !!publishResult 防重发守卫（2303c15 已入库），非 B1 锁死，属预期。
    expect(btn.classList.contains('is-loading')).toBe(false)
  })

  it('B2 单成员灰度 pilot 全员 applied → 显式「试点已完成，可推进」，保留人工推进', async () => {
    vi.spyOn(runtimesApi.groups, 'canary').mockResolvedValue({
      id: 'can-1', group_id: 'grp-1', config_version_id: 'cv-1', config_version_no: 1,
      pilot_runtime_id: 'rt-1', batch_size: 1, phase: 'pilot', status: 'in_progress',
      member_count: 1, applied_count: 1, results: { 'rt-1': { status: 'applied' } },
      created_by: 'admin', created_at: TS, updated_at: TS,
    } as never)
    const groupTpl = { ...tpl(), scope_type: 'runtime_group', scope_id: 'grp-1' } as ConfigTemplate
    await mountView([ver('published')], groupTpl)
    buttonByText('灰度')!.click()
    await flush()
    buttonByText('创建灰度')!.click()
    await flush()
    expect(document.body.textContent).toContain('试点已完成，可推进')
    // 不自动推进：推进按钮仍在且可点（人工确认保留）
    const advance = buttonByText('推进下一阶段')
    expect(advance).not.toBeNull()
    expect(advance!.disabled).toBe(false)
  })

  it('B3 发布成功文案消费后端 affected_summary（灰度场景「待灰度批次下发」，不再自己数 ids）', async () => {
    vi.spyOn(configApi.versions, 'publish').mockResolvedValue({
      affected_runtime_ids: ['rt-1'], version: ver('published'),
      distribution_mode: 'canary',
      affected_summary: '发布成功，该配置走灰度下发：已确认下发 0 个 Runtime，其余 1 个待灰度批次下发（不是未生效，是等灰度推进）',
      confirmed_runtime_count: 0, pending_runtime_count: 1,
    } as unknown as PublishResult)
    await mountView([ver('validated')])
    await openPublishDialog()
    publishConfirmBtn().click()
    await flush()
    const texts = messageTexts().join('|')
    expect(texts).toContain('待灰度批次下发')
    expect(texts).not.toContain('影响 1 个 Runtime')
  })

  it('INFO-1：affected_summary 缺失 → 兜底中性「发布成功」（不得自数 ids 误报影响面，canary 场景其余待灰度）', async () => {
    vi.spyOn(configApi.versions, 'publish').mockResolvedValue({
      affected_runtime_ids: ['rt-1'], version: ver('published'),
      distribution_mode: 'canary',
    } as unknown as PublishResult)
    await mountView([ver('validated')])
    await openPublishDialog()
    publishConfirmBtn().click()
    await flush()
    const texts = messageTexts().join('|')
    expect(texts).toContain('发布成功')
    expect(texts).not.toContain('影响 1 个 Runtime')
  })
})

// ---------------------------------------------------------------------------
// UNIT：B4 humanize 与后端 providers.humanize_token_limit 逐字同源
// ---------------------------------------------------------------------------
describe('UNIT v1.3 B4：超上限文案人性化（保留精确整数）', () => {
  it('humanizeTokenLimit：整 M/整 K 带括号精确值；非整倍原样十进制', () => {
    expect(humanizeTokenLimit(393216)).toBe('384K（393216）')
    expect(humanizeTokenLimit(2048)).toBe('2K（2048）')
    expect(humanizeTokenLimit(1048576)).toBe('1M（1048576）')
    expect(humanizeTokenLimit(393728)).toBe('393728')
    expect(humanizeTokenLimit(1024)).toBe('1K（1024）')
  })

  it('schema 越界：384.5K → 「393728 超过上限 384K（393216）」（镜像 iter_schema_errors 中文双写）', () => {
    const body = { schema_version: '1.0', runner: { mode: 'direct', max_model_calls: 1, max_tool_calls: 0 }, provider: { max_tokens: '384.5K' } }
    const out = validateConfigBody(body)
    const hit = out.errors.find((m) => m.includes('超过上限'))
    expect(hit).toBeTruthy()
    expect(hit).toBe('provider/max_tokens: 393728 超过上限 384K（393216）')
  })

  it('Provider 选项范围：Context Window / 最大输出 Token 边界人性化（与后端 resource_service 同源）', () => {
    const cw = validateContextWindow(4000000)
    expect(cw).toBe('Context Window 必须在 2K（2048）~1M（1048576）')
    const mt = validateMaxTokens(400000)
    expect(mt).toBe('最大输出 Token 必须在 1~384K（393216）')
  })
})

// ---------------------------------------------------------------------------
// VIEW：MAJOR-1 修复（t_d7910fb5）—— 模板删除置灰基于全量版本引用，
// 不受当前页 / 模板筛选限制（需求 §A.4；审查 r1 实测筛选态 4/4 误显示可删）。
// harness 与 mountView 的差异：versions.list 走「服务端行为」镜像 ——
// 尊重 template_id 筛选 + 分页（page_size 上限可配），复现真实列表口径。
// ---------------------------------------------------------------------------
type ListParams = { page?: number; page_size?: number; template_id?: string }
type VersionPage = { items: ConfigVersion[]; total: number; page: number; page_size: number; request_id: string }
/** 服务端 GET /config-versions 行为镜像：template_id 筛选 + 分页（cap = 服务端 page_size 上限） */
function serverVersionsList(all: ConfigVersion[], cap = 100): (params?: ListParams) => Promise<VersionPage> {
  return async (params?: ListParams) => {
    const filtered = params?.template_id ? all.filter((v) => v.template_id === params.template_id) : [...all]
    const ps = Math.min(params?.page_size ?? 20, cap)
    const p = params?.page ?? 1
    return { items: filtered.slice((p - 1) * ps, p * ps), total: filtered.length, page: p, page_size: ps, request_id: 'req-v13' }
  }
}
function tplOf(id: string, name: string): ConfigTemplate {
  return { ...tpl(), id, name } as ConfigTemplate
}
function verOf(id: string, templateId: string, versionNo: number, status: string): ConfigVersion {
  return ver(status, { id, template_id: templateId, version_no: versionNo })
}
async function mountViewServer(opts: {
  templates: ConfigTemplate[]
  versions: ConfigVersion[]
  runtimes?: Array<Record<string, unknown>>
  listImpl?: (params?: ListParams) => Promise<VersionPage>
  /** R2 MINOR-3：挂起/拒绝全量聚合请求（page_size>=100），模拟首屏 loading / 聚合失败 */
  aggGate?: Promise<unknown>
}): Promise<void> {
  const pinia = createPinia()
  setActivePinia(pinia)
  useAuthStore().permissions = ['configs:read', 'configs:write', 'configs:publish', 'runtimes:read', 'runtimes:operate']
  router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/config-publish', name: 'config-publish', component: { render: () => null } }],
  })
  await router.push('/config-publish')
  await router.isReady()
  vi.spyOn(configApi.templates, 'list').mockImplementation(async () => page([...opts.templates]))
  const baseVersionsList = opts.listImpl ?? serverVersionsList(opts.versions)
  vi.spyOn(configApi.versions, 'list').mockImplementation((async (params?: ListParams) => {
    if (opts.aggGate && (params?.page_size ?? 0) >= 100) await opts.aggGate
    return baseVersionsList(params)
  }) as never)
  vi.spyOn(runtimesApi, 'listAll').mockResolvedValue((opts.runtimes ?? [{ ...RUNTIME_ROW }]) as never)
  vi.spyOn(runtimesApi.groups, 'list').mockImplementation(async () => page([{ id: 'grp-1', name: '组1', description: '', member_count: 1, member_ids: ['rt-1'], created_at: TS }]))
  vi.spyOn(providersApi, 'list').mockImplementation(async () => page([]))
  vi.spyOn(profilesApi, 'list').mockImplementation(async () => page([]))
  host = document.createElement('div')
  document.body.appendChild(host)
  app = createApp(ConfigPublishView)
  app.use(pinia)
  app.use(router)
  app.use(ElementPlus, { locale: zhCn })
  for (const [name, component] of Object.entries(ElementPlusIconsVue)) app.component(name, component)
  app.mount(host)
  await flush()
}
/** 模板行的删除按钮（按模板名定位；版本行无 template-delete* hook，不会误匹配） */
function tplRowDelete(tplName: string): HTMLButtonElement | null {
  const rows = [...document.querySelectorAll('.el-table__row')]
  for (const r of rows) {
    if (!r.textContent?.includes(tplName)) continue
    const btn = r.querySelector('[data-test="template-delete-protected"], [data-test="template-delete"]') as HTMLButtonElement | null
    if (btn) return btn
  }
  return null
}
/** hover 触发 el-tooltip，返回当前所有 popper 文本（EP tooltip 挂 body） */
async function tooltipTexts(trigger: HTMLElement): Promise<string[]> {
  const span = (trigger.closest('span') ?? trigger) as HTMLElement
  span.dispatchEvent(new MouseEvent('mouseenter', { bubbles: true }))
  await flush()
  return [...document.querySelectorAll('.el-popper')].map((p) => p.textContent ?? '')
}
/** 真实用户路径：模板筛选 el-select → mousedown 打开 → 点选目标模板（同 configPublishDef017）。
 *  优先 data-test hook；基线无 hook 时按 placeholder 定位（保证基线证伪走真实筛选交互）。 */
async function pickTemplateFilter(label: string): Promise<void> {
  let wrapper = document.querySelector('[data-test="template-filter"] .el-select__wrapper') as HTMLElement | null
  if (!wrapper) {
    wrapper = ([...document.querySelectorAll('.el-select__wrapper')] as HTMLElement[])
      .find((w) => w.textContent?.includes('按模板筛选')) ?? null
  }
  expect(wrapper, '模板筛选 select 应存在').toBeTruthy()
  wrapper!.dispatchEvent(new MouseEvent('mousedown', { bubbles: true }))
  await flush()
  const items = [...document.querySelectorAll('.el-select-dropdown__item')] as HTMLElement[]
  const target = items.find((el) => el.textContent?.trim() === label)
  expect(target, `筛选选项「${label}」应可见（候选：${items.map((i) => i.textContent?.trim()).join('|')}）`).toBeTruthy()
  target!.click()
  await flush()
}

describe('VIEW v1.3 MAJOR-1 修复：模板删除置灰全量版本引用（不受当前页/筛选限制）', () => {
  beforeEach(() => { vi.restoreAllMocks(); document.body.innerHTML = '' })
  afterEach(() => { cleanup(); vi.restoreAllMocks() })

  const TPLS = [tplOf('tpl-a', '模板A'), tplOf('tpl-b', '模板B'), tplOf('tpl-c', '模板C')]
  const VERS = [
    verOf('cv-a1', 'tpl-a', 1, 'draft'),
    verOf('cv-b1', 'tpl-b', 1, 'published'),
    verOf('cv-c1', 'tpl-c', 1, 'published'),
  ]

  it('MAJOR-1 证伪：按模板A筛选时，模板B/C（被引用）删除仍置灰 + tooltip 版本清单', async () => {
    await mountViewServer({ templates: TPLS, versions: VERS })
    await pickTemplateFilter('模板A')
    // 筛选后版本列表只剩模板A的版本（服务端 template_id 过滤）；B/C 的置灰不得跟着消失
    for (const name of ['模板B', '模板C']) {
      const btn = tplRowDelete(name)
      expect(btn, `${name} 删除按钮应存在`).not.toBeNull()
      expect(btn!.disabled, `${name} 被版本引用 → 必须置灰（不受筛选影响）`).toBe(true)
      expect(btn!.getAttribute('data-test')).toBe('template-delete-protected')
      const tips = await tooltipTexts(btn!)
      expect(
        tips.some((t) => t.includes('1 个配置版本引用') && t.includes('v1（已发布）')),
        `${name} tooltip 应含全量版本清单（现有：${tips.join('|')}）`,
      ).toBe(true)
    }
    // 被筛选的模板A自身同样置灰（引用判定与筛选无关）
    expect(tplRowDelete('模板A')!.disabled).toBe(true)
  })

  it('MAJOR-1 证伪：total > 当前页（25 版本 / page_size 上限 20）—— 第 2 页的模板C引用仍置灰', async () => {
    const many: ConfigVersion[] = []
    for (let i = 1; i <= 24; i++) many.push(verOf(`cv-a${i}`, 'tpl-a', i, 'draft'))
    many.push(verOf('cv-c1', 'tpl-c', 1, 'published')) // 第 25 条，落在第 2 页
    const listSpy = vi.fn(serverVersionsList(many, 20))
    await mountViewServer({ templates: TPLS, versions: many, listImpl: listSpy })
    const btn = tplRowDelete('模板C')
    expect(btn!.disabled, '第 2 页的引用必须被聚合到').toBe(true)
    expect(btn!.getAttribute('data-test')).toBe('template-delete-protected')
    // 全量聚合必须翻过当前页：page_size=100 的请求被服务端 cap 到 20 → 至少 2 页
    const refCalls = listSpy.mock.calls.filter((c) => (c[0]?.page_size ?? 0) >= 100)
    expect(refCalls.length, '全量引用加载应分页拉取（≥2 页）').toBeGreaterThanOrEqual(2)
  })

  it('MAJOR-1 fail-safe：全量引用加载失败 → 所有模板删除置灰 + 安全文案（宁误置灰不误放行）', async () => {
    await mountViewServer({
      templates: TPLS, versions: VERS,
      listImpl: async () => { throw new ApiError(500, { code: 'INTERNAL', message: '服务端错误' } as never, '') },
    })
    for (const name of ['模板A', '模板B', '模板C']) {
      const btn = tplRowDelete(name)
      expect(btn!.disabled, `${name} 引用未知 → 必须置灰`).toBe(true)
      const tips = await tooltipTexts(btn!)
      expect(tips.some((t) => t.includes('版本引用加载失败')), `${name} 应有 fail-safe tooltip`).toBe(true)
    }
  })

  it('MAJOR-1 回归：删尽最后一个版本后模板转为可删（全量引用随写操作同步刷新，无需 F5）', async () => {
    const versions = [verOf('cv-b1', 'tpl-b', 1, 'draft')]
    vi.spyOn(configApi.versions, 'remove').mockImplementation(async (id: string) => {
      const i = versions.findIndex((v) => v.id === id)
      if (i >= 0) versions.splice(i, 1)
    })
    vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
    await mountViewServer({ templates: [tplOf('tpl-b', '模板B')], versions })
    expect(tplRowDelete('模板B')!.disabled).toBe(true)
    const vDel = document.querySelector('[data-test="version-delete"]') as HTMLButtonElement
    expect(vDel).not.toBeNull()
    vDel.click()
    await flush()
    const btn = tplRowDelete('模板B')
    expect(btn!.disabled, '删尽后应可删').toBe(false)
    expect(btn!.getAttribute('data-test')).toBe('template-delete')
  })
})

describe('VIEW v1.3 MINOR-2 修复：退役已知 Runtime 引用前置置灰', () => {
  beforeEach(() => { vi.restoreAllMocks(); document.body.innerHTML = '' })
  afterEach(() => { cleanup(); vi.restoreAllMocks() })

  it.each([
    ['desired_version_id'],
    ['applied_version_id'],
    ['last_good_version_id'],
  ])('MINOR-2 证伪：published 版本被 Runtime %s 引用 → 退役置灰 + tooltip 与后端 blocker 逐字同源', async (field) => {
    await mountViewServer({
      templates: [tpl()], versions: [ver('published')],
      runtimes: [{ ...RUNTIME_ROW, id: 'rt-sup-01', name: '客服Runtime', [field]: 'cv-1' }],
    })
    const btn = document.querySelector('[data-test="version-retire-protected"]') as HTMLButtonElement
    expect(btn, '已知 Runtime 引用 → 退役应前置置灰').not.toBeNull()
    expect(btn.disabled).toBe(true)
    const tips = await tooltipTexts(btn)
    const t = tips.join('|')
    expect(t).toContain('该版本仍被 Runtime 的 desired/applied/last_good 引用')
    expect(t).toContain('先把这些 Runtime 切到其他版本（发布/回滚）并确认应用完成，再继续')
    expect(t).toContain('rt-sup-01')
    expect(document.querySelector('[data-test="version-retire"]')).toBeNull()
  })

  it('MINOR-2 边界：无 Runtime 引用的 published 版本 → 退役可点（活跃灰度无批量端点，409 对话框兜底）', async () => {
    await mountViewServer({ templates: [tpl()], versions: [ver('published')], runtimes: [{ ...RUNTIME_ROW }] })
    const btn = document.querySelector('[data-test="version-retire"]') as HTMLButtonElement
    expect(btn).not.toBeNull()
    expect(btn.disabled).toBe(false)
    expect(document.querySelector('[data-test="version-retire-protected"]')).toBeNull()
  })
})

describe('UNIT v1.3 MINOR-3：可退役状态单一事实源（与后端 VERSION_LIFECYCLE_TRANSITIONS 逐字等价）', () => {
  beforeEach(() => { vi.restoreAllMocks(); document.body.innerHTML = '' })
  afterEach(() => { cleanup(); vi.restoreAllMocks() })

  // 后端 v1.3/retire-delete-fix@bd6bc94 console/services/config_service.py::VERSION_LIFECYCLE_TRANSITIONS 逐字
  const BE_VERSION_LIFECYCLE_TRANSITIONS: Record<string, readonly string[]> = {
    draft: ['validated'],
    validated: ['published'],
    published: ['applying', 'retired'],
    applying: ['applied', 'failed', 'retired'],
    applied: ['rolled_back', 'retired'],
    failed: ['rolled_back', 'applying', 'retired'],
    rolled_back: ['applying', 'retired'],
    retired: [],
  }
  const beRetirable = Object.entries(BE_VERSION_LIFECYCLE_TRANSITIONS)
    .filter(([, targets]) => targets.includes('retired'))
    .map(([s]) => s)
    .sort()

  it('等价：后端可退役集 === RETIRABLE_VERSION_STATUSES === isRetirableVersion 为 true 的状态集', () => {
    expect(beRetirable).toEqual(['applied', 'applying', 'failed', 'published', 'rolled_back'])
    expect([...RETIRABLE_VERSION_STATUSES].sort()).toEqual(beRetirable)
    const all = ['draft', 'validated', 'published', 'applying', 'applied', 'failed', 'rolled_back', 'retired']
    expect(all.filter((s) => isRetirableVersion(s)).sort()).toEqual(beRetirable)
  })

  it.each(beRetirable)('视图消费：%s 状态版本行显示退役入口（isRetirableVersion 单一事实源）', async (status) => {
    await mountViewServer({ templates: [tpl()], versions: [ver(status)] })
    expect(
      document.querySelector('[data-test="version-retire"], [data-test="version-retire-protected"]'),
      `${status} 应显示退役入口`,
    ).not.toBeNull()
  })
})

// ---------------------------------------------------------------------------
// R2 残留 MINOR 修复（t_5b3b5688）：
// MINOR-1 模板 409 对话框消费后端 message/guidance（逐字同源，不再硬编码 v1.2 旧口径）；
// MINOR-3 全量聚合 loading/error/ready 三态 —— 首屏加载中不误报「加载失败」。
// ---------------------------------------------------------------------------
describe('VIEW R2 MINOR-1：模板 409 对话框渲染后端 message/guidance（逐字同源）', () => {
  beforeEach(() => { vi.restoreAllMocks(); document.body.innerHTML = '' })
  afterEach(() => { cleanup(); vi.restoreAllMocks() })

  const BE_MESSAGE = '模板仍被配置版本引用，不能删除：先把可退役的版本退役（POST /config-versions/{id}/retire），再删除这些版本（DELETE /config-versions/{id}），版本删尽后即可删除本模板'
  const BE_GUIDANCE = '先退役可退役的版本（POST /config-versions/{id}/retire），再逐个删除（DELETE /config-versions/{id}），版本删尽后即可删除模板'

  /** 无本地引用 → 删除可点；remove 注入后端 409（真实用户路径：确认 → 409 对话框） */
  async function mountAndTrigger409(details: Record<string, unknown>): Promise<HTMLElement> {
    await mountViewServer({ templates: [tpl()], versions: [] })
    vi.spyOn(configApi.templates, 'remove').mockRejectedValue(new ApiError(409, {
      code: 'TEMPLATE_IN_USE', message: BE_MESSAGE, details,
    } as never, ''))
    vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
    const btn = document.querySelector('[data-test="template-delete"]') as HTMLButtonElement
    expect(btn, '无引用时删除应可点').not.toBeNull()
    btn.click()
    await flush()
    const dialog = [...document.querySelectorAll('.el-dialog')].find((d) => d.textContent?.includes('TEMPLATE_IN_USE'))
    expect(dialog, '409 引用清单对话框应出现').toBeTruthy()
    return dialog as HTMLElement
  }

  it('MINOR-1 证伪：对话框逐字渲染后端 message + details.guidance（v1.2 硬编码旧口径废除）', async () => {
    const dialog = await mountAndTrigger409({
      template_id: 'tpl-a', versions_count: 1, guidance: BE_GUIDANCE,
      versions: [{ version_id: 'cv-x', version_no: 3, status: 'published' }],
    })
    const text = dialog.textContent ?? ''
    expect(text).toContain(BE_MESSAGE)
    expect(text).toContain(BE_GUIDANCE)
    expect(text).toContain('cv-x')
    expect(text).not.toContain('配置审计链')
    expect(text).not.toContain('改用其他模板')
    expect(text).not.toContain('不允许删除')
  })

  it('MINOR-1 兜底：details.guidance 缺失 → 内置兜底文案（逐字镜像后端 guidance）', async () => {
    const dialog = await mountAndTrigger409({
      template_id: 'tpl-a', versions_count: 1,
      versions: [{ version_id: 'cv-x', version_no: 3, status: 'published' }],
    })
    const text = dialog.textContent ?? ''
    expect(text).toContain(BE_MESSAGE)
    expect(text).toContain(BE_GUIDANCE) // 兜底 === 后端 guidance 逐字
    expect(text).not.toContain('配置审计链')
  })

  it('MINOR-1 tooltip 结论句：v1.3「退役→删除→删尽后删模板」路径（保留引用数+清单）', async () => {
    await mountViewServer({ templates: [tpl()], versions: [ver('published')] })
    const btn = tplRowDelete('模板A')
    expect(btn!.disabled).toBe(true)
    const tips = (await tooltipTexts(btn!)).join('|')
    expect(tips).toContain('1 个配置版本引用')
    expect(tips).toContain('先退役可退役的版本，再逐个删除，版本删尽后即可删除本模板')
    expect(tips).not.toContain('配置审计链')
    expect(tips).not.toContain('改用其他模板')
  })
})

describe('VIEW R2 MINOR-3：全量聚合 loading/error/ready 三态（加载中不误报失败）', () => {
  beforeEach(() => { vi.restoreAllMocks(); document.body.innerHTML = '' })
  afterEach(() => { cleanup(); vi.restoreAllMocks() })

  it('MINOR-3 证伪：首屏聚合加载中 → tooltip「加载中」而非「加载失败」，置灰方向不变', async () => {
    let openGate!: () => void
    const gate = new Promise<void>((r) => { openGate = r })
    await mountViewServer({ templates: [tpl()], versions: [], aggGate: gate })
    const btn = tplRowDelete('模板A')
    expect(btn, '加载中删除按钮应存在').not.toBeNull()
    expect(btn!.disabled, '加载中引用未知 → fail-safe 置灰方向不变').toBe(true)
    const tips = (await tooltipTexts(btn!)).join('|')
    expect(tips, `加载中应显示加载中文案（现有：${tips}）`).toContain('版本引用加载中')
    expect(tips).not.toContain('加载失败')
    // 聚合完成（无引用）→ 自动转可删，无需 F5
    openGate()
    await flush()
    const after = tplRowDelete('模板A')
    expect(after!.disabled, '加载完成且无引用 → 应可删').toBe(false)
    expect(after!.getAttribute('data-test')).toBe('template-delete')
  })

  it('MINOR-3 证伪：聚合真失败 → 仍 fail-safe 置灰 + 「加载失败」文案（与加载中可区分）', async () => {
    await mountViewServer({
      templates: [tpl()], versions: [],
      aggGate: Promise.reject(new ApiError(500, { code: 'INTERNAL', message: '服务端错误' } as never, '')),
    })
    const btn = tplRowDelete('模板A')
    expect(btn!.disabled, '聚合失败 → fail-safe 置灰保留').toBe(true)
    const tips = (await tooltipTexts(btn!)).join('|')
    expect(tips).toContain('版本引用加载失败')
    expect(tips).not.toContain('版本引用加载中')
  })
})