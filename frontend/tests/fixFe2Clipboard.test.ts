// @vitest-environment jsdom
/**
 * [v1.1.1][FIX-FE2] D6 证伪回归：复制按钮在非安全上下文（http://192.168.112.55）下的兜底。
 *
 * 缺陷：四处复制（token / 部署命令 / profile_id / backfill 命令）直调 navigator.clipboard.writeText。
 * 该 API 仅安全上下文（HTTPS/localhost）可用；HTTP IP 部署下 navigator.clipboard === undefined，
 * catch 只弹「浏览器不允许自动复制」——用户无任何可用复制路径。
 *
 * 修复后行为：统一 utils/clipboard.copyText —— clipboard 优先；不可用/被拒时回退
 * document.execCommand('copy')（临时 textarea select+copy），成功提示不变；双失败才提示手动选择。
 *
 * 基线证伪：本文件在基线 25b96e8 隔离 worktree 全红（clipboard undefined → TypeError → 仅 warning，
 * execCommand 从未被调用）；修复分支全绿。
 */
import { createApp, nextTick, type App } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { createRouter, createMemoryHistory, type Router } from 'vue-router'
import ElementPlus from 'element-plus'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import * as ElementPlusIconsVue from '@element-plus/icons-vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { copyText } from '@/utils/clipboard'
import TokenOnceDialog from '@/components/TokenOnceDialog.vue'
import ConfigBodyEditor from '@/components/ConfigBodyEditor.vue'
import ConfigPublishView from '@/views/ConfigPublishView.vue'
import { configApi } from '@/api/modules/config'
import { runtimesApi } from '@/api/modules/runtimes'
import { providersApi } from '@/api/modules/providers'
import { profilesApi } from '@/api/modules/profiles'
import { useAuthStore } from '@/stores/auth'
import { defaultRuntimeConfig } from '@/utils/configSchema'
import type {
  ConfigTemplate, ConfigVersion, EnrollmentCreated, Profile, ProviderPreset, RuntimeInfo, ValidateResult,
} from '@/api/types'

class ResizeObserverStub {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}
vi.stubGlobal('ResizeObserver', ResizeObserverStub)

let app: App<Element> | null = null
let host: HTMLDivElement
let router: Router
let execCommandMock: ReturnType<typeof vi.fn>

async function flush(): Promise<void> {
  for (let i = 0; i < 3; i++) {
    await nextTick()
    await new Promise((r) => setTimeout(r, 0))
  }
  await nextTick()
}

async function waitFor(check: () => boolean, label: string): Promise<void> {
  for (let i = 0; i < 40; i++) {
    if (check()) return
    await flush()
  }
  expect(check(), `等待超时：${label}`).toBe(true)
}

function q(selector: string): Element | null {
  return document.body.querySelector(selector)
}
function qa(selector: string): Element[] {
  return [...document.body.querySelectorAll(selector)]
}
function messageTexts(): string[] {
  return qa('.el-message').map((m) => m.textContent ?? '')
}

/** 模拟非安全上下文：navigator.clipboard 不存在（HTTP IP 部署的真实形态） */
function removeClipboard(): void {
  Object.defineProperty(navigator, 'clipboard', { value: undefined, configurable: true })
}
function setClipboard(writeText: ReturnType<typeof vi.fn>): void {
  Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true })
}

function mountApp(component: Parameters<typeof createApp>[0]): void {
  const pinia = createPinia()
  setActivePinia(pinia)
  host = document.createElement('div')
  document.body.appendChild(host)
  app = createApp(component)
  app.use(pinia)
  app.use(ElementPlus, { locale: zhCn })
  for (const [name, c] of Object.entries(ElementPlusIconsVue)) app.component(name, c)
}

beforeEach(() => {
  // jsdom 未实现 execCommand：显式安装可控替身（回退路径的观测点）
  execCommandMock = vi.fn(() => true)
  Object.defineProperty(document, 'execCommand', { value: execCommandMock, configurable: true, writable: true })
  removeClipboard()
})
afterEach(() => {
  app?.unmount()
  app = null
  host?.remove()
  document.body.innerHTML = ''
  vi.restoreAllMocks()
})

describe('D6-1 copyText 统一工具：clipboard 优先 + execCommand 回退', () => {
  it('clipboard 可用且成功 → 直接 writeText，不走 execCommand', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    setClipboard(writeText)
    expect(await copyText('hello')).toBe(true)
    expect(writeText).toHaveBeenCalledWith('hello')
    expect(execCommandMock).not.toHaveBeenCalled()
  })

  it('非安全上下文（clipboard undefined）→ execCommand 回退成功，文本经临时 textarea 选中复制', async () => {
    removeClipboard()
    expect(await copyText('flash-agent enroll --token t-1')).toBe(true)
    expect(execCommandMock).toHaveBeenCalledWith('copy')
    // 临时 textarea 已清理（不留 DOM 残留、不泄露令牌到页面）
    expect(document.body.querySelectorAll('textarea').length).toBe(0)
  })

  it('clipboard.writeText 被拒（权限/焦点）→ 回退 execCommand 成功', async () => {
    setClipboard(vi.fn().mockRejectedValue(new DOMException('Denied', 'NotAllowedError')))
    expect(await copyText('cmd')).toBe(true)
    expect(execCommandMock).toHaveBeenCalledWith('copy')
  })

  it('双通道均失败 → 返回 false（调用方提示手动选择，不抛异常）', async () => {
    setClipboard(vi.fn().mockRejectedValue(new Error('denied')))
    execCommandMock.mockReturnValue(false)
    expect(await copyText('cmd')).toBe(false)
  })
})

