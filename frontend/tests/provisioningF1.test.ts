// @vitest-environment jsdom
/**
 * v1.2 F1（W2-9）证伪用例（设计 docs/design/v1.2/01_node_provisioning.md §8.2，先红后绿）。
 *
 * 后端真源：backend .worktrees/t_67cac4db（provision_service / deprovision_service /
 * ops.py / fleet.py / node/provisioner.py）。Mock 镜像其错误码/顺序/文案：
 *  - §8.2-1 alpine:latest / 非白名单 → 400 PROVISION_IMAGE_REJECTED（resolve_image 在 Node 闸后）
 *  - §8.2-3 未知 payload 键 → 400 PROVISION_PARAMS_INVALID / DEPROVISION_PARAMS_INVALID
 *  - §8.2-7 旧 Node → 400 NODE_PROVISION_UNSUPPORTED + details.manual_command（人工命令回退）
 *  - D8-1 provision 需二次确认（403 CONFIRMATION_REQUIRED，不得显示成权限不足）
 *  - D8 卷默认保留：{} 无需确认；remove_volumes=true 必须确认（intent 绑定卷名）
 *  - D8-2 purge 遇容器 → 409 RUNTIME_CONTAINER_PRESENT；force 仅 system_admin
 *    （403 PURGE_FORCE_FORBIDDEN）+ runtime.purge_force 二次确认 + 单独审计
 *  - 幂等重放先于确认闸（重放不消耗凭据）
 *
 * B 段为 UI 接线证伪：向导降级引导/容量能力提示/镜像校验、Detail 三确认入口、List 供给入口。
 */
import { createApp, type App } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { createRouter, createWebHistory, type Router } from 'vue-router'
import { afterEach, beforeAll, afterAll, beforeEach, describe, expect, it, vi } from 'vitest'
import { setupServer } from 'msw/node'
import ElementPlus from 'element-plus'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import * as ElementPlusIconsVue from '@element-plus/icons-vue'
import { apiPost, ApiError } from '@/api/client'
import { provisioningApi } from '@/api/modules/provisioning'
import { confirmationsApi } from '@/api/modules/confirmations'
import { operationsApi } from '@/api/modules/operations'
import { runtimesApi } from '@/api/modules/runtimes'
import type { Operation } from '@/api/types'
import type { Permission } from '@/utils/permissions'
import { useAuthStore } from '@/stores/auth'
import { authHandlers } from '@/mocks/handlers/auth'
import { resourceHandlers } from '@/mocks/handlers/resources'
import { configHandlers } from '@/mocks/handlers/config'
import { opsHandlers } from '@/mocks/handlers/ops'
import { adminHandlers } from '@/mocks/handlers/admin'
import { deviceHandlers } from '@/mocks/handlers/device'
import { confirmationHandlers } from '@/mocks/handlers/confirmations'
import { provisioningHandlers } from '@/mocks/handlers/provisioning'
import { auditEvents, DEMO_PASSWORD, initDb, nodes, operations, runtimes } from '@/mocks/db'
import { runtimeContainerName, runtimeVolumeNames } from '@/utils/provisioning'
import RuntimeProvisionView from '@/views/RuntimeProvisionView.vue'
import RuntimeDetailView from '@/views/RuntimeDetailView.vue'
import RuntimeListView from '@/views/RuntimeListView.vue'

vi.mock('@/views/LoginView.vue', () => ({ default: { render: () => null } }))

const flush = async (times = 12): Promise<void> => { for (let i = 0; i < times; i++) await new Promise((r) => setTimeout(r, 0)) }
const sleep = (ms: number): Promise<void> => new Promise((r) => setTimeout(r, ms))

const server = setupServer(
  ...authHandlers, ...resourceHandlers, ...configHandlers, ...opsHandlers,
  ...adminHandlers, ...deviceHandlers, ...confirmationHandlers, ...provisioningHandlers,
)

