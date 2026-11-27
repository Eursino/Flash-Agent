// @vitest-environment jsdom
/**
 * [v1.1.1][FIX-FE2-FOLLOWUP] D5 复审遗留 4 MINOR 收口证伪回归（t_e3c11b57）。
 * 基线 = v1.1.1/fix-fe2 @ 7a64cea（FIX-FE2 已通过审查）；每条 MINOR 在基线红、修复绿：
 *
 * MINOR-1 超限粘贴仍为「计数器可见的静默截断」：
 *   pasteGuard 指令在 paste 事件比对 clipboardData 文本长度 > maxlength 时
 *   ElMessage.warning 显式「已截断」提示。覆盖 cv-changelog / 详情页元数据 description /
 *   SkillsView 创建与编辑 description（卡片三处）+ display_name（复审 MINOR-1 位置同列）；
 *   负向：未超限粘贴不提示。基线无指令 → 无 warning → 红。
 *
 * MINOR-2 「版本合计 2MB」守卫分支无用例：
 *   md 250KB + 8×240KB 脚本（每个 <256KB）→ cv-size-error 含「版本总体积」且 cv-submit 禁用。
 *   该分支基线已存在（本条为补测），红证据 = 变异「删掉第三分支 → 用例必红」。
 *
 * MINOR-3 大正文实时预览卡顿（预存在）：
 *   预览默认关闭（v-if 按需）+ 开启时 300ms 防抖 + 开启瞬间立即同步；
 *   cvTotalBytes 改 flush:'post' 汇总缓存后体积提示口径不变。基线无开关/防抖 → 红。
 *
 * MINOR-4 MSW 校验顺序与后端相反：
 *   changelog schema 校验上移至 entryErr（及 archived 等服务层守卫）之前。
 *   「SKILL.md 不合规 + changelog 超长」→ VALIDATION_ERROR（基线先抛 SKILL_ENTRY_INVALID → 红）；
 *   回归：仅 SKILL.md 不合规仍 SKILL_ENTRY_INVALID；archived + changelog 超长 → VALIDATION_ERROR。
 */
import { describe, it, expect, beforeAll, afterAll, beforeEach, afterEach, vi } from 'vitest'
import { createApp, nextTick, type App } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { createRouter, createMemoryHistory, type Router } from 'vue-router'
import ElementPlus from 'element-plus'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import * as ElementPlusIconsVue from '@element-plus/icons-vue'
import { setupServer } from 'msw/node'
import SkillDetailView from '@/views/SkillDetailView.vue'
import SkillsView from '@/views/SkillsView.vue'
import { skillsApi } from '@/api/modules/skills'
import { ApiError } from '@/api/client'
import { useAuthStore } from '@/stores/auth'
import { authHandlers } from '@/mocks/handlers/auth'
import { skillHandlers } from '@/mocks/handlers/skills'
import { initDb, DEMO_PASSWORD } from '@/mocks/db'
import { initSkillDb, resetSkillDb } from '@/mocks/skillDb'

vi.mock('@/views/LoginView.vue', () => ({ default: { render: () => null } }))

/** jsdom 无 ResizeObserver（el-table 依赖）——最小替身 */
class ResizeObserverStub {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}
vi.stubGlobal('ResizeObserver', ResizeObserverStub)

const server = setupServer(...authHandlers, ...skillHandlers)

beforeAll(async () => {
  await initDb()
  server.listen({ onUnhandledRequest: 'error' })
})
afterAll(() => server.close())

beforeEach(async () => {
  resetSkillDb()
  await initSkillDb()
})

let app: App<Element> | null = null
let host: HTMLDivElement
let router: Router

afterEach(() => {
  app?.unmount()
  app = null
  document.body.innerHTML = ''
})

async function flush(): Promise<void> {
  await nextTick()
  await new Promise((r) => setTimeout(r, 0))
  await nextTick()
  await new Promise((r) => setTimeout(r, 0))
}

