// @vitest-environment jsdom
/**
 * t_59ee0cf4（v1.3.5 FIX-TOOLS-ALLOWED-FE）默认 tools.allowed 镜像修正 + 启用即可用 UX 护栏。
 *
 * 根因（镜像后端 cbb5c22 / 卡 t_9208f9bd）：default_runtime_config() 默认 tools.allowed=[]，
 * M-02 三态语义下 [] = 白名单空集 = 全部禁用 —— 「启用 http_request 只 patch enabled 不动
 * allowed」的配置一出生就被全禁（工具 0 下发 → 模型写 DSML → unresolved_tool_intent）。
 * 后端修复 = 默认**省略 allowed 键**（不是 null：Console JSON Schema tools.allowed type=array，
 * null 会被 config_errors 拒绝，见后端证据 null_allowed_probe.txt）。
 *
 * 本文件护栏（before = 基线 74a8a93，after = 本卡修复）：
 *  A. 默认值镜像：defaultRuntimeConfig() tools 省略 allowed 键、denied 保持 []（A1 基线红）；
 *     默认 body 仍过完整 schema（A2）；三态写入合法性：缺键/[]/[names] 合法、null 非法（A3，
 *     防「改成 null」的错误修法）。
 *  B. HttpToolEditor 启用即可用：默认 body 启用 http_request 后 emit patch 不 reintroduce
 *     allowed:[]（B1 基线红）；存量显式 allowed=[] 原样保留（不静默迁移）+ 全禁警示（B2）；
 *     白名单不含 http_request 时警示（B3）；缺键 = 不限制无警示（B4）。
 *  C. ConfigBodyEditor mergeSection/示例插入不默认填 allowed:[]（C1/C2 基线红）；
 *     tools 段示例的 allowed=["query_ticket"] 是显式白名单示例，保留（C3）。
 *  D. 白名单三态语义 UI 提示文案（CONFIG_BODY_GUIDE.tools.desc，D1 基线红）。
 */
import { createApp, nextTick, type App } from 'vue'
import ElementPlus from 'element-plus'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import { afterEach, describe, expect, it, vi } from 'vitest'
import HttpToolEditor from '@/components/HttpToolEditor.vue'
import ConfigBodyEditor from '@/components/ConfigBodyEditor.vue'
import { CONFIG_BODY_GUIDE, defaultRuntimeConfig, validateConfigBody } from '@/utils/configSchema'

vi.stubGlobal('matchMedia', vi.fn().mockImplementation((query: string) => ({
  matches: false, media: query, onchange: null,
  addListener: vi.fn(), removeListener: vi.fn(),
  addEventListener: vi.fn(), removeEventListener: vi.fn(), dispatchEvent: vi.fn(),
})))
class ResizeObserverStub {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}
vi.stubGlobal('ResizeObserver', ResizeObserverStub)

let app: App<Element> | null = null
let host: HTMLDivElement
let emitted: Array<Record<string, unknown>> = []

async function flush(): Promise<void> {
  for (let i = 0; i < 3; i++) {
    await nextTick()
    await new Promise((r) => setTimeout(r, 0))
  }
  await nextTick()
}

function mountHttpEditor(body: Record<string, unknown> | null): void {
  host = document.createElement('div')
  document.body.appendChild(host)
  emitted = []
  app = createApp(HttpToolEditor, {
    body,
    onPatch: (section: Record<string, unknown>) => { emitted.push(section) },
  })
  app.use(ElementPlus, { locale: zhCn })
  app.mount(host)
}

/** 启用 http_request 并点击「写入配置 body」，返回 emit 的 tools 段 */
async function enableAndApply(): Promise<Record<string, unknown>> {
  const sw = host.querySelector('[data-test="http-enabled"]') as HTMLElement
  expect(sw, '缺少启用开关').not.toBeNull()
  if (!sw.classList.contains('is-checked')) {
    sw.click()
    await flush()
  }
  const apply = host.querySelector('[data-test="http-apply"]') as HTMLElement
  expect(apply, '缺少写入按钮').not.toBeNull()
  apply.click()
  await flush()
  expect(emitted).toHaveLength(1)
  return emitted[0].tools as Record<string, unknown>
}

