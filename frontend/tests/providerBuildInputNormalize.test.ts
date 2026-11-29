// @vitest-environment jsdom
/**
 * v1.2.1 TOKEN-UNITS-FE-FIX（t_0d08403f）MINOR-2 承重：ProviderView.buildInput 客户端归一。
 *
 * 审查 t_4d4d2daf §MINOR-2 / 变异 m6：把 buildInput 里两行 parseTokenLimit 赋值删掉后
 * tokenUnitsGolden 106/106 全绿（存活）——客户端归一此前无任何 CI 承重，只在真实浏览器被验证。
 * 本文件以真实 SFC 挂载 + setupState 驱动 buildInput()，断言 K/M 字符串归一为 int 再提交：
 *   form.context_window_tokens='1M' / max_tokens='384K' → buildInput().options 为 1048576 / 393216（number）。
 * 若 m6 移除归一，options 留字符串 → 本用例红（承重成立）。
 */
import { createApp, nextTick, type App } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { createRouter, createMemoryHistory, type Router } from 'vue-router'
import ElementPlus from 'element-plus'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import * as ElementPlusIconsVue from '@element-plus/icons-vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import ProviderView from '@/views/ProviderView.vue'
import { providersApi } from '@/api/modules/providers'
import { secretsApi } from '@/api/modules/secrets'
import type { ProviderPresetInput } from '@/api/types'

class ResizeObserverStub {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}
vi.stubGlobal('ResizeObserver', ResizeObserverStub)

let app: App | null = null
let host: HTMLElement
let router: Router

async function flush(): Promise<void> {
  await nextTick()
  await new Promise((r) => setTimeout(r, 0))
  await nextTick()
}

function setupState(): Record<string, any> {
  return (app as any)._instance.setupState as Record<string, any>
}

beforeEach(async () => {
  vi.spyOn(providersApi, 'list').mockResolvedValue({ items: [], total: 0, page: 1, page_size: 20 } as any)
  vi.spyOn(secretsApi, 'listAll').mockResolvedValue([] as any)
  setActivePinia(createPinia())
  router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/providers', name: 'providers', component: { render: () => null } }],
  })
  await router.push('/providers')
  await router.isReady()
  host = document.createElement('div')
  document.body.appendChild(host)
  app = createApp(ProviderView)
  app.use(createPinia())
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

describe('MINOR-2：ProviderView.buildInput 客户端归一承重（变异 m6 杀手）', () => {
  it('K/M 字符串 → buildInput().options 归一为 int（1M→1048576、384K→393216）', () => {
    const st = setupState()
    st.form.name = 'unit-probe'
    st.form.base_url = 'https://mock.local/v1'
    st.form.model_id = 'mock-small'
    st.form.context_window_tokens = '1M'
    st.form.max_tokens = '384K'
    const input = st.buildInput() as ProviderPresetInput | null
    expect(input).not.toBeNull()
    expect(input!.options!.context_window_tokens).toBe(1048576)
    expect(input!.options!.max_tokens).toBe(393216)
    // 类型承重：必须是 number（m6 移除归一后留 string → 红）
    expect(typeof input!.options!.context_window_tokens).toBe('number')
    expect(typeof input!.options!.max_tokens).toBe('number')
  })

  it('小写 k 与首尾空白容忍（262k→268288、" 262K "→268288）', () => {
    const st = setupState()
    st.form.name = 'unit-probe-2'
    st.form.base_url = 'https://mock.local/v1'
    st.form.model_id = 'mock-small'
    st.form.context_window_tokens = '262k'
    st.form.max_tokens = ' 262K '
    const input = st.buildInput() as ProviderPresetInput | null
    expect(input).not.toBeNull()
    expect(input!.options!.context_window_tokens).toBe(268288)
    expect(input!.options!.max_tokens).toBe(268288)
    expect(typeof input!.options!.max_tokens).toBe('number')
  })

  it('纯整数字符串也归一为 number（"32768"→32768、"4096"→4096）', () => {
    const st = setupState()
    st.form.name = 'unit-probe-3'
    st.form.base_url = 'https://mock.local/v1'
    st.form.model_id = 'mock-small'
    st.form.context_window_tokens = '32768'
    st.form.max_tokens = '4096'
    const input = st.buildInput() as ProviderPresetInput | null
    expect(input).not.toBeNull()
    expect(input!.options!.context_window_tokens).toBe(32768)
    expect(input!.options!.max_tokens).toBe(4096)
    expect(typeof input!.options!.context_window_tokens).toBe('number')
  })
})