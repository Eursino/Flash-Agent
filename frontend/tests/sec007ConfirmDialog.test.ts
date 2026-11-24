// @vitest-environment jsdom
/**
 * SEC-007 视图级效果测试（t_c00aa658 交付要求 6）：
 * 「无凭据 → 弹窗 → 有凭据 → 请求成功」全链路，真实 SFC × Element Plus × 真实 MSW handlers
 * （不打 API spy 替身——请求真的发到 mock 闸门，断言库内副作用真实发生）：
 *  - SecretsView 轮换：首次执行 403 → 统一确认弹窗（action 中文名/目标/原因/倒计时）→
 *    确认后自动带 X-Confirmation-Id/X-Confirm-Token 重放 → key_version 真实 +1、凭据 consumed、审计确认链；
 *  - SecretsView 删除取消：弹窗取消 → 原请求绝不重放（密钥仍在库、无确认记录发起）；
 *  - SecretsView rekey：全库 key_version +1；
 *  - RuntimeListView recreate：OperationConfirmDialog → SEC-007 弹窗 → Operation 真实落库 + consumed；
 *  - restart 回归：低风险路径绝不弹 SEC-007 窗、Operation 直接落库。
 */
import { createApp, nextTick, type App } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { createRouter, createMemoryHistory, type Router } from 'vue-router'
import ElementPlus from 'element-plus'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import * as ElementPlusIconsVue from '@element-plus/icons-vue'
import { setupServer } from 'msw/node'
import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'
import SecretsView from '@/views/SecretsView.vue'
import RuntimeListView from '@/views/RuntimeListView.vue'
import { authHandlers } from '@/mocks/handlers/auth'
import { resourceHandlers } from '@/mocks/handlers/resources'
import { configHandlers } from '@/mocks/handlers/config'
import { opsHandlers } from '@/mocks/handlers/ops'
import { adminHandlers } from '@/mocks/handlers/admin'
import { deviceHandlers } from '@/mocks/handlers/device'
import { confirmationHandlers } from '@/mocks/handlers/confirmations'
import { initDb, secrets, runtimes, operations, confirmations, auditEvents, DEMO_PASSWORD } from '@/mocks/db'
import { apiPost } from '@/api/client'
import { useAuthStore } from '@/stores/auth'
import type { Permission } from '@/utils/permissions'

class ResizeObserverStub {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}
vi.stubGlobal('ResizeObserver', ResizeObserverStub)
class IntersectionObserverStub {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}
vi.stubGlobal('IntersectionObserver', IntersectionObserverStub)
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
let host: HTMLDivElement
let router: Router

async function flush(times = 12): Promise<void> {
  for (let i = 0; i < times; i++) {
    await nextTick()
    await new Promise((r) => setTimeout(r, 0))
  }
}

function buttonsOf(scope: Element): HTMLElement[] {
  return [...scope.querySelectorAll('button')] as HTMLElement[]
}
function btnByText(scope: Element, text: string): HTMLElement | undefined {
  return buttonsOf(scope).find((b) => b.textContent?.trim() === text)
}
function setInputValue(input: HTMLInputElement | HTMLTextAreaElement, value: string): void {
  const proto = input instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype
  Object.getOwnPropertyDescriptor(proto, 'value')!.set!.call(input, value)
  input.dispatchEvent(new Event('input', { bubbles: true }))
}
function visibleDialog(titlePart: string): HTMLElement | undefined {
  return [...document.querySelectorAll('.el-dialog')].find((d) => d.textContent?.includes(titlePart)) as HTMLElement | undefined
}
/** SEC-007 统一确认弹窗（关闭过渡期间根节点仍在 DOM：按 overlay 可见性判定） */
function hrDialog(): HTMLElement | null {
  const el = document.querySelector('[data-test="high-risk-confirm-dialog"]') as HTMLElement | null
  if (!el) return null
  const overlay = el.closest('.el-overlay') as HTMLElement | null
  if (overlay && overlay.style.display === 'none') return null
  return el
}
function rowByName(name: string): HTMLElement {
  const rows = [...host.querySelectorAll('tbody tr')] as HTMLElement[]
  const row = rows.find((r) => r.textContent?.includes(name))
  expect(row, `行「${name}」应渲染`).toBeTruthy()
  return row!
}

async function mountAt(component: unknown, path: string, perms: Permission[]): Promise<void> {
  const pinia = createPinia()
  setActivePinia(pinia)
  useAuthStore().permissions = perms
  router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path, name: 'page', component: { render: () => null } }],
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
    app.component(name, comp)
  }
  app.mount(host)
  await flush()
}