afterEach(() => {
  app?.unmount()
  app = null
  host?.remove()
  document.body.querySelectorAll('.el-overlay, .el-message').forEach((n) => n.remove())
})

describe('A 默认值镜像（后端 cbb5c22：省略 allowed 键 = 不限制）', () => {
  it('A1 defaultRuntimeConfig() tools 省略 allowed 键；denied 保持 []', () => {
    const tools = defaultRuntimeConfig().tools as Record<string, unknown>
    // 缺键 = 不限制（M-02 三态）；基线默认 allowed:[] = 全禁 → 本断言红
    expect('allowed' in tools).toBe(false)
    expect(tools.denied).toEqual([])
    expect(tools.max_tools_per_request).toBe(16)
  })

  it('A2 默认 body（无 allowed 键）仍通过完整 schema 校验', () => {
    expect(validateConfigBody(defaultRuntimeConfig(), false)).toEqual({ valid: true, errors: [] })
  })

  it('A3 三态写入合法性：缺键/[]/[names] 合法；null 被 schema 拒绝（不得写 null）', () => {
    expect(validateConfigBody({ tools: { denied: [] } }, true).valid).toBe(true)
    expect(validateConfigBody({ tools: { allowed: [] } }, true).valid).toBe(true)
    expect(validateConfigBody({ tools: { allowed: ['http_request'] } }, true).valid).toBe(true)
    // Console JSON Schema tools.allowed type=array → null 非法（后端 null_allowed_probe 实测）
    expect(validateConfigBody({ tools: { allowed: null } }, true).valid).toBe(false)
  })
})

describe('B HttpToolEditor 启用即可用（patch 不 reintroduce allowed:[]）', () => {
  it('B1 默认 body 启用 http_request → patch 无 allowed 键（基线红：allowed:[] 被保留）', async () => {
    mountHttpEditor(defaultRuntimeConfig())
    await flush()
    const tools = await enableAndApply()
    expect((tools.http_request as Record<string, unknown>).enabled).toBe(true)
    expect('allowed' in tools).toBe(false)
    expect(tools.denied).toEqual([])
  })

  it('B2 存量显式 allowed=[] 原样保留（不静默迁移）+ 启用态全禁警示', async () => {
    const body = defaultRuntimeConfig()
    ;(body.tools as Record<string, unknown>).allowed = []
    mountHttpEditor(body)
    await flush()
    // 启用后出现「全部禁止」警示（新 UX；基线无此元素 → 红）
    const sw = host.querySelector('[data-test="http-enabled"]') as HTMLElement
    sw.click()
    await flush()
    const warn = host.querySelector('[data-test="http-allowed-deny-all"]')
    expect(warn, '缺少 allowed=[] 全禁警示').not.toBeNull()
    expect(warn!.textContent).toContain('全部禁止')
    expect(warn!.textContent).toContain('http_request')
    // patch 保留用户显式 []（后端同款：存量不迁移），不静默改语义
    const tools = await enableAndApply()
    expect(tools.allowed).toEqual([])
  })

  it('B3 白名单不含 http_request → 警示；含 http_request → 无警示', async () => {
    const body = defaultRuntimeConfig()
    ;(body.tools as Record<string, unknown>).allowed = ['local_exec']
    mountHttpEditor(body)
    await flush()
    const sw = host.querySelector('[data-test="http-enabled"]') as HTMLElement
    sw.click()
    await flush()
    const warn = host.querySelector('[data-test="http-allowed-missing"]')
    expect(warn, '缺少白名单未含 http_request 警示').not.toBeNull()
    expect(warn!.textContent).toContain('local_exec')
    app?.unmount(); app = null; host.remove()
    document.body.querySelectorAll('.el-overlay, .el-message').forEach((n) => n.remove())

    const body2 = defaultRuntimeConfig()
    ;(body2.tools as Record<string, unknown>).allowed = ['http_request']
    mountHttpEditor(body2)
    await flush()
    const sw2 = host.querySelector('[data-test="http-enabled"]') as HTMLElement
    sw2.click()
    await flush()
    expect(host.querySelector('[data-test="http-allowed-missing"]')).toBeNull()
    expect(host.querySelector('[data-test="http-allowed-deny-all"]')).toBeNull()
  })

  it('B4 缺键（不限制）→ 启用态无任何白名单警示', async () => {
    mountHttpEditor(defaultRuntimeConfig())
    await flush()
    const sw = host.querySelector('[data-test="http-enabled"]') as HTMLElement
    sw.click()
    await flush()
    expect(host.querySelector('[data-test="http-allowed-deny-all"]')).toBeNull()
    expect(host.querySelector('[data-test="http-allowed-missing"]')).toBeNull()
  })
})

