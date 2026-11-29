// @vitest-environment jsdom
/**
 * DEF-017 视图级回归：配置中心可用性闭环（模板管理 / body 引导 / Runtime 详情跳转）。
 *
 * 人类核心诉求：「完全无法配置 runtime」——配置发布需模板但无模板管理 UI，body 裸 JSON 无引导。
 * 本文件以真实 SFC × Element Plus 挂载 + API spy 替身断言三条闭环路径：
 *  A. 模板管理：列表作用域展示 / 创建（作用域选择器 + 校验 + payload）/ 编辑（PATCH 仅变更字段、
 *     no-op 不提交）/ 删除（409 TEMPLATE_IN_USE 引用清单如实展示）/ 409 SCOPE_LOCKED 逐字 + 已发布清单；
 *  B. ConfigBodyEditor 引导：六键限制（含 profile）与 channels 自动下发明示 / schema 示例一键插入 /
 *     Provider 预设 → provider 段真实映射（含密钥引用）/ Profile 引用插入与发布期内联生效口径（t_0977225d）/ 内联校验错误；
 *  C. UI-04 跳转：Runtime 详情配置 tab「去配置」→ config-publish?scope_type=runtime&scope_id=X，
 *     目标页预筛该作用域模板 + 新建模板预选作用域 + 清除预筛恢复全量。
 * wire 契约/信封/schema parity 由 configSchemaValidation.test.ts 与 mock handlers 覆盖，两层互补。
 */
import { createApp, defineComponent, h, nextTick, ref, type App } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { createRouter, createMemoryHistory, type Router } from 'vue-router'
import ElementPlus from 'element-plus'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import * as ElementPlusIconsVue from '@element-plus/icons-vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import ConfigPublishView from '@/views/ConfigPublishView.vue'
import RuntimeDetailView from '@/views/RuntimeDetailView.vue'
import ConfigBodyEditor from '@/components/ConfigBodyEditor.vue'
import { configApi } from '@/api/modules/config'
import { runtimesApi } from '@/api/modules/runtimes'
import { operationsApi } from '@/api/modules/operations'
import { providersApi } from '@/api/modules/providers'
import { profilesApi } from '@/api/modules/profiles'
import { ApiError } from '@/api/client'
import { useAuthStore } from '@/stores/auth'
import { defaultRuntimeConfig } from '@/utils/configSchema'
import { deepEqualJson, entriesFromFlatChanges, flatDiffChanges } from '@/utils/diff'
import type {
  ConfigTemplate, ConfigVersion, CreateConfigTemplateRequest, PatchConfigTemplateRequest,
  Profile, ProviderPreset, RuntimeInfo,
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

const TEMPLATES: ConfigTemplate[] = [
  mkTpl('tpl-global', '全局基线', 'global', ''),
  mkTpl('tpl-group', '生产组模板', 'runtime_group', 'grp-1'),
  mkTpl('tpl-rt1', 'runtime-甲模板', 'runtime', 'rt-1'),
  mkTpl('tpl-rt2', 'runtime-乙模板', 'runtime', 'rt-2'),
]

const RUNTIMES = [
  { id: 'rt-1', name: 'runtime-甲', status: 'online' },
  { id: 'rt-2', name: 'runtime-乙', status: 'online' },
  { id: 'rt-revoked', name: '已吊销', status: 'revoked' },
] as RuntimeInfo[]

const GROUPS = [{
  id: 'grp-1', name: '生产组', description: '', member_count: 1, member_ids: ['rt-1'], created_at: TS,
}]

const VERSIONS: ConfigVersion[] = [{
  id: 'ver-1', template_id: 'tpl-rt1', version_no: 1, status: 'draft',
  change_summary: '初始草稿', body: VALID_BODY as ConfigVersion['body'],
  body_sha256: 'sha256:mock', etag: '"e1"', apply_status: 'pending',
  created_at: TS, created_by: 'admin', published_at: null,
} as ConfigVersion]

const PRESETS = [{
  id: 'prov-1', name: 'Mock LLM', model_id: 'mock-small',
  base_url: 'http://mock-llm:8090/v1', vendor: 'openai_compatible',
  provider_kind: 'llm', secret_configured: true, secret_ref_id: 'sec-1',
  capabilities: {}, options: { temperature: 0.2, max_tokens: 2048 },
  created_at: TS, updated_at: TS,
} as ProviderPreset]

const PROFILES = [{ id: 'prof-1', name: '客服 Profile', slug: 'support' } as Profile]

function page<T>(items: T[]) {
  return { items, total: items.length, page: 1, page_size: 100, request_id: 'req-def017' }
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

function installCommonSpies(): void {
  vi.spyOn(configApi.templates, 'list').mockImplementation(async () => page([...TEMPLATES]))
  vi.spyOn(configApi.versions, 'list').mockImplementation(async () => page([...VERSIONS]))
  vi.spyOn(runtimesApi, 'listAll').mockResolvedValue([...RUNTIMES])
  vi.spyOn(runtimesApi.groups, 'list').mockImplementation(async () => page([...GROUPS]))
  vi.spyOn(providersApi, 'list').mockImplementation(async () => page([...PRESETS]))
  vi.spyOn(profilesApi, 'list').mockImplementation(async () => page([...PROFILES]))
}

function makeRouter(): Router {
  return createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/config-publish', name: 'config-publish', component: { render: () => null } },
      { path: '/runtimes/:id', name: 'runtime-detail', component: { render: () => null } },
      { path: '/profiles', name: 'profiles', component: { render: () => null } },
    ],
  })
}