function q(sel: string): HTMLElement | null {
  return host.querySelector(sel)
}
function text(sel: string): string {
  return q(sel)?.textContent?.trim() ?? ''
}
function setInputValue(input: HTMLInputElement | HTMLTextAreaElement, value: string): void {
  const proto = input instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype
  Object.getOwnPropertyDescriptor(proto, 'value')!.set!.call(input, value)
  input.dispatchEvent(new Event('input', { bubbles: true }))
}
function nativeInput(testId: string): HTMLInputElement | HTMLTextAreaElement {
  const el = q(`[data-test="${testId}"]`) as HTMLElement
  // el-input 的 data-test 透传到原生 input/textarea 本身（inheritAttrs:false 内层绑定）
  if (el instanceof HTMLInputElement || el instanceof HTMLTextAreaElement) return el
  return el.querySelector('input, textarea') as HTMLInputElement | HTMLTextAreaElement
}
async function click(sel: string): Promise<void> {
  const el = q(sel)
  if (!el) throw new Error(`missing ${sel}`)
  el.dispatchEvent(new MouseEvent('click', { bubbles: true }))
  await flush()
}
async function waitFor(cond: () => boolean, label: string, timeout = 8000): Promise<void> {
  const t0 = Date.now()
  while (!cond()) {
    if (Date.now() - t0 > timeout) throw new Error(`timeout waiting: ${label}`)
    await flush()
  }
}
function messageTexts(): string[] {
  return [...document.querySelectorAll('.el-message')].map((m) => m.textContent?.trim() ?? '')
}
function warningTexts(): string[] {
  return [...document.querySelectorAll('.el-message--warning')].map((m) => m.textContent?.trim() ?? '')
}

/**
 * 真实粘贴事件替身：jsdom 无 DataTransfer，按 ClipboardEvent 契约手工挂 clipboardData。
 * 事件自原生 input/textarea 冒泡，pasteGuard 在 el-input 根节点捕获阶段接收。
 */
function paste(input: HTMLInputElement | HTMLTextAreaElement, clipboardText: string): void {
  const ev = new Event('paste', { bubbles: true, cancelable: true })
  Object.defineProperty(ev, 'clipboardData', {
    value: { getData: (type: string) => (type === 'text' ? clipboardText : '') },
  })
  input.dispatchEvent(ev)
}

async function mountView(view: unknown, path: string): Promise<void> {
  // 先登录再挂载（skillDetailView.test.ts 同范式）：避免视图首载请求撞 401 的竞态
  const pinia = createPinia()
  setActivePinia(pinia)
  const auth = useAuthStore()
  await auth.login('admin', DEMO_PASSWORD)
  host = document.createElement('div')
  document.body.appendChild(host)
  router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/login', component: { render: () => null } },
      { path: '/skills', component: SkillsView as never },
      { path: '/skills/:id', component: view as never },
    ],
  })
  app = createApp(view as never)
  app.use(pinia)
  app.use(router)
  app.use(ElementPlus, { locale: zhCn })
  for (const [name, comp] of Object.entries(ElementPlusIconsVue)) app.component(name, comp as never)
  await router.push(path)
  await router.isReady()
  app.mount(host)
  await flush()
}

async function mountDetail(): Promise<void> {
  await mountView(SkillDetailView, '/skills/skill-invoice')
  await waitFor(() => q('[data-test="create-version-btn"]') !== null, '详情页就绪')
}

async function openCvDialog(): Promise<void> {
  await click('[data-test="create-version-btn"]')
  await waitFor(() => q('[data-test="create-version-dialog"]') !== null, '新建草稿对话框打开')
}

async function openDetailEdit(): Promise<void> {
  await click('[data-test="skill-edit-metadata-btn"]')
  await waitFor(() => q('[data-test="skill-edit-dialog"]') !== null, '元数据编辑对话框打开')
}

async function mountList(): Promise<void> {
  await mountView(SkillsView, '/skills')
  await waitFor(() => q('[data-test="skill-name-skill-invoice"]') !== null, '技能列表就绪')
}

/** 经文件编辑对话框添加一个附属脚本（真实 UI 路径）。
 *  el-dialog 关闭后 DOM 保留（v-show），以「文件行出现在草稿表格」为保存成功判据。 */
async function addScript(relPath: string, body: string): Promise<void> {
  await click('[data-test="cv-add-file"]')
  await waitFor(() => q('[data-test="file-editor-dialog"]') !== null, '文件编辑对话框打开')
  setInputValue(nativeInput('fe-rel-path'), relPath)
  setInputValue(nativeInput('fe-body'), body)
  await flush()
  await click('[data-test="fe-submit"]')
  await waitFor(() => text('[data-test="cv-files-table"]').includes(relPath), `脚本 ${relPath} 已入草稿列表`)
}

