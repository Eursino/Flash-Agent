// @vitest-environment jsdom
/**
 * t_59ee0cf4（v1.3.5 FIX-TOOLS-ALLOWED-FE）C 组：ConfigBodyEditor 集成路径不默认填 allowed:[]。
 * 与 tests/toolsAllowedDefault.test.ts（A/B/D 组）同源护栏；单独成文保持每文件单组件
 * （避免 vue/one-component-per-file 告警，沿用 feContractSyncDeepseek 惯例）。
 *
 * C1 = 真实 UX 链路：内嵌 HttpToolEditor 启用+写入 → onHttpToolPatch → mergeSection →
 *      update:modelValue（基线红：默认 allowed:[] 被 spread 保留）。
 * C2 = tools.http_request 示例插入（insertExample 保留既有 tools 键路径，基线红）。
 * C3 = tools 段示例 allowed=["query_ticket"] 为显式白名单示例（非 []，保留）。
 */
import { createApp, nextTick, type App } from 'vue'
import ElementPlus from 'element-plus'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import { afterEach, describe, expect, it, vi } from 'vitest'
import ConfigBodyEditor from '@/components/ConfigBodyEditor.vue'
import { defaultRuntimeConfig } from '@/utils/configSchema'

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
let bodyText: string

async function flush(): Promise<void> {
  for (let i = 0; i < 3; i++) {
    await nextTick()
    await new Promise((r) => setTimeout(r, 0))
  }
  await nextTick()
}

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

afterEach(() => {
  app?.unmount()
  app = null
  host?.remove()
  document.body.querySelectorAll('.el-overlay, .el-message').forEach((n) => n.remove())
})

describe('C ConfigBodyEditor 集成路径不默认填 allowed:[]', () => {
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
