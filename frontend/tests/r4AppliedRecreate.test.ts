// @vitest-environment jsdom
/**
 * R4 真实用户旅程缺陷修复回归（t_2dbc30df）：
 *  - BUG-R4-001（P2）：version status=applied 等 published 派生生命周期态的展示/操作/对比标签；
 *    mock 与后端 version_lifecycle()/rollback_runtime()/mark_applied 同源镜像。
 *  - BUG-R4-004（P3）：Runtime 列表「重建」入口 → OperationConfirmDialog（recreate 高风险+必填原因+
 *    grace 输入+审计载荷），operation_type/params 白名单与后端 operation_service 逐字同源。
 *  - O-3：新建版本「基于版本」点选后「已载入 vN」可见提示；切模板清空旧选择。
 * 视图层沿用 configPublishDef017 的 spy 范式；契约层走真实 MSW handlers × 真实 api client。
 */
import { createApp, type App } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { createRouter, createWebHistory, type Router } from 'vue-router'
import { afterEach, beforeAll, afterAll, beforeEach, describe, expect, it, vi } from 'vitest'
import { setupServer } from 'msw/node'
import ElementPlus from 'element-plus'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import * as ElementPlusIconsVue from '@element-plus/icons-vue'
import { configApi } from '@/api/modules/config'
import { operationsApi } from '@/api/modules/operations'
import { profilesApi } from '@/api/modules/profiles'
import { runtimesApi } from '@/api/modules/runtimes'
import { nodesApi } from '@/api/modules/nodes'
import { apiGet, apiList, apiPost, ApiError } from '@/api/client'
import type {
  ConfigTemplate, ConfigVersion, ConfigVersionStatus, NodeInfo, Operation, Page, Profile, RuntimeConfigDiff, RuntimeInfo,
} from '@/api/types'
import type { Permission } from '@/utils/permissions'
import { useAuthStore } from '@/stores/auth'
import { authHandlers } from '@/mocks/handlers/auth'
import { resourceHandlers } from '@/mocks/handlers/resources'
import { configHandlers } from '@/mocks/handlers/config'
import { opsHandlers } from '@/mocks/handlers/ops'
import { adminHandlers } from '@/mocks/handlers/admin'
import { deviceHandlers } from '@/mocks/handlers/device'
import { confirmationHandlers } from '@/mocks/handlers/confirmations'
import { confirmationsApi } from '@/api/modules/confirmations'
import { configVersions, DEMO_PASSWORD, initDb, operations, runtimes } from '@/mocks/db'
import { advanceOperation, computeOperation } from '@/mocks/jobs'
import {
  ALLOWED_OPERATION_PARAMS, CONFIG_VERSION_DISPLAY, OPERATION_PHASE_LABELS, OPERATION_TYPES,
  configVersionDisplay, isPublishedVersion,
} from '@/utils/stateMachine'
import ConfigPublishView from '@/views/ConfigPublishView.vue'
import RuntimeListView from '@/views/RuntimeListView.vue'

vi.mock('@/views/LoginView.vue', () => ({ default: { render: () => null } }))

const flush = async (times = 12): Promise<void> => { for (let i = 0; i < times; i++) await new Promise((r) => setTimeout(r, 0)) }
function page<T>(items: T[]): Page<T> { return { items, total: items.length, page: 1, page_size: 20 } }

