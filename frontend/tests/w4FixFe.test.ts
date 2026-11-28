// @vitest-environment jsdom
/**
 * [v1.2][W4-FIX-FE] A 类前端 minors 证伪（t_b0733503，基线 31be414 红 → 修复后绿）：
 *  - P3-1 容量提示口径：provision-node-hint 必须按后端 45eb61d ensure_capacity 的
 *    **活跃受管口径**（同 Node 且 status != revoked 的 Runtime 行，排除待供给目标），
 *    不得读 NodeOut.runtime_count/runtime_ids（全量行含已注销/历史 → UI「6/5/3」vs 后端「3/3」）。
 *  - P3-2 最近操作错误列：error_code 与 error_message 是独立字段，失败行可能只有
 *    error_message（后端进度失败/旧数据）；任一有值即渲染，不得显示「—」吞掉消息。
 *  - manual_fallback MSW 镜像：与 backend 45eb61d shared/protocols/provisioning.py::manual_fallback
 *    逐字同源（provision command="" + enrollment 引导；deprovision 真实 teardown 命令；
 *    旧 Node 专门文案；code 缺省回落；detail 截断 300）。
 *  - P2-1 渲染面板：失败/被拒终态 → 人工出口面板出现；deprovision 命令可复制。
 *    真实环境渲染验证留待 redeploy 后 tester 复测（本卡只证 mock/组件层）。
 */
import { describe, it, expect, beforeAll, afterAll, beforeEach, afterEach, vi } from 'vitest'
import { createApp, nextTick, type App } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { createRouter, createMemoryHistory } from 'vue-router'
import ElementPlus from 'element-plus'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import * as ElementPlusIconsVue from '@element-plus/icons-vue'
import { setupServer } from 'msw/node'
import RuntimeProvisionView from '@/views/RuntimeProvisionView.vue'
import RuntimeDetailView from '@/views/RuntimeDetailView.vue'
import OperationsView from '@/views/OperationsView.vue'
import { authHandlers } from '@/mocks/handlers/auth'
import { resourceHandlers } from '@/mocks/handlers/resources'
import { opsHandlers } from '@/mocks/handlers/ops'
import { provisioningHandlers } from '@/mocks/handlers/provisioning'
import { confirmationHandlers } from '@/mocks/handlers/confirmations'
import { nodes, operations, runtimes, auditEvents, initDb, DEMO_PASSWORD } from '@/mocks/db'
import { useAuthStore } from '@/stores/auth'
import { provisioningApi } from '@/api/modules/provisioning'
import { operationsApi } from '@/api/modules/operations'
import { runtimesApi } from '@/api/modules/runtimes'
import { confirmationsApi } from '@/api/modules/confirmations'
import { ApiError } from '@/api/client'
import type { Permission } from '@/utils/permissions'
// 命名空间导入：activeManagedCount 为修复新增导出，基线不存在时仅该用例红（不炸整文件加载）
import * as provisioningUtils from '@/utils/provisioning'
import { manualFallback, managedRuntimeCount } from '@/mocks/provisioningState'
import { runtimeTeardownCommand, runtimeVolumeNames } from '@/utils/provisioning'
import type { Operation, RuntimeInfo } from '@/api/types'

vi.mock('@/views/LoginView.vue', () => ({ default: { render: () => null } }))

class ResizeObserverStub {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}
vi.stubGlobal('ResizeObserver', ResizeObserverStub)

const server = setupServer(
  ...authHandlers,
  ...resourceHandlers,
  ...opsHandlers,
  ...provisioningHandlers,
  ...confirmationHandlers,
)

const FULL_PERMS: Permission[] = ['runtimes:read', 'runtimes:operate', 'runtimes:write', 'nodes:read', 'nodes:write', 'audit:read']

