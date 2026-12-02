// @vitest-environment jsdom
/**
 * t_8f643fc8（v1.3.5 LOCAL-EXEC-TOGGLE-FE）：LocalExecEditor 组件级证伪/守卫。
 *
 * 契约源 = backend c69d126 resolve_local_exec_settings（读取归一）+ 人类裁决 UX：
 *  - 显性「免审批（自动执行）」el-switch 绑定 tools.local_exec.auto_approve；
 *  - 开 → 风险警示「免审批后 runtime 可在容器内自主执行系统命令/安装应用，请确保容器隔离与审计；仅建议受控环境开启」；
 *  - 关 → 「每次调用需人工审批」（默认）；
 *  - 旧 boolean true/false 读取归一为 {enabled, auto_approve:false}，编辑回写对象格式；
 *  - enabled=false 时免审批不生效（runtime 按 enabled ∧ auto_approve 判定），开关禁用。
 *
 * 证伪点（未修基线 aa5727b）：LocalExecEditor.vue 不存在 → import 失败整组红。
 * 沿用 createApp harness 仓库惯例（tests/httpToolEditor.test.ts），不新增依赖。
 */
import { createApp, h, nextTick, ref, type App } from 'vue'
import ElementPlus from 'element-plus'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import { afterEach, describe, expect, it, vi } from 'vitest'
import LocalExecEditor from '@/components/LocalExecEditor.vue'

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
const APPROVAL_HINT = '每次调用需人工审批'

let app: App<Element> | null = null
let host: HTMLDivElement
let emitted: Array<Record<string, unknown>> = []
/** 响应式 body：emit patch 后合并写回，模拟父级 mergeSection 链路 */
const bodyRef = ref<Record<string, unknown> | null>(null)

async function flush(): Promise<void> {
  for (let i = 0; i < 3; i++) {
    await nextTick()
    await new Promise((r) => setTimeout(r, 0))
  }
  await nextTick()
}

/** 挂载并模拟父级写回：emit patch → 合并进 body → 更新 props（与 ConfigBodyEditor.mergeSection 同语义） */
function mountEditor(body: Record<string, unknown> | null): void {
  host = document.createElement('div')
  document.body.appendChild(host)
  emitted = []
  bodyRef.value = body
  app = createApp({
    render() {
      return h(LocalExecEditor, {
        body: bodyRef.value,
        onPatch: (section: Record<string, unknown>) => {
          emitted.push(section)
          if (bodyRef.value !== null) bodyRef.value = { ...bodyRef.value, ...section }
        },
      })
    },
  })
  app.use(ElementPlus, { locale: zhCn })
  app.mount(host)
}

function q(selector: string): HTMLElement {
  const el = host.querySelector(selector)
  expect(el, `缺少元素 ${selector}`).not.toBeNull()
  return el as HTMLElement
}

function switchChecked(selector: string): boolean {
  return q(selector).classList.contains('is-checked')
}

function switchDisabled(selector: string): boolean {
  return q(selector).classList.contains('is-disabled')
}

/** 最近一次 emit 的 tools.local_exec 段 */
function lastLocalExec(): Record<string, unknown> {
  expect(emitted.length).toBeGreaterThan(0)
  const section = emitted[emitted.length - 1]
  expect(Object.keys(section)).toEqual(['tools'])
  const tools = section.tools as Record<string, unknown>
  return tools.local_exec as Record<string, unknown>
}

afterEach(() => {
  app?.unmount()
  app = null
  host?.remove()
})

describe('L1 旧 boolean 兼容：读取归一 + 回写对象格式', () => {
  it('local_exec:true → enabled 开/免审批关 + 审批提示；点开免审批 → 回写 {enabled:true,auto_approve:true}', async () => {
    mountEditor({ tools: { local_exec: true } })
    await flush()
    expect(switchChecked('[data-test="local-exec-enabled"]')).toBe(true)
    expect(switchChecked('[data-test="local-exec-auto-approve"]')).toBe(false)
    expect(host.textContent).toContain(APPROVAL_HINT)
    expect(host.querySelector('[data-test="local-exec-auto-approve-risk"]')).toBeNull()

    q('[data-test="local-exec-auto-approve"]').click()
    await flush()
    expect(lastLocalExec()).toEqual({ enabled: true, auto_approve: true })
    expect(switchChecked('[data-test="local-exec-auto-approve"]')).toBe(true)
    expect(q('[data-test="local-exec-auto-approve-risk"]').textContent).toContain(RISK_TEXT)
    expect(host.textContent).not.toContain(APPROVAL_HINT)
  })

  it('local_exec:false → enabled 关；免审批开关禁用；点开 enabled → 回写对象 {enabled:true,auto_approve:false}', async () => {
    mountEditor({ tools: { local_exec: false } })
    await flush()
    expect(switchChecked('[data-test="local-exec-enabled"]')).toBe(false)
    expect(switchDisabled('[data-test="local-exec-auto-approve"]')).toBe(true)

    q('[data-test="local-exec-enabled"]').click()
    await flush()
    expect(lastLocalExec()).toEqual({ enabled: true, auto_approve: false })
    expect(switchChecked('[data-test="local-exec-enabled"]')).toBe(true)
    expect(switchDisabled('[data-test="local-exec-auto-approve"]')).toBe(false)
  })

  it('缺 local_exec 键 → 默认 enabled 开（后端 resolve 缺键=True）/免审批关', async () => {
    mountEditor({ tools: {} })
    await flush()
    expect(switchChecked('[data-test="local-exec-enabled"]')).toBe(true)
    expect(switchChecked('[data-test="local-exec-auto-approve"]')).toBe(false)
    expect(host.textContent).toContain(APPROVAL_HINT)
  })
})