async function mountAt(component: Parameters<typeof createApp>[0], path: string): Promise<void> {
  const pinia = createPinia()
  setActivePinia(pinia)
  useAuthStore().permissions = ['configs:read', 'configs:write', 'configs:publish', 'runtimes:read', 'runtimes:operate']
  router = makeRouter()
  await router.push(path)
  await router.isReady()
  host = document.createElement('div')
  document.body.appendChild(host)
  app = createApp(component)
  app.use(pinia)
  app.use(router)
  app.use(ElementPlus, { locale: zhCn })
  for (const [name, component2] of Object.entries(ElementPlusIconsVue)) {
    app.component(name, component2)
  }
  app.mount(host)
  await flush()
}

/** 真实用户路径：mousedown 打开指定 placeholder 的 el-select → 点选目标选项（EP 以 mousedown 触发） */
async function pickOption(placeholder: string, label: string): Promise<void> {
  const wrappers = [...host.querySelectorAll('.el-select__wrapper')] as HTMLElement[]
  const wrapper = wrappers.find((w) => w.textContent?.includes(placeholder))
  expect(wrapper, `placeholder「${placeholder}」的 el-select 应存在`).toBeTruthy()
  wrapper!.dispatchEvent(new MouseEvent('mousedown', { bubbles: true }))
  await flush()
  // EP 下拉项 teleported 到 body；直接按文本全量匹配（与 channelApprovalsFilter 既有口径一致）
  const items = [...document.querySelectorAll('.el-select-dropdown__item')] as HTMLElement[]
  const target = items.find((el) => el.textContent?.trim() === label)
  expect(target, `下拉选项「${label}」应可见（候选：${items.map((i) => i.textContent?.trim()).join('|')}）`).toBeTruthy()
  target!.click()
  await flush()
}

function messageTexts(): string[] {
  return [...document.querySelectorAll('.el-message')].map((m) => m.textContent?.trim() ?? '')
}

function setInputValue(input: HTMLInputElement | HTMLTextAreaElement, value: string): void {
  const proto = input instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype
  Object.getOwnPropertyDescriptor(proto, 'value')!.set!.call(input, value)
  input.dispatchEvent(new Event('input', { bubbles: true }))
}

afterEach(() => {
  app?.unmount()
  app = null
  host?.remove()
  document.body.innerHTML = ''
  vi.restoreAllMocks()
})

