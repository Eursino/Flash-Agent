// @vitest-environment jsdom
/**
 * FIX-J-FE 旅程缺陷修复证伪回归（t_e9dac42b 收尾 / 根因检查点 t_19a5c6b4 comment 325）。
 * 来源：docs/test_report_v11_journey.md §4 四项前端缺陷。每个用例先证伪原缺陷、再验证修复：
 *
 *  P2-1（SkillDetailView）：后端 SkillFileOut 未声明 body → include_body=true 的 files[].body
 *       被 response_model 剥离。MSW override 逐字镜像该剥离（body 键缺失）：
 *       A1 正文面板 fail-closed 显式告警（不静默渲染空正文）；
 *       A2 新建草稿预填失败告警 + 手动粘贴兜底可提交；
 *       A3 附属脚本大小列显示「未返回」（不再 formatBytes(undefined) 崩溃/假 0）；
 *       A4 「基于版本」下拉切换触发重预填（原缺陷：切换不生效）；
 *       A5 剥离态下切换仍 fail-closed；A6 部分恢复（v1 有 body）切换即恢复预填、告警自动消失。
 *
 *  P3-1（ProfileEditorView 挂载）：PUT /profiles/{id}/skills 响应（ProfileSkillsWriteOut）
 *       直接回填 + loadMounts 序列守卫作废在途旧 GET + toast 区分本次新增/当前总数。
 *       B1 延迟 GET 下 PUT 响应即时回填 2 行（不依赖 GET）+ toast 计数 + 服务端回读；
 *       B2 在途旧 GET（延迟返回旧快照）被序列守卫丢弃，列表不被打回 1 行。
 *
 *  P3-2（ProfileEditorView 发布）：publishingArtifactId 防重入 —— 发布在途时两处入口
 *       （toolbar/表格行）loading/disabled，函数入口忽略重入；响应即时回填 status→published。
 *       C1 取消确认不发请求、状态不泄漏；C2 在途连点 + 直接函数重入仅 1 个请求、
 *       发布按钮随响应立即消失（早于整表 GET 刷新）。
 *
 *  P3-3（RuntimeDetailView 配置应用面板）：发布对话框文案指向的真实 DryRun/Apply 入口。
 *       D1 面板渲染 + 可应用版本下拉（global/所属分组/本 Runtime 作用域 published，排除 draft/validated）；
 *       D2 DryRun 200 accepted=false 无副作用 + preview 形状（sha256 必须为 64 位 hex 字符串）；
 *       D3 Apply 二次确认 → 202 受理 toast + desired 回填 + config_apply 操作创建；
 *       D4 viewer 无 configs:publish → 面板门禁提示、无操作入口；
 *       D5 MSW apply 错误码逐字镜像后端：404 VERSION_NOT_FOUND / 409 VERSION_NOT_APPLICABLE /
 *          409 VERSION_NOT_PUBLISHED / 409 CONFIG_CONFLICT（含 dry_run 同口径）。
 *
 * R1 复审修复轮（t_7eaf73d5）新增/强化：
 *   A7 [MINOR-2] 含脚本技能剥离态：空 body 脚本行提交前拦截，补全后创建草稿不丢脚本；
 *   B2 强化 [MINOR-1] 被丢弃的前台 GET 落地后加载态必须收敛（不得永久 loading）；
 *   C1 强化 [MINOR-6] 按基线也存在的按钮文本定位（红信号=行为而非元素缺失）；
 *   C2 强化 [MINOR-6] 在途重入显式断言不新增确认框（原仅靠 20s 超时隐式兜底）；
 *   C3 [MINOR-5] 确认前双击：守卫先于确认置位，不得堆叠两个确认框；
 *   D6 [MAJOR-1] runtime_group 模板可应用：财务组 v1 经面板 DryRun+Apply 全链路
 *      （含 MINOR-3 策略选择透传 / MINOR-4 切换版本清空旧预览）；
 *   D7 [MAJOR-1] 分组隔离：非成员组版本不得出现在可应用下拉。
 */
import { createApp, nextTick, type App } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { createRouter, createMemoryHistory, type Router } from 'vue-router'
import ElementPlus from 'element-plus'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import * as ElementPlusIconsVue from '@element-plus/icons-vue'
import { describe, it, expect, beforeAll, afterAll, beforeEach, afterEach, vi } from 'vitest'
import { setupServer } from 'msw/node'
import { http, HttpResponse, delay } from 'msw'
import SkillDetailView from '@/views/SkillDetailView.vue'
import ProfileEditorView from '@/views/ProfileEditorView.vue'
import RuntimeDetailView from '@/views/RuntimeDetailView.vue'
import { configApi } from '@/api/modules/config'
import { profilesApi } from '@/api/modules/profiles'
import { runtimesApi } from '@/api/modules/runtimes'
import { profileSkillsApi, skillsApi } from '@/api/modules/skills'
import { ApiError } from '@/api/client'
import { useAuthStore } from '@/stores/auth'
import { authHandlers } from '@/mocks/handlers/auth'
import { skillHandlers } from '@/mocks/handlers/skills'
import { resourceHandlers } from '@/mocks/handlers/resources'
import { configHandlers, buildEffective } from '@/mocks/handlers/config'
import { opsHandlers } from '@/mocks/handlers/ops'
import { initDb, DEMO_PASSWORD, configVersions, runtimes, operations, sha256Hex, resetRuntimeTags } from '@/mocks/db'
import { initSkillDb, resetSkillDb, skillVersions } from '@/mocks/skillDb'
import { API } from '@/mocks/helpers'
import { canonicalJsonString } from '@/utils/configSchema'
import type { ProfileArtifact } from '@/api/types'

vi.mock('@/views/LoginView.vue', () => ({ default: { render: () => null } }))
vi.stubGlobal('matchMedia', vi.fn().mockImplementation((query: string) => ({
  matches: false, media: query, onchange: null,
  addListener: vi.fn(), removeListener: vi.fn(),
  addEventListener: vi.fn(), removeEventListener: vi.fn(), dispatchEvent: vi.fn(),
})))
/** jsdom 无 ResizeObserver（el-table 依赖）——最小替身 */
class ResizeObserverStub {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}
vi.stubGlobal('ResizeObserver', ResizeObserverStub)

