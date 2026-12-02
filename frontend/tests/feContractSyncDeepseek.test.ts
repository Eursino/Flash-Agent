// @vitest-environment jsdom
/**
 * v1.3.3 FE-CONTRACT-SYNC（t_1f199678）vendor 枚举 +deepseek 证伪回归。
 *
 * 证伪基线 = 3a1ac5f（v1.3.2，契约快照 md5 394b7223…）：
 * 下列断言在基线上按缺陷行为红（契约/镜像枚举仅 5 值无 deepseek、种子 vendor='openai'、
 * VENDOR_LABELS 无 deepseek、vendor 下拉无 deepseek 选项），同步分支 v1.3.3/fe-contract-sync 全绿。
 *
 * 契约增量 = BE main@f8b7aa3（DeepSeek 工具调用修复），彼时 md5 42d6b6dfa492eb8512bd6fcdd460cb0d；
 * v1.3.5 起契约前进至 9dd557e3…（conversation-approval @da61ce5，t_8f643fc8 同步），本护栏钉最新值：
 * 113 paths 不变，仅 schema 变更 2 处（ProviderPresetCreate / ProviderPresetPatch 的
 * options.vendor 枚举 +deepseek，插在 strata 之后、openai_compatible 之前）。
 * 本文件全部期望值经 BE f8b7aa3 真实函数探针对拍（VENDORS / validate_config_body /
 * VENDOR_SPECS / normalize_vendor / detect_vendor），非手写猜测。
 *
 * 范式同 feAlignContract.test.ts：真实 SFC × Element Plus(zhCn) × 真实 MSW handlers，
 * 不打 API spy 替身；EP 下拉在 jsdom 恒 display:none，选项经 aria-controls → listbox 精确归属。
 */
import { readFileSync, existsSync } from 'node:fs'
import { resolve } from 'node:path'
import { createHash } from 'node:crypto'
import { createApp, nextTick, type App } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { createRouter, createMemoryHistory, type Router } from 'vue-router'
import { afterEach, beforeAll, afterAll, beforeEach, describe, expect, it, vi } from 'vitest'
import ElementPlus from 'element-plus'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import * as ElementPlusIconsVue from '@element-plus/icons-vue'
import { setupServer } from 'msw/node'
import ConfigBodyEditor from '@/components/ConfigBodyEditor.vue'
import VisionRouteEditor from '@/components/VisionRouteEditor.vue'
import { RUNTIME_CONFIG_SCHEMA, validateConfigBody } from '@/utils/configSchema'
import { VENDOR_LABELS, normalizeVendor, detectVendor, modelIdentityLine } from '@/utils/profileInline'
import { authHandlers } from '@/mocks/handlers/auth'
import { resourceHandlers } from '@/mocks/handlers/resources'
import { confirmationHandlers } from '@/mocks/handlers/confirmations'
import { initDb, providers, DEMO_PASSWORD } from '@/mocks/db'
import { apiPost } from '@/api/client'
import { useAuthStore } from '@/stores/auth'

vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
vi.stubGlobal('IntersectionObserver', class { observe() {} unobserve() {} disconnect() {} })
vi.stubGlobal('matchMedia', vi.fn().mockImplementation((query: string) => ({
  matches: false, media: query, onchange: null,
  addListener: vi.fn(), removeListener: vi.fn(),
  addEventListener: vi.fn(), removeEventListener: vi.fn(), dispatchEvent: vi.fn(),
})))

const server = setupServer(...authHandlers, ...resourceHandlers, ...confirmationHandlers)
beforeAll(() => server.listen({ onUnhandledRequest: 'error' }))
afterAll(() => server.close())

/** BE f8b7aa3 shared/protocols/providers.py::VENDORS（探针逐字） */
const VENDORS = ['llama_cpp', 'vllm', 'strata', 'deepseek', 'openai_compatible', 'generic']
const TARGET_MD5 = '9dd557e32ef5cece35080c45bb331577' // v1.3.5/conversation-approval @da61ce5（t_8f643fc8 同步，原 42d6b6df）

const SNAPSHOT_PATH = resolve(process.cwd(), 'tests/contract-snapshot/openapi.json')
/** 项目真源候选：worktree 内副本 / 主仓布局 / worktree 布局的 monorepo 根 */
const SOURCE_CANDIDATES = [
  resolve(process.cwd(), 'docs/contracts/openapi.json'),
  resolve(process.cwd(), '../../docs/contracts/openapi.json'),
  resolve(process.cwd(), '../../../docs/contracts/openapi.json'),
]
function md5(path: string): string {
  return createHash('md5').update(readFileSync(path)).digest('hex')
}
function contractJson(path: string): Record<string, any> {
  return JSON.parse(readFileSync(path, 'utf-8')) as Record<string, any>
}