/** 在 SEC-007 弹窗填原因并点「确认并执行」，等待三段式完成 */
async function submitHr(reason: string): Promise<void> {
  const dlg = hrDialog()
  expect(dlg, 'SEC-007 确认弹窗应出现').toBeTruthy()
  const reasonWrap = dlg!.querySelector('[data-test="confirmation-reason"]') as HTMLElement
  const textarea = (reasonWrap.tagName === 'TEXTAREA' ? reasonWrap : reasonWrap.querySelector('textarea')) as HTMLTextAreaElement
  setInputValue(textarea, reason)
  await flush(2)
  const submit = dlg!.querySelector('[data-test="confirmation-submit"]') as HTMLButtonElement
  expect(submit.disabled, '填原因后提交钮应启用').toBe(false)
  submit.click()
  // issue → confirm → 重放原请求：三次真实 HTTP 往返；轮询至弹窗关闭（destroy-on-close）
  for (let i = 0; i < 80 && hrDialog(); i++) {
    await nextTick()
    await new Promise((r) => setTimeout(r, 5))
  }
}

beforeEach(async () => {
  await initDb()
  confirmations.length = 0
  auditEvents.length = 0
  operations.length = 0
  server.resetHandlers()
  // mock 闸门按登录会话解析当前用户：必须真实登录（store 权限只驱动 UI 门控）
  await apiPost('/auth/login', { username: 'admin', password: DEMO_PASSWORD })
})

afterEach(() => {
  app?.unmount()
  app = null
  host?.remove()
  document.body.innerHTML = ''
  vi.restoreAllMocks()
})

describe('SecretsView × SEC-007（真实 MSW 闸门）', () => {
  const PERMS: Permission[] = ['secrets:read', 'secrets:write', 'configs:read']

  it('轮换全链路：无凭据 403 → 弹窗 → 确认后带凭据重放 → key_version 真实 +1 + consumed + 审计确认链', async () => {
    await mountAt(SecretsView, '/secrets', PERMS)
    const s = secrets.find((x) => x.id === 'sec-provider')!
    const v0 = s.key_version
    btnByText(rowByName('provider-api-key'), '轮换')!.click()
    await flush()
    const rotateDlg = visibleDialog('轮换')
    expect(rotateDlg, '轮换对话框应出现').toBeTruthy()
    setInputValue(rotateDlg!.querySelector('input') as HTMLInputElement, '视图级新值-rotate')
    await flush(2)
    btnByText(rotateDlg!, '确认轮换')!.click()
    await flush()

    // 首次执行被闸门 403 → 统一确认弹窗（不得显示成权限不足）
    const dlg = hrDialog()
    expect(dlg, 'SEC-007 弹窗应出现').toBeTruthy()
    expect(dlg!.textContent).toContain('轮换密钥值')
    expect(dlg!.textContent).toContain('provider-api-key')
    expect(dlg!.querySelector('[data-test="confirmation-countdown"]')).toBeTruthy()
    expect(document.querySelector('.el-message--error')?.textContent ?? '').not.toContain('权限不足')
    expect(s.key_version, '弹窗阶段副作用未发生').toBe(v0)
    // 弹窗先开、凭据在提交时才发起（issue 在 submit 内）
    expect(confirmations.length).toBe(0)

    await submitHr('视图级效果测试：轮换')
    expect(hrDialog(), '成功后弹窗关闭').toBeNull()
    expect(s.key_version, '重放真实生效').toBe(v0 + 1)
    expect(confirmations.length).toBe(1)
    expect(confirmations[0].status).toBe('consumed')
    const ev = auditEvents.find((e) => e.action === 'secret.rotate' && e.target_id === s.id)
    expect((ev!.detail as { confirmation?: { confirmed_by: string; confirm_method: string } }).confirmation)
      .toMatchObject({ confirmed_by: 'usr-admin', confirm_method: 'token' })
    expect(document.querySelector('.el-message--success')?.textContent).toContain('Secret 已轮换')
  })

  it('删除取消幂等：弹窗取消 → 原请求绝不重放（密钥仍在库、未发起确认、无删除审计）', async () => {
    await mountAt(SecretsView, '/secrets', PERMS)
    btnByText(rowByName('unused-demo-secret'), '删除')!.click()
    await flush(6)
    // SEC-007 统一弹窗取代原轻量 ElMessageBox：删除直接进确认流
    const dlg = hrDialog()
    expect(dlg, 'secret.delete 闸门 → SEC-007 弹窗').toBeTruthy()
    expect(dlg!.textContent).toContain('删除密钥')
    // 直接取消（不填原因不提交）
    ;(dlg!.querySelector('[data-test="confirmation-cancel"]') as HTMLElement).click()
    for (let i = 0; i < 80 && hrDialog(); i++) {
      await nextTick()
      await new Promise((r) => setTimeout(r, 5))
    }
    expect(hrDialog()).toBeNull()
    expect(secrets.some((x) => x.id === 'sec-unused'), '取消后密钥仍在库').toBe(true)
    expect(confirmations.length, '取消不得发起确认记录').toBe(0)
    expect(auditEvents.some((e) => e.action === 'secret.delete' && e.outcome === 'success')).toBe(false)
  })

  it('rekey 全链路：弹窗确认 → 全库 key_version +1（target_id=all）', async () => {
    await mountAt(SecretsView, '/secrets', PERMS)
    const before = secrets.map((s) => s.key_version)
    ;(host.querySelector('[data-test="rekey-btn"]') as HTMLElement).click()
    await flush()
    const dlg = hrDialog()
    expect(dlg, 'rekey 直接进 SEC-007 弹窗').toBeTruthy()
    expect(dlg!.textContent).toContain('主密钥 rekey')
    await submitHr('视图级效果测试：rekey')
    expect(hrDialog()).toBeNull()
    secrets.forEach((s, i) => expect(s.key_version).toBe(before[i] + 1))
    const row = confirmations.find((r) => r.action === 'secret.rekey')!
    expect(row.target_id).toBe('all')
    expect(row.status).toBe('consumed')
  })
})