const server = setupServer(
  ...authHandlers, ...skillHandlers, ...resourceHandlers, ...configHandlers, ...opsHandlers,
)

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

const sleep = (ms: number): Promise<void> => new Promise((r) => setTimeout(r, ms))

/** MSW 响应跨多个宏任务（含 delay override）：轮询等待断言成立 */
async function waitFor(check: () => boolean, label: string): Promise<void> {
  for (let i = 0; i < 240; i++) {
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
function text(selector: string): string {
  return q(selector)?.textContent ?? ''
}

function setInputValue(input: HTMLInputElement | HTMLTextAreaElement, value: string): void {
  const proto = input instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype
  Object.getOwnPropertyDescriptor(proto, 'value')!.set!.call(input, value)
  input.dispatchEvent(new Event('input', { bubbles: true }))
}

async function click(sel: string): Promise<void> {
  const el = q(sel)
  expect(el, `元素 ${sel} 应存在`).toBeTruthy()
  ;(el as HTMLElement).click()
  await flush()
}

async function clickButtonByText(substr: string): Promise<void> {
  const btn = qa('button').find((b) => b.textContent?.includes(substr))
  expect(btn, `应有包含「${substr}」的按钮`).toBeTruthy()
  ;(btn as HTMLButtonElement).click()
  await flush()
}

async function clickMessageBoxButton(btnText: string): Promise<void> {
  await flush()
  const boxes = document.body.querySelectorAll('.el-message-box')
  const box = boxes[boxes.length - 1]
  expect(box, 'MessageBox 应已弹出').toBeTruthy()
  const btn = [...box.querySelectorAll('.el-message-box__btns button')].find(
    (b) => b.textContent?.trim() === btnText,
  )
  expect(btn, `MessageBox 应有「${btnText}」按钮`).toBeTruthy()
  ;(btn as HTMLButtonElement).click()
  await flush()
}

function lastMessage(): string {
  const msgs = document.body.querySelectorAll('.el-message')
  return msgs[msgs.length - 1]?.textContent ?? ''
}

async function waitForMessage(substr: string): Promise<string> {
  for (let i = 0; i < 160; i++) {
    const texts = qa('.el-message').map((m) => m.textContent ?? '')
    if (texts.some((t) => t.includes(substr))) return texts.join('|')
    await flush()
  }
  // 末轮 flush 期间消息可能刚好落地：抛出前再查一次，避免边界竞态误报
  const finalTexts = qa('.el-message').map((m) => m.textContent ?? '')
  if (finalTexts.some((t) => t.includes(substr))) return finalTexts.join('|')
  throw new Error(`等待消息「${substr}」超时；现有消息：${lastMessage()}`)
}

/** 视图 setupState（dev 模式 <script setup> 全量绑定暴露；沿用 channelApprovalsFilter 口径） */
function setup(): Record<string, any> {
  return (app as any)._instance.setupState as Record<string, any>
}

/** el-select 选项点选：jsdom 下 popper 不可见但选项常驻 DOM，经 aria-controls 定位列表直接点选 */
async function selectOption(selectTestId: string, labelSubstr: string): Promise<void> {
  const el = q(`[data-test="${selectTestId}"]`)
  expect(el, `select ${selectTestId} 应存在`).toBeTruthy()
  const input = el instanceof HTMLInputElement ? el : el!.querySelector('input')
  expect(input, 'select 内应有 input').toBeTruthy()
  const listId = input!.getAttribute('aria-controls')
  const list = listId ? document.getElementById(listId) : null
  expect(list, 'select 应有 aria-controls 选项列表').toBeTruthy()
  const opt = [...list!.querySelectorAll('li')].find((li) => li.textContent?.includes(labelSubstr))
  expect(opt, `应有包含「${labelSubstr}」的选项`).toBeTruthy()
  ;(opt as HTMLElement).click()
  await flush()
}

function selectOptionTexts(selectTestId: string): string[] {
  const el = q(`[data-test="${selectTestId}"]`)
  const input = el instanceof HTMLInputElement ? el : el?.querySelector('input')
  const listId = input?.getAttribute('aria-controls')
  const list = listId ? document.getElementById(listId) : null
  return [...(list?.querySelectorAll('li') ?? [])].map((li) => li.textContent ?? '')
}

// --- 视图挂载（真实 SFC × Element Plus × 真实路由 × 真实登录 × 真实 MSW） ------

async function mountSkillDetail(skillId: string, username = 'admin'): Promise<void> {
  const pinia = createPinia()
  setActivePinia(pinia)
  await useAuthStore().login(username, DEMO_PASSWORD)
  router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/skills', name: 'skills', component: { render: () => null } },
      { path: '/skills/:id', name: 'skill-detail', component: { render: () => null } },
    ],
  })
  await router.push(`/skills/${skillId}`)
  await router.isReady()
  host = document.createElement('div')
  document.body.appendChild(host)
  app = createApp(SkillDetailView)
  app.use(pinia)
  app.use(router)
  app.use(ElementPlus, { locale: zhCn })
  for (const [name, component] of Object.entries(ElementPlusIconsVue)) app.component(name, component)
  app.mount(host)
  await flush()
}

async function mountProfileEditor(username = 'admin'): Promise<void> {
  const pinia = createPinia()
  setActivePinia(pinia)
  await useAuthStore().login(username, DEMO_PASSWORD)
  router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/profiles', name: 'profiles', component: { render: () => null } },
      { path: '/skills/:id', name: 'skill-detail', component: { render: () => null } },
    ],
  })
  await router.push('/profiles')
  await router.isReady()
  host = document.createElement('div')
  document.body.appendChild(host)
  app = createApp(ProfileEditorView)
  app.use(pinia)
  app.use(router)
  app.use(ElementPlus, { locale: zhCn })
  for (const [name, component] of Object.entries(ElementPlusIconsVue)) app.component(name, component)
  app.mount(host)
  await flush()
  setup().selectedProfileId = 'prof-finance'
  await flush()
}

