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
import { advanceOperation, computeOperation, subscribeJobEvents, type JobEvent } from '@/mocks/jobs'
import { runtimeContainerName, runtimeTeardownCommand, runtimeVolumeNames } from '@/utils/provisioning'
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
    // MAJOR-2 文案收敛：受管 Runtime n + 上限服务端配置（默认 3），不再出现「容量 x/y」旧口径
    expect(hint!.textContent).toContain('受管 Runtime')
    expect(hint!.textContent).toContain('上限服务端配置（默认 3）')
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

// ============================================================================
// C. W2-10 复审 4 MAJOR 证伪（基线 45f5c9a 红 → 修复 56b4b0c/87ae04d/6a26077 绿）
//    MAJOR-1 人工命令同源 / MAJOR-2 容量满保留表单+排除待供给目标 /
//    MAJOR-3 provision 失败 command="" 渲染引导 / MAJOR-4 deprovision 人工命令接线
// ============================================================================
describe('C. W2-10 4MAJOR 修复证伪', () => {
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

  it('C1 MAJOR-1 人工部署命令同源：向导渲染 = enrollment 签发命令（非手写），labels/env/卷/chown 真实形状', async () => {
    await mountAt(RuntimeProvisionView, '/runtimes/rt-legacy-01/provision', FULL_PERMS)
    await flush(20)
    const cmd = q('[data-test="provision-manual-command"]')
    expect(cmd, '人工部署命令应展示').toBeTruthy()
    const rendered = cmd!.textContent ?? ''
    // 真实形状探针：镜像 shared/protocols/enrollment.py runtime_deployment_command 的结构要素
    expect(rendered).toContain(`docker run -d --name ${runtimeContainerName('rt-legacy-01')}`)
    expect(rendered).toContain('--label com.flashagent.managed=true')
    expect(rendered).toContain('--label com.flashagent.runtime_id=rt-legacy-01')
    expect(rendered).toContain('--label com.flashagent.node_id=node-d')
    expect(rendered).toContain('-e FA_RUNTIME_ID=rt-legacy-01')
    expect(rendered).toContain('-e FA_RUNTIME_STATE_DIR=/data')
    expect(rendered).toContain('-e FA_RUNTIME_WORKSPACE=/workspace')
    expect(rendered).toContain('chown -R 10001:10001 /data')
    expect(rendered).toContain(`docker volume create ${runtimeVolumeNames('rt-legacy-01')[0]}`)
    // 同源证明：再签发一次 enrollment，令牌归一后逐字相等（令牌每次不同，其余必须一致）
    const issued = await runtimesApi.createEnrollment('rt-legacy-01')
    expect(issued.deployment, 'enrollment 应签发 deployment 命令').toBeTruthy()
    const norm = (s: string): string => s.replace(/FA_ENROLLMENT_TOKEN=\S+/g, 'FA_ENROLLMENT_TOKEN=<TOKEN>')
    expect(norm(rendered), '向导命令必须与 enrollment 签发命令同源（禁手写）').toBe(norm(issued.deployment!.command))
  })

  it('C2 MAJOR-2 容量满保留自动供给表单（非旧 Node 降级）+ 待供给目标不计入受管数（excludeRuntimeId）', async () => {
    const nodeA = nodes.find((n) => n.id === 'node-a')!
    const dev01 = runtimes.find((r) => r.id === 'rt-dev-01')!
    // W4-FIX P3-1（镜像 45eb61d ensure_capacity）：受管数事实源 = 活跃 Runtime 行
    // （同 Node、非 revoked、排除待供给目标），不再读 NodeOut.runtime_count/runtime_ids
    // （全量行含已注销/历史 → P3-1「6/5/3」漂移）。
    // 场景一：dev-01 移入 node-a → 活跃受管 3/3 满；能力齐备 → 保留表单 + 分级 warning
    dev01.node_id = 'node-a'
    nodeA.runtime_ids = ['rt-fin-01', 'rt-fin-02', 'rt-dev-01']
    await mountAt(RuntimeProvisionView, '/runtimes/rt-dev-02/provision', FULL_PERMS)
    await flush(20)
    const warn = q('[data-test="provision-node-warnings"]')
    expect(warn, '容量约束应分级提示（warning）').toBeTruthy()
    expect(warn!.textContent).toContain('容量已满')
    expect(q('[data-test="provision-submit"]'), '容量满不得隐藏自动供给表单（服务端最终裁决）').toBeTruthy()
    expect(q('[data-test="provision-degraded"]'), '容量满不是旧 Node，不得走 manual-only 降级').toBeNull()
    expect(q('[data-test="provision-node-hint"]')!.textContent).toContain('存在约束')
    // 场景二：dev-01 移回 node-b → 活跃行 = fin-01/fin-02（目标行 rt-dev-02 在 node-a 但被排除）
    // → used=2 < 3 → 支持（镜像 backend ensure_capacity(exclude_runtime_id)；无排除时此处误报容量满）
    app?.unmount()
    host?.remove()
    dev01.node_id = 'node-b'
    nodeA.runtime_ids = ['rt-fin-01', 'rt-fin-02', 'rt-dev-02']
    await mountAt(RuntimeProvisionView, '/runtimes/rt-dev-02/provision', FULL_PERMS)
    await flush(20)
    const hint = q('[data-test="provision-node-hint"]')!
    expect(hint.querySelector('.el-tag')!.textContent?.trim()).toBe('支持自动 provisioning')
    expect(hint.textContent).not.toContain('容量已满')
    expect(q('[data-test="provision-node-warnings"]')).toBeNull()
  })

  it('C3 MAJOR-3 provision 失败人工出口：command="" → message 引导 + endpoint，不渲染空命令框/复制按钮', async () => {
    await mountAt(RuntimeProvisionView, '/runtimes/rt-dev-02/provision', FULL_PERMS)
    await flush(20)
    q('[data-test="provision-submit"]')!.click()
    await flush(20)
    // D8-1 二次确认弹窗（CONFIRMATION_REQUIRED 非权限不足）：reason 必填 → 真实三段式凭据流
    const reason = document.body.querySelector('textarea[data-test="confirmation-reason"]') as HTMLTextAreaElement
    expect(reason, '二次确认弹窗应弹出').toBeTruthy()
    reason.value = '证伪：provision 失败人工出口'
    reason.dispatchEvent(new Event('input', { bubbles: true }))
    await flush()
    ;(document.body.querySelector('[data-test="confirmation-submit"]') as HTMLElement).click()
    // 等待 provision op 落库 → 注入演示失败并回拨创建时间（时间线为经过时间纯函数，立即到终态）
    let op: Operation | undefined
    for (let i = 0; i < 60 && !op; i++) {
      op = operations.find((o) => o.operation_type === 'provision' && o.runtime_id === 'rt-dev-02')
      if (!op) await sleep(50)
    }
    expect(op, 'provision 操作应已创建').toBeTruthy()
    op!.params = { ...(op!.params ?? {}), simulate: 'fail' }
    op!.created_at = new Date(Date.now() - 60_000).toISOString()
    // 等待 useJobWatch 轮询拾取终态（POLL_INTERVAL_MS=2000）
    let failure: HTMLElement | null = null
    for (let i = 0; i < 40 && !failure; i++) {
      failure = q('[data-test="provision-failure"]')
      if (!failure) await sleep(250)
    }
    expect(failure, '失败提示应渲染').toBeTruthy()
    expect(q('[data-test="provision-manual-fallback"]'), '失败人工出口应渲染').toBeTruthy()
    const guidance = q('[data-test="provision-fallback-guidance"]')
    expect(guidance, 'command=""（backend 刻意）→ 应渲染 message 引导').toBeTruthy()
    expect(guidance!.textContent).toContain('/api/v1/runtimes/rt-dev-02/enrollment')
    expect(guidance!.textContent).toContain('人工部署命令')
    expect(q('[data-test="provision-fallback-command"]'), 'command="" 不得渲染空命令框').toBeNull()
    expect(q('[data-test="provision-fallback-copy"]'), 'command="" 不得渲染复制按钮').toBeNull()
  })

  it('C4 MAJOR-4 deprovision 被拒 → 真实人工清理命令出口（details.manual_command 同源，D8 默认保留卷）', async () => {
    await mountAt(RuntimeDetailView, '/runtimes/rt-legacy-01', FULL_PERMS)
    await flush(20)
    const deprov = q('[data-test="deprovision-btn"]')
    expect(deprov, 'pending 旧 Node Runtime 应有清理入口').toBeTruthy()
    deprov!.click()
    await flush()
    ;(document.body.querySelector('[data-test="deprovision-submit"]') as HTMLElement).click()
    await flush(20)
    // 旧 Node（node-d 无 container_provision）→ 400 NODE_PROVISION_UNSUPPORTED + details.manual_command
    const dialog = document.body.querySelector('[data-test="deprovision-manual-dialog"]')
    expect(dialog, 'deprovision 被拒应弹人工清理命令出口（非仅 toast）').toBeTruthy()
    const cmd = document.body.querySelector('[data-test="deprovision-manual-command"]')
    expect(cmd, '应渲染真实人工清理命令').toBeTruthy()
    expect(cmd!.textContent).toContain(`docker rm -f ${runtimeContainerName('rt-legacy-01')}`)
    expect(cmd!.textContent).not.toContain('docker volume rm')
    expect(cmd!.textContent, '命令必须与 utils 同源推导逐字一致').toBe(runtimeTeardownCommand('rt-legacy-01'))
    expect(document.body.querySelector('[data-test="deprovision-manual-copy"]'), '复制按钮应存在').toBeTruthy()
  })
})

