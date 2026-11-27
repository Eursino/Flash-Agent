// @vitest-environment jsdom
/**
 * t_9fbfb83a（v1.2 W1-7-FIX）R1 MINOR-1 收口：HttpToolEditor 组件级回归护栏。
 *
 * R1（t_cf539f2f）变异 M4（默认 max_response_bytes 改 65536）/ M5（移除 allow_write
 * 二次确认）注入后 tests/httpToolConfig.test.ts（纯 schema/MSW 层）仍全绿 —— 组件
 * 默认值、fail-closed 风险确认、写回合并语义此前无测试护栏。本文件挂载真实 SFC ×
 * Element Plus 补齐（不新增依赖，沿用 createApp harness 仓库惯例）：
 *  E1. 运行期默认值（10/262144/3/8/[80,443]/enabled=false/allow_write=false）镜像
 *      runtime/http_policy.py HttpPolicyConfig（M4 护栏）；
 *  E2. allow_write fail-closed：点击 → 风险确认框；取消 → 保持 false 且无警示；
 *      确认 → true 且出现三重闸门警示（M5 护栏）；
 *  E3. 「写入配置 body」emit 的 tools 段含 http_request 九字段，且其余键
 *      （allowed/denied/max_tools_per_request/local_exec）原样保留（合并非替换）；
 *  E4. R1 MAJOR-1 文案护栏：读工具 hint = GET/HEAD（不含 OPTIONS）；写工具风险
 *      确认框与三重闸门警示均含 POST/PUT/PATCH/DELETE/OPTIONS（后端 READ_ONLY={GET,HEAD}，
 *      WRITE={POST,PUT,PATCH,DELETE,OPTIONS}，d13db76 实测）。
 */
import { createApp, nextTick, type App } from 'vue'
import ElementPlus from 'element-plus'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import { afterEach, describe, expect, it, vi } from 'vitest'
import HttpToolEditor from '@/components/HttpToolEditor.vue'
import {
  HTTP_REQUEST_PORTS_DEFAULT,
  HTTP_REQUEST_REDIRECTS_MAX,
  HTTP_REQUEST_RESPONSE_BYTES_MAX,
} from '@/utils/configSchema'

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

async function waitFor(check: () => boolean, label: string): Promise<void> {
  for (let i = 0; i < 40; i++) {
    if (check()) return
    await flush()
  }
  expect(check(), `等待超时：${label}`).toBe(true)
}