async function mountRuntimeDetail(runtimeId: string, username = 'admin'): Promise<void> {
  const pinia = createPinia()
  setActivePinia(pinia)
  await useAuthStore().login(username, DEMO_PASSWORD)
  router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/runtimes', name: 'runtimes', component: { render: () => null } },
      { path: '/runtimes/:id', name: 'runtime-detail', component: { render: () => null } },
      { path: '/login', name: 'login', component: { render: () => null } },
    ],
  })
  await router.push(`/runtimes/${runtimeId}`)
  await router.isReady()
  host = document.createElement('div')
  document.body.appendChild(host)
  app = createApp(RuntimeDetailView)
  app.use(pinia)
  app.use(router)
  app.use(ElementPlus, { locale: zhCn })
  for (const [name, component] of Object.entries(ElementPlusIconsVue)) app.component(name, component)
  app.mount(host)
  await flush()
}

async function clickConfigTab(): Promise<void> {
  const tab = qa('.el-tabs__item').find((t) => t.textContent?.trim() === '配置')
  expect(tab, '应有「配置」页签').toBeTruthy()
  ;(tab as HTMLElement).click()
  await flush()
}

beforeAll(async () => {
  await initDb()
  server.listen({ onUnhandledRequest: 'error' })
})
afterAll(() => server.close())
beforeEach(async () => {
  server.resetHandlers()
  resetSkillDb()
  await initSkillDb()
  resetRuntimeTags()
})
afterEach(() => {
  app?.unmount()
  app = null
  host?.remove()
  document.body.innerHTML = ''
  vi.restoreAllMocks()
})

// ============================================================================
// A. P2-1 SkillDetailView：body 剥离 fail-closed + 下拉切换预填
// ============================================================================

/**
 * MSW override 镜像真实后端剥离：SkillFileOut 未声明 body → response_model 丢弃
 * files[].body（probe 实证 HTTP 200 但 body 键缺失）。include_body=false 本就不带 body；
 * include_body=true 时按 onlyVersion 选择性剥离（缺省全部剥离）。
 */
function useStrippedBodyVersions(opts: { onlyVersion?: number } = {}): void {
  server.use(
    http.get(`${API}/skills/:skillId/versions`, ({ request, params }) => {
      const url = new URL(request.url)
      const includeBody = url.searchParams.get('include_body') === 'true'
      const items = skillVersions
        .filter((v) => v.skill_id === params.skillId)
        .sort((a, b) => b.version - a.version)
        .map((v) => {
          const strip = !includeBody || opts.onlyVersion == null || v.version === opts.onlyVersion
          // 逐字镜像 versionPayload（含 manifest_sha256/file_count 等模板消费字段），仅剥离 body
          return {
            id: v.id, skill_id: v.skill_id, version: v.version, status: v.status,
            entry_rel_path: v.entry_rel_path, manifest_sha256: v.manifest_sha256,
            file_count: v.file_count, total_bytes: v.total_bytes, changelog: v.changelog,
            based_on_version: v.based_on_version, created_by: v.created_by, created_at: v.created_at,
            published_at: v.published_at,
            published_by: v.status === 'published' ? v.published_by : null,
            revoked_at: v.revoked_at,
            files: [...v.files].sort((a, b) => a.rel_path.localeCompare(b.rel_path)).map((f) => strip
              ? { rel_path: f.rel_path, sha256: f.sha256, size_bytes: f.size_bytes, content_kind: f.content_kind }
              : { rel_path: f.rel_path, sha256: f.sha256, size_bytes: f.size_bytes, content_kind: f.content_kind, body: f.body }),
          }
        })
      return HttpResponse.json({ items, total: items.length, page: 1, page_size: 100, request_id: 'fix-j-strip-body' })
    }),
  )
}

async function openCreateVersionDialog(): Promise<void> {
  await click('[data-test="create-version-btn"]')
  await waitFor(() => q('[data-test="create-version-dialog"]') !== null, '新建草稿对话框打开')
}

describe('A. P2-1 body 剥离 fail-closed（镜像真实后端 SkillFileOut 无 body）', () => {
  it('A1 正文面板：有文件但 body 全缺失 → 显式告警，不静默渲染空正文', async () => {
    useStrippedBodyVersions()
    await mountSkillDetail('skill-invoice')
    await waitFor(() => q('[data-test="version-no-skv-invoice-2"]') !== null, '版本表渲染')
    await waitFor(() => q('[data-test="content-body-error"]') !== null, '正文 fail-closed 告警出现')
    expect(text('[data-test="content-body-error"]')).toContain('服务端未返回文件内容')
    expect(text('[data-test="content-body-error"]')).toContain('include_body 未生效')
    // 原缺陷行为：静默渲染空 SKILL.md 预览 —— 修复后不得出现
    expect(q('[data-test="skill-md-preview"]'), 'body 缺失时不得渲染空正文预览').toBeNull()
  })

  it('A2 新建草稿：预填失败显式告警 + 手动粘贴兜底可创建草稿', async () => {
    useStrippedBodyVersions()
    await mountSkillDetail('skill-invoice')
    await waitFor(() => q('[data-test="create-version-btn"]') !== null, '详情页就绪')
    await openCreateVersionDialog()
    await waitFor(() => q('[data-test="cv-prefill-error"]') !== null, '预填失败告警出现')
    expect(text('[data-test="cv-prefill-error"]')).toContain('无法预填 v2 的正文')
    expect(text('[data-test="cv-prefill-error"]')).toContain('服务端未返回文件内容')
    const md = q('[data-test="cv-skill-md"]') as HTMLTextAreaElement
    expect(md.value, '预填失败时正文为空（不静默假预填）').toBe('')
    expect((q('[data-test="cv-submit"]') as HTMLButtonElement).disabled, '空正文禁止提交').toBe(true)
    // 手动粘贴兜底：输入后可提交，服务端真实创建 v3
    setInputValue(md, '# invoice-lookup\n\n手动粘贴兜底内容（body 剥离场景）。')
    await flush()
    await click('[data-test="cv-submit"]')
    await waitForMessage('草稿 v3 已创建')
    // 回读前移除剥离 override：真实 handler 返回 body，验证手动兜底内容真实落库
    server.resetHandlers()
    const page = await skillsApi.listVersions('skill-invoice', { include_body: true, page_size: 100 })
    const v3 = page.items.find((v) => v.version === 3)
    expect(v3, '手动兜底应真实创建 v3').toBeTruthy()
    expect((v3!.files ?? []).find((f) => f.rel_path === 'SKILL.md')?.body).toContain('手动粘贴兜底内容')
  })

  it('A3 附属脚本大小列：body 缺失显示「未返回」（不再对 undefined 取 length）', async () => {
    useStrippedBodyVersions()
    await mountSkillDetail('skill-triage')
    await waitFor(() => q('[data-test="create-version-btn"]') !== null, '详情页就绪')
    await openCreateVersionDialog()
    await waitFor(() => q('[data-test="cv-prefill-error"]') !== null, '预填失败告警出现')
    const filesText = text('[data-test="cv-files-table"]')
    expect(filesText).toContain('scripts/triage.py')
    expect(filesText).toContain('未返回')
  })
})

