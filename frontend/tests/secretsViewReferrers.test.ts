// @vitest-environment jsdom
/**
 * DEF-016 视图级回归：SecretsView 展开行如实展示「显式绑定 + 配置引用」。
 *
 * 缺陷复盘（人类实测）：密钥被 Provider/MCP/Channel 经 secret_ref_id 引用时，
 * 旧 UI 只看 SecretBinding，展开行误报「无绑定，可安全删除」，而真实删除被 409 拒绝。
 * 本文件以真实 SFC × Element Plus 挂载 + API spy 替身断言展示判定：
 *  - 仅配置引用（无绑定）→ 引用明细（类型/名称/ID）+「删除将被服务端拒绝（409）」，绝不显示可安全删除；
 *  - 两来源皆空 → 「无引用，可安全删除」；
 *  - 引用数 = 绑定 + 配置引用合计；
 *  - fail-closed：任一来源查询失败 → 「未知」+ 错误提示，绝不宣称可安全删除；
 *  - 删除 409 SECRET_IN_USE → 逐字展示后端 message（旧码 IN_USE 分支已修正）。
 * wire 契约/信封/排序/权限由 secretReferrers.test.ts（真实 MSW handlers × 真实 client）覆盖，两层互补。
 */
import { createApp, nextTick, type App } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { createRouter, createMemoryHistory, type Router } from 'vue-router'
import ElementPlus from 'element-plus'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import * as ElementPlusIconsVue from '@element-plus/icons-vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import SecretsView from '@/views/SecretsView.vue'
import { secretsApi } from '@/api/modules/secrets'
import { confirmationsApi } from '@/api/modules/confirmations'
import { ApiError } from '@/api/client'
import { useAuthStore } from '@/stores/auth'
import type { SecretBinding, SecretMeta, SecretReferrers, Confirmation, ConfirmationCreated } from '@/api/types'

/** jsdom 无 ResizeObserver（el-table 依赖）——最小替身 */
class ResizeObserverStub {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}
vi.stubGlobal('ResizeObserver', ResizeObserverStub)

function mkSecret(id: string, name: string): SecretMeta {
  return {
    id, name, configured: true, fingerprint: 'sha256:mock', algorithm: 'AES-256-GCM',
    key_version: 1, rotated_at: null, created_at: '2026-11-22T00:00:00Z', updated_at: '2026-11-22T00:00:00Z',
  } as SecretMeta
}

const SECRETS: SecretMeta[] = [
  mkSecret('sec-bind-only', 'bind-only-key'),
  mkSecret('sec-ref-only', 'wecom-bot-secret'),
  mkSecret('sec-both', 'both-key'),
  mkSecret('sec-none', 'unused-key'),
]

const BINDINGS: SecretBinding[] = [
  { id: 'bind-a', secret_id: 'sec-bind-only', resource_type: 'provider', resource_id: 'prov-x', purpose: 'api_key', created_at: '2026-11-22T00:00:00Z' },
  { id: 'bind-b', secret_id: 'sec-both', resource_type: 'mcp', resource_id: 'mcp-x', purpose: 'bearer_token', created_at: '2026-11-22T00:00:00Z' },
]

const REFERRERS: Record<string, SecretReferrers> = {
  'sec-bind-only': { secret_id: 'sec-bind-only', references: [], references_count: 0 },
  'sec-ref-only': {
    secret_id: 'sec-ref-only',
    references: [{ resource_type: 'channel', resource_id: 'chan-wecom', name: '企微群机器人（Mock）' }],
    references_count: 1,
  },
  'sec-both': {
    secret_id: 'sec-both',
    references: [
      { resource_type: 'provider', resource_id: 'prov-y', name: 'Y Provider' },
      { resource_type: 'mcp', resource_id: 'mcp-y', name: 'Y MCP' },
    ],
    references_count: 2,
  },
  'sec-none': { secret_id: 'sec-none', references: [], references_count: 0 },
}

function fakePage() {
  return { items: [...SECRETS], total: SECRETS.length, page: 1, page_size: 20, request_id: 'req-def016' }
}

let app: App<Element> | null = null
let host: HTMLDivElement
let router: Router
let listCalls = 0