describe('RuntimeListView × SEC-007（真实 MSW 闸门）', () => {
  const PERMS: Permission[] = ['runtimes:read', 'runtimes:operate', 'nodes:read']

  it('recreate 全链路：原因门控 → SEC-007 弹窗 → Operation 真实落库 + consumed + 审计确认链', async () => {
    await mountAt(RuntimeListView, '/runtimes', PERMS)
    const rt = runtimes.find((r) => r.id === 'rt-fin-01')!
    const opsBefore = operations.length
    btnByText(rowByName('finance-assistant-01'), '重建')!.click()
    await flush()
    const opDlg = visibleDialog('确认执行：容器重建')
    expect(opDlg, 'recreate 确认对话框应出现').toBeTruthy()
    setInputValue(opDlg!.querySelector('textarea') as HTMLTextAreaElement, '视图级重建原因')
    await flush(2)
    btnByText(opDlg!, '确认执行容器重建')!.click()
    await flush()

    const dlg = hrDialog()
    expect(dlg, '首次执行 403 → SEC-007 弹窗').toBeTruthy()
    expect(dlg!.textContent).toContain('容器重建')
    expect(operations.length, '弹窗阶段 Operation 未落库').toBe(opsBefore)
    await submitHr('视图级效果测试：recreate')
    expect(hrDialog()).toBeNull()
    expect(operations.length, '重放真实落库').toBe(opsBefore + 1)
    const op = operations[operations.length - 1]
    expect(op.operation_type).toBe('recreate')
    expect(op.runtime_id).toBe(rt.id)
    const row = confirmations.find((r) => r.action === 'runtime.recreate')!
    expect(row.status).toBe('consumed')
    const ev = auditEvents.find((e) => e.action === 'runtime.recreate' && e.target_id === rt.id)
    expect((ev!.detail as { confirmation?: { confirmed_by: string } }).confirmation?.confirmed_by).toBe('usr-admin')
  })

  it('restart 回归：不弹 SEC-007 窗、Operation 直接落库、零确认记录', async () => {
    await mountAt(RuntimeListView, '/runtimes', PERMS)
    const opsBefore = operations.length
    btnByText(rowByName('finance-assistant-01'), '重启')!.click()
    await flush()
    const opDlg = visibleDialog('确认执行：重启')
    expect(opDlg).toBeTruthy()
    setInputValue(opDlg!.querySelector('textarea') as HTMLTextAreaElement, '视图级重启原因')
    await flush(2)
    btnByText(opDlg!, '确认执行重启')!.click()
    await flush(24)
    expect(hrDialog(), 'restart 不得触发 SEC-007 弹窗').toBeNull()
    expect(operations.length).toBe(opsBefore + 1)
    expect(operations[operations.length - 1].operation_type).toBe('restart')
    expect(confirmations.length).toBe(0)
  })
})