describe('A4-A6. P2-1 「基于版本」下拉切换触发重预填', () => {
  it('A4 正常链路：打开对话框预填选中 v2，切换 v1 立即重预填（原缺陷：切换不生效）', async () => {
    await mountSkillDetail('skill-invoice')
    await waitFor(() => q('[data-test="create-version-btn"]') !== null, '详情页就绪')
    await openCreateVersionDialog()
    const md = q('[data-test="cv-skill-md"]') as HTMLTextAreaElement
    await waitFor(() => md.value.includes('批量查询（v2 新增）'), '打开时预填当前选中 v2 正文')
    await selectOption('cv-based-on', 'v1（')
    await waitFor(() => md.value.includes('发票查询技能') && !md.value.includes('批量查询（v2 新增）'), '切换 v1 后重预填 v1 正文')
    expect(q('[data-test="cv-prefill-error"]'), '正常链路无预填告警').toBeNull()
  })

  it('A5 剥离态：切换 v1 仍 fail-closed（两个版本都无 body）', async () => {
    useStrippedBodyVersions()
    await mountSkillDetail('skill-invoice')
    await waitFor(() => q('[data-test="create-version-btn"]') !== null, '详情页就绪')
    await openCreateVersionDialog()
    await waitFor(() => q('[data-test="cv-prefill-error"]') !== null, 'v2 预填失败告警')
    await selectOption('cv-based-on', 'v1（')
    await waitFor(() => text('[data-test="cv-prefill-error"]').includes('无法预填 v1 的正文'), '切换 v1 后告警更新为 v1')
    expect((q('[data-test="cv-skill-md"]') as HTMLTextAreaElement).value).toBe('')
  })

  it('A6 部分恢复：仅 v2 被剥离时，切换 v1 恢复预填且告警自动消失（后端修复后检测自动失效）', async () => {
    useStrippedBodyVersions({ onlyVersion: 2 })
    await mountSkillDetail('skill-invoice')
    await waitFor(() => q('[data-test="create-version-btn"]') !== null, '详情页就绪')
    await openCreateVersionDialog()
    await waitFor(() => q('[data-test="cv-prefill-error"]') !== null, 'v2 预填失败告警')
    await selectOption('cv-based-on', 'v1（')
    const md = q('[data-test="cv-skill-md"]') as HTMLTextAreaElement
    await waitFor(() => md.value.includes('发票查询技能'), '切换 v1 后恢复预填')
    expect(q('[data-test="cv-prefill-error"]'), 'body 恢复后告警自动消失').toBeNull()
  })

  it('A7 [MINOR-2] 含脚本技能剥离态：空 body 脚本行提交前拦截，补全后创建草稿不丢脚本', async () => {
    useStrippedBodyVersions()
    await mountSkillDetail('skill-triage')
    await waitFor(() => q('[data-test="create-version-btn"]') !== null, '详情页就绪')
    await openCreateVersionDialog()
    await waitFor(() => q('[data-test="cv-prefill-error"]') !== null, '预填失败告警出现')
    expect(setup().cvFiles.map((f: { rel_path: string }) => f.rel_path)).toEqual(['scripts/triage.py'])
    // 手动粘贴 SKILL.md 兜底后，脚本行 body 仍为空 → 必须拦截提交并显式提示
    // （原缺陷：只校验 SKILL.md 非空即放行，空 body 脚本提交被服务端 400 / 静默丢弃）
    setInputValue(q('[data-test="cv-skill-md"]') as HTMLTextAreaElement, '# ticket-triage\n\n手动补全的正文。')
    await flush()
    expect((q('[data-test="cv-submit"]') as HTMLButtonElement).disabled, '空 body 脚本行禁止提交').toBe(true)
    expect(text('[data-test="cv-files-body-error"]')).toContain('scripts/triage.py')
    expect(text('[data-test="cv-files-body-error"]')).toContain('补全')
    // 经文件编辑器补全脚本 → 提交放行，创建 v2 且脚本真实落库（不静默丢弃）
    await click('[data-test="cv-file-edit-0"]')
    await waitFor(() => q('[data-test="file-editor-dialog"]') !== null, '文件编辑器打开')
    setInputValue(q('[data-test="fe-body"]') as HTMLTextAreaElement, '#!/usr/bin/env python3\nprint("manual-triage")\n')
    await click('[data-test="fe-submit"]')
    await waitFor(() => (setup().cvFiles[0].body as string).includes('manual-triage'), '脚本正文补全')
    expect(q('[data-test="cv-files-body-error"]'), '补全后提示消失').toBeNull()
    expect((q('[data-test="cv-submit"]') as HTMLButtonElement).disabled).toBe(false)
    await click('[data-test="cv-submit"]')
    await waitForMessage('草稿 v2 已创建')
    // 回读前移除剥离 override：验证脚本内容真实落库
    server.resetHandlers()
    const page = await skillsApi.listVersions('skill-triage', { include_body: true, page_size: 100 })
    const v2 = page.items.find((v) => v.version === 2)
    expect(v2, '应真实创建 v2').toBeTruthy()
    expect((v2!.files ?? []).map((f) => f.rel_path).sort()).toEqual(['SKILL.md', 'scripts/triage.py'])
    expect((v2!.files ?? []).find((f) => f.rel_path === 'scripts/triage.py')?.body).toContain('manual-triage')
  })
})