// ============================================================================
// A. 单元层：状态映射与后端同源（BUG-R4-001 根因）
describe('A. applied 状态映射同源（version_lifecycle 派生态）', () => {
  it('CONFIG_VERSION_DISPLAY 覆盖全部 8 态，applied=已应用/success', () => {
    expect(Object.keys(CONFIG_VERSION_DISPLAY)).toHaveLength(8)
    expect(CONFIG_VERSION_DISPLAY.applied).toEqual({ label: '已应用', tag: 'success' })
    expect(CONFIG_VERSION_DISPLAY.applying.label).toBe('应用中')
    expect(CONFIG_VERSION_DISPLAY.failed.label).toBe('应用失败')
    expect(CONFIG_VERSION_DISPLAY.rolled_back.label).toBe('已回滚')
  })
  it('isPublishedVersion：published 全部派生态为真（可作回滚/灰度目标），draft/validated/retired 为假', () => {
    for (const s of ['published', 'applying', 'applied', 'failed', 'rolled_back']) expect(isPublishedVersion(s)).toBe(true)
    for (const s of ['draft', 'validated', 'retired', '']) expect(isPublishedVersion(s)).toBe(false)
  })
  it('configVersionDisplay：已知态取映射；未知态回退原始字面量（不再吞成「未知」）', () => {
    expect(configVersionDisplay('applied').label).toBe('已应用')
    expect(configVersionDisplay('future_state').label).toBe('future_state')
    expect(configVersionDisplay(null).label).toBe('未知')
  })
  it('recreate 阶段标签与 Node _recreate 同源（recreating/health_checking）', () => {
    expect(OPERATION_PHASE_LABELS.recreating).toBe('重建容器')
    expect(OPERATION_PHASE_LABELS.health_checking).toBe('健康检查')
  })
  it('OPERATION_TYPES/ALLOWED_OPERATION_PARAMS 逐字镜像 operation_service.py', () => {
    // v1.2 F1（W2-5/W2-6）：OPERATION_TYPES 追加 provision/deprovision（专用 :provision/:deprovision
    // 端点创建，DB CHECK 迁移）；ALLOWED_OPERATION_PARAMS 不变。真源 backend t_67cac4db@a71e0dd。
    expect([...OPERATION_TYPES]).toEqual(['config_apply', 'config_rollback', 'restart', 'start', 'stop', 'recreate', 'upgrade', 'rollback', 'provision', 'deprovision'])
    expect([...ALLOWED_OPERATION_PARAMS]).toEqual(['grace_period_seconds', 'target_image', 'backup_id', 'reason', 'require_healthy_after', 'skip_backup'])
  })
})

// ============================================================================
// B. 契约层：真实 MSW handlers × 真实 api client（mock 镜像后端事实）
const server = setupServer(...authHandlers, ...resourceHandlers, ...configHandlers, ...opsHandlers, ...adminHandlers, ...deviceHandlers, ...confirmationHandlers)
let versionsSnapshot: ConfigVersion[] = []
let runtimesSnapshot: RuntimeInfo[] = []
let operationsSnapshot: Operation[] = []

async function expectApiError(p: Promise<unknown>, status: number, code: string): Promise<ApiError> {
  const err = (await p.catch((e: unknown) => e)) as ApiError
  expect(err).toBeInstanceOf(ApiError)
  expect(err.status).toBe(status)
  expect(err.code).toBe(code)
  return err
}