describe('C ConfigBodyEditor 集成路径不默认填 allowed:[]', () => {
  let bodyText: string
  function mountBodyEditor(initial: Record<string, unknown>): void {
    host = document.createElement('div')
    document.body.appendChild(host)
    bodyText = JSON.stringify(initial, null, 2)
    app = createApp(ConfigBodyEditor, {
      modelValue: bodyText,
      'onUpdate:modelValue': (v: string) => { bodyText = v },
    })
    app.use(ElementPlus, { locale: zhCn })
    app.mount(host)
  }
  function editorState(): {
    insertExample: (s: Record<string, unknown>) => void
    SCHEMA_HELP: Array<{ key: string; example: Record<string, unknown> }>
  } {
    const el = host.firstElementChild as HTMLElement & { __vueParentComponent?: { setupState: Record<string, unknown> } }
    const state = el.__vueParentComponent?.setupState
    expect(state, '无法读取 ConfigBodyEditor setupState').toBeTruthy()
    return state as unknown as {
      insertExample: (s: Record<string, unknown>) => void
      SCHEMA_HELP: Array<{ key: string; example: Record<string, unknown> }>
    }
  }
  function guideExample(key: string): Record<string, unknown> {
    const h = editorState().SCHEMA_HELP.find((x) => x.key === key)
    expect(h, `SCHEMA_HELP 缺少 ${key}`).toBeTruthy()
    return h!.example
  }

  it('C1 默认 body 经内嵌 HttpToolEditor 启用+写入（真实 onHttpToolPatch→mergeSection 路径）→ 无 allowed 键（基线红）', async () => {
    mountBodyEditor(defaultRuntimeConfig())
    await flush()
    const sw = host.querySelector('[data-test="http-enabled"]') as HTMLElement
    expect(sw, 'ConfigBodyEditor 未内嵌 HttpToolEditor').not.toBeNull()
    sw.click()
    await flush()
    ;(host.querySelector('[data-test="http-apply"]') as HTMLElement).click()
    await flush()
    const tools = (JSON.parse(bodyText) as Record<string, unknown>).tools as Record<string, unknown>
    expect((tools.http_request as Record<string, unknown>).enabled).toBe(true)
    expect('allowed' in tools).toBe(false)
    expect(tools.denied).toEqual([])
  })

  it('C2 默认 body 插入 tools.http_request 示例（保留既有 tools 键路径）→ 无 allowed 键（基线红）', async () => {
    mountBodyEditor(defaultRuntimeConfig())
    await flush()
    editorState().insertExample(guideExample('tools.http_request'))
    await flush()
    const tools = (JSON.parse(bodyText) as Record<string, unknown>).tools as Record<string, unknown>
    expect('allowed' in tools).toBe(false)
    expect(tools.http_request).toBeTruthy()
  })

  it('C3 tools 段示例 allowed=["query_ticket"] 为显式白名单示例（非 []，保留）', async () => {
    mountBodyEditor(defaultRuntimeConfig())
    await flush()
    editorState().insertExample(guideExample('tools'))
    await flush()
    const tools = (JSON.parse(bodyText) as Record<string, unknown>).tools as Record<string, unknown>
    expect(tools.allowed).toEqual(['query_ticket'])
  })
})

describe('D 白名单三态语义 UI 提示（CONFIG_BODY_GUIDE.tools.desc）', () => {
  it('D1 tools 段帮助文案点明：缺键=不限制 / 显式名字=白名单 / []=全部禁止（基线红）', () => {
    const entry = CONFIG_BODY_GUIDE.find((g) => g.key === 'tools')
    expect(entry, 'CONFIG_BODY_GUIDE 缺少 tools 段').toBeTruthy()
    const desc = entry!.desc
    expect(desc).toContain('不限制')
    expect(desc).toContain('白名单')
    expect(desc).toContain('全部禁止')
    expect(desc).toContain('[]')
  })
})