// ============================================================================
// B. P3-1 ProfileEditorView：PUT 响应回填 + 序列守卫 + toast 计数
// ============================================================================

/** 切到「Skill（绑定技能）」页签并等待 prof-finance 的挂载行渲染 */
async function openSkillTab(): Promise<void> {
  const radio = qa('.el-radio-button').find((el) => el.textContent?.includes('Skill（绑定技能）'))
  expect(radio, '应有「Skill（绑定技能）」页签').toBeTruthy()
  ;(radio as HTMLElement).click()
  await waitFor(() => q('[data-test="mount-detail-skill-invoice"]') !== null, '挂载行 invoice 渲染')
}

async function mountTriageViaDialog(): Promise<void> {
  await clickButtonByText('挂载技能')
  await waitFor(() => q('[data-test="mount-dialog"]') !== null, '挂载对话框打开')
  const label = qa('.el-checkbox').find((el) => el.textContent?.includes('工单分诊技能'))
  expect(label, '候选应有「工单分诊技能」').toBeTruthy()
  const box = label!.querySelector('input') as HTMLInputElement
  box.click()
  await flush()
  await clickButtonByText('挂载（1）')
}

/** 旧快照（1 行 invoice）——镜像 mountOut 形状，模拟线上 GET 读到的过期缓存 */
function staleInvoiceSnapshot(): Record<string, unknown> {
  return {
    profile_id: 'prof-finance', profile_slug: 'finance-assistant', resolvable: true,
    skills: [{
      binding_id: 'skb-fin-invoice', skill_id: 'skill-invoice', slug: 'invoice-lookup',
      name: 'invoice-lookup', display_name: '发票查询技能', description: '', risk_level: 'read_only',
      skill_status: 'active', version_mode: 'latest', pinned_version: null, pinned_version_id: null,
      sort_order: 10, enabled: true, resolved_version: 1, resolved_version_id: 'skv-invoice-1',
      resolvable: true, resolution_error: null,
    }],
  }
}

describe('B. P3-1 挂载 PUT 响应回填 + 序列守卫', () => {
  it('B1 GET 延迟时 PUT 响应即时回填 2 行 + toast 区分新增/总数 + 服务端回读一致', async () => {
    // 首次 GET 正常（初始 1 行）；此后 GET 一律延迟 400ms —— PUT 后的背景刷新必然晚于断言
    let getN = 0
    server.use(
      http.get(`${API}/profiles/:profileId/skills`, async () => {
        getN += 1
        if (getN > 1) await delay(400)
        // 返回 undefined → 落回真实 handler（数据权威）
      }),
    )
    await mountProfileEditor()
    await openSkillTab()
    await mountTriageViaDialog()
    // PUT 响应（ProfileSkillsWriteOut.skills）直接回填：GET 尚在途，2 行必须已可见
    await waitFor(() => q('[data-test="mount-detail-skill-triage"]') !== null, 'PUT 响应即时回填 triage 行')
    expect(q('[data-test="mount-detail-skill-invoice"]'), '原 invoice 行保留').toBeTruthy()
    expect(lastMessage()).toContain('已挂载 1 个技能（当前共 2 个')
    // 延迟 GET 落地后仍为 2 行（服务端已提交，回读一致）
    await sleep(500)
    await flush()
    expect(q('[data-test="mount-detail-skill-triage"]'), 'GET 刷新后 triage 行仍在').toBeTruthy()
    const readback = await profileSkillsApi.list('prof-finance')
    expect((readback.skills ?? []).map((m) => m.skill_id).sort()).toEqual(['skill-invoice', 'skill-triage'])
  })

  it('B2 在途旧 GET 延迟返回旧快照 → 序列守卫丢弃，列表不被打回 1 行', async () => {
    await mountProfileEditor()
    await openSkillTab() // GET#1 正常：1 行 invoice
    // 下一次 GET（loadMounts 手动触发）延迟 600ms 返回旧快照；再之后的 GET 落回真实 handler
    let overrideN = 0
    server.use(
      http.get(`${API}/profiles/:profileId/skills`, async () => {
        overrideN += 1
        if (overrideN === 1) {
          await delay(600)
          return HttpResponse.json({ data: staleInvoiceSnapshot(), request_id: 'stale-snapshot' })
        }
      }),
    )
    // 在途旧 GET（seq=N）尚未返回时执行挂载 PUT：回填 2 行 + seq 前进 + 背景 GET（seq=N+1）
    void setup().loadMounts()
    await mountTriageViaDialog()
    await waitFor(() => q('[data-test="mount-detail-skill-triage"]') !== null, 'PUT 回填 2 行')
    expect(lastMessage()).toContain('已挂载 1 个技能（当前共 2 个')
    // 旧快照 GET 在 PUT 之后才落地 —— 无守卫时会被打回 1 行；修复后必须丢弃
    await sleep(750)
    await flush()
    expect(q('[data-test="mount-detail-skill-triage"]'), '旧快照被丢弃，triage 行仍在').toBeTruthy()
    expect(q('[data-test="mount-detail-skill-invoice"]'), 'invoice 行仍在').toBeTruthy()
    expect(qa('[data-test^="mount-detail-"]').length, '列表保持 2 行').toBe(2)
    // [MINOR-1] 被丢弃的前台 GET 落地后加载态必须收敛：后台刷新接管 seq 时，原 finally 的
    // `seq === mountsSeq` 条件使被丢弃请求永不清零 loading → 数据已回填仍被 PageState 永久遮罩。
    expect(setup().mountsLoading, '前台 GET 被丢弃后加载态必须收敛（不得永久 loading）').toBe(false)
    expect(setup().mountsError).toBeNull()
  })
})

// ============================================================================
// C. P3-2 ProfileEditorView：发布防重入 + 响应即时回填
// ============================================================================

const PUBLISH_PATH = `${API}/profiles/:id/artifacts/:artifactId\\:publish`