describe('B. mock 契约镜像（version_lifecycle / rollback_runtime / operation_service）', () => {
  beforeAll(async () => {
    await initDb()
    server.listen({ onUnhandledRequest: 'error' })
    setActivePinia(createPinia())
    await apiPost('/auth/login', { username: 'admin', password: DEMO_PASSWORD })
  })
  afterAll(() => server.close())
  beforeEach(() => {
    versionsSnapshot = JSON.parse(JSON.stringify(configVersions)) as ConfigVersion[]
    runtimesSnapshot = JSON.parse(JSON.stringify(runtimes)) as RuntimeInfo[]
    operationsSnapshot = JSON.parse(JSON.stringify(operations)) as Operation[]
  })
  afterEach(() => {
    configVersions.splice(0, configVersions.length, ...JSON.parse(JSON.stringify(versionsSnapshot)))
    runtimes.splice(0, runtimes.length, ...JSON.parse(JSON.stringify(runtimesSnapshot)))
    operations.splice(0, operations.length, ...JSON.parse(JSON.stringify(operationsSnapshot)))
  })

  it('GET /config-versions：wire status 按 version_lifecycle 派生（被应用版本=applied，仅发布=published）', async () => {
    const res = await apiList<ConfigVersion>('/config-versions', { page_size: 100 })
    const byId = new Map(res.items.map((v) => [v.id, v]))
    expect(byId.get('cv-fin-v2')!.status).toBe('applied') // rt-fin-01/02/03 applied 指向它
    expect(byId.get('cv-global-v2')!.status).toBe('published') // 发布但无 Runtime 应用
    expect(byId.get('cv-fin-v3')!.status).toBe('validated') // 未发布不派生
  })

  it('recreate 操作：创建成功，时间线镜像 Node _recreate（draining/stopping/recreating/health_checking，无 pulling）', async () => {
    // SEC-007（后端 b6d7cf3）：recreate 设闸——先三段式取凭据（intent 与执行 params 同形）
    const params = { reason: 'R4 重建契约冒烟', grace_period_seconds: 30, require_healthy_after: true }
    const created = await confirmationsApi.create({
      action: 'runtime.recreate', target_type: 'runtime', target_id: 'rt-fin-01',
      intent: { params }, reason: 'R4 重建契约冒烟',
    })
    await confirmationsApi.confirm(created.id, { token: created.confirm_token })
    const op = await operationsApi.createForRuntime('rt-fin-01', {
      operation_type: 'recreate',
      params,
    }, { confirmation: { confirmationId: created.id, confirmToken: created.confirm_token } })
    expect(op.operation_type).toBe('recreate')
    const computed = computeOperation(op, Date.parse(op.created_at) + 30_000)
    const phases = computed.events.map((e) => e.phase)
    expect(phases).toContain('draining')
    expect(phases).toContain('stopping')
    expect(phases).toContain('recreating')
    expect(phases).toContain('health_checking')
    expect(phases).not.toContain('pulling') // recreate 不拉新镜像（与 upgrade/rollback 区分）
    expect(computed.status).toBe('succeeded')
  })

  it('操作类型/参数白名单与后端逐字同源（400 INVALID_OPERATION_TYPE / INVALID_OPERATION_PARAMS / TARGET_IMAGE_REQUIRED）', async () => {
    await expectApiError(
      operationsApi.createForRuntime('rt-fin-01', { operation_type: 'explode' as never, params: { reason: 'x' } }),
      400, 'INVALID_OPERATION_TYPE')
    await expectApiError(
      operationsApi.createForRuntime('rt-fin-01', { operation_type: 'recreate', params: { reason: 'x', evil_key: 1 } }),
      400, 'INVALID_OPERATION_PARAMS')
    const err = await expectApiError(
      operationsApi.createForRuntime('rt-fin-01', { operation_type: 'upgrade', params: { reason: 'x' } }),
      400, 'TARGET_IMAGE_REQUIRED')
    expect(err.message).toContain('必须提供固定版本镜像')
  })

  it('config:rollback：目标非 published → 409 VERSION_NOT_PUBLISHED；applied 目标可回滚且当前版本 mark_rolled_back', async () => {
    await expectApiError(
      apiPost('/runtimes/rt-fin-02/config:rollback', { target_version_id: 'cv-fin-v4', reason: 'draft 不可作目标' }),
      409, 'VERSION_NOT_PUBLISHED')
    // rt-fin-02 desired=cv-fin-v3（validated），applied/last_good=cv-fin-v2（wire applied）
    const out = await apiPost<{ accepted: boolean; operation_id: string | null }>(
      '/runtimes/rt-fin-02/config:rollback', { target_version_id: 'cv-fin-v2', reason: 'R4 回滚到已应用版本' })
    expect(out.accepted).toBe(true)
    const current = configVersions.find((v) => v.id === 'cv-fin-v3')!
    expect(current.apply_status).toBe('rolled_back') // 无其他 Runtime 仍指向它
    expect(current.rolled_back_at).toBeTruthy()
    // 操作成功后副作用镜像 mark_applied：目标版本 applied，last_good 不被改写（M-06）
    const op = operations.find((o) => o.id === out.operation_id)!
    advanceOperation(op, Date.parse(op.created_at) + 60_000)
    await apiGet(`/operations/${op.id}`) // GET 触发 advance + side effects
    const rt = runtimes.find((r) => r.id === 'rt-fin-02')!
    expect(rt.applied_version_id).toBe('cv-fin-v2')
    expect(rt.last_good_version_id).toBe('cv-fin-v2')
    expect(configVersions.find((v) => v.id === 'cv-fin-v2')!.apply_status).toBe('applied')
  })
})