describe('MINOR-1 超限粘贴显式「已截断」提示（pasteGuard 指令）', () => {
  it('cv-changelog：paste 3000 字 → warning「内容超出 2000 字上限，已截断至 2000 字，请确认尾部内容」', async () => {
    await mountDetail()
    await openCvDialog()
    paste(nativeInput('cv-changelog'), 'A'.repeat(3000))
    await flush()
    expect(warningTexts().some((t) => t.includes('内容超出 2000 字上限，已截断至 2000 字，请确认尾部内容'))).toBe(true)
  })

  it('详情页元数据 description：paste 1500 字 → warning 1000 字口径', async () => {
    await mountDetail()
    await openDetailEdit()
    paste(nativeInput('skill-edit-description'), 'A'.repeat(1500))
    await flush()
    expect(warningTexts().some((t) => t.includes('内容超出 1000 字上限，已截断至 1000 字，请确认尾部内容'))).toBe(true)
  })

  it('SkillsView 创建 description：paste 1500 字 → warning 1000 字口径', async () => {
    await mountList()
    await click('[data-test="skill-create-btn"]')
    await waitFor(() => q('[data-test="skill-create-dialog"]') !== null, '新建技能对话框打开')
    paste(nativeInput('skill-create-description'), 'A'.repeat(1500))
    await flush()
    expect(warningTexts().some((t) => t.includes('内容超出 1000 字上限，已截断至 1000 字，请确认尾部内容'))).toBe(true)
  })

  it('SkillsView 编辑 description：paste 1500 字 → warning 1000 字口径', async () => {
    await mountList()
    await click('[data-test="skill-edit-skill-invoice"]')
    await waitFor(() => q('[data-test="skill-edit-dialog"]') !== null, '编辑技能对话框打开')
    paste(nativeInput('skill-edit-description'), 'A'.repeat(1500))
    await flush()
    expect(warningTexts().some((t) => t.includes('内容超出 1000 字上限，已截断至 1000 字，请确认尾部内容'))).toBe(true)
  })

  it('display_name 同口径：paste 200 字 → warning 128 字（复审 MINOR-1 位置含 display_name）', async () => {
    await mountDetail()
    await openDetailEdit()
    paste(nativeInput('skill-edit-display-name'), 'A'.repeat(200))
    await flush()
    expect(warningTexts().some((t) => t.includes('内容超出 128 字上限，已截断至 128 字，请确认尾部内容'))).toBe(true)
  })

  it('负向：未超限粘贴（100 字 ≤ 2000）不产生截断提示', async () => {
    await mountDetail()
    await openCvDialog()
    paste(nativeInput('cv-changelog'), 'A'.repeat(100))
    await flush()
    expect(messageTexts().some((t) => t.includes('已截断'))).toBe(false)
  })
})

describe('MINOR-2 版本合计 2MB 守卫分支用例（补测；红证据=删分支变异）', () => {
  it('md 250KB + 8×240KB 脚本（每个 <256KB）→ cv-size-error 含「版本总体积」且提交禁用', async () => {
    await mountDetail()
    await openCvDialog()
    setInputValue(nativeInput('cv-skill-md'), 'A'.repeat(250 * 1024))
    await flush()
    for (let i = 0; i < 8; i++) {
      await addScript(`scripts/f${i}.py`, 'B'.repeat(240 * 1024))
    }
    await flush()
    // 250KB + 8×240KB = 2170KB > 2048KB；单文件均未超 256KB → 必命中第三分支
    expect(text('[data-test="cv-size-error"]')).toContain('版本总体积')
    expect(text('[data-test="cv-size-error"]')).not.toContain('单文件')
    expect((q('[data-test="cv-submit"]') as HTMLButtonElement).disabled).toBe(true)
  })
})