describe('C. P3-2 制品发布 publishingArtifactId 防重入', () => {
  it('C1 取消确认：不发请求、发布状态不泄漏（按钮按文本定位，基线亦存在）', async () => {
    let publishN = 0
    server.use(http.post(PUBLISH_PATH, () => { publishN += 1 }))
    await mountProfileEditor()
    // [MINOR-6] 用基线也存在的按钮文本定位（原 data-test 属性基线不存在 → 红信号是「元素缺失」而非行为）
    await waitFor(() => qa('button').some((b) => b.textContent?.includes('发布此版本')), '草稿 v2 的 toolbar 发布按钮可见')
    await clickButtonByText('发布此版本')
    await clickMessageBoxButton('取消')
    expect(publishN, '取消后不得发出发布请求').toBe(0)
    expect(setup().publishingArtifactId, '取消后 publishingArtifactId 复位（基线无此守卫状态 → undefined）').toBeNull()
    const btn = qa('button').find((b) => b.textContent?.includes('发布此版本')) as HTMLButtonElement
    expect(btn.disabled, '取消后按钮恢复可用').toBe(false)
  })

  it('C3 [MINOR-5] 确认前双击：守卫先于确认置位，不得堆叠两个确认框', async () => {
    let publishN = 0
    server.use(http.post(PUBLISH_PATH, () => { publishN += 1 }))
    await mountProfileEditor()
    await waitFor(() => qa('button').some((b) => b.textContent?.includes('发布此版本')), 'toolbar 发布按钮可见')
    const draft = (setup().allArtifacts as ProfileArtifact[]).find((a) => a.id === 'art-fin-soul-2')!
    await clickButtonByText('发布此版本') // 第一击：确认框弹出（此时请求尚未发出）
    await waitFor(() => document.body.querySelectorAll('.el-message-box').length === 1, '首个确认框弹出')
    // 第二击（确认前竞态重入）：守卫必须已置位 → 忽略，不得新增确认框
    // （原缺陷：守卫置位在 confirm 之后，确认悬停窗口内重入会堆叠第二个确认框 → 两次发布）
    void setup().publishArtifact(draft)
    await flush()
    expect(document.body.querySelectorAll('.el-message-box').length, '确认前重入不得堆叠第二个确认框').toBe(1)
    // 取消收尾（不消耗唯一草稿，C2 仍需发布它）：守卫复位、零请求
    await clickMessageBoxButton('取消')
    await flush()
    expect(publishN, '取消后不得发出发布请求').toBe(0)
    expect(setup().publishingArtifactId, '取消后守卫复位').toBeNull()
  })

  it('C2 在途连点两处入口 + 函数重入仅 1 个请求；响应即时回填（早于整表 GET）', async () => {
    let publishN = 0
    let artifactGetN = 0
    server.use(
      http.post(PUBLISH_PATH, async () => {
        publishN += 1
        await delay(300)
        // 返回 undefined → 落回真实 handler（真实发布语义）
      }),
      http.get(`${API}/profiles/:id/artifacts`, async () => {
        artifactGetN += 1
        if (artifactGetN > 1) await delay(600)
      }),
    )
    await mountProfileEditor()
    await waitFor(() => q('[data-test="publish-artifact-art-fin-soul-2"]') !== null, '草稿行发布按钮可见')
    await click('[data-test="publish-current-artifact"]')
    await clickMessageBoxButton('发布')
    // 发布在途：两处入口均禁用，函数入口忽略重入
    await waitFor(() => publishN === 1, '首个发布请求已发出')
    expect(setup().publishingArtifactId).toBe('art-fin-soul-2')
    expect((q('[data-test="publish-current-artifact"]') as HTMLButtonElement).disabled, 'toolbar 入口在途禁用').toBe(true)
    expect((q('[data-test="publish-artifact-art-fin-soul-2"]') as HTMLButtonElement).disabled, '表格行入口在途禁用').toBe(true)
    // 首个确认框关闭动画落地后再做重入断言（jsdom 下移除需若干 rAF，避免把残留框误判为新增）
    await waitFor(() => document.body.querySelectorAll('.el-message-box').length === 0, '首个确认框已关闭')
    ;(q('[data-test="publish-artifact-art-fin-soul-2"]') as HTMLButtonElement).click()
    await flush()
    const draft = (setup().allArtifacts as ProfileArtifact[]).find((a) => a.id === 'art-fin-soul-2')!
    await setup().publishArtifact(draft) // 直接函数重入（防御第二层）
    await flush()
    expect(publishN, '连点 + 函数重入不得产生第二个请求').toBe(1)
    // [MINOR-6] 显式断言：在途重入不得新增确认框（原仅靠 20s 超时隐式兜底，红信号弱）
    expect(document.body.querySelectorAll('.el-message-box').length, '在途重入不得新增确认框').toBe(0)
    // 响应落地：toast + 草稿发布按钮立即消失（此时整表 GET 仍延迟在途 → 证明是响应回填）
    await waitForMessage('v2 已发布')
    expect(q('[data-test="publish-artifact-art-fin-soul-2"]'), '发布响应即时回填：草稿行按钮立即消失').toBeNull()
    expect(setup().publishingArtifactId, '完成后复位').toBeNull()
    // 整表 GET 落地后与服务端一致
    await sleep(700)
    await flush()
    const readback = await profilesApi.artifacts('prof-finance', { latest_only: false })
    expect(readback.items.find((a) => a.id === 'art-fin-soul-2')?.status).toBe('published')
    expect(q('[data-test="publish-artifact-art-fin-soul-2"]'), '已发布行无发布按钮').toBeNull()
  })
})

// ============================================================================
// D. P3-3 RuntimeDetailView：配置应用面板（DryRun / Apply / 门禁 / 错误镜像）
// ============================================================================