// ============================================================================
// C/D 视图层公共 harness（spy 范式，同 configPublishDef017）
let app: App | null = null
let host: HTMLElement
let router: Router

function makeRouter(): Router {
  return createRouter({
    history: createWebHistory(),
    routes: [
      { path: '/config-publish', name: 'config-publish', component: { render: () => null } },
      { path: '/runtimes', name: 'runtimes', component: { render: () => null } },
      { path: '/operations', name: 'operations', component: { render: () => null } },
      { path: '/profiles', name: 'profiles', component: { render: () => null } },
    ],
  })
}

async function mountAt(component: Parameters<typeof createApp>[0], path: string, permissions: Permission[]): Promise<void> {
  const pinia = createPinia()
  setActivePinia(pinia)
  useAuthStore().permissions = permissions
  router = makeRouter()
  await router.push(path)
  await router.isReady()
  host = document.createElement('div')
  document.body.appendChild(host)
  app = createApp(component)
  app.use(pinia)
  app.use(router)
  app.use(ElementPlus, { locale: zhCn })
  for (const [name, c] of Object.entries(ElementPlusIconsVue)) app.component(name, c)
  app.mount(host)
  await flush()
}

function buttonsOf(el: Element): HTMLElement[] { return [...el.querySelectorAll('button')] as HTMLElement[] }
function btnByText(scope: Element, text: string): HTMLElement | undefined {
  return buttonsOf(scope).find((b) => b.textContent?.trim() === text)
}
function setInputValue(input: HTMLInputElement | HTMLTextAreaElement, value: string): void {
  const proto = input instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype
  Object.getOwnPropertyDescriptor(proto, 'value')!.set!.call(input, value)
  input.dispatchEvent(new Event('input', { bubbles: true }))
}
/** 按表单 label 定位 el-select（已有选中值时 placeholder 不渲染），打开后按文本点选 */
async function pickOptionByLabel(formLabel: string, optionLabel: string): Promise<void> {
  const items = [...document.querySelectorAll('.el-form-item')] as HTMLElement[]
  const item = items.find((el) => el.querySelector('.el-form-item__label')?.textContent?.trim() === formLabel)
  expect(item, `表单项「${formLabel}」应存在`).toBeTruthy()
  const wrapper = item!.querySelector('.el-select__wrapper') as HTMLElement
  expect(wrapper, `表单项「${formLabel}」内应有 el-select`).toBeTruthy()
  wrapper.dispatchEvent(new MouseEvent('mousedown', { bubbles: true }))
  await flush()
  const options = [...document.querySelectorAll('.el-select-dropdown__item')] as HTMLElement[]
  const target = options.find((el) => el.textContent?.trim() === optionLabel)
  expect(target, `下拉选项「${optionLabel}」应可见（候选：${options.map((i) => i.textContent?.trim()).join('|')}）`).toBeTruthy()
  target!.click()
  await flush()
}
function visibleDialog(titlePart: string): HTMLElement | undefined {
  return [...document.querySelectorAll('.el-dialog')].find((d) => d.textContent?.includes(titlePart)) as HTMLElement | undefined
}

afterEach(() => {
  app?.unmount()
  app = null
  host?.remove()
  document.body.innerHTML = ''
  vi.restoreAllMocks()
})