// 快照/还原（镜像 provisioningF1 夹具）：restoreSnapshot 以克隆替换数组元素，
// 测试体内必须重新 find 引用，不得跨 beforeEach 持有旧对象。
interface Snapshot {
  runtimes: typeof runtimes
  operations: typeof operations
  nodes: typeof nodes
  audit: typeof auditEvents
}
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
let snap: Snapshot

beforeAll(async () => {
  await initDb()
  server.listen({ onUnhandledRequest: 'error' })
  snap = takeSnapshot()
})
afterAll(() => server.close())
beforeEach(() => restoreSnapshot(snap))

let app: App<Element> | null = null
let host: HTMLDivElement | null = null

afterEach(() => {
  app?.unmount()
  app = null
  host?.remove()
  host = null
  document.body.querySelectorAll('.el-overlay, .el-message-box, .el-message').forEach((n) => n.remove())
})

async function flush(times = 8): Promise<void> {
  for (let i = 0; i < times; i++) {
    await nextTick()
    await new Promise((r) => setTimeout(r, 0))
  }
}
const sleep = (ms: number): Promise<void> => new Promise((r) => setTimeout(r, ms))

function q(sel: string): HTMLElement | null {
  return (host ?? document.body).querySelector(sel)
}
function qa(sel: string): HTMLElement[] {
  return [...(host ?? document.body).querySelectorAll(sel)] as HTMLElement[]
}

async function mountAt(component: unknown, path: string): Promise<void> {
  const pinia = createPinia()
  setActivePinia(pinia)
  const auth = useAuthStore(pinia)
  await auth.login('admin', DEMO_PASSWORD)
  auth.permissions = [...FULL_PERMS]
  const stub = { render: () => null }
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/runtimes', name: 'runtimes', component: stub },
      { path: '/runtimes/:id', name: 'runtime-detail', component: stub },
      { path: '/runtimes/:id/provision', name: 'runtime-provision', component: stub },
      { path: '/runtimes/:id/register', name: 'runtime-register', component: stub },
      { path: '/operations', name: 'operations', component: stub },
      { path: '/operations/:id', name: 'job-progress', component: stub },
      { path: '/nodes', name: 'nodes', component: stub },
      { path: '/login', name: 'login', component: stub },
    ],
  })
  await router.push(path)
  await router.isReady()
  host = document.createElement('div')
  document.body.appendChild(host)
  app = createApp(component as never)
  app.use(pinia)
  app.use(router)
  app.use(ElementPlus, { locale: zhCn })
  for (const [name, comp] of Object.entries(ElementPlusIconsVue)) {
    app.component(name, comp as never)
  }
  app.mount(host)
  await flush()
}

/** 克隆一条种子 Runtime 为指定 Node 上的已注销行（P3-1 历史行场景） */
function revokedClone(id: string, nodeId: string): RuntimeInfo {
  const base = runtimes.find((r) => r.id === 'rt-fin-01')!
  return { ...base, id, name: `revoked-${id}`, node_id: nodeId, status: 'revoked', group_ids: [] }
}

/** 构造终态失败 op（直接注入 operations 账本，供详情/操作中心渲染） */
function failedOp(id: string, runtimeId: string, type: 'provision' | 'deprovision', result: Record<string, unknown>): Operation {
  const now = new Date().toISOString()
  return {
    id,
    runtime_id: runtimeId,
    node_id: 'node-a',
    operation_type: type,
    status: 'failed',
    phase: 'failed',
    requested_by: 'u-admin',
    params: {},
    result,
    error_code: (result.manual_fallback as Record<string, unknown> | undefined)?.code as string ?? 'PROVISION_START_FAILED',
    error_message: '演示失败',
    created_at: now,
    started_at: now,
    finished_at: now,
    events: [],
  }
}

/** 三段式确认：create → confirm(token) → 凭据（镜像 provisioningF1 confirmCred） */
async function confirmCred(
  action: 'runtime.provision' | 'runtime.deprovision',
  targetId: string,
  intent: Record<string, unknown>,
): Promise<{ confirmationId: string; confirmToken: string }> {
  const created = await confirmationsApi.create({
    action, target_type: 'runtime', target_id: targetId, intent, reason: '',
  })
  await confirmationsApi.confirm(created.id, { token: created.confirm_token })
  return { confirmationId: created.id, confirmToken: created.confirm_token }
}