describe('D. P3-3 配置应用面板', () => {
  it('D1 面板渲染：可应用版本下拉含 global/所属分组/本 Runtime 作用域的 published 版本', async () => {
    await mountRuntimeDetail('rt-fin-01')
    await clickConfigTab()
    await waitFor(() => q('[data-test="apply-version-select"]') !== null, '配置应用面板版本下拉渲染')
    expect(document.body.textContent ?? '').toContain('配置应用')
    const options = selectOptionTexts('apply-version-select')
    // [MAJOR-1] 镜像后端 _template_applies：global×2 + 财务组 published×2 + rt-fin01×1 = 5
    // （原期望 3 是把「漏 runtime_group」的收窄写成了期望值）
    expect(options.length, 'global×2 + 财务组 published×2 + rt-fin01×1 = 5 个可应用版本').toBe(5)
    expect(options.join('|')).toContain('v1 · 初始公司默认配置')
    expect(options.join('|')).toContain('v2 · 超时 60s→180s（热加载）')
    expect(options.join('|')).toContain('v1 · rt-fin-01 低温度覆盖')
    expect(options.join('|')).toContain('v1 · 财务组初始模板')
    expect(options.join('|')).toContain('v2 · 超时 120s→90s（热加载）')
    // 分组隔离：非成员组（客服组/研发组）与 draft/validated 版本不得出现在下拉
    expect(options.join('|')).not.toContain('客服组')
    expect(options.join('|')).not.toContain('研发组')
    expect(options.join('|')).not.toContain('切换 Provider') // cv-fin-v3 validated
    expect(options.join('|')).not.toContain('输出上限') // cv-fin-v4 draft
    expect(setup().applyVersionId, '默认选中首个可应用版本').toBeTruthy()
    expect(q('[data-test="apply-dry-run"]'), 'DryRun 入口存在').toBeTruthy()
    expect(q('[data-test="apply-confirm"]'), '应用入口存在').toBeTruthy()
  })

  it('D2 DryRun：200 accepted=false 无副作用；preview sha256 为 64 位 hex（非 Promise 序列化 {}）', async () => {
    await mountRuntimeDetail('rt-fin-01')
    await clickConfigTab()
    await waitFor(() => q('[data-test="apply-dry-run"]') !== null, 'DryRun 按钮就绪')
    // 默认选中 created_at 最新的可应用版本（cv-global-v2）——以 setupState 为权威，不硬编码
    const versionId = setup().applyVersionId as string
    const target = configVersions.find((v) => v.id === versionId)!
    expect(target.status).toBe('published')
    await click('[data-test="apply-dry-run"]')
    await waitFor(() => q('[data-test="apply-preview-result"]') !== null, 'DryRun 结果告警渲染')
    expect(text('[data-test="apply-preview-result"]')).toContain('DryRun 结果：变更分类')
    expect(text('[data-test="apply-preview-result"]')).toContain(`目标 v${target.version_no}`)
    const payloadText = text('[data-test="apply-preview-payload"]')
    const payload = JSON.parse(payloadText) as Record<string, unknown>
    expect(payload.dry_run).toBe(true)
    expect(String(payload.target_sha256), 'target_sha256 必须为 64 位 hex 字符串').toMatch(/^[0-9a-f]{64}$/)
    expect(String(payload.current_sha256), 'current_sha256 必须为 64 位 hex 字符串').toMatch(/^[0-9a-f]{64}$/)
    expect(Array.isArray(payload.reasons)).toBe(true)
    // wire 层同源断言：target=版本 body_sha256；current=三级继承有效配置 canonical sha256
    const res = await configApi.apply('rt-fin-01', {
      config_version_id: versionId, deployment_strategy: 'rolling', dry_run: true,
    })
    expect(res.accepted, 'dry_run 不得受理').toBe(false)
    expect(res.operation_id, 'dry_run 不创建操作').toBeNull()
    expect(res.dry_run!.target_sha256).toBe(target.body_sha256)
    const expectedCurrent = await sha256Hex(canonicalJsonString(buildEffective('rt-fin-01').body))
    expect(res.dry_run!.current_sha256).toBe(expectedCurrent)
    // 无副作用：desired/applied 均不变
    const rt = await runtimesApi.get('rt-fin-01')
    expect(rt.desired_version_id).toBe('cv-fin-v2')
    expect(rt.applied_version_id).toBe('cv-fin-v2')
  })

  it('D3 Apply：二次确认 → 202 受理 toast + desired 回填 + config_apply 操作创建', async () => {
    await mountRuntimeDetail('rt-fin-01')
    await clickConfigTab()
    await waitFor(() => q('[data-test="apply-confirm"]') !== null, '应用按钮就绪')
    const versionId = setup().applyVersionId as string
    expect(versionId).toBeTruthy()
    await click('[data-test="apply-confirm"]')
    await clickMessageBoxButton('应用')
    await waitForMessage('配置应用已受理（操作')
    expect(q('[data-test="apply-preview-result"]'), '受理后清空 DryRun 预览').toBeNull()
    await waitFor(() => setup().runtime?.desired_version_id === versionId, 'desired_version_id 回填为所选版本')
    const op = operations.find(
      (o) => o.operation_type === 'config_apply'
        && (o.params as Record<string, unknown>)?.config_version_id === versionId,
    )
    expect(op, '应创建 config_apply 操作').toBeTruthy()
    expect(op!.runtime_id).toBe('rt-fin-01')
  })

  it('D4 viewer 无 configs:publish：面板门禁提示，无 DryRun/Apply 入口', async () => {
    await mountRuntimeDetail('rt-fin-01', 'viewer')
    await clickConfigTab()
    await waitFor(() => (document.body.textContent ?? '').includes('当前角色无 configs:publish 权限'), '门禁提示渲染')
    expect(q('[data-test="apply-dry-run"]'), 'viewer 无 DryRun 入口').toBeNull()
    expect(q('[data-test="apply-confirm"]'), 'viewer 无 Apply 入口').toBeNull()
    expect(q('[data-test="apply-version-select"]'), 'viewer 无版本选择').toBeNull()
  })

  it('D6 [MAJOR-1] runtime_group 模板可应用：财务组 v1 经面板 DryRun+Apply 全链路（策略透传/切换清预览）', async () => {
    const applyBodies: Array<Record<string, unknown>> = []
    server.use(
      http.post(`${API}/runtimes/:id/config\\:apply`, async ({ request }) => {
        // clone 后读取：passthrough 的真实 handler 仍需读原始 body（直接读会 Body already read）
        applyBodies.push(await request.clone().json() as Record<string, unknown>)
        // 返回 undefined → 落回真实 handler（真实 apply 语义）
      }),
    )
    await mountRuntimeDetail('rt-fin-01')
    await clickConfigTab()
    await waitFor(() => q('[data-test="apply-version-select"]') !== null, '版本下拉渲染')
    // 组作用域版本必须可选（原缺陷：下拉只有 global/runtime，财务组版本根本不可见）
    await selectOption('apply-version-select', '财务组初始模板')
    expect(setup().applyVersionId).toBe('cv-fin-v1')
    // [MINOR-3] 策略选择：切到 immediate 并断言随 DryRun 请求透传（原硬编码 rolling）
    const immediate = qa('.el-radio-button').find((el) => el.textContent?.includes('立即'))
    expect(immediate, '应有「立即（immediate）」策略选项').toBeTruthy()
    ;(immediate as HTMLElement).click()
    await flush()
    expect(setup().applyStrategy).toBe('immediate')
    await click('[data-test="apply-dry-run"]')
    await waitFor(() => q('[data-test="apply-preview-result"]') !== null, 'DryRun 预览渲染')
    expect(text('[data-test="apply-preview-result"]')).toContain('目标 v1')
    expect(applyBodies[0]).toMatchObject({ config_version_id: 'cv-fin-v1', deployment_strategy: 'immediate', dry_run: true })
    // [MINOR-4] 切换版本必须清空旧预览（不得残留上一版本的 DryRun 结论）
    await selectOption('apply-version-select', '初始公司默认配置')
    expect(q('[data-test="apply-preview-result"]'), '切换版本后旧预览必须清空').toBeNull()
    await selectOption('apply-version-select', '财务组初始模板')
    // Apply 全链路：202 受理 + desired 回填为组版本 + 操作参数带策略
    await click('[data-test="apply-confirm"]')
    await clickMessageBoxButton('应用')
    await waitForMessage('配置应用已受理（操作')
    await waitFor(() => setup().runtime?.desired_version_id === 'cv-fin-v1', 'desired 回填为财务组 v1')
    const applyBody = applyBodies.find((b) => b.dry_run === false)!
    expect(applyBody).toMatchObject({ config_version_id: 'cv-fin-v1', deployment_strategy: 'immediate' })
    const op = operations.find(
      (o) => o.operation_type === 'config_apply'
        && (o.params as Record<string, unknown>)?.config_version_id === 'cv-fin-v1',
    )
    expect(op, '应创建组版本 config_apply 操作').toBeTruthy()
    expect((op!.params as Record<string, unknown>).deployment_strategy).toBe('immediate')
  })

  it('D7 [MAJOR-1] 分组隔离：非成员组版本不得出现（rt-sup-01 仅 global+客服组）', async () => {
    await mountRuntimeDetail('rt-sup-01')
    await clickConfigTab()
    await waitFor(() => q('[data-test="apply-version-select"]') !== null, '版本下拉渲染')
    const options = selectOptionTexts('apply-version-select')
    expect(options.length, 'global×2 + 客服组×1 = 3 个可应用版本').toBe(3)
    expect(options.join('|')).toContain('v1 · 客服组初始模板')
    expect(options.join('|')).not.toContain('财务组')
    expect(options.join('|')).not.toContain('研发组')
    expect(options.join('|')).not.toContain('rt-fin-01')
  })
})