// ---------------------------------------------------------------------------
// SYNC-1 契约同步（fs 直读，三方 md5 对账 + schema-only 增量核实）
// ---------------------------------------------------------------------------

describe('SYNC-1 契约同步（md5 9dd557e3 / 113 paths / vendor 枚举 2 处 +deepseek）', () => {
  it('快照 md5 = 9dd557e3… 且与项目真源逐字节一致（三方对账）', () => {
    expect(md5(SNAPSHOT_PATH), '测试快照应为后端最新契约').toBe(TARGET_MD5)
    const source = SOURCE_CANDIDATES.find((p) => existsSync(p))
    expect(source, '应能定位项目契约真源 docs/contracts/openapi.json').toBeTruthy()
    expect(md5(source!), '快照 ≡ 真源（三方对账）').toBe(TARGET_MD5)
  })

  it('113 paths 不变；ProviderPresetCreate/ProviderPresetPatch options.vendor 枚举 ≡ VENDORS（含序）', () => {
    const spec = contractJson(SNAPSHOT_PATH)
    expect(Object.keys(spec.paths).length).toBe(113)
    for (const name of ['ProviderPresetCreate', 'ProviderPresetPatch']) {
      const vendor = spec.components.schemas[name].properties.options.properties.vendor
      expect(vendor.enum, `${name}.options.vendor 枚举应含 deepseek 且与 BE VENDORS 同序`).toEqual(VENDORS)
    }
  })
})

// ---------------------------------------------------------------------------
// SYNC-2 FE 镜像 ≡ 契约（configSchema / py 快照 / golden fixture）
// ---------------------------------------------------------------------------

describe('SYNC-2 FE 镜像 ≡ 契约（vendor 枚举单一来源）', () => {
  it('RUNTIME_CONFIG_SCHEMA provider.vendor / providers.items.vendor 枚举 ≡ 契约枚举', () => {
    const spec = contractJson(SNAPSHOT_PATH)
    const contractEnum = spec.components.schemas.ProviderPresetCreate.properties.options.properties.vendor.enum
    const props = RUNTIME_CONFIG_SCHEMA.properties as Record<string, any>
    expect(props.provider.properties.vendor.enum).toEqual(contractEnum)
    expect(props.providers.items.properties.vendor.enum).toEqual(contractEnum)
  })

  it('config_schema.py 快照 vendor 枚举走 VENDORS 单一来源（与 BE f8b7aa3 同源）', () => {
    const py = readFileSync(resolve(process.cwd(), 'tests/contract-snapshot/config_schema.py'), 'utf-8')
    expect(py).toContain('VENDORS,')
    expect(py.match(/"enum": list\(VENDORS\)/g)?.length, 'provider/providers 两处 vendor 枚举均应 list(VENDORS)').toBe(2)
    expect(py).not.toContain('"enum": ["llama_cpp", "vllm", "strata", "openai_compatible", "generic"]')
  })

  it('golden_vision fixture vendor 枚举报错含 deepseek（BE 真函数重求值）', () => {
    const golden = JSON.parse(readFileSync(resolve(process.cwd(), 'tests/fixtures/golden_vision.json'), 'utf-8'))
    const entry = golden.validate.find((e: any) => e.name === 'providers vendor enum')
    expect(entry).toBeTruthy()
    expect(entry.errors).toEqual([
      "providers/0/vendor: 'bogus' is not one of ['llama_cpp', 'vllm', 'strata', 'deepseek', 'openai_compatible', 'generic']",
    ])
    // FE 镜像对拍：同 body 走 validateConfigBody 逐字一致
    const out = validateConfigBody(entry.body, true)
    expect(out.valid).toBe(false)
    expect(out.errors).toEqual(entry.errors)
  })
})

// ---------------------------------------------------------------------------
// SYNC-3 validateConfigBody：deepseek 合法 + 非法 vendor 报错文案（探针对拍）
// ---------------------------------------------------------------------------

describe('SYNC-3 validateConfigBody vendor=deepseek（partial 口径）', () => {
  it('provider.vendor=deepseek 合法', () => {
    const out = validateConfigBody({ provider: { vendor: 'deepseek' } }, true)
    expect(out).toEqual({ valid: true, errors: [] })
  })

  it('providers[0].vendor=deepseek 合法', () => {
    const out = validateConfigBody({
      providers: [{ name: 'ds', base_url: 'https://api.deepseek.com/v1', model: 'deepseek-chat', vendor: 'deepseek' }],
    }, true)
    expect(out).toEqual({ valid: true, errors: [] })
  })

  it('非法 vendor 报错枚举列表含 deepseek（azure/bogus 两路，探针逐字）', () => {
    const azure = validateConfigBody({ provider: { vendor: 'azure' } }, true)
    expect(azure.errors).toEqual([
      "provider/vendor: 'azure' is not one of ['llama_cpp', 'vllm', 'strata', 'deepseek', 'openai_compatible', 'generic']",
    ])
    const bogus = validateConfigBody({
      provider: { base_url: 'http://llm:8000/v1', model: 'qwen3-8b' },
      providers: [{ name: 'v', base_url: 'http://x/v1', model: 'm', vendor: 'bogus' }],
    }, true)
    expect(bogus.errors).toEqual([
      "providers/0/vendor: 'bogus' is not one of ['llama_cpp', 'vllm', 'strata', 'deepseek', 'openai_compatible', 'generic']",
    ])
  })
})