async function flush(): Promise<void> {
  await nextTick()
  await new Promise((r) => setTimeout(r, 0))
  await nextTick()
  await new Promise((r) => setTimeout(r, 0))
}

/** 真实用户路径：点击第 i 行展开图标，返回展开区元素 */
async function expandRow(index: number, id: string): Promise<HTMLElement> {
  const icons = [...host.querySelectorAll('.el-table__expand-icon')] as HTMLElement[]
  expect(icons.length).toBe(SECRETS.length)
  icons[index].click()
  await flush()
  const box = host.querySelector(`[data-test="secret-expand-${id}"]`) as HTMLElement
  expect(box, `展开区 secret-expand-${id} 应渲染`).toBeTruthy()
  return box
}

function refCount(id: string): string {
  return host.querySelector(`[data-test="ref-count-${id}"]`)?.textContent?.trim() ?? ''
}

/** 以当前 spy 配置重新挂载（失败路径用例用）；权限口径与 beforeEach 一致 */
async function remount(): Promise<void> {
  app!.unmount()
  host.remove()
  document.body.innerHTML = ''
  const pinia = createPinia()
  setActivePinia(pinia)
  useAuthStore().permissions = ['secrets:read', 'secrets:write']
  host = document.createElement('div')
  document.body.appendChild(host)
  app = createApp(SecretsView)
  app.use(pinia)
  app.use(router)
  app.use(ElementPlus, { locale: zhCn })
  for (const [name, component] of Object.entries(ElementPlusIconsVue)) {
    app.component(name, component)
  }
  app.mount(host)
  await flush()
}

beforeEach(async () => {
  listCalls = 0
  vi.spyOn(secretsApi, 'list').mockImplementation(async () => {
    listCalls += 1
    return fakePage()
  })
  vi.spyOn(secretsApi.bindings, 'listAll').mockResolvedValue([...BINDINGS])
  vi.spyOn(secretsApi, 'referrers').mockImplementation(async (id: string) => {
    return REFERRERS[id] ?? { secret_id: id, references: [], references_count: 0 }
  })
  // SEC-007：删除改走统一确认弹窗（issue→confirm→带凭据重放）。
  // 本文件聚焦 409 文案/刷新行为，确认三段式以 spy 替身供凭据（wire 语义由 sec007 套件覆盖）。
  vi.spyOn(confirmationsApi, 'create').mockResolvedValue({
    id: 'conf-def016', action: 'secret.delete', target_type: 'secret', target_id: 'sec-x',
    intent_sha256: 'sha256:def016', status: 'pending', expires_at: '2026-11-22T00:05:00Z',
    confirm_token: 'tok-def016',
  } as ConfirmationCreated)
  vi.spyOn(confirmationsApi, 'confirm').mockResolvedValue({
    id: 'conf-def016', status: 'confirmed', confirmed_by: 'usr-admin', confirm_method: 'token',
  } as Confirmation)
  const pinia = createPinia()
  setActivePinia(pinia)
  // canManage 在 setup 求值：挂载前授予密钥管理权限（镜像 main.ts 单一 pinia）
  useAuthStore().permissions = ['secrets:read', 'secrets:write']
  router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/secrets', name: 'secrets', component: { render: () => null } }],
  })
  await router.push('/secrets')
  await router.isReady()
  host = document.createElement('div')
  document.body.appendChild(host)
  app = createApp(SecretsView)
  app.use(pinia)
  app.use(router)
  app.use(ElementPlus, { locale: zhCn })
  for (const [name, component] of Object.entries(ElementPlusIconsVue)) {
    app.component(name, component)
  }
  app.mount(host)
  await flush()
})

afterEach(() => {
  app?.unmount()
  app = null
  host.remove()
  document.body.innerHTML = ''
  vi.restoreAllMocks()
})