// ============================================================================
// C. ConfigPublishView 视图级（BUG-R4-001 + O-3）
function mkTpl(id: string, name: string, scope_type: ConfigTemplate['scope_type'], scope_id = ''): ConfigTemplate {
  return {
    id, name, scope_type, scope_id, body: { schema_version: '1.0' }, schema_version: '1.0',
    created_by: 'user-admin',
    created_at: '2026-11-20T00:00:00Z', updated_at: '2026-11-20T00:00:00Z',
  }
}
const TPLS = [mkTpl('tpl-global', '全局基线', 'global'), mkTpl('tpl-rt1', 'R4 闭环模板', 'runtime', 'rt-fin-01')]
function mkVersion(id: string, template_id: string, version_no: number, status: ConfigVersionStatus, summary: string): ConfigVersion {
  return {
    id, template_id, version_no, status, apply_status: status === 'applied' ? 'applied' : '',
    schema_version: '1.0', body: { schema_version: '1.0' }, body_sha256: `sha-${id}`,
    change_summary: summary, created_by: 'user-admin', created_at: '2026-11-21T00:00:00Z',
    published_at: status === 'draft' ? null : '2026-11-21T01:00:00Z',
    applied_at: status === 'applied' ? '2026-11-21T02:00:00Z' : null, rolled_back_at: null, etag: `sha-${id}`,
  }
}
const VERSIONS = [
  mkVersion('ver-applied', 'tpl-rt1', 2, 'applied', 'R4 applied 基线'),
  mkVersion('ver-draft', 'tpl-rt1', 3, 'draft', 'R4 新草稿'),
  mkVersion('ver-pub', 'tpl-global', 1, 'published', '全局基线 v1'),
]
const RT: RuntimeInfo = {
  id: 'rt-fin-01', node_id: 'node-a', name: 'runtime-甲', status: 'online',
  desired_version_id: 'ver-applied', applied_version_id: 'ver-applied', last_good_version_id: 'ver-applied',
  effective_config_sha256: 'sha-ver-applied', config_status: 'applied', in_flight_tasks: 0,
  protocol_version: '1.0', runtime_version: '0.1.0',
  created_at: '2026-11-20T00:00:00Z', updated_at: '2026-11-22T00:00:00Z',
}
const DIFF: RuntimeConfigDiff = { left: 'sha-ver-applied', right: 'sha-ver-draft', changes: {} }

function installConfigSpies(): void {
  vi.spyOn(configApi.templates, 'list').mockImplementation(async (q) => page(TPLS.filter((t) => !q?.scope_type || t.scope_type === q.scope_type)))
  vi.spyOn(configApi.versions, 'list').mockImplementation(async (q) =>
    page(VERSIONS.filter((v) => !q?.template_id || v.template_id === q.template_id).sort((a, b) => b.version_no - a.version_no)))
  vi.spyOn(configApi.versions, 'diff').mockResolvedValue(DIFF)
  vi.spyOn(runtimesApi, 'listAll').mockResolvedValue([RT])
  vi.spyOn(profilesApi, 'list').mockResolvedValue(page([] as Profile[]))
  vi.spyOn(nodesApi, 'listAll').mockResolvedValue([] as NodeInfo[])
}