describe('D5. P3-3 MSW apply 错误码逐字镜像后端（config_m2.py apply_config）', () => {
  async function loginAdmin(): Promise<void> {
    const pinia = createPinia()
    setActivePinia(pinia)
    await useAuthStore().login('admin', DEMO_PASSWORD)
  }

  async function expectApiError(
    p: Promise<unknown>, status: number, code: string, msgSubstr: string,
  ): Promise<void> {
    let caught: unknown = null
    try { await p } catch (e) { caught = e }
    expect(caught, `应抛出 ApiError（${code}）`).toBeInstanceOf(ApiError)
    const err = caught as ApiError
    expect(err.status).toBe(status)
    expect(err.code).toBe(code)
    expect(err.message).toContain(msgSubstr)
  }

  it('版本不存在 → 404 VERSION_NOT_FOUND「配置版本不存在」', async () => {
    await loginAdmin()
    await expectApiError(
      configApi.apply('rt-fin-01', { config_version_id: 'cv-nonexistent', deployment_strategy: 'rolling', dry_run: true }),
      404, 'VERSION_NOT_FOUND', '配置版本不存在',
    )
  })

  it('作用域不符 → 409 VERSION_NOT_APPLICABLE「该版本不属于此 Runtime 的配置范围」', async () => {
    await loginAdmin()
    await expectApiError(
      configApi.apply('rt-fin-01', { config_version_id: 'cv-sup-v1', deployment_strategy: 'rolling', dry_run: true }),
      409, 'VERSION_NOT_APPLICABLE', '该版本不属于此 Runtime 的配置范围',
    )
  })

  it('validated 未发布 → 409 VERSION_NOT_PUBLISHED「只能应用已发布版本」（dry_run 同口径）', async () => {
    await loginAdmin()
    await expectApiError(
      configApi.apply('rt-fin-01', { config_version_id: 'cv-fin-v3', deployment_strategy: 'rolling', dry_run: false }),
      409, 'VERSION_NOT_PUBLISHED', '只能应用已发布版本',
    )
    await expectApiError(
      configApi.apply('rt-fin-01', { config_version_id: 'cv-fin-v3', deployment_strategy: 'rolling', dry_run: true }),
      409, 'VERSION_NOT_PUBLISHED', '只能应用已发布版本',
    )
  })

  it('if_applied_version 不匹配 → 409 CONFIG_CONFLICT（文案含当前/请求 version_no）', async () => {
    await loginAdmin()
    const rt2 = runtimes.find((r) => r.id === 'rt-fin-02')!
    const appliedNo = configVersions.find((v) => v.id === rt2.applied_version_id)?.version_no ?? null
    const wrong = (appliedNo ?? 0) + 999
    await expectApiError(
      configApi.apply('rt-fin-02', {
        config_version_id: 'cv-fin-v2', deployment_strategy: 'rolling', dry_run: true, if_applied_version: wrong,
      }),
      409, 'CONFIG_CONFLICT', `请求 if_applied_version=${wrong}`,
    )
  })
})