describe('DEF-016 展开行如实展示（视图级）', () => {
  it('仅配置引用（无绑定）→ 引用明细 + 409 警示，绝不显示「可安全删除」（核心缺陷场景）', async () => {
    const box = await expandRow(1, 'sec-ref-only')
    expect(box.textContent).toContain('无显式绑定')
    const table = box.querySelector('[data-test="referrers-table"]')
    expect(table).toBeTruthy()
    expect(table!.textContent).toContain('Channel')
    expect(table!.textContent).toContain('企微群机器人（Mock）')
    expect(table!.textContent).toContain('chan-wecom')
    const hint = box.querySelector('[data-test="in-use-hint"]')
    expect(hint).toBeTruthy()
    expect(hint!.textContent).toContain('删除将被服务端拒绝（409）')
    expect(box.querySelector('[data-test="safe-delete-hint"]')).toBeNull()
    expect(box.textContent).not.toContain('可安全删除')
    expect(refCount('sec-ref-only')).toBe('1')
    // 每个密钥都查询了 referrers（与后端删除守卫同源端点）
    expect(secretsApi.referrers).toHaveBeenCalledWith('sec-ref-only')
  })

  it('两来源皆空 → 「无引用，可安全删除」；引用数 0', async () => {
    const box = await expandRow(3, 'sec-none')
    expect(box.textContent).toContain('无显式绑定')
    expect(box.textContent).toContain('无配置引用')
    expect(box.querySelector('[data-test="safe-delete-hint"]')?.textContent).toContain('无引用，可安全删除')
    expect(box.querySelector('[data-test="in-use-hint"]')).toBeNull()
    expect(box.querySelector('[data-test="refs-error-hint"]')).toBeNull()
    expect(refCount('sec-none')).toBe('0')
  })

  it('绑定 + 配置引用并存 → 两张明细表都展示，引用数为合计', async () => {
    const box = await expandRow(2, 'sec-both')
    expect(box.querySelector('[data-test="bindings-table"]')!.textContent).toContain('mcp-x')
    const refsTable = box.querySelector('[data-test="referrers-table"]')!
    expect(refsTable.textContent).toContain('prov-y')
    expect(refsTable.textContent).toContain('mcp-y')
    expect(box.textContent).toContain('显式绑定（1）')
    expect(box.textContent).toContain('配置引用（2）')
    expect(box.querySelector('[data-test="in-use-hint"]')).toBeTruthy()
    expect(box.querySelector('[data-test="safe-delete-hint"]')).toBeNull()
    expect(refCount('sec-both')).toBe('3')
  })

  it('仅显式绑定（无配置引用）→ 绑定明细 + 409 警示，不显示可安全删除', async () => {
    const box = await expandRow(0, 'sec-bind-only')
    expect(box.querySelector('[data-test="bindings-table"]')!.textContent).toContain('prov-x')
    expect(box.textContent).toContain('无配置引用')
    expect(box.querySelector('[data-test="in-use-hint"]')).toBeTruthy()
    expect(box.querySelector('[data-test="safe-delete-hint"]')).toBeNull()
    expect(refCount('sec-bind-only')).toBe('1')
  })

  it('旧误导文案「无绑定，可安全删除」不得再出现于任何展开行', async () => {
    for (let i = 0; i < SECRETS.length; i++) await expandRow(i, SECRETS[i].id)
    expect(host.textContent).not.toContain('无绑定，可安全删除')
  })
})

describe('DEF-016 fail-closed：查询失败不得宣称可安全删除', () => {
  it('referrers 查询失败 → 该密钥「未知」+ 错误提示；其余密钥不受影响', async () => {
    vi.spyOn(secretsApi, 'referrers').mockImplementation(async (id: string) => {
      if (id === 'sec-none') throw new ApiError(500, { code: 'INTERNAL', message: '内部错误' }, 'req-x')
      return REFERRERS[id]
    })
    await remount()
    const box = await expandRow(3, 'sec-none')
    expect(box.querySelector('[data-test="refs-error-hint"]')?.textContent).toContain('无法确认是否可安全删除')
    expect(box.querySelector('[data-test="safe-delete-hint"]')).toBeNull()
    expect(refCount('sec-none')).toBe('未知')
    // 其他密钥仍如实展示
    const okBox = await expandRow(1, 'sec-ref-only')
    expect(okBox.querySelector('[data-test="in-use-hint"]')).toBeTruthy()
    expect(refCount('sec-ref-only')).toBe('1')
  })

  it('绑定查询失败 → 全部密钥「未知」，即使配置引用为空也不显示可安全删除', async () => {
    vi.spyOn(secretsApi.bindings, 'listAll').mockRejectedValue(new ApiError(500, { code: 'INTERNAL', message: '内部错误' }, 'req-x'))
    await remount()
    const box = await expandRow(3, 'sec-none')
    expect(box.querySelector('[data-test="refs-error-hint"]')?.textContent).toContain('绑定查询失败')
    expect(box.querySelector('[data-test="safe-delete-hint"]')).toBeNull()
    for (const s of SECRETS) expect(refCount(s.id)).toBe('未知')
  })
})