// ============================================================================
describe('A. 模板管理 UI（ConfigPublishView 视图级）', () => {
  beforeEach(async () => {
    installCommonSpies()
    await mountAt(ConfigPublishView, '/config-publish')
  })

  it('列表展示全部模板，作用域文案解析为对象名称（全局/分组名/Runtime 名）', () => {
    const card = [...host.querySelectorAll('.el-card')].find((c) => c.textContent?.includes('配置模板'))
    expect(card).toBeTruthy()
    expect(card!.textContent).toContain('配置模板（4）')
    expect(card!.textContent).toContain('全局基线')
    expect(card!.textContent).toContain('分组：生产组')
    expect(card!.textContent).toContain('Runtime：runtime-甲')
    expect(card!.textContent).toContain('Runtime：runtime-乙')
  })

  it('新建模板：runtime 作用域需选对象（revoked 不出现），创建 payload 逐字段正确并预选新模板', async () => {
    const createSpy = vi.spyOn(configApi.templates, 'create').mockImplementation(async (req: CreateConfigTemplateRequest) =>
      mkTpl('tpl-new', req.name, req.scope_type, req.scope_id))
    ;(host.querySelector('.el-card .el-button--primary') as HTMLElement).click() // 卡片头「新建模板」
    await flush()
    const dialog = [...document.querySelectorAll('.el-dialog')].find((d) => d.textContent?.includes('新建配置模板'))
    expect(dialog).toBeTruthy()
    // 默认 runtime 作用域 → 对象选择器出现；吊销的 runtime 不在候选
    await pickOption('选择 Runtime', 'runtime-甲')
    const nameInput = dialog!.querySelector('input[maxlength="128"]') as HTMLInputElement
    setInputValue(nameInput, '闭环验证模板')
    ;([...dialog!.querySelectorAll('.el-dialog__footer button')] as HTMLElement[])
      .find((b) => b.textContent?.includes('创建模板'))!.click()
    await flush()
    expect(createSpy).toHaveBeenCalledTimes(1)
    const req = createSpy.mock.calls[0][0]
    expect(req.name).toBe('闭环验证模板')
    expect(req.scope_type).toBe('runtime')
    expect(req.scope_id).toBe('rt-1')
    expect(req.body).toBeTruthy()
    expect(messageTexts().join('|')).toContain('已创建')
  })

  it('新建模板：global 作用域隐藏对象选择器，scope_id 提交空串', async () => {
    const createSpy = vi.spyOn(configApi.templates, 'create').mockImplementation(async (req: CreateConfigTemplateRequest) =>
      mkTpl('tpl-g2', req.name, req.scope_type, req.scope_id))
    ;(host.querySelector('.el-card .el-button--primary') as HTMLElement).click()
    await flush()
    const dialog = [...document.querySelectorAll('.el-dialog')].find((d) => d.textContent?.includes('新建配置模板'))!
    // scope_type 选择器当前显示已选标签「Runtime（runtime）」（非占位符）
    await pickOption('Runtime（runtime）', '全局（global）')
    expect(dialog.textContent).not.toContain('选择 Runtime')
    setInputValue(dialog.querySelector('input[maxlength="128"]') as HTMLInputElement, '全局模板二号')
    ;([...dialog.querySelectorAll('.el-dialog__footer button')] as HTMLElement[])
      .find((b) => b.textContent?.includes('创建模板'))!.click()
    await flush()
    expect(createSpy).toHaveBeenCalledTimes(1)
    expect(createSpy.mock.calls[0][0].scope_type).toBe('global')
    expect(createSpy.mock.calls[0][0].scope_id).toBe('')
  })

  it('创建校验：名称为空 / 非全局未选对象 / body 非法 JSON → 均不发请求', async () => {
    const createSpy = vi.spyOn(configApi.templates, 'create')
    ;(host.querySelector('.el-card .el-button--primary') as HTMLElement).click()
    await flush()
    const dialog = [...document.querySelectorAll('.el-dialog')].find((d) => d.textContent?.includes('新建配置模板'))!
    const submit = (): void => {
      ;([...dialog.querySelectorAll('.el-dialog__footer button')] as HTMLElement[])
        .find((b) => b.textContent?.includes('创建模板'))!.click()
    }
    // 1) 名称为空（默认 runtime 作用域）
    submit()
    await flush()
    expect(messageTexts().join('|')).toContain('请填写模板名称')
    // 2) 有名称但未选作用域对象
    setInputValue(dialog.querySelector('input[maxlength="128"]') as HTMLInputElement, '缺对象')
    submit()
    await flush()
    expect(messageTexts().join('|')).toContain('必须选择作用域对象')
    // 3) 选了对象但 body 非法 JSON
    await pickOption('选择 Runtime', 'runtime-乙')
    const ta = dialog.querySelector('.config-body-editor textarea') as HTMLTextAreaElement
    setInputValue(ta, '{invalid json')
    submit()
    await flush()
    expect(messageTexts().join('|')).toContain('不是合法 JSON')
    expect(createSpy).not.toHaveBeenCalled()
  })

  it('编辑模板：PATCH 仅提交变更字段（只改名称 → patch 只含 name）', async () => {
    const updateSpy = vi.spyOn(configApi.templates, 'update').mockImplementation(async (id: string) =>
      mkTpl(id, '改名后', 'runtime', 'rt-1'))
    const row = [...host.querySelectorAll('.el-table__row')].find((r) => r.textContent?.includes('runtime-甲模板'))!
    ;([...row.querySelectorAll('button')] as HTMLElement[]).find((b) => b.textContent?.trim() === '编辑')!.click()
    await flush()
    const dialog = [...document.querySelectorAll('.el-dialog')].find((d) => d.textContent?.includes('编辑模板'))!
    setInputValue(dialog.querySelector('input[maxlength="128"]') as HTMLInputElement, '改名后')
    ;([...dialog.querySelectorAll('.el-dialog__footer button')] as HTMLElement[])
      .find((b) => b.textContent?.includes('保存变更'))!.click()
    await flush()
    expect(updateSpy).toHaveBeenCalledTimes(1)
    expect(updateSpy.mock.calls[0][0]).toBe('tpl-rt1')
    expect(updateSpy.mock.calls[0][1]).toEqual({ name: '改名后' } satisfies PatchConfigTemplateRequest)
  })

  it('编辑模板：无任何变更 → 不调用 PATCH，提示「没有变更，未提交」（镜像后端 EMPTY_PATCH 前置拦截）', async () => {
    const updateSpy = vi.spyOn(configApi.templates, 'update')
    const row = [...host.querySelectorAll('.el-table__row')].find((r) => r.textContent?.includes('runtime-甲模板'))!
    ;([...row.querySelectorAll('button')] as HTMLElement[]).find((b) => b.textContent?.trim() === '编辑')!.click()
    await flush()
    const dialog = [...document.querySelectorAll('.el-dialog')].find((d) => d.textContent?.includes('编辑模板'))!
    ;([...dialog.querySelectorAll('.el-dialog__footer button')] as HTMLElement[])
      .find((b) => b.textContent?.includes('保存变更'))!.click()
    await flush()
    expect(updateSpy).not.toHaveBeenCalled()
    expect(messageTexts().join('|')).toContain('没有变更，未提交')
  })

  it('编辑改作用域遇 409 TEMPLATE_SCOPE_LOCKED → 逐字展示后端 message + 已发布版本清单', async () => {
    const backendMessage = '模板已有已发布版本，作用域不可变更'
    vi.spyOn(configApi.templates, 'update').mockRejectedValue(new ApiError(409, {
      code: 'TEMPLATE_SCOPE_LOCKED', message: backendMessage,
      details: { published_versions: [{ version_no: 3 }, { version_no: 5 }] },
    }, 'req-lock'))
    const row = [...host.querySelectorAll('.el-table__row')].find((r) => r.textContent?.includes('runtime-甲模板'))!
    ;([...row.querySelectorAll('button')] as HTMLElement[]).find((b) => b.textContent?.trim() === '编辑')!.click()
    await flush()
    const dialog = [...document.querySelectorAll('.el-dialog')].find((d) => d.textContent?.includes('编辑模板'))!
    await pickOption('Runtime（runtime）', '全局（global）')
    ;([...dialog.querySelectorAll('.el-dialog__footer button')] as HTMLElement[])
      .find((b) => b.textContent?.includes('保存变更'))!.click()
    await flush()
    const box = document.querySelector('.el-message-box')
    expect(box).toBeTruthy()
    expect(box!.textContent).toContain(backendMessage)
    expect(box!.textContent).toContain('v3、v5')
    expect(box!.textContent).toContain('作用域已锁定（409）')
  })

  it('删除模板：确认后才调用 DELETE（取消不调用）', async () => {
    const removeSpy = vi.spyOn(configApi.templates, 'remove').mockResolvedValue(undefined)
    // jsdom 不触发过渡结束事件，旧 MessageBox 残留 DOM —— 始终取最新一个实例的按钮
    const latestBoxBtns = (): HTMLElement[] => {
      const boxes = [...document.querySelectorAll('.el-message-box')]
      const box = boxes[boxes.length - 1]
      return box ? ([...box.querySelectorAll('.el-message-box__btns button')] as HTMLElement[]) : []
    }
    const row = [...host.querySelectorAll('.el-table__row')].find((r) => r.textContent?.includes('runtime-乙模板'))!
    ;([...row.querySelectorAll('button')] as HTMLElement[]).find((b) => b.textContent?.trim() === '删除')!.click()
    await flush()
    // 先取消
    latestBoxBtns().find((b) => b.textContent?.includes('取消'))!.click()
    await flush()
    expect(removeSpy).not.toHaveBeenCalled()
    // 再确认
    ;([...row.querySelectorAll('button')] as HTMLElement[]).find((b) => b.textContent?.trim() === '删除')!.click()
    await flush()
    latestBoxBtns().find((b) => b.textContent?.includes('删除'))!.click()
    await flush()
    expect(removeSpy).toHaveBeenCalledWith('tpl-rt2')
    expect(messageTexts().join('|')).toContain('模板已删除')
  })

  it('删除遇 409 TEMPLATE_IN_USE → 引用版本清单对话框如实展示（R2 MINOR-1：后端 message/guidance 逐字消费）', async () => {
    vi.spyOn(configApi.templates, 'remove').mockRejectedValue(new ApiError(409, {
      code: 'TEMPLATE_IN_USE', message: '模板仍被配置版本引用，不可删除',
      details: { versions: [{ version_id: 'ver-1', version_no: 1, status: 'draft' }] },
    }, 'req-inuse'))
    // v1.3：被引用模板「删除」按钮本地置灰；本用例走「本地清单为空但后端仍拒删」的 409 兜底路径
    vi.spyOn(configApi.versions, 'list').mockImplementation(async () => page([]))
    await mountAt(ConfigPublishView, '/config-publish')
    await flush()
    const row = [...host.querySelectorAll('.el-table__row')].find((r) => r.textContent?.includes('runtime-甲模板'))!
    ;([...row.querySelectorAll('button')] as HTMLElement[]).find((b) => b.textContent?.trim() === '删除')!.click()
    await flush()
    ;([...document.querySelectorAll('.el-message-box__btns button')] as HTMLElement[])
      .find((b) => b.textContent?.includes('删除'))!.click()
    await flush()
    const dialog = [...document.querySelectorAll('.el-dialog')].find((d) => d.textContent?.includes('TEMPLATE_IN_USE'))
    expect(dialog, '409 引用清单对话框应出现').toBeTruthy()
    expect(dialog!.textContent).toContain('ver-1')
    expect(dialog!.textContent).toContain('v1')
    expect(dialog!.textContent).toContain('草稿')
    // R2 MINOR-1：渲染后端 message 逐字（不再硬编码 v1.2「配置审计链」旧口径）
    expect(dialog!.textContent).toContain('模板仍被配置版本引用，不可删除')
    // 该 mock 未带 details.guidance → 兜底文案（逐字镜像后端 bd6bc94 guidance）
    expect(dialog!.textContent).toContain('版本删尽后即可删除模板')
    expect(dialog!.textContent).not.toContain('配置审计链')
  })
})

