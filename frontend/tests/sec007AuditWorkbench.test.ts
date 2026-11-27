// @vitest-environment jsdom
/**
 * SEC-007 视图级效果测试（其二）：审计确认人列（交付要求 4）+ 审批工作台（交付要求 5）。
 *
 * 范式同 sec007ConfirmDialog.test.ts：真实 SFC × Element Plus × 真实 MSW handlers，
 * 不打 API spy 替身；断言 mock 库内副作用真实发生。
 *
 *  1) 审计页「确认人」列：真实走完 rotate 三段式（发起→本人确认→带凭据执行）后挂载
 *     AuditBackupView，secret.rotate 事件行渲染 detail.confirmation.confirmed_by
 *     （usr-admin）+「本人确认」标签；无确认链事件（user.login）显示 —。
 *  2) 审批工作台四眼全链路：admin 发起 runtime.recreate 凭据 → 第二位管理员 ops
 *     （runtime_admin，具 audit:read + runtimes:operate）在工作台看到 pending 行 →
 *     D8 点「审批」弹决策框 → 选「同意」→ 确认（空 body，method=approver）→
 *     库内 confirmed_by=usr-ops → 记录原位保留可见（已确认待执行，不被 pending 过滤吞掉）→
 *     发起人 admin 带凭据执行 recreate 成功（Operation 落库 + 凭据 consumed）。
 *     全程 token 不得出现在任何渲染文本中。
 *  3) 自审拒绝：发起人本人在工作台决策框批准自己的 pending → 403 提示，行保持 pending。
 *  4) 无 audit:read → 工作台显式警告，不渲染表格。
 */
import { createApp, nextTick, type App } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { createRouter, createMemoryHistory } from 'vue-router'
import { afterEach, beforeAll, afterAll, beforeEach, describe, expect, it, vi } from 'vitest'
import ElementPlus from 'element-plus'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import * as ElementPlusIconsVue from '@element-plus/icons-vue'
import { setupServer } from 'msw/node'
import AuditBackupView from '@/views/AuditBackupView.vue'
import ApprovalWorkbenchView from '@/views/ApprovalWorkbenchView.vue'
import { authHandlers } from '@/mocks/handlers/auth'
import { resourceHandlers } from '@/mocks/handlers/resources'
import { configHandlers } from '@/mocks/handlers/config'
import { opsHandlers } from '@/mocks/handlers/ops'
import { adminHandlers } from '@/mocks/handlers/admin'
import { deviceHandlers } from '@/mocks/handlers/device'
import { confirmationHandlers } from '@/mocks/handlers/confirmations'
import { initDb, secrets, operations, confirmations, auditEvents, DEMO_PASSWORD } from '@/mocks/db'
import { apiPost } from '@/api/client'
import { secretsApi } from '@/api/modules/secrets'
import { confirmationsApi } from '@/api/modules/confirmations'
import { operationsApi } from '@/api/modules/operations'
import { useAuthStore } from '@/stores/auth'
import type { Permission } from '@/utils/permissions'

vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
vi.stubGlobal('IntersectionObserver', class { observe() {} unobserve() {} disconnect() {} })
vi.stubGlobal('matchMedia', vi.fn().mockImplementation((query: string) => ({
  matches: false, media: query, onchange: null,
  addListener: vi.fn(), removeListener: vi.fn(),
  addEventListener: vi.fn(), removeEventListener: vi.fn(), dispatchEvent: vi.fn(),
})))

const server = setupServer(
  ...authHandlers, ...resourceHandlers, ...configHandlers,
  ...opsHandlers, ...adminHandlers, ...deviceHandlers, ...confirmationHandlers,
)
beforeAll(() => server.listen({ onUnhandledRequest: 'error' }))
afterAll(() => server.close())

let app: App<Element> | null = null
let host: HTMLElement

async function flush(times = 12): Promise<void> {
  for (let i = 0; i < times; i++) { await nextTick(); await new Promise((r) => setTimeout(r, 0)) }
}
function buttonsOf(scope: ParentNode): HTMLButtonElement[] {
  return [...scope.querySelectorAll('button')] as HTMLButtonElement[]
}
function btnByText(scope: ParentNode, text: string): HTMLButtonElement | undefined {
  return buttonsOf(scope).find((b) => b.textContent?.trim() === text)
}
async function loginAs(username: string): Promise<void> {
  await apiPost('/auth/login', { username, password: DEMO_PASSWORD })
}
async function mountView(view: unknown, permissions: Permission[]): Promise<void> {
  host = document.createElement('div')
  document.body.appendChild(host)
  const pinia = createPinia()
  setActivePinia(pinia)
  // 权限须在 mount 前就位：视图 onMounted 按 canView 决定是否 load
  useAuthStore().permissions = permissions
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/:pathMatch(.*)*', component: { render: () => null } }],
  })
  await router.push('/')
  await router.isReady()
  app = createApp(view as never)
  app.use(pinia)
  app.use(router)
  app.use(ElementPlus, { locale: zhCn })
  for (const [name, comp] of Object.entries(ElementPlusIconsVue)) app.component(name, comp)
  app.mount(host)
  await flush()
}
/** D8 审批决策框：行内点「审批」→ 弹框（渲染在组件树内）→ 选同意/拒绝 → 确认决策。
 *  替代旧「批准」按钮 + ElMessageBox 预设立场确认。 */