/** API 返回的是 wire 克隆；改演示参数必须改账本对象（镜像 C3 夹具） */
function ledgerOp(id: string): Operation {
  const op = operations.find((o) => o.id === id)
  expect(op, `账本应存在 op ${id}`).toBeTruthy()
  return op!
}

// ---------------------------------------------------------------------------
// P3-1 容量提示口径（基线红：读 runtime_count 全量行 → 注销后仍「容量已满」）
// ---------------------------------------------------------------------------

describe('W4-FIX-FE P3-1 容量提示活跃受管口径（镜像 45eb61d ensure_capacity）', () => {
  it('P3-1a 已注销/历史行不计入容量：runtime_count=6（含 3 revoked）→ 提示「受管 Runtimes 2」而非「容量已满（5/3）」', async () => {
    const nodeA = nodes.find((n) => n.id === 'node-a')!
    const originalCount = nodeA.runtime_count
    const originalIds = [...(nodeA.runtime_ids ?? [])]
    const extra = [revokedClone('rt-rev-01', 'node-a'), revokedClone('rt-rev-02', 'node-a'), revokedClone('rt-rev-03', 'node-a')]
    runtimes.push(...extra)
    // 服务端 NodeOut 派生统计是全量行（含 revoked）：6 行 / 排除目标后 5 —— 正是报告「6/5/3」现场
    nodeA.runtime_count = 6
    nodeA.runtime_ids = ['rt-fin-01', 'rt-fin-02', 'rt-dev-02', 'rt-rev-01', 'rt-rev-02', 'rt-rev-03']
    try {
      await mountAt(RuntimeProvisionView, '/runtimes/rt-dev-02/provision')
      await flush(20)
      const hint = q('[data-test="provision-node-hint"]')
      expect(hint, 'Node 提示应渲染').toBeTruthy()
      // 活跃口径：node-a 上非 revoked = rt-fin-01/rt-fin-02（目标 rt-dev-02 排除）= 2 < 3
      expect(hint!.textContent, '容量提示必须按活跃受管口径（基线读 runtime_count → 5/3 容量已满）').toContain('受管 Runtime 2')
      expect(hint!.textContent, '后端 ensure_capacity 已放行（2<3），UI 不得显示容量已满').not.toContain('容量已满')
      expect((q('[data-test="provision-submit"]') as HTMLButtonElement).disabled, '活跃口径未满 → 可提交').toBe(false)
    } finally {
      for (const r of extra) {
        const i = runtimes.indexOf(r)
        if (i >= 0) runtimes.splice(i, 1)
      }
      nodeA.runtime_count = originalCount
      nodeA.runtime_ids = originalIds
    }
  })

  it('P3-1b 注销后不再显示「容量已满」而后端已放行：3/3 满 → revoke 一行 → 重挂载提示 2/3 可提交', async () => {
    const nodeA = nodes.find((n) => n.id === 'node-a')!
    const dev01 = runtimes.find((r) => r.id === 'rt-dev-01')!
    const originalNodeId = dev01.node_id
    const originalCount = nodeA.runtime_count
    const originalIds = [...(nodeA.runtime_ids ?? [])]
    const fin02 = runtimes.find((r) => r.id === 'rt-fin-02')!
    const originalStatus = fin02.status
    try {
      // 活跃 3（fin-01/fin-02/dev-01）+ 目标 dev-02 → 排除目标后 3/3 满
      dev01.node_id = 'node-a'
      nodeA.runtime_count = 4
      nodeA.runtime_ids = ['rt-fin-01', 'rt-fin-02', 'rt-dev-01', 'rt-dev-02']
      await mountAt(RuntimeProvisionView, '/runtimes/rt-dev-02/provision')
      await flush(20)
      expect(q('[data-test="provision-node-hint"]')!.textContent).toContain('容量已满（3/3）')

      // 注销 rt-fin-02（mock DELETE 只改 status，不回写 runtime_count —— 与后端 NodeOut 派生统计滞后一致）
      await runtimesApi.remove('rt-fin-02')
      expect(fin02.status).toBe('revoked')
      expect(nodeA.runtime_count, 'NodeOut.runtime_count 仍是全量行（滞后）').toBe(4)

      app?.unmount()
      app = null
      await mountAt(RuntimeProvisionView, '/runtimes/rt-dev-02/provision')
      await flush(20)
      const hint = q('[data-test="provision-node-hint"]')!
      expect(hint.textContent, '注销后活跃受管=2，后端已放行（基线仍读 runtime_count=4 → 3/3 容量已满）').toContain('受管 Runtime 2')
      expect(hint.textContent).not.toContain('容量已满')
      expect((q('[data-test="provision-submit"]') as HTMLButtonElement).disabled).toBe(false)
    } finally {
      dev01.node_id = originalNodeId
      fin02.status = originalStatus
      nodeA.runtime_count = originalCount
      nodeA.runtime_ids = originalIds
    }
  })

  it('P3-1c 纯函数 activeManagedCount 镜像 managed_runtime_count：同 Node 非 revoked、排除目标', () => {
    const rows = [
      { id: 'a', node_id: 'n1', status: 'online' },
      { id: 'b', node_id: 'n1', status: 'revoked' },
      { id: 'c', node_id: 'n1', status: 'pending' },
      { id: 'd', node_id: 'n2', status: 'online' },
      { id: 'e', node_id: 'n1', status: 'offline' },
    ]
    const fn = (provisioningUtils as Record<string, unknown>).activeManagedCount as
      | ((rows: ReadonlyArray<{ id?: string | null; node_id?: string | null; status?: string | null }>, nodeId: string, exclude?: string | null) => number)
      | undefined
    expect(fn, 'utils/provisioning 应新增 activeManagedCount（镜像 backend managed_runtime_count）').toBeTypeOf('function')
    expect(fn!(rows, 'n1')).toBe(3)
    expect(fn!(rows, 'n1', 'c')).toBe(2)
    expect(fn!(rows, 'n2')).toBe(1)
    expect(fn!(rows, 'n3')).toBe(0)
    // 与 MSW 侧 managedRuntimeCount 同口径（种子 node-a：fin-01/fin-02，排除目标 dev-02）
    expect(fn!(runtimes, 'node-a', 'rt-dev-02')).toBe(managedRuntimeCount('node-a', 'rt-dev-02'))
  })
})