describe('L2 对象形态：auto_approve 正确读写 + 风险警示两态', () => {
  it('{enabled:true,auto_approve:true} → 免审批开 + 风险警示；关 → 回写 {enabled:true,auto_approve:false} + 审批提示', async () => {
    mountEditor({ tools: { local_exec: { enabled: true, auto_approve: true } } })
    await flush()
    expect(switchChecked('[data-test="local-exec-auto-approve"]')).toBe(true)
    expect(q('[data-test="local-exec-auto-approve-risk"]').textContent).toContain(RISK_TEXT)

    q('[data-test="local-exec-auto-approve"]').click()
    await flush()
    expect(lastLocalExec()).toEqual({ enabled: true, auto_approve: false })
    expect(host.querySelector('[data-test="local-exec-auto-approve-risk"]')).toBeNull()
    expect(host.textContent).toContain(APPROVAL_HINT)
  })

  it('{enabled:false,auto_approve:true} → 免审批显示关且禁用（effective=enabled∧auto_approve）；开 enabled → 保留 raw auto_approve:true', async () => {
    mountEditor({ tools: { local_exec: { enabled: false, auto_approve: true } } })
    await flush()
    expect(switchChecked('[data-test="local-exec-enabled"]')).toBe(false)
    expect(switchChecked('[data-test="local-exec-auto-approve"]')).toBe(false)
    expect(switchDisabled('[data-test="local-exec-auto-approve"]')).toBe(true)

    q('[data-test="local-exec-enabled"]').click()
    await flush()
    expect(lastLocalExec()).toEqual({ enabled: true, auto_approve: true })
    expect(switchChecked('[data-test="local-exec-auto-approve"]')).toBe(true)
    expect(q('[data-test="local-exec-auto-approve-risk"]').textContent).toContain(RISK_TEXT)
  })

  it('关 enabled（raw auto_approve:true）→ 回写 {enabled:false,auto_approve:true}（不静默丢用户配置）', async () => {
    mountEditor({ tools: { local_exec: { enabled: true, auto_approve: true } } })
    await flush()
    q('[data-test="local-exec-enabled"]').click()
    await flush()
    expect(lastLocalExec()).toEqual({ enabled: false, auto_approve: true })
    expect(switchDisabled('[data-test="local-exec-auto-approve"]')).toBe(true)
  })
})

describe('L3 合并非替换：tools 段其余键原样保留', () => {
  it('allowed/denied/max_tools_per_request/http_request 不随 local_exec 回写丢失', async () => {
    mountEditor({
      tools: {
        allowed: ['echo'],
        denied: ['shell'],
        max_tools_per_request: 3,
        http_request: { enabled: false },
        local_exec: true,
      },
    })
    await flush()
    q('[data-test="local-exec-auto-approve"]').click()
    await flush()
    const section = emitted[emitted.length - 1]
    const tools = section.tools as Record<string, unknown>
    expect(tools.allowed).toEqual(['echo'])
    expect(tools.denied).toEqual(['shell'])
    expect(tools.max_tools_per_request).toBe(3)
    expect(tools.http_request).toEqual({ enabled: false })
    expect(tools.local_exec).toEqual({ enabled: true, auto_approve: true })
  })
})

describe('L4 JSON 不可解析兜底', () => {
  it('body=null → 表单不可用提示，无开关', async () => {
    mountEditor(null)
    await flush()
    expect(host.textContent).toContain('当前 JSON 无法解析')
    expect(host.querySelector('[data-test="local-exec-enabled"]')).toBeNull()
    expect(host.querySelector('[data-test="local-exec-auto-approve"]')).toBeNull()
  })
})