async function openDecisionDialog(row: Element): Promise<HTMLElement> {
  btnByText(row, '审批')!.click()
  await flush()
  const dlg = document.querySelector('[data-test="approval-decision-dialog"]') as HTMLElement | null
  expect(dlg, '审批决策框应可见').toBeTruthy()
  return dlg!
}
async function chooseDecision(dlg: HTMLElement, choice: 'approve' | 'reject'): Promise<void> {
  const input = dlg.querySelector(`[data-test="decision-${choice}"] input`) as HTMLInputElement | null
  expect(input, `决策选项「${choice}」应存在`).toBeTruthy()
  input!.click()
  await flush()
}
function submitDecisionBtn(): HTMLButtonElement {
  const btn = btnByText(document, '确认决策')
  expect(btn, '「确认决策」按钮应可见').toBeTruthy()
  return btn!
}
async function submitDecision(): Promise<void> {
  submitDecisionBtn().click()
  await flush()
}

beforeEach(async () => {
  await initDb()
  await loginAs('admin')
})
afterEach(() => {
  app?.unmount()
  app = null
  host?.remove()
  document.body.innerHTML = ''
})

describe('审计页「确认人」列（detail.confirmation.confirmed_by，交付要求 4）', () => {
  it('rotate 全链路后：secret.rotate 行显示确认人 usr-admin + 本人确认；无凭据事件显示 —', async () => {
    // 真实三段式：发起 → 本人确认 → 带凭据执行（副作用：key_version +1 + 审计确认链）
    const created = await confirmationsApi.create({
      action: 'secret.rotate', target_type: 'secret', target_id: 'sec-provider',
      intent: { value: '审计确认人列新值' }, reason: '审计确认人列效果测试',
    })
    await confirmationsApi.confirm(created.id, { token: created.confirm_token })
    await secretsApi.rotate('sec-provider', { value: '审计确认人列新值' }, {
      confirmationId: created.id, confirmToken: created.confirm_token,
    })
    expect(secrets.find((s) => s.id === 'sec-provider')!.key_version).toBeGreaterThan(1)

    await mountView(AuditBackupView, ['audit:read'])
    const rows = [...host.querySelectorAll('.el-table__row')]
    const rotateRow = rows.find((r) => r.textContent?.includes('secret.rotate'))
    expect(rotateRow, '审计列表应含 secret.rotate 事件').toBeTruthy()
    const confirmer = rotateRow!.querySelector('[data-test="audit-confirmer"]')
    expect(confirmer, 'secret.rotate 行应渲染确认人单元格').toBeTruthy()
    expect(confirmer!.textContent).toContain('usr-admin')
    // 确认方式标签与确认人同格渲染（el-tag 为兄弟节点）
    expect(confirmer!.parentElement!.textContent).toContain('本人确认')
    // 无确认链事件（登录审计）：不渲染确认人单元格，占位 —
    const loginRow = rows.find((r) => r.textContent?.includes('user.login'))
    expect(loginRow, '审计列表应含 user.login 事件').toBeTruthy()
    expect(loginRow!.querySelector('[data-test="audit-confirmer"]')).toBeNull()
    // 库内审计确认链与凭据 id 绑定（可追溯）
    const ev = auditEvents.find((e) => e.action === 'secret.rotate')!
    expect((ev.detail as { confirmation: { confirmation_id: string } }).confirmation.confirmation_id)
      .toBe(created.id)
  })
})