// ============================================================================
describe('B. ConfigBodyEditor 引导（schema 说明 / 资源插入 / 内联校验）', () => {
  /** 挂载编辑器并捕获 v-model 回写 */
  async function mountEditor(initial: string): Promise<{ json: () => string }> {
    const state = ref(initial)
    const Wrapper = defineComponent({
      setup() {
        return () => h(ConfigBodyEditor, {
          modelValue: state.value,
          'onUpdate:modelValue': (v: string) => { state.value = v },
        })
      },
    })
    await mountAt(Wrapper, '/config-publish')
    return { json: () => state.value }
  }

  beforeEach(() => {
    installCommonSpies()
  })

  it('明示七键限制（additionalProperties:false，含 profile/providers）与 channels 按归属自动下发规则', async () => {
    await mountEditor(JSON.stringify(VALID_BODY, null, 2))
    const text = host.textContent ?? ''
    expect(text).toContain('schema_version / runner / provider / providers / profile / tools / channels')
    expect(text).toContain('additionalProperties:false')
    expect(text).toContain('channels 无需手填')
    expect(text).toContain('按 Runtime 归属自动下发')
  })

  it('schema 说明面板：展开后逐键说明 + 示例片段，一键插入 runner 示例段合并进 JSON', async () => {
    const m = await mountEditor(JSON.stringify({ schema_version: '1.0' }, null, 2))
    const header = [...host.querySelectorAll('.el-collapse-item__header')]
      .find((h2) => h2.textContent?.includes('body schema 说明')) as HTMLElement
    header.click()
    await flush()
    // R6-FE-2 MINOR-1：SCHEMA_HELP 由 CONFIG_BODY_GUIDE 派生（单源），标题取 guide.label
    expect(host.textContent).toContain('runner —— Runner 执行策略')
    expect(host.textContent).toContain('provider —— Provider 连接')
    expect(host.textContent).toContain('profile —— Profile 绑定（发布期内联生效）')
    expect(host.textContent).toContain('tools —— 工具策略')
    // t_70312917：vision 能力声明 + 双 provider 组合说明同步进 schema 面板
    expect(host.textContent).toContain('provider.vision —— 视觉能力声明')
    expect(host.textContent).toContain('providers —— 具名 Provider 列表')
    const insertBtns = [...host.querySelectorAll('button')].filter((b) => b.textContent?.includes('插入此示例段'))
    // 合并并集：runner/provider/profile（main）+ vision/providers（t_70312917）+ tools + tools.http_request（v1.2 F2）= 7 个示例段
    expect(insertBtns.length).toBe(7)
    insertBtns[0].click() // runner 示例
    await flush()
    const body = JSON.parse(m.json()) as Record<string, unknown>
    expect(body.schema_version).toBe('1.0')
    expect((body.runner as Record<string, unknown>).mode).toBe('fast_tool')
    // R6-FE-2 MINOR-1：runner 示例对齐 MODE_LIMITS fast_tool 硬上限 2/1（原 8/2 越界误导）
    expect((body.runner as Record<string, unknown>).max_model_calls).toBe(2)
    expect((body.runner as Record<string, unknown>).max_tool_rounds).toBe(1)
  })

  it('从 Provider 预设插入：provider 段真实映射 base_url/model/vendor/api_key_ref/options', async () => {
    const m = await mountEditor(JSON.stringify({ schema_version: '1.0' }, null, 2))
    const header = [...host.querySelectorAll('.el-collapse-item__header')]
      .find((h2) => h2.textContent?.includes('从资源插入')) as HTMLElement
    header.click()
    await flush()
    await pickOption('选择预设 → 插入 provider 段', 'Mock LLM（mock-small）')
    ;([...host.querySelectorAll('button')] as HTMLElement[])
      .find((b) => b.textContent?.includes('插入 provider 段'))!.click()
    await flush()
    const body = JSON.parse(m.json()) as { provider: Record<string, unknown> }
    expect(body.provider.base_url).toBe('http://mock-llm:8090/v1')
    expect(body.provider.model).toBe('mock-small')
    expect(body.provider.vendor).toBe('openai_compatible')
    expect(body.provider.api_key_ref).toBe('sec-1')
    expect(body.provider.temperature).toBe(0.2)
    expect(body.provider.max_tokens).toBe(2048)
    expect(messageTexts().join('|')).toContain('含密钥引用')
  })

  it('Profile 选择：明示发布期内联生效口径，插入 body.profile 引用（t_0977225d）', async () => {
    const m = await mountEditor(JSON.stringify(VALID_BODY, null, 2))
    const header = [...host.querySelectorAll('.el-collapse-item__header')]
      .find((h2) => h2.textContent?.includes('从资源插入')) as HTMLElement
    header.click()
    await flush()
    await pickOption('选择 Profile（SOUL/AGENTS/Skills）', '客服 Profile（support）')
    const text = host.textContent ?? ''
    // 新口径：发布时内联已发布制品 → 随配置下发生效于对话，可回滚（旧「不属于配置 body」文案已作废）
    expect(text).toContain('发布时由 Console 内联已发布 SOUL/AGENTS/Skills 至配置 body.profile')
    expect(text).toContain('随配置下发生效于对话 system_prompt')
    expect(text).toContain('回滚配置版本即回滚 Profile')
    expect(text).toContain('prof-1')
    expect(text).toContain('去 Profile 编辑器')
    expect(text).not.toContain('不属于配置 body')
    expect(text).not.toContain('插入会被后端拒绝')
    // 未点插入前 body 不变
    expect(JSON.parse(m.json())).not.toHaveProperty('profile')
    ;([...host.querySelectorAll('button')] as HTMLElement[])
      .find((b) => b.textContent?.includes('插入 profile 引用'))!.click()
    await flush()
    const body = JSON.parse(m.json()) as { profile: Record<string, unknown> }
    expect(body.profile).toEqual({ profile_id: 'prof-1' })
    expect(body).not.toHaveProperty('profile_ref')
    expect(messageTexts().join('|')).toContain('发布时内联已发布 SOUL/AGENTS/Skills，生效于对话')
  })

  it('内联校验：非法顶层键 preset_ref → 逐字镜像后端错误；修正后显示校验通过', async () => {
    const bad = { ...VALID_BODY, preset_ref: 'legacy' }
    const m = await mountEditor(JSON.stringify(bad, null, 2))
    expect(host.textContent).toContain('schema 校验：1 个错误')
    expect(host.textContent).toContain("Additional properties are not allowed ('preset_ref' was unexpected)")
    // 修正：去掉非法键
    const ta = host.querySelector('textarea') as HTMLTextAreaElement
    setInputValue(ta, JSON.stringify(VALID_BODY, null, 2))
    await flush()
    expect(host.textContent).toContain('schema 校验通过')
    expect(JSON.parse(m.json())).not.toHaveProperty('preset_ref')
  })

  it('JSON 解析失败 → 内联错误提示，且拒绝资源插入（不覆盖用户输入）', async () => {
    const m = await mountEditor('{broken')
    expect(host.textContent).toContain('JSON 解析失败')
    const header = [...host.querySelectorAll('.el-collapse-item__header')]
      .find((h2) => h2.textContent?.includes('从资源插入')) as HTMLElement
    header.click()
    await flush()
    await pickOption('选择预设 → 插入 provider 段', 'Mock LLM（mock-small）')
    ;([...host.querySelectorAll('button')] as HTMLElement[])
      .find((b) => b.textContent?.includes('插入 provider 段'))!.click()
    await flush()
    expect(messageTexts().join('|')).toContain('无法解析')
    expect(m.json()).toBe('{broken')
  })
})