describe('DEF-016 删除 409 SECRET_IN_USE —— 逐字展示后端文案', () => {
  /** 真实用户路径（SEC-007 后）：点删除 → 统一确认弹窗填原因 → 「确认并执行」 */
  async function clickDelete(rowIndex: number): Promise<void> {
    const rows = [...host.querySelectorAll('.el-table__body-wrapper tbody tr.el-table__row')] as HTMLElement[]
    const btns = [...rows[rowIndex].querySelectorAll('button')] as HTMLElement[]
    const del = btns.find((b) => b.textContent?.trim() === '删除')
    expect(del, '删除按钮应可见（canManage）').toBeTruthy()
    del!.click()
    await flush()
    const dlg = document.querySelector('[data-test="high-risk-confirm-dialog"]') as HTMLElement
    expect(dlg, 'SEC-007 确认弹窗应出现').toBeTruthy()
    const reason = dlg.querySelector('[data-test="confirmation-reason"]') as HTMLTextAreaElement
    reason.value = 'DEF-016 视图回归删除'
    reason.dispatchEvent(new Event('input', { bubbles: true }))
    await flush()
    const submit = dlg.querySelector('[data-test="confirmation-submit"]') as HTMLButtonElement
    expect(submit.disabled).toBe(false)
    submit.click()
    // issue→confirm→remove 均为 spy 替身（微任务即决）；轮询至弹窗关闭
    for (let i = 0; i < 60; i++) {
      const overlay = dlg.closest('.el-overlay') as HTMLElement | null
      if (!document.contains(dlg) || (overlay && overlay.style.display === 'none')) break
      await flush()
    }
    await flush()
  }

  it('409 SECRET_IN_USE → el-message--error 逐字后端 message，密钥仍在列表', async () => {
    const backendMessage = '密钥仍被 Provider / MCP / 通道引用，先解除引用再删除'
    // SEC-007 闸门镜像：首次无凭据 → 403 CONFIRMATION_REQUIRED；带凭据重放 → 409 业务拒绝
    vi.spyOn(secretsApi, 'remove').mockImplementation(async (_id: string, cred?: { confirmationId: string }) => {
      if (!cred) throw new ApiError(403, { code: 'CONFIRMATION_REQUIRED', message: '该操作需要二次确认' }, 'req-gate')
      throw new ApiError(409, { code: 'SECRET_IN_USE', message: backendMessage, details: { references_count: 1 } }, 'req-409')
    })
    const callsBefore = listCalls
    await clickDelete(1)
    const msg = document.querySelector('.el-message--error')
    expect(msg, '应出现错误 toast').toBeTruthy()
    expect(msg!.textContent).toContain(backendMessage)
    // 重放确实携带了确认凭据（第二段式生效）
    const calls = (secretsApi.remove as ReturnType<typeof vi.fn>).mock.calls
    expect(calls.length).toBe(2)
    expect(calls[1][1]).toEqual({ confirmationId: 'conf-def016', confirmToken: 'tok-def016' })
    // 409 后刷新引用展示（reloadAll），密钥未被删除仍在列表
    expect(listCalls).toBeGreaterThan(callsBefore)
    expect(host.textContent).toContain('wecom-bot-secret')
  })

  it('删除成功 → 刷新列表与两类引用数据', async () => {
    vi.spyOn(secretsApi, 'remove').mockImplementation(async (_id: string, cred?: { confirmationId: string }) => {
      if (!cred) throw new ApiError(403, { code: 'CONFIRMATION_REQUIRED', message: '该操作需要二次确认' }, 'req-gate')
      return { ok: true }
    })
    const refCallsBefore = (secretsApi.referrers as ReturnType<typeof vi.fn>).mock.calls.length
    await clickDelete(3)
    expect(document.querySelector('.el-message--success')?.textContent).toContain('已删除')
    expect((secretsApi.referrers as ReturnType<typeof vi.fn>).mock.calls.length).toBeGreaterThan(refCallsBefore)
  })
})