describe('审批工作台（交付要求 5：四眼审批全链路）', () => {
  const PARAMS = { reason: '四眼审批重建验证', grace_period_seconds: 30, require_healthy_after: true }

  it('admin 发起 → ops 工作台批准（空 body）→ admin 带凭据执行成功；token 永不渲染', async () => {
    const created = await confirmationsApi.create({
      action: 'runtime.recreate', target_type: 'runtime', target_id: 'rt-fin-01',
      intent: { params: PARAMS }, reason: '四眼审批重建验证',
    })
    // 第二位管理员（runtime_admin：audit:read + runtimes:operate）
    await loginAs('ops')
    await mountView(ApprovalWorkbenchView, ['audit:read', 'runtimes:read', 'runtimes:operate'])
    const row = [...host.querySelectorAll('.el-table__row')].find(
      (r) => r.textContent?.includes('rt-fin-01'),
    )
    expect(row, 'pending 凭据行应可见').toBeTruthy()
    expect(row!.textContent).toContain('容器重建（recreate）')
    expect(row!.textContent).toContain('待确认')
    expect(row!.textContent).toContain('usr-admin') // 发起人
    // token 不得出现在任何渲染文本
    expect(document.body.textContent).not.toContain(created.confirm_token)

    // D8：点「审批」→ 决策框（详情 + 选同意/拒绝 + 确认），不再预设立场
    const dlg = await openDecisionDialog(row!)
    expect(dlg.textContent).toContain('高风险确认单')
    expect(dlg.textContent).toContain('容器重建（recreate）')
    // 参数键名摘要可见、参数值不可见（intent 服务端只存 sha256）
    expect(dlg.textContent).toContain('params.reason')
    expect(dlg.textContent).toContain('params.grace_period_seconds')
    // 未选择决策前「确认决策」禁用（不预设立场）
    expect(submitDecisionBtn().disabled).toBe(true)
    await chooseDecision(dlg, 'approve')
    expect(submitDecisionBtn().disabled).toBe(false)
    await submitDecision()

    // 库内：confirmed_by=第二位管理员，method=approver，仍待执行
    const rec = confirmations.find((r) => r.id === created.id)!
    expect(rec.status).toBe('confirmed')
    expect(rec.confirmed_by).toBe('usr-ops')
    expect(rec.confirm_method).toBe('approver')
    // D8 批准反馈/历史：批准后记录**原位保留**在当前视图（不再被 pending 过滤瞬间吞掉），
    // 状态即时更新为「已确认（待执行）」+ 决策人可见；API 回读确认状态一致
    await flush()
    const rowAfter = [...host.querySelectorAll('.el-table__row')].find(
      (r) => r.textContent?.includes('rt-fin-01'),
    )
    expect(rowAfter, 'D8：批准后记录应原位保留可见（历史不被 pending 过滤吞掉）').toBeTruthy()
    expect(rowAfter!.textContent).toContain('已确认（待执行）')
    expect(rowAfter!.textContent).toContain('usr-ops')
    const readback = await confirmationsApi.get(created.id)
    expect(readback.status).toBe('confirmed')
    expect(readback.confirmed_by).toBe('usr-ops')
    expect(readback.confirm_method).toBe('approver')

    // 发起人带凭据执行 → Operation 真实落库 + 凭据 consumed
    await loginAs('admin')
    const opsBefore = operations.length
    const op = await operationsApi.createForRuntime('rt-fin-01', {
      operation_type: 'recreate', params: PARAMS,
    }, { confirmation: { confirmationId: created.id, confirmToken: created.confirm_token } })
    expect(operations.length).toBe(opsBefore + 1)
    expect(op.operation_type).toBe('recreate')
    expect(confirmations.find((r) => r.id === created.id)!.status).toBe('consumed')
  })

  it('自审拒绝：发起人本人在工作台批准自己的 pending → 错误提示，行保持待确认', async () => {
    const created = await confirmationsApi.create({
      action: 'runtime.recreate', target_type: 'runtime', target_id: 'rt-fin-01',
      intent: { params: PARAMS }, reason: '自审拒绝验证',
    })
    await mountView(ApprovalWorkbenchView, ['audit:read', 'runtimes:read', 'runtimes:operate'])
    const row = [...host.querySelectorAll('.el-table__row')].find(
      (r) => r.textContent?.includes('rt-fin-01'),
    )!
    // D8 决策框：选「同意」→ 确认决策（空 body，approver 通道）
    const dlg = await openDecisionDialog(row)
    await chooseDecision(dlg, 'approve')
    await submitDecision()
    // 后端语义镜像：本人确认需持 token（CONFIRMATION_TOKEN_REQUIRED），不得静默成功
    expect(document.body.textContent).toContain('token')
    expect(confirmations.find((r) => r.id === created.id)!.status).toBe('pending')
    expect(row.textContent).toContain('待确认')
  })

  it('无 audit:read → 显式警告，不渲染凭据表格', async () => {
    await mountView(ApprovalWorkbenchView, ['runtimes:read'])
    expect(host.textContent).toContain('无审计查看权限')
    expect(host.querySelector('.el-table')).toBeNull()
  })
})