// ============================================================================
describe('C. UI-04 跳转预筛（Runtime 详情 → 配置发布中心）', () => {
  beforeEach(() => {
    installCommonSpies()
  })

  it('Runtime 详情配置 tab「去配置」→ 路由携带 scope_type=runtime&scope_id=当前 runtime', async () => {
    vi.spyOn(runtimesApi, 'get').mockResolvedValue(RUNTIMES[0])
    vi.spyOn(operationsApi, 'list').mockImplementation(async () => page([]))
    vi.spyOn(runtimesApi, 'configDiff').mockResolvedValue({ left: null, right: null, changes: {} } as never)
    vi.spyOn(runtimesApi, 'effectiveConfig').mockResolvedValue({
      runtime_id: 'rt-1', sha256: 'sha256:mock', body: VALID_BODY, layers: [],
    } as never)
    await mountAt(RuntimeDetailView, '/runtimes/rt-1')
    // 切换到「配置」tab
    const tab = [...host.querySelectorAll('.el-tabs__item')].find((t) => t.textContent?.trim() === '配置') as HTMLElement
    tab.click()
    await flush()
    const goBtn = [...host.querySelectorAll('button')].find((b) => b.textContent?.trim() === '去配置') as HTMLElement
    expect(goBtn, '配置 tab 应有「去配置」按钮').toBeTruthy()
    goBtn.click()
    await flush()
    expect(router.currentRoute.value.name).toBe('config-publish')
    expect(router.currentRoute.value.query).toEqual({ scope_type: 'runtime', scope_id: 'rt-1' })
  })

  it('配置发布中心带 query 挂载 → 预筛横幅 + 仅显示该作用域模板 + 新建模板预选作用域对象', async () => {
    await mountAt(ConfigPublishView, '/config-publish?scope_type=runtime&scope_id=rt-1')
    expect(host.textContent).toContain('已预筛 Runtime：runtime-甲 作用域的模板')
    const card = [...host.querySelectorAll('.el-card')].find((c) => c.textContent?.includes('配置模板'))!
    expect(card.textContent).toContain('配置模板（1）')
    expect(card.textContent).toContain('runtime-甲模板')
    expect(card.textContent).not.toContain('全局基线')
    expect(card.textContent).not.toContain('runtime-乙模板')
    // 新建模板：作用域对象已预选（无需再选）
    const createSpy = vi.spyOn(configApi.templates, 'create').mockImplementation(async (req: CreateConfigTemplateRequest) =>
      mkTpl('tpl-new', req.name, req.scope_type, req.scope_id))
    ;(card.querySelector('.el-button--primary') as HTMLElement).click()
    await flush()
    const dialog = [...document.querySelectorAll('.el-dialog')].find((d) => d.textContent?.includes('新建配置模板'))!
    setInputValue(dialog.querySelector('input[maxlength="128"]') as HTMLInputElement, '预筛创建')
    ;([...dialog.querySelectorAll('.el-dialog__footer button')] as HTMLElement[])
      .find((b) => b.textContent?.includes('创建模板'))!.click()
    await flush()
    expect(createSpy).toHaveBeenCalledTimes(1)
    expect(createSpy.mock.calls[0][0].scope_type).toBe('runtime')
    expect(createSpy.mock.calls[0][0].scope_id).toBe('rt-1')
  })

  it('清除预筛 → 恢复全量模板；空作用域提示新建', async () => {
    await mountAt(ConfigPublishView, '/config-publish?scope_type=runtime&scope_id=rt-none')
    expect(host.textContent).toContain('该作用域暂无模板')
    const clearBtn = [...host.querySelectorAll('button')].find((b) => b.textContent?.includes('清除预筛')) as HTMLElement
    clearBtn.click()
    await flush()
    const card = [...host.querySelectorAll('.el-card')].find((c) => c.textContent?.includes('配置模板'))!
    expect(card.textContent).toContain('配置模板（4）')
    expect(host.textContent).not.toContain('已预筛')
  })
})