// ---------------------------------------------------------------------------
// SYNC-4 profileInline 镜像（VENDOR_LABELS / normalize / detect / 自述行）
// ---------------------------------------------------------------------------

describe('SYNC-4 profileInline vendor 镜像 +deepseek', () => {
  it('VENDOR_LABELS.deepseek=DeepSeek，键序 ≡ VENDORS', () => {
    expect(VENDOR_LABELS.deepseek).toBe('DeepSeek')
    expect(Object.keys(VENDOR_LABELS)).toEqual(VENDORS)
  })

  it('normalizeVendor / detectVendor deepseek 组（BE f8b7aa3 探针逐组对拍）', () => {
    expect(normalizeVendor('DeepSeek')).toBe('deepseek')
    // 连字符别名不成立：deep_seek 不在 VENDORS，两侧同归 generic（BE 探针对拍）
    expect(normalizeVendor('DEEP-SEEK')).toBe('generic')
    expect(detectVendor({ baseUrl: 'https://api.deepseek.com/v1', model: 'deepseek-chat' })).toBe('deepseek')
    expect(detectVendor({ baseUrl: 'http://localhost:8000/v1', model: 'deepseek-r1' })).toBe('deepseek')
    expect(detectVendor({ baseUrl: 'https://api.openai.com/v1', model: 'deepseek-chat' })).toBe('deepseek')
    expect(detectVendor({ hint: 'DeepSeek', baseUrl: '', model: '' })).toBe('deepseek')
    // 显式 hint 优先于域名推断（镜像后端 detect_vendor）
    expect(detectVendor({ baseUrl: 'https://api.deepseek.com/v1', model: 'm', hint: 'strata' })).toBe('strata')
  })

  it('deepseek 模型自述行（VENDOR_SPECS.deepseek.label）', () => {
    expect(modelIdentityLine({ vendor: 'deepseek', model: 'deepseek-chat', baseUrl: 'https://api.deepseek.com/v1' }))
      .toBe('你当前使用 DeepSeek 的 deepseek-chat（endpoint https://api.deepseek.com/v1）；被问到用什么模型时如实回答这个标识。')
  })
})

// ---------------------------------------------------------------------------
// SYNC-5 mock 种子镜像（prov-deepseek vendor 归一 deepseek）
// ---------------------------------------------------------------------------

describe('SYNC-5 mock 种子 prov-deepseek vendor=deepseek', () => {
  beforeAll(async () => { await initDb() })

  it('顶层 vendor 与 options.vendor 均为 deepseek；streaming/tool_calls 能力已验证', () => {
    const p = providers.find((x) => x.id === 'prov-deepseek')
    expect(p, '种子 prov-deepseek 应存在').toBeTruthy()
    expect(p!.vendor).toBe('deepseek')
    expect((p!.options as Record<string, unknown>).vendor).toBe('deepseek')
    expect(p!.capabilities).toEqual({ stream: true, tools: true })
    expect(p!.model_id).toBe('deepseek-chat')
  })
})

// ---------------------------------------------------------------------------
// SYNC-6 UI 接线（真实 SFC × Element Plus × 真实 MSW）
// ---------------------------------------------------------------------------

let app: App<Element> | null = null
let host: HTMLElement
let router: Router
/** 路由占位组件（单一共享，避免 vue/one-component-per-file 多组件告警） */
const NullRoute = { render: () => null }

async function flush(times = 14): Promise<void> {
  for (let i = 0; i < times; i++) { await nextTick(); await new Promise((r) => setTimeout(r, 0)) }
}

function mountApp(component: unknown, props: Record<string, unknown> = {}): void {
  host = document.createElement('div')
  document.body.appendChild(host)
  const pinia = createPinia()
  setActivePinia(pinia)
  useAuthStore().permissions = ['configs:read', 'configs:write', 'providers:read', 'profiles:read']
  router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/:pathMatch(.*)*', component: NullRoute }],
  })
  app = createApp(component as never, props)
  app.use(pinia)
  app.use(router)
  app.use(ElementPlus, { locale: zhCn })
  for (const [name, comp] of Object.entries(ElementPlusIconsVue)) app.component(name, comp)
  app.mount(host)
}

