// @vitest-environment jsdom
/**
 * t_8f643fc8（v1.3.5 LOCAL-EXEC-TOGGLE-FE）：ConfigBodyEditor 集成路径 —— local_exec 免审批开关。
 * 与 tests/localExecEditor.test.ts（组件级）同源护栏；单独成文保持每文件单组件惯例。
 *
 * I1 = 真实 UX 链路：body 含 tools.local_exec 对象 → 面板渲染开关 + 风险警示；
 *      点击免审批开关 → onLocalExecPatch → mergeSection → update:modelValue 回写对象格式。
 * I2 = 旧 boolean true 配置打开面板 → 免审批默认关 + 审批提示（兼容归一）。
 * 证伪点（未修基线 aa5727b）：面板无 local-exec-* 开关（行为红）。
 */
import { createApp, h, nextTick, ref, type App } from 'vue'
import ElementPlus from 'element-plus'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import { afterEach, describe, expect, it, vi } from 'vitest'
import ConfigBodyEditor from '@/components/ConfigBodyEditor.vue'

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

const RISK_TEXT = '免审批后 runtime 可在容器内自主执行系统命令/安装应用，请确保容器隔离与审计；仅建议受控环境开启'

let app: App<Element> | null = null
let host: HTMLDivElement
let bodyText: string
/** 响应式 modelValue：模拟真实父级 v-model 回写（静态 props 不会随 emit 更新） */
const modelRef = ref('')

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
  modelRef.value = bodyText
  app = createApp({
    render() {
      return h(ConfigBodyEditor, {
        modelValue: modelRef.value,
        'onUpdate:modelValue': (v: string) => { modelRef.value = v; bodyText = v },
      })
    },
  })
  app.use(ElementPlus, { locale: zhCn })
  app.mount(host)
}

afterEach(() => {
  app?.unmount()
  app = null
  host?.remove()
})

describe('I1 对象形态：面板开关 + 风险警示 + 回写对象', () => {
  it('{enabled:true,auto_approve:true} → 免审批开 + 警示；点击关闭 → JSON 回写 {enabled:true,auto_approve:false}', async () => {
    mountBodyEditor({ tools: { local_exec: { enabled: true, auto_approve: true } } })
    await flush()
    const sw = host.querySelector('[data-test="local-exec-auto-approve"]')
    expect(sw, '工具配置面板缺少免审批开关').not.toBeNull()
    expect(sw!.classList.contains('is-checked')).toBe(true)
    expect(host.querySelector('[data-test="local-exec-auto-approve-risk"]')?.textContent).toContain(RISK_TEXT)

    ;(sw as HTMLElement).click()
    await flush()
    const body = JSON.parse(bodyText) as { tools: { local_exec: unknown } }
    expect(body.tools.local_exec).toEqual({ enabled: true, auto_approve: false })
    expect(host.textContent).toContain('每次调用需人工审批')
  })
})

describe('I2 旧 boolean 兼容：面板归一显示', () => {
  it('local_exec:true → enabled 开/免审批关 + 审批提示；点开免审批 → 回写对象格式', async () => {
    mountBodyEditor({ tools: { local_exec: true } })
    await flush()
    const enabled = host.querySelector('[data-test="local-exec-enabled"]')
    expect(enabled, '工具配置面板缺少 local_exec 启用开关').not.toBeNull()
    expect(enabled!.classList.contains('is-checked')).toBe(true)
    const sw = host.querySelector('[data-test="local-exec-auto-approve"]') as HTMLElement
    expect(sw.classList.contains('is-checked')).toBe(false)
    expect(host.textContent).toContain('每次调用需人工审批')

    sw.click()
    await flush()
    const body = JSON.parse(bodyText) as { tools: { local_exec: unknown } }
    expect(body.tools.local_exec).toEqual({ enabled: true, auto_approve: true })
    expect(host.querySelector('[data-test="local-exec-auto-approve-risk"]')?.textContent).toContain(RISK_TEXT)
  })
})