// ---------------------------------------------------------------------------
// P3-2 最近操作错误列（基线红：v-if="row.error_code" 吞掉仅有 error_message 的失败行）
// ---------------------------------------------------------------------------

describe('W4-FIX-FE P3-2 最近操作错误列展示 error_message', () => {
  it('P3-2a 失败行仅有 error_message（error_code=null）→ 错误列展示消息而非「—」', async () => {
    const now = new Date().toISOString()
    operations.push({
      id: 'op-w4-p32-only-msg',
      runtime_id: 'rt-fin-01',
      node_id: 'node-a',
      operation_type: 'restart',
      status: 'failed',
      phase: '',
      requested_by: 'u-admin',
      params: {},
      result: null,
      error_code: null,
      error_message: '镜像拉取失败：registry 连接超时',
      created_at: now,
      started_at: now,
      finished_at: now,
      events: [],
    })
    operations.push({
      id: 'op-w4-p32-both',
      runtime_id: 'rt-fin-01',
      node_id: 'node-a',
      operation_type: 'upgrade',
      status: 'failed',
      phase: '',
      requested_by: 'u-admin',
      params: {},
      result: null,
      error_code: 'UPGRADE_FAILED',
      error_message: '健康检查未通过',
      created_at: now,
      started_at: now,
      finished_at: now,
      events: [],
    })
    try {
      await mountAt(RuntimeDetailView, '/runtimes/rt-fin-01')
      await flush(20)
      const tab = qa('.el-tabs__item').find((t) => t.textContent?.includes('最近操作'))
      expect(tab, '最近操作 tab 应存在').toBeTruthy()
      tab!.click()
      let cells: HTMLElement[] = []
      for (let i = 0; i < 40 && cells.length === 0; i++) {
        await flush(4)
        cells = qa('[data-test="recent-op-error"]')
        if (cells.length === 0) await sleep(50)
      }
      const allText = cells.map((c) => c.textContent ?? '').join('\n')
      expect(allText, '仅有 error_message 的失败行必须渲染消息（基线 v-if=error_code → 「—」）').toContain('镜像拉取失败：registry 连接超时')
      expect(allText, 'code+message 都有时两者都展示').toContain('UPGRADE_FAILED')
      expect(allText).toContain('健康检查未通过')
    } finally {
      for (const id of ['op-w4-p32-only-msg', 'op-w4-p32-both']) {
        const i = operations.findIndex((o) => o.id === id)
        if (i >= 0) operations.splice(i, 1)
      }
    }
  }, 20000)
})