beforeAll(() => server.listen({ onUnhandledRequest: 'error' }))
afterAll(() => server.close())
afterEach(() => server.resetHandlers())

/** 跨用例状态隔离（镜像 runtimePurgeD1.test.ts 的 snapshot/restore 范式） */
interface Snapshot {
  runtimes: typeof runtimes
  operations: typeof operations
  nodes: typeof nodes
  audit: typeof auditEvents
}
let snap: Snapshot
function takeSnapshot(): Snapshot {
  return {
    runtimes: JSON.parse(JSON.stringify(runtimes)) as typeof runtimes,
    operations: JSON.parse(JSON.stringify(operations)) as typeof operations,
    nodes: JSON.parse(JSON.stringify(nodes)) as typeof nodes,
    audit: JSON.parse(JSON.stringify(auditEvents)) as typeof auditEvents,
  }
}
function restoreSnapshot(s: Snapshot): void {
  runtimes.splice(0, runtimes.length, ...JSON.parse(JSON.stringify(s.runtimes)))
  operations.splice(0, operations.length, ...JSON.parse(JSON.stringify(s.operations)))
  nodes.splice(0, nodes.length, ...JSON.parse(JSON.stringify(s.nodes)))
  auditEvents.splice(0, auditEvents.length, ...JSON.parse(JSON.stringify(s.audit)))
}

async function login(username: string): Promise<void> {
  await apiPost('/auth/login', { username, password: DEMO_PASSWORD })
}

/** 三段式确认：create → confirm(token) → 凭据（镜像 useHighRiskConfirmation 内部流程） */
async function confirmCred(
  action: 'runtime.provision' | 'runtime.deprovision' | 'runtime.purge_force',
  targetId: string,
  intent: Record<string, unknown>,
): Promise<{ confirmationId: string; confirmToken: string }> {
  const created = await confirmationsApi.create({
    action, target_type: 'runtime', target_id: targetId, intent, reason: '',
  })
  await confirmationsApi.confirm(created.id, { token: created.confirm_token })
  return { confirmationId: created.id, confirmToken: created.confirm_token }
}

async function expectApiError(p: Promise<unknown>, status: number, code: string): Promise<ApiError> {
  try {
    await p
  } catch (e) {
    expect(e).toBeInstanceOf(ApiError)
    const err = e as ApiError
    expect(err.status, `错误码应为 ${code}`).toBe(status)
    expect(err.code).toBe(code)
    return err
  }
  throw new Error(`期望 ${status} ${code}，但请求成功了`)
}

const TERMINAL = ['succeeded', 'failed', 'timed_out', 'unknown', 'reconcile_required', 'cancelled']
async function waitOperationTerminal(id: string): Promise<Operation> {
  for (let i = 0; i < 80; i++) {
    const op = await operationsApi.get(id)
    if (TERMINAL.includes(op.status)) return op
    await sleep(200)
  }
  throw new Error(`Operation ${id} 未在预算内到达终态`)
}