/** EP 下拉选项精确归属：input[aria-controls] → listbox（jsdom popper 不展开，不做可见性过滤） */
async function dropdownItems(selectRoot: HTMLElement): Promise<HTMLElement[]> {
  const wrapper = selectRoot.querySelector('.el-select__wrapper') as HTMLElement
  expect(wrapper, 'el-select 应有 wrapper').toBeTruthy()
  wrapper.dispatchEvent(new MouseEvent('mousedown', { bubbles: true }))
  await flush()
  const listboxId = selectRoot.querySelector('input')?.getAttribute('aria-controls')
  const listbox = listboxId ? document.getElementById(listboxId) : null
  const scope: ParentNode = listbox ?? document
  return [...scope.querySelectorAll('.el-select-dropdown__item')] as HTMLElement[]
}

beforeEach(async () => {
  await initDb()
  await apiPost('/auth/login', { username: 'admin', password: DEMO_PASSWORD })
})
afterEach(() => {
  app?.unmount()
  app = null
  host?.remove()
  document.body.innerHTML = ''
})

describe('SYNC-6 UI 识别 deepseek vendor', () => {
  it('VisionRouteEditor 具名 Provider vendor 下拉含 deepseek（6 项 ≡ VENDORS 同序）', async () => {
    mountApp(VisionRouteEditor, {
      body: {
        provider: { base_url: 'http://llm:8000/v1', model: 'qwen3-8b', vision: { enabled: true, mode: 'native' } },
        providers: [{ name: 'vl', base_url: 'http://vl:8001/v1', model: 'vl-model' }],
      },
    })
    await flush()
    const row = host.querySelector('[data-test="provider-row"]') as HTMLElement
    expect(row, '应渲染具名 Provider 行').toBeTruthy()
    const select = row.querySelector('.el-select') as HTMLElement
    expect(select, 'vendor 下拉应存在').toBeTruthy()
    const items = await dropdownItems(select)
    expect(items.map((el) => el.textContent?.trim())).toEqual(VENDORS)
  })

  it('ConfigBodyEditor 从资源插入 DeepSeek 预设 → provider 段 vendor=deepseek（真实 MSW 旅程）', async () => {
    let emitted = ''
    const initial = JSON.stringify({ schema_version: '1.0', runner: {} })
    host = document.createElement('div')
    document.body.appendChild(host)
    const pinia = createPinia()
    setActivePinia(pinia)
    useAuthStore().permissions = ['configs:read', 'configs:write', 'providers:read', 'profiles:read']
    router = createRouter({
      history: createMemoryHistory(),
      routes: [{ path: '/:pathMatch(.*)*', component: NullRoute }],
    })
    app = createApp(ConfigBodyEditor, {
      modelValue: initial,
      'onUpdate:modelValue': (v: string) => { emitted = v },
    })
    app.use(pinia)
    app.use(router)
    app.use(ElementPlus, { locale: zhCn })
    for (const [name, comp] of Object.entries(ElementPlusIconsVue)) app.component(name, comp)
    app.mount(host)
    await flush()

    // 展开「从资源插入」折叠面板
    const headers = [...host.querySelectorAll('.el-collapse-item__header')] as HTMLElement[]
    const resourceHeader = headers.find((el) => el.textContent?.includes('从资源插入'))
    expect(resourceHeader, '「从资源插入」折叠面板应存在').toBeTruthy()
    resourceHeader!.click()
    await flush()

    // 预设下拉选 DeepSeek-Chat（纯文本）（EP 2.14 placeholder 在 .el-select__placeholder span）
    const presetSelect = [...host.querySelectorAll('.el-select')]
      .find((el) => el.querySelector('.el-select__placeholder')?.textContent?.includes('选择预设')) as HTMLElement
    expect(presetSelect, '预设选择器应存在').toBeTruthy()
    const items = await dropdownItems(presetSelect)
    const target = items.find((el) => el.textContent?.includes('DeepSeek-Chat'))
    expect(target, '预设下拉应含 DeepSeek-Chat（纯文本）').toBeTruthy()
    target!.click()
    await flush()

    // 点「插入 provider 段」
    const insertBtn = [...host.querySelectorAll('button')]
      .find((el) => el.textContent?.trim() === '插入 provider 段') as HTMLButtonElement
    expect(insertBtn, '插入按钮应存在').toBeTruthy()
    expect(insertBtn.disabled, '选中预设后插入按钮应可用').toBe(false)
    insertBtn.click()
    await flush()

    expect(emitted, '应 emit 新 modelValue').toBeTruthy()
    const body = JSON.parse(emitted) as Record<string, any>
    expect(body.provider.vendor, '插入的 provider 段 vendor 应为 deepseek（VENDOR_ENUM 放行）').toBe('deepseek')
    expect(body.provider.base_url).toBe('http://127.0.0.1:9103/v1')
    expect(body.provider.model).toBe('deepseek-chat')
  })
})