function mountEditor(body: Record<string, unknown> | null): void {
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

function q(selector: string): HTMLElement {
  const el = host.querySelector(selector)
  expect(el, `缺少元素 ${selector}`).not.toBeNull()
  return el as HTMLElement
}

function switchChecked(selector: string): boolean {
  return q(selector).classList.contains('is-checked')
}

function numberValue(selector: string): string {
  return (q(`${selector} input`) as HTMLInputElement).value
}

/** ElMessageBox teleport 到 body；取消/关闭后 overlay v-show 置 display:none，取最后一个可见框 */
function visibleMessageBox(): HTMLElement | null {
  const boxes = [...document.body.querySelectorAll('.el-message-box')]
  const visible = boxes.filter((b) => {
    const overlay = b.closest('.el-overlay') as HTMLElement | null
    return !overlay || overlay.style.display !== 'none'
  })
  return (visible[visible.length - 1] as HTMLElement) ?? null
}

async function clickMessageBoxButton(text: string): Promise<void> {
  const box = visibleMessageBox()
  expect(box, '缺少可见的 ElMessageBox').not.toBeNull()
  const btn = [...box!.querySelectorAll('.el-message-box__btns button')]
    .find((b) => b.textContent?.trim() === text)
  expect(btn, `确认框缺少按钮「${text}」`).toBeTruthy()
  ;(btn as HTMLButtonElement).click()
  await flush()
}

/** tools 段带 local_exec 等其余键（验证合并非替换）；http 缺省 = 不带 http_request 键 */
function bodyWithTools(http?: Record<string, unknown>): Record<string, unknown> {
  const tools: Record<string, unknown> = {
    allowed: ['local_exec'],
    denied: ['shell'],
    max_tools_per_request: 16,
    local_exec: { enabled: false },
  }
  if (http) tools.http_request = http
  return { schema_version: 1, tools }
}

afterEach(() => {
  app?.unmount()
  app = null
  host?.remove()
  // 清理 teleport 残留（ElMessageBox/ElMessage 独立挂载点）
  document.body.querySelectorAll('.el-overlay, .el-message').forEach((n) => n.remove())
})

describe('E1 运行期默认值（镜像 http_policy；R1 变异 M4 护栏）', () => {
  it('缺键=关闭：enabled/allow_write 默认 false；开启后 10/262144/3/8/[80,443]', async () => {
    mountEditor(bodyWithTools())
    await flush()
    expect(switchChecked('[data-test="http-enabled"]')).toBe(false)
    expect(host.textContent).toContain('默认关闭（enabled=false）')
    // 未启用时不渲染参数字段
    expect(host.querySelector('[data-test="http-timeout"]')).toBeNull()

    q('[data-test="http-enabled"]').click()
    await flush()
    expect(switchChecked('[data-test="http-enabled"]')).toBe(true)
    expect(switchChecked('[data-test="http-allow-write"]')).toBe(false)
    expect(numberValue('[data-test="http-timeout"]')).toBe('10')
    expect(numberValue('[data-test="http-max-bytes"]')).toBe(String(HTTP_REQUEST_RESPONSE_BYTES_MAX))
    expect(numberValue('[data-test="http-max-bytes"]')).toBe('262144')
    expect(numberValue('[data-test="http-max-redirects"]')).toBe(String(HTTP_REQUEST_REDIRECTS_MAX))
    expect(numberValue('[data-test="http-max-redirects"]')).toBe('3')
    expect(numberValue('[data-test="http-per-run"]')).toBe('8')
    const portRows = [...host.querySelectorAll('[data-test="http-port-row"]')]
    expect(portRows.map((r) => (r.querySelector('input') as HTMLInputElement).value))
      .toEqual([...HTTP_REQUEST_PORTS_DEFAULT].map(String))
    expect(portRows).toHaveLength(2)
    // 主机白/黑名单默认空
    expect(host.querySelectorAll('[data-test="http-allowed-host-row"]')).toHaveLength(0)
    expect(host.querySelectorAll('[data-test="http-denied-host-row"]')).toHaveLength(0)
  })

  it('body=null：表单不可用提示，无写入按钮', async () => {
    mountEditor(null)
    await flush()
    expect(host.textContent).toContain('当前 JSON 无法解析')
    expect(host.querySelector('[data-test="http-apply"]')).toBeNull()
  })
})

describe('E2 allow_write fail-closed 风险确认（R1 变异 M5 护栏）+ E4 写工具文案', () => {
  it('点击 → 确认框（含 OPTIONS）；取消 → 保持 false；确认 → true + 三重闸门警示', async () => {
    mountEditor(bodyWithTools({ enabled: true }))
    await flush()
    const aw = q('[data-test="http-allow-write"]')
    expect(switchChecked('[data-test="http-allow-write"]')).toBe(false)
    expect(host.querySelector('[data-test="http-write-risk"]')).toBeNull()

    // 第一次点击 → 风险确认框（M5：若移除确认框，waitFor 超时转红）
    aw.click()
    await waitFor(() => visibleMessageBox() !== null, '写工具风险确认框')
    const box = visibleMessageBox()!
    expect(box.textContent).toContain('开启写工具（高风险操作）')
    expect(box.textContent).toContain('http_request_write（POST/PUT/PATCH/DELETE/OPTIONS）')
    expect(box.textContent).toContain('FA_ALLOW_WRITE_TOOLS=true')

    // 取消 → 开关回弹 false，警示不出现
    await clickMessageBoxButton('取消')
    await waitFor(() => visibleMessageBox() === null, '取消后确认框关闭')
    expect(aw.classList.contains('is-checked')).toBe(false)
    expect(host.querySelector('[data-test="http-write-risk"]')).toBeNull()

    // 再次点击 → 确认 → true + 三重闸门警示（含 OPTIONS）
    aw.click()
    await waitFor(() => visibleMessageBox() !== null, '第二次风险确认框')
    await clickMessageBoxButton('确认开启')
    await waitFor(() => aw.classList.contains('is-checked'), 'allow_write=true')
    const risk = q('[data-test="http-write-risk"]')
    expect(risk.textContent).toContain('写工具三重闸门（缺一不可）')
    expect(risk.textContent).toContain('POST/PUT/PATCH/DELETE/OPTIONS')
    expect(risk.textContent).toContain('FA_ALLOW_WRITE_TOOLS=true')
    expect(risk.textContent).toContain('人工审批')
  })
})

describe('E3 写入配置 body：九字段全量 + tools 其余键保留（合并非替换）', () => {
  it('emit patch 的 tools.http_request 九字段默认值；local_exec/allowed/denied 原样保留', async () => {
    mountEditor(bodyWithTools({ enabled: true }))
    await flush()
    q('[data-test="http-apply"]').click()
    await flush()
    expect(emitted).toHaveLength(1)
    const section = emitted[0]
    expect(Object.keys(section)).toEqual(['tools'])
    const tools = section.tools as Record<string, unknown>
    expect(tools.local_exec).toEqual({ enabled: false })
    expect(tools.allowed).toEqual(['local_exec'])
    expect(tools.denied).toEqual(['shell'])
    expect(tools.max_tools_per_request).toBe(16)
    const hr = tools.http_request as Record<string, unknown>
    expect(Object.keys(hr).sort()).toEqual([
      'allow_write', 'allowed_hosts', 'allowed_ports', 'denied_hosts', 'enabled',
      'max_redirects', 'max_requests_per_run', 'max_response_bytes', 'timeout_seconds',
    ])
    expect(hr).toEqual({
      enabled: true,
      allow_write: false,
      allowed_hosts: [],
      denied_hosts: [],
      allowed_ports: [80, 443],
      timeout_seconds: 10,
      max_response_bytes: 262144,
      max_redirects: 3,
      max_requests_per_run: 8,
    })
  })
})

describe('E4 读工具方法枚举文案（R1 MAJOR-1 护栏）', () => {
  it('启用 hint = 只读工具 http_request（GET/HEAD，read_only），不含 OPTIONS', async () => {
    mountEditor(bodyWithTools({ enabled: true }))
    await flush()
    const item = q('[data-test="http-enabled"]').closest('.el-form-item') as HTMLElement
    expect(item.textContent).toContain('已启用：下发只读工具 http_request（GET/HEAD，read_only）')
    expect(item.textContent).not.toContain('OPTIONS')
  })
})