// ---------------------------------------------------------------------------
// manual_fallback 镜像（纯函数逐字断言，真源 git show 45eb61d:shared/protocols/provisioning.py）
// ---------------------------------------------------------------------------

describe('W4-FIX-FE manual_fallback MSW 镜像对齐 backend 45eb61d', () => {
  const EP = '/api/v1/runtimes/rt-dev-02/enrollment'

  it('M1 provision 普通失败：command="" + 「自动 provisioning 失败（reason）：可在 Console 重试…」逐字文案', () => {
    const fb = manualFallback('rt-dev-02', 'provision', 'PROVISION_START_FAILED', '容器启动失败：OCI runtime 错误')
    expect(fb.code).toBe('PROVISION_START_FAILED')
    expect(fb.operation_type).toBe('provision')
    expect(fb.endpoint).toBe(EP)
    expect(fb.command, 'provision 刻意 command=""（部署命令需现签一次性注册令牌）').toBe('')
    expect(fb.message).toBe(
      `自动 provisioning 失败（容器启动失败：OCI runtime 错误）：可在 Console 重试 provisioning，或改用人工部署命令（POST ${EP} 获取 docker run 命令），Runtime 注册流不受影响`,
    )
  })

  it('M2 provision 旧 Node（NODE_PROVISION_UNSUPPORTED）：专门文案，不拼 detail', () => {
    const fb = manualFallback('rt-dev-02', 'provision', 'NODE_PROVISION_UNSUPPORTED', '任意 detail 不应出现')
    expect(fb.command).toBe('')
    expect(fb.message).toBe(
      `Node 未声明 container_provision 能力（旧 Node），无法自动 provisioning：请改用人工部署命令（POST ${EP} 获取 docker run 命令），Runtime 注册流不受影响`,
    )
  })

  it('M3 deprovision 普通失败：真实 teardown 命令（默认保留卷）+ 逐字文案', () => {
    const fb = manualFallback('rt-dev-02', 'deprovision', 'DEPROVISION_FAILED', '清理失败')
    // MAJOR-1 守卫（R1 t_0b028f7e）：后端 endpoint=MANUAL_FALLBACK_ENDPOINT 恒定，
    // deprovision 分支只改 command/message；契约无 /deprovision 路径（真实为 :deprovision 动作式）
    expect(fb.endpoint, 'deprovision 亦须 enrollment endpoint（逐字镜像 45eb61d）').toBe(EP)
    expect(fb.command).toBe(runtimeTeardownCommand('rt-dev-02'))
    expect(fb.command).toBe('docker rm -f fa-runtime-rtdev02')
    expect(fb.message).toBe(
      '自动 deprovision 失败（清理失败）：请在目标主机执行人工清理命令（默认保留数据卷；删卷需显式 remove_volumes=true 并二次确认）',
    )
  })

  it('M4 deprovision remove_volumes=true：命令追加 docker volume rm（显式卷名）', () => {
    const names = runtimeVolumeNames('rt-dev-02')
    const fb = manualFallback('rt-dev-02', 'deprovision', 'DEPROVISION_VOLUME_REMOVE_FAILED', '删卷失败', {
      removeVolumes: true,
      volumeNames: names,
    })
    expect(fb.command).toBe(`docker rm -f fa-runtime-rtdev02 && docker volume rm ${names.join(' ')}`)
  })

  it('M5 code 缺省回落 NODE_PROVISION_UNSUPPORTED（镜像 error_code.strip() or CODE）', () => {
    const fb = manualFallback('rt-dev-02', 'provision', '  ', 'detail')
    expect(fb.code).toBe('NODE_PROVISION_UNSUPPORTED')
    expect(fb.message).toContain('Node 未声明 container_provision 能力（旧 Node），无法自动 provisioning')
  })

  it('M6 detail 截断 300 字符（镜像 str(detail).strip()[:300]）', () => {
    const detail = 'x'.repeat(400)
    const fb = manualFallback('rt-dev-02', 'provision', 'PROVISION_START_FAILED', detail)
    expect(fb.message).toContain(`自动 provisioning 失败（${'x'.repeat(300)}）`)
    expect(fb.message).not.toContain('x'.repeat(301))
  })

  it('M7 runtime_id 未知：endpoint 保留 {runtime_id} 模板（镜像 if runtime_id else MANUAL_FALLBACK_ENDPOINT）', () => {
    const fb = manualFallback('', 'provision', 'PROVISION_CAPACITY_EXCEEDED', '容量超限')
    expect(fb.endpoint).toBe('/api/v1/runtimes/{runtime_id}/enrollment')
    expect(fb.message).toContain('POST /api/v1/runtimes/{runtime_id}/enrollment')
  })
})