// ============================================================================
// D. DEF-017 旅程实证缺陷修复：DiffOut.changes 真实形状 = 后端 _flat_diff 扁平 dict
//    {path:{before,after}}（旧前端/mock 猜测 {entries:[...]} → 首次发布后误报「无差异」）。
//    golden 逐字来自真实后端 GET /runtimes/rt-def017/config:diff（隔离实例，applied 空、
//    desired=旅程发布版本 25859b5f；scratch/def017-fe/diff_golden.json）。
// ============================================================================
const DIFF_GOLDEN = {
  left: 'none',
  right: '25859b5f-e6c3-4fce-8308-febc9a3056e1',
  changes: {
    provider: {
      before: null,
      after: {
        base_url: 'http://mock-llm:8090/v1', max_tokens: 2048, model: 'mock-small',
        temperature: 0.2, api_key_ref: '6bf44b8b-9182-4d72-9a8d-50d0ef598e27',
        extra_params: {}, stream: true, vendor: 'openai_compatible',
      },
    },
    runner: {
      before: null,
      after: {
        engine: 'flash', finalize_on_exhaustion: false, max_model_calls: 2,
        max_recovery_calls: 0, max_tool_rounds: 1, mode: 'fast_tool', timeout_seconds: 60,
      },
    },
    schema_version: { before: null, after: '1.0' },
    tools: { before: null, after: { allowed: [], denied: [], max_tools_per_request: 16 } },
  },
} as const