// ============================================================================
// A. 契约层证伪（§8.2 + D8）：真实 MSW handlers × 真实 api client × 真实登录
describe('A. F1 provisioning 契约证伪（§8.2 / D8）', () => {
  beforeAll(async () => {
    await initDb()
    setActivePinia(createPinia())
    await login('admin')
    snap = takeSnapshot()
  })
  beforeEach(async () => {
    restoreSnapshot(snap)
    setActivePinia(createPinia())
    await login('ops')
  })

  it('§8.2-1 alpine:latest → 400 PROVISION_IMAGE_REJECTED（禁止 latest）', async () => {
    const err = await expectApiError(
      provisioningApi.provision('rt-dev-02', { image: 'alpine:latest' }, { idempotencyKey: 'f1-img-1' }),
      400, 'PROVISION_IMAGE_REJECTED',
    )
    expect(err.message).toContain('镜像引用被拒绝')
  })

  it('§8.2-3 未知 payload 键 → 400 PROVISION_PARAMS_INVALID（details.unknown 回显）', async () => {
    const err = await expectApiError(
      provisioningApi.provision('rt-dev-02', { image: 'alpine:3.20', bogus: 1 } as never, { idempotencyKey: 'f1-unk-1' }),
      400, 'PROVISION_PARAMS_INVALID',
    )
    expect((err.details as { unknown: string[] }).unknown).toEqual(['bogus'])
    const err2 = await expectApiError(
      provisioningApi.deprovision('rt-dev-02', { remove_volumes: false, hack: true } as never, { idempotencyKey: 'f1-unk-2' }),
      400, 'DEPROVISION_PARAMS_INVALID',
    )
    expect((err2.details as { unknown: string[] }).unknown).toEqual(['hack'])
  })

  it('§8.2-7 旧 Node（online 无 container_provision）→ 400 NODE_PROVISION_UNSUPPORTED + 人工命令', async () => {
    const err = await expectApiError(
      provisioningApi.provision('rt-legacy-01', {}, { idempotencyKey: 'f1-old-1' }),
      400, 'NODE_PROVISION_UNSUPPORTED',
    )
    expect(err.message).toContain('人工部署')
    const err2 = await expectApiError(
      provisioningApi.deprovision('rt-legacy-01', {}, { idempotencyKey: 'f1-old-2' }),
      400, 'NODE_PROVISION_UNSUPPORTED',
    )
    const cmd = (err2.details as { manual_command: string }).manual_command
    expect(cmd).toContain(`docker rm -f ${runtimeContainerName('rt-legacy-01')}`)
    // D8：人工命令默认不含删卷（卷保留语义）
    expect(cmd).not.toContain('docker volume rm')
  })

  it('D8-1 provision 无凭据 → 403 CONFIRMATION_REQUIRED；确认后 201；幂等重放不消耗凭据', async () => {
    await expectApiError(
      provisioningApi.provision('rt-dev-02', {}, { idempotencyKey: 'f1-conf-1' }),
      403, 'CONFIRMATION_REQUIRED',
    )
    const cred = await confirmCred('runtime.provision', 'rt-dev-02', { params: {} })
    const op = await provisioningApi.provision('rt-dev-02', {}, { idempotencyKey: 'f1-conf-1', confirmation: cred })
    expect(op.operation_type).toBe('provision')
    expect(op.status).toBe('queued')
    // 幂等重放：同键重发 → 同一 Operation（凭据已 consume，重放不得 403）
    const replay = await provisioningApi.provision('rt-dev-02', {}, { idempotencyKey: 'f1-conf-1' })
    expect(replay.id).toBe(op.id)
  })

  it('D8 显式删卷：remove_volumes=true 无凭据 → 403，确认 intent 绑定卷名后放行', async () => {
    const volumes = runtimeVolumeNames('rt-dev-02')
    await expectApiError(
      provisioningApi.deprovision('rt-dev-02', { remove_volumes: true, volume_names: volumes }, { idempotencyKey: 'f1-d8-rm' }),
      403, 'CONFIRMATION_REQUIRED',
    )
    const cred = await confirmCred('runtime.deprovision', 'rt-dev-02', { remove_volumes: true, volume_names: volumes })
    const op2 = await provisioningApi.deprovision(
      'rt-dev-02', { remove_volumes: true, volume_names: volumes },
      { idempotencyKey: 'f1-d8-rm', confirmation: cred },
    )
    expect(op2.operation_type).toBe('deprovision')
    expect(op2.params?.remove_volumes).toBe(true)
  })

  it('D8 卷默认保留：{} 无需二次确认直接受理', async () => {
    const op = await provisioningApi.deprovision('rt-dev-02', {}, { idempotencyKey: 'f1-d8-keep' })
    expect(op.operation_type).toBe('deprovision')
    expect(op.params?.remove_volumes ?? false).toBe(false)
  })

  it('D8-2 purge 全旅程：provision→revoke→purge 409 容器闸→force 非超管 403→超管确认后删除+单独审计', async () => {
    // 1) provision（确认后）→ 轮询至成功（容器在场）
    const cred = await confirmCred('runtime.provision', 'rt-dev-02', { params: {} })
    const op = await provisioningApi.provision('rt-dev-02', {}, { idempotencyKey: 'f1-purge-prov', confirmation: cred })
    const done = await waitOperationTerminal(op.id)
    expect(done.status).toBe('succeeded')
    expect(done.result?.container_name).toBe(runtimeContainerName('rt-dev-02'))
    // 2) 软注销 → revoked（purge 前置态）
    await runtimesApi.remove('rt-dev-02')
    // 3) 普通 purge → 409 容器闸（details 含人工命令）
    const err = await expectApiError(runtimesApi.purge('rt-dev-02'), 409, 'RUNTIME_CONTAINER_PRESENT')
    const d = err.details as { container_presence: string; container_name: string; manual_command: string }
    expect(d.container_presence).toBe('provisioned')
    expect(d.container_name).toBe(runtimeContainerName('rt-dev-02'))
    expect(d.manual_command).toContain('docker rm -f')
    // 4) force 非超管 → 403 PURGE_FORCE_FORBIDDEN
    await expectApiError(runtimesApi.purge('rt-dev-02', { force: true }), 403, 'PURGE_FORCE_FORBIDDEN')
    // 5) 超管 force 无凭据 → 403 CONFIRMATION_REQUIRED
    await login('admin')
    await expectApiError(runtimesApi.purge('rt-dev-02', { force: true }), 403, 'CONFIRMATION_REQUIRED')
    // 6) 超管 + runtime.purge_force 确认 → 删除成功 + 单独审计
    const cred2 = await confirmCred('runtime.purge_force', 'rt-dev-02', {
      force: true, container_presence: 'provisioned', container_name: runtimeContainerName('rt-dev-02'),
    })
    const result = await runtimesApi.purge('rt-dev-02', { force: true, confirmation: cred2 })
    expect(result.deleted).toBe(true)
    expect(auditEvents.some((a) => a.action === 'runtime.purge_force')).toBe(true)
    expect(auditEvents.some((a) => a.action === 'runtime.purge')).toBe(true)
  }, 20000)
})