describe('C. ConfigPublishView：applied 展示/操作/对比标签（BUG-R4-001）', () => {
  beforeEach(async () => {
    installConfigSpies()
    await mountAt(ConfigPublishView, '/config-publish', ['configs:read', 'configs:write', 'configs:publish', 'runtimes:read'])
  })

  it('applied 版本状态列显示「已应用」，全页无「未知」回退', () => {
    const row = [...host.querySelectorAll('.el-table__row')].find((r) => r.textContent?.includes('R4 applied 基线'))
    expect(row, 'applied 版本行应存在').toBeTruthy()
    expect(row!.textContent).toContain('已应用')
    expect(host.textContent).not.toContain('未知')
  })

  it('applied 行操作列：对比/回滚可见，发布/校验/编辑不出现（派生态不可再校验/发布）', () => {
    const row = [...host.querySelectorAll('.el-table__row')].find((r) => r.textContent?.includes('R4 applied 基线'))!
    const labels = buttonsOf(row).map((b) => b.textContent?.trim())
    expect(labels).toContain('对比')
    expect(labels).toContain('回滚')
    expect(labels).not.toContain('发布')
    expect(labels).not.toContain('校验')
    expect(labels).not.toContain('编辑')
    // draft 行仍可编辑/校验（不回归）
    const draftRow = [...host.querySelectorAll('.el-table__row')].find((r) => r.textContent?.includes('R4 新草稿'))!
    expect(buttonsOf(draftRow).map((b) => b.textContent?.trim())).toContain('校验')
  })

  it('对比对话框双下拉为友好标签「新：vN（状态）」，不再裸 id', async () => {
    const row = [...host.querySelectorAll('.el-table__row')].find((r) => r.textContent?.includes('R4 applied 基线'))!
    btnByText(row, '对比')!.click()
    await flush()
    const dialog = visibleDialog('配置版本对比')
    expect(dialog).toBeTruthy()
    // 打开右侧（新值）下拉：dialog 内第二个 el-select
    const wrappers = [...dialog!.querySelectorAll('.el-select__wrapper')] as HTMLElement[]
    expect(wrappers.length).toBe(2)
    wrappers[1].dispatchEvent(new MouseEvent('mousedown', { bubbles: true }))
    await flush()
    const items = [...document.querySelectorAll('.el-select-dropdown__item')].map((i) => i.textContent?.trim() ?? '')
    expect(items.some((t) => t.includes('新：v2（已应用）'))).toBe(true)
    expect(items.some((t) => t.includes('新：v3（草稿）'))).toBe(true)
    expect(items.some((t) => t.includes('ver-applied'))).toBe(false) // 裸 id 消除
  })
})

describe('C2. O-3：基于版本点选后「已载入 vN」可见提示 + 切模板清理', () => {
  beforeEach(async () => {
    installConfigSpies()
    await mountAt(ConfigPublishView, '/config-publish', ['configs:read', 'configs:write', 'configs:publish', 'runtimes:read'])
  })

  it('选择基于版本后出现「已载入 v2」提示；切换模板后提示与旧选择一并清除', async () => {
    btnByText(host, '新建配置版本')!.click()
    await flush()
    const dialog = visibleDialog('新建配置版本')
    expect(dialog, '新建版本对话框应打开').toBeTruthy()
    await pickOptionByLabel('配置模板', 'R4 闭环模板（Runtime）')
    await pickOptionByLabel('基于版本', 'v2 R4 applied 基线')
    expect(dialog!.textContent).toContain('已载入 v2')
    // 切到另一模板：旧 baseVersionId 不得残留（根因修复），提示消失
    await pickOptionByLabel('配置模板', '全局基线（全局）')
    expect(dialog!.textContent).not.toContain('已载入 v2')
  })
})

