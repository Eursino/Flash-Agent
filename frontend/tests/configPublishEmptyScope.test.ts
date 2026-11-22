// @vitest-environment jsdom
/**
 * DEF-017 审查 MAJOR M-1 修复回归：预筛作用域 0 模板时「新建配置版本」静默绑定全局 company-default。
 *
 * 缺陷（code_review_report_def017_fe_r1.md §5 M-1）：openCreate 回退 templates[0]（全局模板），
 * 而下拉 options 只渲染 visibleTemplates（空）→ 下拉空白但可提交，用户以为在配本 Runtime，
 * 实际创建了 global 作用域版本。
 *
 * 本文件以真实 SFC × Element Plus 挂载 + API spy 替身断言修复后行为：
 *  E1. 预筛 0 模板 → 空态明示「该作用域暂无模板」+「先创建模板」引导按钮；
 *  E2. 点「新建配置版本」→ 禁止静默回退：不打开版本对话框、不调 create、明示警告 +
 *      打开模板创建对话框且作用域对象已预选；
 *  E3. 引导闭环：预筛作用域建模板 → 再建版本，下拉如实显示绑定且仅可选该作用域模板 →
 *      创建 payload 绑定新模板（绝非全局 company-default）；
 *  E4. 预筛有模板 → 下拉 options 与模型值同源（仅该作用域），选中项如实展示不空白；
 *  E5. 无预筛且全库 0 模板 → 空态引导 + 打开模板创建（默认 runtime 作用域，无预选对象）。
 */
import { createApp, nextTick, type App } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { createRouter, createMemoryHistory, type Router } from 'vue-router'
import ElementPlus from 'element-plus'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import * as ElementPlusIconsVue from '@element-plus/icons-vue'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import ConfigPublishView from '@/views/ConfigPublishView.vue'
import { configApi } from '@/api/modules/config'
import { runtimesApi } from '@/api/modules/runtimes'
import { useAuthStore } from '@/stores/auth'
import { defaultRuntimeConfig } from '@/utils/configSchema'
import type {
  ConfigTemplate, ConfigVersion, CreateConfigTemplateRequest, CreateConfigVersionRequest, RuntimeInfo,
} from '@/api/types'

/** jsdom 无 ResizeObserver（el-table/el-select 依赖）——最小替身 */
class ResizeObserverStub {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}
vi.stubGlobal('ResizeObserver', ResizeObserverStub)

const TS = '2026-11-22T00:00:00Z'
const VALID_BODY = defaultRuntimeConfig()

function mkTpl(id: string, name: string, scope_type: string, scope_id: string): ConfigTemplate {
  return {
    id, name, scope_type, scope_id, schema_version: '1.0',
    body: VALID_BODY as ConfigTemplate['body'],
    created_at: TS, updated_at: TS, created_by: 'admin',
  } as ConfigTemplate
}

const RUNTIMES = [
  { id: 'rt-1', name: 'runtime-甲', status: 'online' },
  { id: 'rt-2', name: 'runtime-乙', status: 'online' },
] as RuntimeInfo[]

function page<T>(items: T[]) {
  return { items, total: items.length, page: 1, page_size: 100, request_id: 'req-m1' }
}

let app: App<Element> | null = null
let host: HTMLDivElement
let router: Router
/** 可变模板/版本存储：templates.create / versions.create 写入后 list 如实反映（镜像真实后端） */
let tplStore: ConfigTemplate[] = []
let verStore: ConfigVersion[] = []

async function flush(): Promise<void> {
  for (let i = 0; i < 3; i++) {
    await nextTick()
    await new Promise((r) => setTimeout(r, 0))
  }
  await nextTick()
}

function installSpies(): void {
  vi.spyOn(configApi.templates, 'list').mockImplementation(async () => page([...tplStore]))
  vi.spyOn(configApi.templates, 'create').mockImplementation(async (req: CreateConfigTemplateRequest) => {
    const t = mkTpl('tpl-new', req.name, req.scope_type, req.scope_id)
    tplStore.push(t)
    return t
  })
  vi.spyOn(configApi.versions, 'list').mockImplementation(async (params?: { template_id?: string }) =>
    page(verStore.filter((v) => !params?.template_id || v.template_id === params.template_id)))
  vi.spyOn(configApi.versions, 'create').mockImplementation(async (req: CreateConfigVersionRequest) => {
    const no = verStore.filter((v) => v.template_id === req.template_id).length + 1
    const v = {
      id: `ver-new-${no}`, template_id: req.template_id, version_no: no, status: 'draft',
      change_summary: req.change_summary, body: req.body, body_sha256: 'sha256:mock', etag: '"e1"',
      apply_status: 'pending', created_at: TS, created_by: 'admin', published_at: null,
    } as ConfigVersion
    verStore.push(v)
    return v
  })
  vi.spyOn(runtimesApi, 'listAll').mockResolvedValue([...RUNTIMES])
  vi.spyOn(runtimesApi.groups, 'list').mockImplementation(async () => page([]))
}