describe('MINOR-3 大正文预览卡顿治理（按需 v-if + 300ms 防抖 + flush:post 汇总缓存）', () => {
  it('预览默认关闭：开关存在、MarkdownView 未渲染、关闭提示可见', async () => {
    await mountDetail()
    await openCvDialog()
    expect(q('[data-test="cv-preview-toggle"]')).toBeTruthy()
    expect(q('.md-editor-preview .markdown-view')).toBeNull()
    expect(q('[data-test="cv-preview-off-hint"]')).toBeTruthy()
  })

  it('开启预览：立即同步渲染当前正文（不等防抖）', async () => {
    await mountDetail()
    await openCvDialog()
    setInputValue(nativeInput('cv-skill-md'), '# 预览标题ABC\n\n正文。')
    await flush()
    await click('[data-test="cv-preview-toggle"]')
    const preview = q('.md-editor-preview .markdown-view')
    expect(preview).toBeTruthy()
    expect(preview!.textContent).toContain('预览标题ABC')
  })

  it('开启期间连续输入走 300ms 防抖：flush 后仍是旧内容，≥300ms 后才更新', async () => {
    await mountDetail()
    await openCvDialog()
    setInputValue(nativeInput('cv-skill-md'), '# 旧内容')
    await flush()
    await click('[data-test="cv-preview-toggle"]')
    expect(q('.md-editor-preview .markdown-view')!.textContent).toContain('旧内容')
    setInputValue(nativeInput('cv-skill-md'), '# 新内容DEF')
    await flush() // 两轮 setTimeout(0) ≪ 300ms
    expect(q('.md-editor-preview .markdown-view')!.textContent).toContain('旧内容')
    expect(q('.md-editor-preview .markdown-view')!.textContent).not.toContain('新内容DEF')
    await new Promise((r) => setTimeout(r, 350))
    await flush()
    expect(q('.md-editor-preview .markdown-view')!.textContent).toContain('新内容DEF')
  })

  it('关闭预览：MarkdownView 卸载（v-if），回到关闭提示', async () => {
    await mountDetail()
    await openCvDialog()
    setInputValue(nativeInput('cv-skill-md'), '# 内容')
    await flush()
    await click('[data-test="cv-preview-toggle"]')
    expect(q('.md-editor-preview .markdown-view')).toBeTruthy()
    await click('[data-test="cv-preview-toggle"]')
    expect(q('.md-editor-preview .markdown-view')).toBeNull()
    expect(q('[data-test="cv-preview-off-hint"]')).toBeTruthy()
  })

  it('flush:post 汇总缓存口径不变：md 1KB + 脚本 2KB → 体积提示「版本合计 3.0 KB」', async () => {
    await mountDetail()
    await openCvDialog()
    setInputValue(nativeInput('cv-skill-md'), 'A'.repeat(1024))
    await flush()
    await addScript('scripts/sum.py', 'B'.repeat(2048))
    await flush()
    expect(text('[data-test="cv-skill-md-size"]')).toContain('版本合计 3.0 KB')
    expect(q('[data-test="cv-size-error"]')).toBeNull()
    expect((q('[data-test="cv-submit"]') as HTMLButtonElement).disabled).toBe(false)
  })
})

describe('MINOR-4 MSW 校验顺序对齐后端（pydantic schema 先于服务层）', () => {
  /** 直调 API 不挂视图：自带 pinia + 登录，不依赖前序用例残留状态（-t 过滤单跑亦绿） */
  async function freshAuth(): Promise<void> {
    const pinia = createPinia()
    setActivePinia(pinia)
    await useAuthStore().login('admin', DEMO_PASSWORD)
  }

  it('双违规：SKILL.md 为空 + changelog 2001 字 → VALIDATION_ERROR（基线先抛 SKILL_ENTRY_INVALID）', async () => {
    await freshAuth()
    let err: unknown = null
    try {
      await skillsApi.createVersion('skill-invoice', { skill_md: '', changelog: 'A'.repeat(2001), files: [] })
    } catch (e) {
      err = e
    }
    expect(err).toBeInstanceOf(ApiError)
    expect((err as ApiError).code).toBe('VALIDATION_ERROR')
    const fields = ((err as ApiError).details as { fields?: Array<{ loc: string[] }> })?.fields
    expect(fields?.[0]?.loc).toEqual(['body', 'changelog'])
  })

  it('回归：仅 SKILL.md 不合规（changelog 合法）仍抛 SKILL_ENTRY_INVALID', async () => {
    await freshAuth()
    let err: unknown = null
    try {
      await skillsApi.createVersion('skill-invoice', { skill_md: '', changelog: '合法说明', files: [] })
    } catch (e) {
      err = e
    }
    expect(err).toBeInstanceOf(ApiError)
    expect((err as ApiError).code).toBe('SKILL_ENTRY_INVALID')
  })

  it('archived + changelog 超长 → VALIDATION_ERROR 先于 SKILL_ARCHIVED（pydantic 先于全部服务层守卫）', async () => {
    await freshAuth()
    await skillsApi.update('skill-invoice', { status: 'archived' })
    let err: unknown = null
    try {
      await skillsApi.createVersion('skill-invoice', { skill_md: '# ok', changelog: 'A'.repeat(2001), files: [] })
    } catch (e) {
      err = e
    }
    expect(err).toBeInstanceOf(ApiError)
    expect((err as ApiError).code).toBe('VALIDATION_ERROR')
  })
})