// ============================================================================
// D. R2-MAJOR-1 终态时序证伪（基线 e8c2154 红 → 修复绿）
//    根因：mock failed 步 durationMs=2000 使 status 早于 finished/result 2s，
//    advanceOperation 真终态不再 emit，useJobWatch 以 status 判终态停轮询 →
//    result_json.manual_fallback 永不入 UI。与 C3 的关键差异：不回拨 created_at，
//    走真实时间线 + 真实轮询/WS 通道。
// ============================================================================
describe('D. R2-MAJOR-1 失败出口终态时序证伪（真实计时，不回拨 created_at）', () => {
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

  /** 构造一个全新 provision op（镜像 handlers/ops.ts 的建 op 形状） */
  function freshProvisionOp(id: string, createdAtMs: number): Operation {
    return {
      id,
      runtime_id: 'rt-dev-02',
      node_id: 'node-a',
      operation_type: 'provision',
      status: 'queued',
      phase: '',
      requested_by: 'u-admin',
      params: { simulate: 'fail' },
      result: null,
      error_code: null,
      error_message: null,
      created_at: new Date(createdAtMs).toISOString(),
      started_at: null,
      finished_at: null,
      events: [],
    }
  }

  it('D1 mock 终态原子性：failed 的 status 与 finished/result 同帧落地（镜像后端同事务写 status+result_json）', () => {
    const start = Date.now()
    const op = freshProvisionOp('op-r2-d1', start)
    // provision 时间线 failed 之前各步时长和：600+800+900+900+1200+1000+1500 = 6900ms
    const atFailed = start + 6900
    const computed = computeOperation(op, atFailed)
    expect(computed.status).toBe('failed')
    expect(computed.finished, 'failed 终态必须同帧 finished（基线此处 false：status 早于 result 2s）').toBe(true)
    advanceOperation(op, atFailed)
    expect(op.status).toBe('failed')
    expect(op.finished_at, 'finished_at 必须与 status 同帧落地').toBeTruthy()
    const mf = op.result?.manual_fallback as Record<string, unknown> | undefined
    expect(mf, 'result.manual_fallback 必须与 failed status 同帧就绪（基线 result=null）').toBeTruthy()
    expect(mf!.command, 'provision 失败 command=""（backend 刻意）').toBe('')
    expect(mf!.endpoint).toBe('/api/v1/runtimes/rt-dev-02/enrollment')
  })

  it('D2 advanceOperation 终态 emit 覆盖 finished 落地：status 已终态时 result 就绪仍须 emit 一次', () => {
    // 模拟残留时序：上一帧已把 status 置 failed，但 finished_at/result 尚未落地
    const op = freshProvisionOp('op-r2-d2', Date.now() - 60_000)
    op.status = 'failed'
    op.phase = 'failed'
    const events: JobEvent[] = []
    const unsub = subscribeJobEvents((ev) => {
      if (ev.type === 'operation_progress' && ev.entity_id === op.id) events.push(ev)
    })
    try {
      const changed = advanceOperation(op)
      expect(op.result?.manual_fallback, '真终态应写入 result.manual_fallback').toBeTruthy()
      expect(changed, 'finished 落地（result 就绪）必须视为状态变化（基线 before===status 返回 false）').toBe(true)
      expect(events.length, '必须 emit operation_progress（否则消费侧停轮询后永远拿不到 result）').toBe(1)
      expect(events[0].payload.finished).toBe(true)
    } finally {
      unsub()
    }
  })

  it('D3 端到端证伪：失败 op 经真实轮询/WS 后 UI 渲染 manual_fallback 引导 + endpoint（不回拨 created_at）', async () => {
    await mountAt(RuntimeProvisionView, '/runtimes/rt-dev-02/provision', FULL_PERMS)
    await flush(20)
    q('[data-test="provision-submit"]')!.click()
    await flush(20)
    const reason = document.body.querySelector('textarea[data-test="confirmation-reason"]') as HTMLTextAreaElement
    expect(reason, '二次确认弹窗应弹出').toBeTruthy()
    reason.value = '证伪：R2-MAJOR-1 真实计时失败出口'
    reason.dispatchEvent(new Event('input', { bubbles: true }))
    await flush()
    ;(document.body.querySelector('[data-test="confirmation-submit"]') as HTMLElement).click()
    let op: Operation | undefined
    for (let i = 0; i < 60 && !op; i++) {
      op = operations.find((o) => o.operation_type === 'provision' && o.runtime_id === 'rt-dev-02')
      if (!op) await sleep(50)
    }
    expect(op, 'provision 操作应已创建').toBeTruthy()
    // 注入演示失败；与 C3 的关键差异：不回拨 created_at —— 真实时间线 ~6.9s 到 failed
    op!.params = { ...(op!.params ?? {}), simulate: 'fail' }
    let guidance: HTMLElement | null = null
    for (let i = 0; i < 60 && !guidance; i++) {
      guidance = q('[data-test="provision-fallback-guidance"]')
      if (!guidance) await sleep(250)
    }
    expect(q('[data-test="provision-failure"]'), '失败提示应渲染').toBeTruthy()
    expect(guidance, '真实计时下失败终态必须经轮询/WS 渲染人工出口引导（基线 result=null 永不出现）').toBeTruthy()
    expect(guidance!.textContent).toContain('/api/v1/runtimes/rt-dev-02/enrollment')
    expect(guidance!.textContent).toContain('人工部署命令')
    expect(q('[data-test="provision-fallback-command"]'), 'command="" 不得渲染空命令框').toBeNull()
    expect(q('[data-test="provision-fallback-copy"]'), 'command="" 不得渲染复制按钮').toBeNull()
    // wire 级：UI 拿到的终态 op 必须带完整 result（基线末次轮询 status=failed/result=null）
    const wire = await operationsApi.get(op!.id)
    expect(wire.status).toBe('failed')
    const mf = wire.result?.manual_fallback as Record<string, unknown> | undefined
    expect(mf, '终态 GET 的 result.manual_fallback 不得缺失').toBeTruthy()
    expect(mf!.command).toBe('')
    expect(mf!.endpoint).toBe('/api/v1/runtimes/rt-dev-02/enrollment')
  }, 30000)

  it('D4 succeeded 路径 result 同样完整（真实计时，不回拨）：终态同帧带 container_name/volume_names 入 UI', async () => {
    await mountAt(RuntimeProvisionView, '/runtimes/rt-dev-02/provision', FULL_PERMS)
    await flush(20)
    q('[data-test="provision-submit"]')!.click()
    await flush(20)
    const reason = document.body.querySelector('textarea[data-test="confirmation-reason"]') as HTMLTextAreaElement
    expect(reason, '二次确认弹窗应弹出').toBeTruthy()
    reason.value = '证伪：R2-MAJOR-1 成功路径 result 完整性'
    reason.dispatchEvent(new Event('input', { bubbles: true }))
    await flush()
    ;(document.body.querySelector('[data-test="confirmation-submit"]') as HTMLElement).click()
    let op: Operation | undefined
    for (let i = 0; i < 60 && !op; i++) {
      op = operations.find((o) => o.operation_type === 'provision' && o.runtime_id === 'rt-dev-02')
      if (!op) await sleep(50)
    }
    expect(op, 'provision 操作应已创建').toBeTruthy()
    let success: HTMLElement | null = null
    for (let i = 0; i < 60 && !success; i++) {
      success = q('[data-test="provision-success"]')
      if (!success) await sleep(250)
    }
    expect(success, '成功提示应渲染（真实计时 ~6.9s）').toBeTruthy()
    const wire = await operationsApi.get(op!.id)
    expect(wire.status).toBe('succeeded')
    expect(wire.result, 'succeeded 终态 result 不得为 null').toBeTruthy()
    expect(wire.result!.container_name).toBe(runtimeContainerName('rt-dev-02'))
    expect(wire.result!.volume_names).toEqual(runtimeVolumeNames('rt-dev-02'))
    expect(wire.result!.summary, 'result.summary 应完整').toBeTruthy()
  }, 30000)
})