const ENROLLMENT = {
  enrollment_token: 'enr-once-token-abc',
  expires_at: new Date(Date.now() + 15 * 60_000).toISOString(),
  deployment: {
    command: 'flash-agent enroll --token enr-once-token-abc --endpoint http://192.168.112.55',
    runtime_group_name: '默认组',
    endpoint: 'http://192.168.112.55',
    runtime_id: 'rt-1',
  },
} as unknown as EnrollmentCreated

async function mountTokenDialog(): Promise<void> {
  const { h } = await import('vue')
  mountApp({
    setup() {
      return () => h(TokenOnceDialog, { modelValue: true, enrollment: ENROLLMENT })
    },
  })
  app!.mount(host)
  await waitFor(() => q('[data-test="copy-token"]') !== null, 'token 复制按钮渲染')
}

describe('D6-2 TokenOnceDialog：token / 部署命令复制（非安全上下文）', () => {
  it('clipboard 不可用 → 「复制 Token」经 execCommand 回退成功（不再「浏览器不允许自动复制」）', async () => {
    await mountTokenDialog()
    ;(q('[data-test="copy-token"]') as HTMLButtonElement).click()
    await flush()
    expect(execCommandMock).toHaveBeenCalledWith('copy')
    const msgs = messageTexts()
    expect(msgs.some((t) => t.includes('已复制到剪贴板')), `应成功提示，实际：${msgs.join('|')}`).toBe(true)
    expect(msgs.some((t) => t.includes('浏览器不允许自动复制'))).toBe(false)
  })

  it('clipboard 不可用 → 「复制部署命令」经 execCommand 回退成功（命令含令牌，仅剪贴板）', async () => {
    await mountTokenDialog()
    ;(q('[data-test="copy-command"]') as HTMLButtonElement).click()
    await flush()
    expect(execCommandMock).toHaveBeenCalledWith('copy')
    const msgs = messageTexts()
    expect(msgs.some((t) => t.includes('部署命令已复制'))).toBe(true)
    expect(msgs.some((t) => t.includes('浏览器不允许自动复制'))).toBe(false)
    // 令牌纪律：提示与 DOM 消息中不回显令牌
    expect(msgs.join('|')).not.toContain('enr-once-token-abc')
  })

  it('双通道失败 → 明确「请手动选择复制」引导（不静默失败）', async () => {
    execCommandMock.mockReturnValue(false)
    await mountTokenDialog()
    ;(q('[data-test="copy-token"]') as HTMLButtonElement).click()
    await flush()
    expect(messageTexts().some((t) => t.includes('请手动选择复制'))).toBe(true)
  })
})

describe('D6-3 ConfigBodyEditor：profile_id 复制（非安全上下文）', () => {
  it('clipboard 不可用 → 复制 profile_id 经 execCommand 回退成功', async () => {
    vi.spyOn(providersApi, 'list').mockResolvedValue({ items: [] as ProviderPreset[], total: 0, page: 1, page_size: 100 })
    vi.spyOn(profilesApi, 'list').mockResolvedValue({
      items: [{ id: 'prof-finance', name: '财务助手', slug: 'finance-assistant' } as Profile],
      total: 1, page: 1, page_size: 100,
    })
    const { h, ref } = await import('vue')
    const body = ref('{}')
    mountApp({ setup: () => () => h(ConfigBodyEditor, { modelValue: body.value, 'onUpdate:modelValue': (v: string) => { body.value = v } }) })
    router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/profiles', name: 'profiles', component: { render: () => null } }] })
    await router.push('/profiles')
    await router.isReady()
    app!.use(router)
    app!.mount(host)
    await waitFor(() => q('.el-collapse-item__header') !== null, '折叠面板渲染')
    // 展开「从资源插入」面板
    const headers = qa('.el-collapse-item__header')
    const resourceHeader = headers.find((h2) => (h2.textContent ?? '').includes('从资源插入')) as HTMLElement
    resourceHeader.click()
    await flush()
    // 选择 Profile（EP 以 mousedown 触发下拉，与 configPublishDef017 同口径）
    const wrappers = qa('.el-select__wrapper') as HTMLElement[]
    const profileWrapper = wrappers.find((w) => (w.textContent ?? '').includes('选择 Profile'))
    expect(profileWrapper, 'Profile el-select 应存在').toBeTruthy()
    profileWrapper!.dispatchEvent(new MouseEvent('mousedown', { bubbles: true }))
    await flush()
    await waitFor(() => qa('.el-select-dropdown__item').length > 0, 'Profile 下拉选项')
    const option = qa('.el-select-dropdown__item').find((el) => (el.textContent ?? '').includes('财务助手')) as HTMLElement
    option.click()
    await flush()
    await waitFor(() => qa('button').some((b) => (b.textContent ?? '').includes('复制 profile_id')), '复制 profile_id 按钮')
    const copyBtn = qa('button').find((b) => (b.textContent ?? '').includes('复制 profile_id')) as HTMLButtonElement
    copyBtn.click()
    await flush()
    expect(execCommandMock).toHaveBeenCalledWith('copy')
    const msgs = messageTexts()
    expect(msgs.some((t) => t.includes('profile_id 已复制') && t.includes('prof-finance')), `实际：${msgs.join('|')}`).toBe(true)
    expect(msgs.some((t) => t.includes('浏览器不允许自动复制'))).toBe(false)
  })
})