// ============================================================================
// D. RuntimeListView 视图级（BUG-R4-004 重建入口）
describe('D. RuntimeListView：重建入口与风险确认对话框（BUG-R4-004）', () => {
  let createSpy: ReturnType<typeof vi.spyOn>
  beforeEach(async () => {
    vi.spyOn(runtimesApi, 'list').mockResolvedValue(page([RT]))
    vi.spyOn(runtimesApi.groups, 'list').mockResolvedValue(page([]))
    vi.spyOn(nodesApi, 'listAll').mockResolvedValue([] as NodeInfo[])
    createSpy = vi.spyOn(operationsApi, 'createForRuntime').mockImplementation(async (runtimeId, body) => ({
      id: 'op-new', runtime_id: runtimeId, node_id: 'node-a', operation_type: body.operation_type,
      params: body.params ?? {}, status: 'queued', phase: '', progress: 0, message: '',
      requested_by: 'user-admin', created_at: '2026-11-22T00:00:00Z', updated_at: '2026-11-22T00:00:00Z',
    }) as unknown as Operation)
    await mountAt(RuntimeListView, '/runtimes', ['runtimes:read', 'runtimes:operate', 'runtimes:write', 'nodes:read'])
  })

  it('在线 Runtime 行有「重建」按钮；点击打开「确认执行：容器重建」高风险对话框（含 grace 输入）', async () => {
    const row = [...host.querySelectorAll('.el-table__row')].find((r) => r.textContent?.includes('runtime-甲'))!
    const recreateBtn = btnByText(row, '重建')
    expect(recreateBtn, '重建入口应存在').toBeTruthy()
    recreateBtn!.click()
    await flush()
    const dialog = visibleDialog('确认执行：容器重建')
    expect(dialog, 'recreate 确认对话框应打开').toBeTruthy()
    expect(dialog!.textContent).toContain('高风险操作')
    expect(dialog!.textContent).toContain('保留数据卷') // 影响说明如实（Node _recreate preserve_volumes=True）
    expect(dialog!.textContent).toContain('优雅等待(秒)') // draining 排空参数输入
    expect(dialog!.querySelector('textarea')!.placeholder).toContain('必填：将写入审计日志')
    // 原因未填 → 确认按钮禁用（必填原因）
    const confirmBtn = btnByText(dialog!, '确认执行容器重建') as HTMLButtonElement
    expect(confirmBtn.disabled).toBe(true)
    expect(createSpy).not.toHaveBeenCalled()
  })

  it('填写原因后确认：载荷 operation_type=recreate + 白名单参数 + Idempotency-Key（审计同源）', async () => {
    const row = [...host.querySelectorAll('.el-table__row')].find((r) => r.textContent?.includes('runtime-甲'))!
    btnByText(row, '重建')!.click()
    await flush()
    const dialog = visibleDialog('确认执行：容器重建')!
    setInputValue(dialog.querySelector('textarea')!, 'R4 重建验证：容器异常需按原配置重建')
    await flush()
    const confirmBtn = btnByText(dialog, '确认执行容器重建') as HTMLButtonElement
    expect(confirmBtn.disabled).toBe(false)
    confirmBtn.click()
    await flush()
    expect(createSpy).toHaveBeenCalledTimes(1)
    const [runtimeId, body, opts] = createSpy.mock.calls[0] as [string, { operation_type: string; params: Record<string, unknown> }, { idempotencyKey?: string }]
    expect(runtimeId).toBe('rt-fin-01')
    expect(body.operation_type).toBe('recreate')
    expect(body.params.reason).toBe('R4 重建验证：容器异常需按原配置重建')
    expect(body.params.grace_period_seconds).toBe(30)
    expect(body.params.require_healthy_after).toBe(true)
    expect(Object.keys(body.params).every((k) => (ALLOWED_OPERATION_PARAMS as readonly string[]).includes(k))).toBe(true)
    expect(opts.idempotencyKey).toBeTruthy()
  })

  it('重启入口不回归：对话框为「确认执行：重启」，载荷 operation_type=restart', async () => {
    const row = [...host.querySelectorAll('.el-table__row')].find((r) => r.textContent?.includes('runtime-甲'))!
    btnByText(row, '重启')!.click()
    await flush()
    const dialog = visibleDialog('确认执行：重启')
    expect(dialog).toBeTruthy()
    setInputValue(dialog!.querySelector('textarea')!, 'R4 重启回归')
    await flush()
    btnByText(dialog!, '确认执行重启')!.click()
    await flush()
    expect(createSpy).toHaveBeenCalledTimes(1)
    const [, body] = createSpy.mock.calls[0] as [string, { operation_type: string }]
    expect(body.operation_type).toBe('restart')
  })

  it('revoked Runtime 不在列表展示（D1 v1.1.1 兜底过滤，强于旧「无重建入口」门槛）', async () => {
    vi.spyOn(runtimesApi, 'list').mockResolvedValue(page([{ ...RT, id: 'rt-old-01', name: 'runtime-旧', status: 'revoked' }]))
    app?.unmount()
    host?.remove()
    await mountAt(RuntimeListView, '/runtimes', ['runtimes:read', 'runtimes:operate', 'runtimes:write', 'nodes:read'])
    // D1（v1.1.1）：revoked 行由后端 GET /runtimes 默认排除（FIX-BE-D1b）+ 前端兜底过滤，
    // 整行不渲染——自然无任何操作入口（原门槛「无重建/重启按钮」被更强语义取代）
    expect(host.textContent).not.toContain('runtime-旧')
    expect(host.querySelectorAll('.el-table__row')).toHaveLength(0)
  })
})