async function mountAt(path: string): Promise<void> {
  const pinia = createPinia()
  setActivePinia(pinia)
  useAuthStore().permissions = ['configs:read', 'configs:write', 'configs:publish', 'runtimes:read']
  router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/config-publish', name: 'config-publish', component: { render: () => null } }],
  })
  await router.push(path)
  await router.isReady()
  host = document.createElement('div')
  document.body.appendChild(host)
  app = createApp(ConfigPublishView)
  app.use(pinia)
  app.use(router)
  app.use(ElementPlus, { locale: zhCn })
  for (const [name, component] of Object.entries(ElementPlusIconsVue)) {
    app.component(name, component)
  }
  app.mount(host)
  await flush()
}

function messageTexts(): string[] {
  return [...document.querySelectorAll('.el-message')].map((m) => m.textContent?.trim() ?? '')
}

function findDialog(titlePart: string): HTMLElement | undefined {
  return [...document.querySelectorAll('.el-dialog')].find((d) => d.textContent?.includes(titlePart)) as HTMLElement | undefined
}

function headerBtn(label: string): HTMLElement {
  const btn = [...host.querySelectorAll('.fa-page-header button')].find((b) => b.textContent?.trim() === label) as HTMLElement
  expect(btn, `页头按钮「${label}」应存在`).toBeTruthy()
  return btn
}

function setInputValue(input: HTMLInputElement | HTMLTextAreaElement, value: string): void {
  const proto = input instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype
  Object.getOwnPropertyDescriptor(proto, 'value')!.set!.call(input, value)
  input.dispatchEvent(new Event('input', { bubbles: true }))
}

/** 读取指定 el-select（按当前显示文本定位 wrapper）的 options 文本。
 * EP 2.9 的 options 常驻渲染在隐藏 popper 中（persistent），无需打开下拉：
 * 经 wrapper 内 input 的 aria-controls → contentId 精确定位该 select 自己的列表，
 * 避免混入工具栏筛选 select 的隐藏 options。 */
function readSelectOptions(scope: ParentNode, displayText: string): string[] {
  const wrapper = [...scope.querySelectorAll('.el-select__wrapper')]
    .find((w) => w.textContent?.includes(displayText)) as HTMLElement
  expect(wrapper, `显示「${displayText}」的 el-select 应存在`).toBeTruthy()
  const contentId = wrapper.querySelector('input')?.getAttribute('aria-controls')
  expect(contentId, 'el-select input 应有 aria-controls 指向其下拉列表').toBeTruthy()
  const list = document.getElementById(contentId!)
  expect(list, 'aria-controls 指向的下拉列表应存在').toBeTruthy()
  return [...list!.querySelectorAll('.el-select-dropdown__item')].map((i) => i.textContent?.trim() ?? '')
}

function tplCard(): HTMLElement {
  const card = [...host.querySelectorAll('.el-card')].find((c) => c.textContent?.includes('配置模板')) as HTMLElement
  expect(card).toBeTruthy()
  return card
}

beforeEach(() => {
  // 真实缺陷场景：全局 company-default 存在（含已发布 v1），runtime 作用域 0 模板
  tplStore = [mkTpl('tpl-global', 'company-default', 'global', '')]
  verStore = [{
    id: 'ver-g1', template_id: 'tpl-global', version_no: 1, status: 'published',
    change_summary: '公司默认', body: VALID_BODY as ConfigVersion['body'],
    body_sha256: 'sha256:mock', etag: '"g1"', apply_status: 'pending',
    created_at: TS, created_by: 'admin', published_at: TS,
  } as ConfigVersion]
  installSpies()
})

afterEach(() => {
  app?.unmount()
  app = null
  host?.remove()
  document.body.innerHTML = ''
  vi.restoreAllMocks()
})