const TS = '2026-11-27T00:00:00Z'
const VALID_BODY = defaultRuntimeConfig()
const TEMPLATES: ConfigTemplate[] = [{
  id: 'tpl-1', name: '全局基线', scope_type: 'global', scope_id: '', schema_version: '1.0',
  body: VALID_BODY as ConfigTemplate['body'],
  created_at: TS, updated_at: TS, created_by: 'admin',
} as ConfigTemplate]
const VERSIONS: ConfigVersion[] = [{
  id: 'ver-1', template_id: 'tpl-1', version_no: 1, status: 'draft',
  change_summary: 'legacy 回填场景', body: VALID_BODY as ConfigVersion['body'],
  body_sha256: 'sha256:mock', etag: '"e1"', apply_status: 'pending',
  created_at: TS, created_by: 'admin', published_at: null,
} as ConfigVersion]
const LEGACY_MESSAGE = 'Profile「财务助手」仍有 1 条 legacy kind=\'SKILL\' 制品（已发布 1 条）：'
  + 'v1.1 起技能只从绑定解析下发，legacy 行不再参与内联；'
  + '请先运行 scripts/backfill_skill_model.py 完成回填（migrate + delete）后重新发布'
const VALIDATE_OUT: ValidateResult = {
  valid: false,
  errors: [`profile: ${LEGACY_MESSAGE}`],
  issues: [{
    code: 'SKILL_LEGACY_BACKFILL_REQUIRED',
    message: LEGACY_MESSAGE,
    details: { profile_id: 'prof-finance', slug: 'finance-assistant', legacy_rows: 1, legacy_published_rows: 1, backfill: 'scripts/backfill_skill_model.py' },
  }],
}
function page<T>(items: T[]) {
  return { items, total: items.length, page: 1, page_size: 100, request_id: 'req-d6' }
}

describe('D6-4 ConfigPublishView：backfill 命令复制（非安全上下文）', () => {
  it('clipboard 不可用 → 「复制回填命令」经 execCommand 回退成功', async () => {
    vi.spyOn(configApi.templates, 'list').mockImplementation(async () => page([...TEMPLATES]))
    vi.spyOn(configApi.versions, 'list').mockImplementation(async () => page([...VERSIONS]))
    vi.spyOn(configApi.versions, 'validate').mockImplementation(async () => ({ ...VALIDATE_OUT }))
    vi.spyOn(runtimesApi, 'listAll').mockResolvedValue([{ id: 'rt-1', name: 'runtime-甲', status: 'online' }] as RuntimeInfo[])
    vi.spyOn(runtimesApi.groups, 'list').mockImplementation(async () => page([]))
    vi.spyOn(providersApi, 'list').mockImplementation(async () => page([] as ProviderPreset[]))
    vi.spyOn(profilesApi, 'list').mockImplementation(async () => page([{ id: 'prof-finance', name: '财务助手', slug: 'finance-assistant' }] as Profile[]))

    const pinia = createPinia()
    setActivePinia(pinia)
    useAuthStore().permissions = ['configs:read', 'configs:write', 'configs:publish', 'runtimes:read']
    router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: '/config-publish', name: 'config-publish', component: { render: () => null } },
        { path: '/profiles', name: 'profiles', component: { render: () => null } },
      ],
    })
    await router.push('/config-publish?version=ver-1')
    await router.isReady()
    host = document.createElement('div')
    document.body.appendChild(host)
    app = createApp(ConfigPublishView)
    app.use(pinia)
    app.use(router)
    app.use(ElementPlus, { locale: zhCn })
    for (const [name, c] of Object.entries(ElementPlusIconsVue)) app.component(name, c)
    app.mount(host)
    await waitFor(() => q('[data-test="copy-backfill-cmd"]') !== null, '回填命令复制按钮渲染')
    ;(q('[data-test="copy-backfill-cmd"]') as HTMLButtonElement).click()
    await flush()
    expect(execCommandMock).toHaveBeenCalledWith('copy')
    const msgs = messageTexts()
    expect(msgs.some((t) => t.includes('已复制到剪贴板')), `实际：${msgs.join('|')}`).toBe(true)
    expect(msgs.some((t) => t.includes('浏览器不允许自动复制'))).toBe(false)
  })
})