// ============================================================================
// B. UI 接线证伪：向导降级/提示/校验 + Detail 三确认入口 + List 供给入口
const FULL_PERMS: Permission[] = ['runtimes:read', 'runtimes:operate', 'runtimes:write', 'nodes:read', 'nodes:write', 'audit:read']
let app: App<Element> | null = null
let host: HTMLElement
let router: Router

function makeRouter(): Router {
  const stub = { render: () => null }
  return createRouter({
    history: createWebHistory(),
    routes: [
      { path: '/runtimes', name: 'runtimes', component: stub },
      { path: '/runtimes/register', name: 'runtime-register', component: stub },
      { path: '/runtimes/:id', name: 'runtime-detail', component: stub },
      { path: '/runtimes/:id/provision', name: 'runtime-provision', component: stub },
      { path: '/operations/:id', name: 'job-progress', component: stub },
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

function q(sel: string): HTMLElement | null { return host.querySelector(sel) }
function btnByText(scope: Element, text: string): HTMLElement | undefined {
  return ([...scope.querySelectorAll('button')] as HTMLElement[]).find((b) => b.textContent?.trim() === text)
}

describe('B. F1 UI 接线证伪', () => {
  beforeEach(async () => {
    restoreSnapshot(snap)
    setActivePinia(createPinia())
    await login('admin')
  })
  afterEach(() => {
    app?.unmount()
    app = null
    host?.remove()
    document.body.querySelectorAll('.el-overlay, .el-message-box, .el-message').forEach((n) => n.remove())
  })

  it('B1 旧 Node 向导 → 降级引导（NODE_PROVISION_UNSUPPORTED 文案 + 可复制人工部署命令，无提交入口）', async () => {
    await mountAt(RuntimeProvisionView, '/runtimes/rt-legacy-01/provision', FULL_PERMS)
    await flush(20)
    expect(q('[data-test="provision-degraded"]'), '降级告警应出现').toBeTruthy()
    expect(q('[data-test="provision-degraded"]')!.textContent).toContain('container_provision')
    const cmd = q('[data-test="provision-manual-command"]')
    expect(cmd, '人工部署命令应展示').toBeTruthy()
    expect(cmd!.textContent).toContain(`docker run -d --name ${runtimeContainerName('rt-legacy-01')}`)
    expect(q('[data-test="provision-manual-copy"]'), '复制按钮应存在').toBeTruthy()
    expect(q('[data-test="provision-submit"]'), '降级时不得提供自动 provisioning 提交').toBeNull()
  })

  it('B2 正常 Node 向导 → 容量/能力提示 + latest 镜像前端校验拦截', async () => {
    await mountAt(RuntimeProvisionView, '/runtimes/rt-dev-02/provision', FULL_PERMS)
    await flush(20)
    const hint = q('[data-test="provision-node-hint"]')
    expect(hint, 'Node 容量/能力提示应出现').toBeTruthy()
    expect(hint!.textContent).toContain('支持自动 provisioning')
    expect(hint!.textContent).toContain('容量')
    expect(q('[data-test="provision-degraded"]')).toBeNull()
    // latest 镜像 → 前端同源校验错误文案（el-input inheritAttrs:false：data-test 落原生 input）
    const input = q('input[data-test="provision-image-input"]') as HTMLInputElement
    input.value = 'alpine:latest'
    input.dispatchEvent(new Event('input', { bubbles: true }))
    await flush()
    expect(q('[data-test="provision-image-error"]'), 'latest 应被前端校验拦截').toBeTruthy()
    expect(q('[data-test="provision-image-error"]')!.textContent).toContain('latest')
  })

  it('B3 Detail 三确认入口：pending 显示供给/清理容器；清理对话框默认保留数据卷（D8）', async () => {
    await mountAt(RuntimeDetailView, '/runtimes/rt-dev-02', FULL_PERMS)
    await flush(20)
    expect(q('[data-test="provision-entry-btn"]'), 'pending 应有供给容器入口').toBeTruthy()
    const deprov = q('[data-test="deprovision-btn"]')
    expect(deprov, 'pending 应有清理容器入口').toBeTruthy()
    deprov!.click()
    await flush()
    const dialog = document.body.querySelector('.el-dialog')
    expect(dialog, 'deprovision 对话框应弹出').toBeTruthy()
    expect(dialog!.textContent).toContain('数据卷默认保留')
    const checkbox = dialog!.querySelector('[data-test="deprovision-remove-volumes"] input') as HTMLInputElement
    expect(checkbox.checked, 'D8：删卷默认不勾选').toBe(false)
    expect(dialog!.textContent).toContain(runtimeVolumeNames('rt-dev-02')[0])
  })

  it('B4 List pending 行 → 供给入口（跳转 provisioning 向导）', async () => {
    await mountAt(RuntimeListView, '/runtimes', FULL_PERMS)
    await flush(20)
    const row = [...host.querySelectorAll('.el-table__row')].find((r) => r.textContent?.includes('dev-assistant-02'))
    expect(row, 'rt-dev-02 行应存在').toBeTruthy()
    const btn = btnByText(row!, '供给')
    expect(btn, 'pending 行应有「供给」入口').toBeTruthy()
    btn!.click()
    await flush()
    expect(router.currentRoute.value.name).toBe('runtime-provision')
    expect(router.currentRoute.value.params.id).toBe('rt-dev-02')
  })
})