// ============================================================================
it('E1. 预筛 0 模板 → 空态明示「该作用域暂无模板」+「先创建模板」引导（不静默回退全局）', async () => {
  await mountAt('/config-publish?scope_type=runtime&scope_id=rt-1')
  expect(host.textContent).toContain('已预筛 Runtime：runtime-甲 作用域的模板')
  const card = tplCard()
  expect(card.textContent).toContain('配置模板（0）')
  expect(card.textContent).toContain('该作用域暂无模板')
  expect(card.textContent).toContain('不会绑定其他作用域（如全局默认）的模板')
  expect(card.textContent).not.toContain('company-default')
  const guideBtn = [...card.querySelectorAll('button')].find((b) => b.textContent?.trim() === '先创建模板')
  expect(guideBtn, '空态应有「先创建模板」引导按钮').toBeTruthy()
})

it('E2. 预筛 0 模板点「新建配置版本」→ 不打开版本对话框/不调 create，明示警告并打开模板创建（作用域已预选）', async () => {
  await mountAt('/config-publish?scope_type=runtime&scope_id=rt-1')
  headerBtn('新建配置版本').click()
  await flush()
  // 禁止静默回退：版本创建对话框不得出现，create 不得被调用
  expect(findDialog('新建配置版本（草稿）'), '不得打开版本创建对话框').toBeUndefined()
  expect(configApi.versions.create).not.toHaveBeenCalled()
  expect(messageTexts().join('|')).toContain('该作用域暂无模板，请先创建该作用域的模板')
  // 引导：模板创建对话框打开，作用域类型与对象均已按预筛预选
  const dialog = findDialog('新建配置模板')
  expect(dialog, '应引导打开模板创建对话框').toBeTruthy()
  const wrappers = [...dialog!.querySelectorAll('.el-select__wrapper')].map((w) => w.textContent ?? '')
  expect(wrappers.join('|')).toContain('Runtime（runtime）')
  expect(wrappers.join('|')).toContain('runtime-甲')
  expect(wrappers.join('|')).not.toContain('company-default')
})

it('E3. 引导闭环：预筛作用域建模板 → 再建版本下拉如实显示且仅可选该作用域模板 → payload 绑定新模板而非全局', async () => {
  await mountAt('/config-publish?scope_type=runtime&scope_id=rt-1')
  // 1) 点「新建配置版本」→ 引导打开模板创建（作用域预选 rt-1）
  headerBtn('新建配置版本').click()
  await flush()
  const tplDialog = findDialog('新建配置模板')!
  setInputValue(tplDialog.querySelector('input[maxlength="128"]') as HTMLInputElement, '闭环模板-m1')
  ;([...tplDialog.querySelectorAll('.el-dialog__footer button')] as HTMLElement[])
    .find((b) => b.textContent?.includes('创建模板'))!.click()
  await flush()
  expect(configApi.templates.create).toHaveBeenCalledTimes(1)
  const tplReq = (configApi.templates.create as ReturnType<typeof vi.fn>).mock.calls[0][0] as CreateConfigTemplateRequest
  expect(tplReq.scope_type).toBe('runtime')
  expect(tplReq.scope_id).toBe('rt-1')
  // 模板列表如实反映：1 条该作用域模板，空态消失
  expect(tplCard().textContent).toContain('配置模板（1）')
  expect(tplCard().textContent).toContain('闭环模板-m1')
  expect(tplCard().textContent).not.toContain('该作用域暂无模板')
  // 2) 再点「新建配置版本」→ 正常打开版本对话框
  headerBtn('新建配置版本').click()
  await flush()
  const dialog = findDialog('新建配置版本（草稿）')
  expect(dialog, '有模板后应正常打开版本创建对话框').toBeTruthy()
  expect(dialog!.textContent).toContain('已预筛 Runtime：runtime-甲：新建版本仅可选择该作用域的模板')
  // 下拉如实显示当前绑定（不空白）：选中项 = 新模板名 + 作用域
  const wrapper = [...dialog!.querySelectorAll('.el-select__wrapper')]
    .find((w) => w.textContent?.includes('闭环模板-m1')) as HTMLElement
  expect(wrapper, '模板下拉应如实显示当前绑定「闭环模板-m1」，不得空白').toBeTruthy()
  expect(wrapper.textContent).toContain('Runtime')
  // options 与模型值同源：仅该作用域模板，全局 company-default 不得出现
  const options = readSelectOptions(dialog!, '闭环模板-m1')
  expect(options).toEqual(['闭环模板-m1（Runtime）'])
  expect(options.join('|')).not.toContain('company-default')
  // 3) 提交 → 绑定新模板（绝非 tpl-global）
  setInputValue(dialog!.querySelector('input[maxlength="500"]') as HTMLInputElement, 'M-1 修复闭环冒烟')
  ;([...dialog!.querySelectorAll('.el-dialog__footer button')] as HTMLElement[])
    .find((b) => b.textContent?.includes('创建草稿'))!.click()
  await flush()
  expect(configApi.versions.create).toHaveBeenCalledTimes(1)
  const verReq = (configApi.versions.create as ReturnType<typeof vi.fn>).mock.calls[0][0] as CreateConfigVersionRequest
  expect(verReq.template_id).toBe('tpl-new')
  expect(verReq.template_id).not.toBe('tpl-global')
  expect(verReq.change_summary).toBe('M-1 修复闭环冒烟')
  expect(messageTexts().join('|')).toContain('草稿 v1 已创建')
  // 版本表如实展示新草稿及其作用域
  expect(host.textContent).toContain('M-1 修复闭环冒烟')
  expect(host.textContent).toContain('Runtime：runtime-甲')
})