// ---------------------------------------------------------------------------
// MSW 集成：容量 409 details.manual_fallback + 失败终态 result_json.manual_fallback
// ---------------------------------------------------------------------------

describe('W4-FIX-FE MSW 失败出口集成（真实 handlers）', () => {
  it('S1 容量 409 details 携带 manual_fallback（镜像 ensure_capacity P2-1：失败即需自助恢复）', async () => {
    const dev01 = runtimes.find((r) => r.id === 'rt-dev-01')!
    const originalNodeId = dev01.node_id
    try {
      dev01.node_id = 'node-a' // 活跃 3/3（排除目标）→ 409
      let err: unknown
      try {
        await provisioningApi.provision('rt-dev-02', {}, { idempotencyKey: 'w4-s1' })
      } catch (e) {
        err = e
      }
      expect(err).toBeInstanceOf(ApiError)
      const e = err as ApiError
      expect(e.status).toBe(409)
      expect(e.code).toBe('PROVISION_CAPACITY_EXCEEDED')
      const fb = (e.details as Record<string, unknown> | null)?.manual_fallback as Record<string, unknown> | undefined
      expect(fb, '容量 409 details 必须带结构化人工出口（基线只有 node_id/managed_runtimes/max_runtimes）').toBeTruthy()
      expect(fb!.code).toBe('PROVISION_CAPACITY_EXCEEDED')
      expect(fb!.operation_type).toBe('provision')
      expect(fb!.command).toBe('')
      expect(fb!.endpoint).toBe('/api/v1/runtimes/rt-dev-02/enrollment')
      expect(fb!.message).toBe(
        '自动 provisioning 失败（Node 受管 Runtime 已达上限 3/3）：可在 Console 重试 provisioning，或改用人工部署命令（POST /api/v1/runtimes/rt-dev-02/enrollment 获取 docker run 命令），Runtime 注册流不受影响',
      )
    } finally {
      dev01.node_id = originalNodeId
    }
  })

  it('S2 provision 失败终态 result.manual_fallback 与后端文案同源（command="" + enrollment 引导）', async () => {
    const cred = await confirmCred('runtime.provision', 'rt-dev-02', { params: {} })
    const created = await provisioningApi.provision('rt-dev-02', {}, { idempotencyKey: 'w4-s2', confirmation: cred })
    const op = ledgerOp(created.id)
    op.params = { ...(op.params ?? {}), simulate: 'fail' }
    op.created_at = new Date(Date.now() - 60_000).toISOString()
    const wire = await operationsApi.get(op.id)
    expect(wire.status).toBe('failed')
    const fb = wire.result?.manual_fallback as Record<string, unknown> | undefined
    expect(fb).toBeTruthy()
    expect(fb!.command).toBe('')
    expect(fb!.endpoint).toBe('/api/v1/runtimes/rt-dev-02/enrollment')
    expect(String(fb!.message), '镜像 backend「自动 provisioning 失败（reason）：可在 Console 重试…」').toContain('自动 provisioning 失败（')
    expect(String(fb!.message)).toContain('可在 Console 重试 provisioning')
    expect(String(fb!.message)).toContain('Runtime 注册流不受影响')
  })

  it('S3 deprovision 失败终态 result.manual_fallback 携带真实 teardown 命令 + 后端文案', async () => {
    // rt-sup-02：node-b（online+能力）上的 offline Runtime → 可 deprovision、零确认
    const created = await provisioningApi.deprovision('rt-sup-02', {}, { idempotencyKey: 'w4-s3' })
    const op = ledgerOp(created.id)
    op.params = { ...(op.params ?? {}), simulate: 'fail' }
    op.created_at = new Date(Date.now() - 60_000).toISOString()
    const wire = await operationsApi.get(op.id)
    expect(wire.status).toBe('failed')
    const fb = wire.result?.manual_fallback as Record<string, unknown> | undefined
    expect(fb).toBeTruthy()
    expect(fb!.command, 'deprovision 失败给真实可执行 teardown（不含令牌）').toBe('docker rm -f fa-runtime-rtsup02')
    expect(String(fb!.message)).toContain('自动 deprovision 失败（')
    expect(String(fb!.message)).toContain('请在目标主机执行人工清理命令（默认保留数据卷；删卷需显式 remove_volumes=true 并二次确认）')
  })

  it('S4 deprovision 删卷失败终态：命令含 docker volume rm（显式卷名，镜像请求参数）', async () => {
    const created = await provisioningApi.deprovision('rt-sup-02', {}, { idempotencyKey: 'w4-s4' })
    const op = ledgerOp(created.id)
    const names = runtimeVolumeNames('rt-sup-02')
    op.params = { ...(op.params ?? {}), simulate: 'fail', remove_volumes: true, volume_names: names }
    op.created_at = new Date(Date.now() - 60_000).toISOString()
    const wire = await operationsApi.get(op.id)
    expect(wire.status).toBe('failed')
    const fb = wire.result?.manual_fallback as Record<string, unknown> | undefined
    expect(fb!.command).toBe(`docker rm -f fa-runtime-rtsup02 && docker volume rm ${names.join(' ')}`)
  })
})