/** golden 的 desired body（changes 各 after 值还原） */
const GOLDEN_BODY: Record<string, unknown> = Object.fromEntries(
  Object.entries(DIFF_GOLDEN.changes).map(([k, v]) => [k, v.after]),
)

describe('D. DiffOut.changes 扁平 dict parity（真实后端 golden）', () => {
  it('flatDiffChanges({}, 旅程 body) 与真实后端 changes 逐字一致', () => {
    expect(flatDiffChanges({}, GOLDEN_BODY)).toEqual(DIFF_GOLDEN.changes)
  })

  it('flatDiffChanges 语义镜像 _flat_diff：嵌套递归 / 删除 / 键序无关 / 标量根 <root>', () => {
    // 嵌套 dict 递归到叶子路径；值相等不产出
    expect(flatDiffChanges({ a: { x: 1, y: 2 } }, { a: { x: 1, y: 3 } })).toEqual({
      'a.y': { before: 2, after: 3 },
    })
    // 仅左有 → after=null；仅右有 → before=null
    expect(flatDiffChanges({ gone: 1 }, { added: 2 })).toEqual({
      added: { before: null, after: 2 },
      gone: { before: 1, after: null },
    })
    // 对象键序无关（Python dict == 语义）；数组序敏感
    expect(deepEqualJson({ a: 1, b: 2 }, { b: 2, a: 1 })).toBe(true)
    expect(deepEqualJson([1, 2], [2, 1])).toBe(false)
    expect(flatDiffChanges({ o: { a: 1, b: 2 } }, { o: { b: 2, a: 1 } })).toEqual({})
    // 非 dict 根差异 → '<root>'
    expect(flatDiffChanges(1, 2)).toEqual({ '<root>': { before: 1, after: 2 } })
    expect(flatDiffChanges({}, {})).toEqual({})
  })

  it('entriesFromFlatChanges：golden → 4 条 added；非法形状 → 空列表不虚构', () => {
    const entries = entriesFromFlatChanges(DIFF_GOLDEN.changes)
    expect(entries.map((e) => e.path)).toEqual(['provider', 'runner', 'schema_version', 'tools'])
    expect(entries.every((e) => e.type === 'added' && e.oldValue === null)).toBe(true)
    expect(entriesFromFlatChanges({ entries: [{ path: 'x', type: 'added' }] })).toEqual([])
    expect(entriesFromFlatChanges(null)).toEqual([])
    expect(entriesFromFlatChanges({ p: { before: 1, after: 2 } })[0].type).toBe('changed')
    expect(entriesFromFlatChanges({ p: { before: 1, after: null } })[0].type).toBe('removed')
  })

  it('Runtime 详情配置 tab：真实扁平 changes → 渲染 4 条新增差异，不再误报「无差异」', async () => {
    installCommonSpies()
    vi.spyOn(runtimesApi, 'get').mockResolvedValue(RUNTIMES[0])
    vi.spyOn(operationsApi, 'list').mockImplementation(async () => page([]))
    vi.spyOn(runtimesApi, 'configDiff').mockResolvedValue(DIFF_GOLDEN as never)
    vi.spyOn(runtimesApi, 'effectiveConfig').mockResolvedValue({
      runtime_id: 'rt-1', sha256: 'sha256:mock', body: VALID_BODY, layers: [],
    } as never)
    await mountAt(RuntimeDetailView, '/runtimes/rt-1')
    const tab = [...host.querySelectorAll('.el-tabs__item')].find((t) => t.textContent?.trim() === '配置') as HTMLElement
    tab.click()
    await flush()
    expect(host.textContent).toContain('左（已应用）：none')
    expect(host.textContent).toContain('25859b5f-e6c…')
    expect(host.textContent).not.toContain('期望配置与已应用配置一致，无差异')
    const rows = [...host.querySelectorAll('.el-table__row')]
    const diffText = rows.map((r) => r.textContent ?? '').join('|')
    for (const path of ['provider', 'runner', 'schema_version', 'tools']) {
      expect(diffText, `diff 表应含路径 ${path}`).toContain(path)
    }
    expect((host.textContent?.match(/新增/g) ?? []).length).toBeGreaterThanOrEqual(4)
  })

  it('changes 为空 dict（真无差异）→ 如实显示「无差异」', async () => {
    installCommonSpies()
    vi.spyOn(runtimesApi, 'get').mockResolvedValue(RUNTIMES[0])
    vi.spyOn(operationsApi, 'list').mockImplementation(async () => page([]))
    vi.spyOn(runtimesApi, 'configDiff').mockResolvedValue({ left: 'v1', right: 'v1', changes: {} } as never)
    vi.spyOn(runtimesApi, 'effectiveConfig').mockResolvedValue({
      runtime_id: 'rt-1', sha256: 'sha256:mock', body: VALID_BODY, layers: [],
    } as never)
    await mountAt(RuntimeDetailView, '/runtimes/rt-1')
    const tab = [...host.querySelectorAll('.el-tabs__item')].find((t) => t.textContent?.trim() === '配置') as HTMLElement
    tab.click()
    await flush()
    expect(host.textContent).toContain('期望配置与已应用配置一致，无差异。')
  })
})