it('E4. 预筛有模板 → 版本下拉仅可选该作用域模板且选中项如实展示，提交绑定正确', async () => {
  tplStore = [
    mkTpl('tpl-global', 'company-default', 'global', ''),
    mkTpl('tpl-rt1', 'runtime-甲模板', 'runtime', 'rt-1'),
    mkTpl('tpl-rt2', 'runtime-乙模板', 'runtime', 'rt-2'),
  ]
  await mountAt('/config-publish?scope_type=runtime&scope_id=rt-1')
  headerBtn('新建配置版本').click()
  await flush()
  const dialog = findDialog('新建配置版本（草稿）')
  expect(dialog).toBeTruthy()
  const wrapper = [...dialog!.querySelectorAll('.el-select__wrapper')]
    .find((w) => w.textContent?.includes('runtime-甲模板')) as HTMLElement
  expect(wrapper, '下拉应如实显示当前绑定，不得空白').toBeTruthy()
  const options = readSelectOptions(dialog!, 'runtime-甲模板')
  expect(options).toEqual(['runtime-甲模板（Runtime）'])
  setInputValue(dialog!.querySelector('input[maxlength="500"]') as HTMLInputElement, '作用域内创建')
  ;([...dialog!.querySelectorAll('.el-dialog__footer button')] as HTMLElement[])
    .find((b) => b.textContent?.includes('创建草稿'))!.click()
  await flush()
  expect(configApi.versions.create).toHaveBeenCalledTimes(1)
  const verReq = (configApi.versions.create as ReturnType<typeof vi.fn>).mock.calls[0][0] as CreateConfigVersionRequest
  expect(verReq.template_id).toBe('tpl-rt1')
})

it('E5. 无预筛且全库 0 模板 → 空态引导「先创建模板」，打开模板创建（默认 runtime，无预选对象），不静默建版本', async () => {
  tplStore = []
  verStore = []
  await mountAt('/config-publish')
  const card = tplCard()
  expect(card.textContent).toContain('暂无配置模板')
  const guideBtn = [...card.querySelectorAll('button')].find((b) => b.textContent?.trim() === '先创建模板') as HTMLElement
  expect(guideBtn).toBeTruthy()
  guideBtn.click()
  await flush()
  const dialog = findDialog('新建配置模板')
  expect(dialog, '引导按钮应打开模板创建对话框').toBeTruthy()
  const wrappers = [...dialog!.querySelectorAll('.el-select__wrapper')].map((w) => w.textContent ?? '')
  expect(wrappers.join('|')).toContain('Runtime（runtime）')
  expect(wrappers.join('|')).toContain('选择 Runtime') // 无预筛 → 对象未预选，占位符如实
  expect(findDialog('新建配置版本（草稿）')).toBeUndefined()
  expect(configApi.versions.create).not.toHaveBeenCalled()
  // 页头「新建配置版本」同样走明示提示 + 引导，而非静默回退
  ;([...dialog!.querySelectorAll('.el-dialog__footer button')] as HTMLElement[])
    .find((b) => b.textContent?.includes('取消'))!.click()
  await flush()
  headerBtn('新建配置版本').click()
  await flush()
  expect(messageTexts().join('|')).toContain('暂无配置模板，请先创建模板')
  expect(findDialog('新建配置版本（草稿）')).toBeUndefined()
  expect(configApi.versions.create).not.toHaveBeenCalled()
})