// ---------------------------------------------------------------------------
// P2-1 渲染面板：失败/被拒 → 面板出现；deprovision 命令可复制
// ---------------------------------------------------------------------------

describe('W4-FIX-FE P2-1 人工出口渲染面板', () => {
  it('R1 操作中心详情抽屉：deprovision 失败终态 → 面板出现 + 命令可复制（clipboard 收到真实命令）', async () => {
    const writeText = vi.fn(async (_t: string) => {})
    Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true })
    const fb = manualFallback('rt-fin-01', 'deprovision', 'DEPROVISION_FAILED', '清理失败')
    const op = failedOp('op-w4-r1', 'rt-fin-01', 'deprovision', {
      summary: '清理失败',
      healthy_after: false,
      manual_fallback: fb,
    })
    operations.push(op)
    try {
      // 列表表格无 id 列 → 走 OperationsView 的 ?job= 深链直接打开详情抽屉
      await mountAt(OperationsView, '/operations?job=op-w4-r1')
      await flush(20)
      let cmd: HTMLElement | null = null
      for (let i = 0; i < 40 && !cmd; i++) {
        await flush(4)
        cmd = document.body.querySelector('[data-test="op-fallback-command"]')
        if (!cmd) await sleep(50)
      }
      expect(cmd, '失败终态 result.manual_fallback 必须渲染人工出口面板（基线操作中心不渲染）').toBeTruthy()
      expect(cmd!.textContent).toContain('docker rm -f fa-runtime-rtfin01')
      const copyBtn = document.body.querySelector('[data-test="op-fallback-copy"]') as HTMLElement | null
      expect(copyBtn, 'deprovision 命令非空 → 复制按钮出现').toBeTruthy()
      copyBtn!.click()
      await flush(10)
      expect(writeText, '复制必须写入真实 teardown 命令').toHaveBeenCalledWith('docker rm -f fa-runtime-rtfin01')
    } finally {
      const i = operations.findIndex((o) => o.id === 'op-w4-r1')
      if (i >= 0) operations.splice(i, 1)
    }
  }, 20000)

  it('R2 provisioning 向导容量被拒（409）→ 渲染 details.manual_fallback 引导面板（command="" 不渲染复制按钮）', async () => {
    const dev01 = runtimes.find((r) => r.id === 'rt-dev-01')!
    const originalNodeId = dev01.node_id
    try {
      // TOCTOU：挂载时 dev-01 仍在 node-b → UI 活跃口径 2/3 放行（P3-1 对齐后预检通过）
      await mountAt(RuntimeProvisionView, '/runtimes/rt-dev-02/provision')
      await flush(20)
      const btn = q('[data-test="provision-submit"]') as HTMLButtonElement
      expect(btn.disabled, 'UI 预检 2/3 应放行').toBe(false)
      // 提交前服务端状态变化（并发注册把 dev-01 迁到 node-a）→ 后端 ensure_capacity 3/3 → 409
      dev01.node_id = 'node-a'
      btn.click()
      // 容量预检先于确认闸（镜像 ensure_capacity 在 enforce 之前）→ 直接 409，
      // 不弹二次确认；视图必须从 ApiError.details.manual_fallback 渲染人工出口
      let guidance: HTMLElement | null = null
      for (let i = 0; i < 40 && !guidance; i++) {
        await flush(4)
        guidance = q('[data-test="provision-reject-fallback-guidance"]')
        if (!guidance) await sleep(50)
      }
      expect(guidance, `容量 409 面板缺失 | toast=${document.body.querySelector('.el-message')?.textContent ?? 'none'} | mismatch=${!!q('[data-test="provision-node-mismatch"]')} | hint=${q('[data-test="provision-node-hint"]')?.textContent?.slice(0, 60)} | btn=${(q('[data-test="provision-submit"]') as HTMLButtonElement | null)?.outerHTML?.slice(0, 160)}`).toBeTruthy()
      expect(guidance!.textContent).toContain('自动 provisioning 失败（Node 受管 Runtime 已达上限 3/3）')
      expect(guidance!.textContent).toContain('/api/v1/runtimes/rt-dev-02/enrollment')
      expect(q('[data-test="provision-reject-fallback-command"]'), 'command="" 不得渲染空命令框（MAJOR-3）').toBeNull()
      expect(q('[data-test="provision-reject-fallback-copy"]'), 'command="" 不得渲染复制按钮（MAJOR-3）').toBeNull()
    } finally {
      dev01.node_id = originalNodeId
    }
  }, 20000)
})
