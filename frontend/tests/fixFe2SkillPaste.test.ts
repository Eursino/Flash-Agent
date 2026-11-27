// @vitest-environment jsdom
/**
 * [v1.1.1][FIX-FE2] D5 证伪回归：技能页粘贴「静默裁剪」根因修复 + 前后端限额对齐。
 *
 * 取证结论（docs/evidence/fix_fe2/d5_root_cause.md，真实浏览器 A/B/C/D/E 复现）：
 *  - SKILL.md / 脚本正文编辑器无 maxlength、JS 无 slice —— 粘贴不裁剪（60032 字符即时+保存完整）；
 *  - 人类看到的「粘贴被裁剪」= changelog(原生 maxlength 2048) / description(1024) 等字段
 *    静默截断且无字数计数器；且前端限宽 > 后端（changelog 2048>2000、description 1024>1000），
 *    夹缝文本提交即 422；
 *  - 超限正文（>256KB）提交后才被服务端 400，编辑期无任何提示。
 *
 * 修复后行为：
 *  1. 受限字段限额逐字对齐后端（changelog 2000 / description 1000 / display_name 128），
 *     一律 show-word-limit 可见计数器 —— 截断不再「静默」；
 *  2. skill_md / 脚本正文保持无 maxlength（不裁剪），新增实时 UTF-8 体积计数 +
 *     超限显式报错并禁用提交/保存（单文件 256KB / 版本 2MB，与后端同口径）；
 *  3. MSW 补 changelog≤2000 schema 校验镜像（400 VALIDATION_ERROR，pydantic 同形）。
 *
 * 基线证伪：本文件在基线 25b96e8 隔离 worktree 红（2048/1024 旧限额、无计数器、无体积守卫、
 * mock 不校验 changelog）；修复分支全绿。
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

async function waitFor(check: () => boolean, label: string): Promise<void> {
  for (let i = 0; i < 60; i++) {
    if (check()) return
    await flush()
  }
  expect(check(), `等待超时：${label}`).toBe(true)
}

function q(sel: string): HTMLElement | null {
  return document.body.querySelector(sel)
}
function qa(sel: string): HTMLElement[] {
  return [...document.body.querySelectorAll(sel)] as HTMLElement[]
}
function messageTexts(): string[] {
  return qa('.el-message').map((m) => m.textContent ?? '')
}

function setInputValue(input: HTMLInputElement | HTMLTextAreaElement, value: string): void {
  const proto = input instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype
  Object.getOwnPropertyDescriptor(proto, 'value')!.set!.call(input, value)
  input.dispatchEvent(new Event('input', { bubbles: true }))
}

async function mountDetail(skillId: string): Promise<void> {
  const pinia = createPinia()
  setActivePinia(pinia)
  await useAuthStore().login('admin', DEMO_PASSWORD)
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
  await waitFor(() => q('[data-test="skill-detail-title"]') !== null, '详情数据加载完成')
}

async function mountList(): Promise<void> {
  const pinia = createPinia()
  setActivePinia(pinia)
  await useAuthStore().login('admin', DEMO_PASSWORD)
  router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/skills', name: 'skills', component: { render: () => null } },
      { path: '/skills/:id', name: 'skill-detail', component: { render: () => null } },
    ],
  })
  await router.push('/skills')
  await router.isReady()
  host = document.createElement('div')
  document.body.appendChild(host)
  app = createApp(SkillsView)
  app.use(pinia)
  app.use(router)
  app.use(ElementPlus, { locale: zhCn })
  for (const [name, component] of Object.entries(ElementPlusIconsVue)) app.component(name, component)
  app.mount(host)
  await waitFor(() => q('[data-test="skill-edit-skill-invoice"]') !== null, '技能列表行渲染')
}

async function openCreateVersionDialog(): Promise<void> {
  ;(q('[data-test="create-version-btn"]') as HTMLButtonElement).click()
  await waitFor(() => q('[data-test="cv-skill-md"]') !== null, '新建草稿对话框')
}


describe('D5-2 SkillDetailView：受限字段对齐 + 可见计数器（不静默裁剪）', () => {
  it('changelog 原生 maxlength=2000（对齐后端，旧 2048 夹缝消除）且有字数计数器', async () => {
    await mountDetail('skill-invoice')
    await openCreateVersionDialog()
    const ta = q('input[data-test="cv-changelog"]') as HTMLInputElement
    expect(ta.getAttribute('maxlength'), 'changelog maxlength 应为后端上限 2000').toBe('2000')
    // show-word-limit 计数器可见（截断不再静默）
    const formItem = ta.closest('.el-form-item') as HTMLElement
    expect(formItem.querySelector('.el-input__count')?.textContent ?? '').toContain('2000')
  })

  it('changelog 字数计数器实时可见（截断/超限不再静默；真实浏览器粘贴由原生 maxlength=2000 截断，见取证 B）', async () => {
    await mountDetail('skill-invoice')
    await openCreateVersionDialog()
    const ta = q('input[data-test="cv-changelog"]') as HTMLInputElement
    setInputValue(ta, 'x'.repeat(1500))
    await flush()
    expect(ta.value.length).toBe(1500)
    const formItem = ta.closest('.el-form-item') as HTMLElement
    // 计数器逐字可见：当前字数 / 上限（旧版无任何计数器 → 静默裁剪）
    expect(formItem.querySelector('.el-input__count')?.textContent ?? '').toContain('1500 / 2000')
  })

  it('元数据编辑：description maxlength=1000（旧 1024 夹缝消除）+ display_name 128，均带计数器', async () => {
    await mountDetail('skill-invoice')
    ;(q('[data-test="skill-edit-metadata-btn"]') as HTMLButtonElement).click()
    await waitFor(() => q('[data-test="skill-edit-description"]') !== null, '元数据编辑对话框')
    const desc = q('textarea[data-test="skill-edit-description"]') as HTMLTextAreaElement
    expect(desc.getAttribute('maxlength')).toBe('1000')
    expect((desc.closest('.el-form-item') as HTMLElement).querySelector('.el-input__count')?.textContent ?? '').toContain('1000')
    const dn = q('input[data-test="skill-edit-display-name"]') as HTMLInputElement
    expect(dn.getAttribute('maxlength')).toBe('128')
    expect((dn.closest('.el-form-item') as HTMLElement).querySelector('.el-input__count')?.textContent ?? '').toContain('128')
  })
})

describe('D5-3 SkillDetailView：正文不裁剪 + 体积守卫（超限显式报错）', () => {
  it('skill_md 粘贴 60000 字 → 即时不裁剪、无 maxlength，提交后回读完整（回归保护）', async () => {
    await mountDetail('skill-invoice')
    await openCreateVersionDialog()
    const ta = q('textarea[data-test="cv-skill-md"]') as HTMLTextAreaElement
    expect(ta.getAttribute('maxlength')).toBeNull()
    const big = 'A'.repeat(60000)
    setInputValue(ta, big)
    await flush()
    expect(ta.value.length, '即时不裁剪').toBe(60000)
    // 实时体积计数可见
    expect(q('[data-test="cv-skill-md-size"]')?.textContent ?? '').toContain('58.6 KB')
    ;(q('[data-test="cv-submit"]') as HTMLButtonElement).click()
    await waitFor(() => messageTexts().some((t) => t.includes('草稿')), '草稿创建成功提示')
    const versions = await skillsApi.listVersions('skill-invoice', { page_size: 100, include_body: true })
    const v3 = versions.items.find((v) => v.version === 3)
    expect(v3, '应创建 v3').toBeTruthy()
    const entry = v3!.files?.find((f) => f.rel_path === 'SKILL.md')
    expect(entry?.body?.length, '保存后不裁剪').toBe(60000)
    expect(entry?.body).toBe(big)
  })

  it('skill_md 超单文件 256KB → 编辑期显式报错 + 禁用提交（不再提交后才 400，更不静默裁剪）', async () => {
    await mountDetail('skill-invoice')
    await openCreateVersionDialog()
    const ta = q('textarea[data-test="cv-skill-md"]') as HTMLTextAreaElement
    setInputValue(ta, 'B'.repeat(270 * 1024)) // 276480 B > 262144 B
    await flush()
    expect(ta.value.length, '超限也不裁剪（保留原文供用户精简）').toBe(270 * 1024)
    const err = q('[data-test="cv-size-error"]')
    expect(err, '应有显式超限报错').toBeTruthy()
    expect(err!.textContent ?? '').toContain('上限')
    expect((q('[data-test="cv-submit"]') as HTMLButtonElement).disabled, '超限禁用提交').toBe(true)
  })

  it('脚本正文超单文件 256KB → 显式报错 + 保存被拦截（文件不入清单）', async () => {
    await mountDetail('skill-invoice')
    await openCreateVersionDialog()
    ;(q('[data-test="cv-add-file"]') as HTMLButtonElement).click()
    await waitFor(() => q('[data-test="fe-body"]') !== null, '脚本编辑对话框')
    setInputValue(q('input[data-test="fe-rel-path"]') as HTMLInputElement, 'scripts/big.py')
    setInputValue(q('textarea[data-test="fe-body"]') as HTMLTextAreaElement, 'C'.repeat(270 * 1024))
    await flush()
    expect(q('[data-test="fe-body-size"]')?.textContent ?? '').toContain('270.0 KB')
    const err = q('[data-test="fe-size-error"]')
    expect(err, '应有显式超限报错').toBeTruthy()
    ;(q('[data-test="fe-submit"]') as HTMLButtonElement).click()
    await flush()
    expect(messageTexts().some((t) => t.includes('上限')), '保存应被拦截并提示').toBe(true)
    // 对话框未关闭、文件未入清单（cv 文件表格无 big.py 行）
    expect(q('[data-test="fe-body"]'), '编辑对话框应仍在').toBeTruthy()
    expect(document.body.textContent ?? '').not.toContain('scripts/big.py')
  })
})

describe('D5-4 SkillsView：创建/编辑对话框限额对齐 + 计数器', () => {
  it('创建对话框：name 64 / display_name 128 / description 1000，均带可见计数器', async () => {
    await mountList()
    ;(q('[data-test="skill-create-btn"]') as HTMLButtonElement).click()
    await waitFor(() => q('[data-test="skill-create-name"]') !== null, '创建对话框')
    const name = q('input[data-test="skill-create-name"]') as HTMLInputElement
    expect(name.getAttribute('maxlength')).toBe('64')
    expect((name.closest('.el-form-item') as HTMLElement).querySelector('.el-input__count')?.textContent ?? '').toContain('64')
    const dn = q('input[data-test="skill-create-display-name"]') as HTMLInputElement
    expect(dn.getAttribute('maxlength')).toBe('128')
    expect((dn.closest('.el-form-item') as HTMLElement).querySelector('.el-input__count')?.textContent ?? '').toContain('128')
    const desc = q('textarea[data-test="skill-create-description"]') as HTMLTextAreaElement
    expect(desc.getAttribute('maxlength'), 'description 对齐后端 1000（旧 1024）').toBe('1000')
    expect((desc.closest('.el-form-item') as HTMLElement).querySelector('.el-input__count')?.textContent ?? '').toContain('1000')
  })

  it('编辑对话框：description maxlength=1000 + 计数器', async () => {
    await mountList()
    const editBtn = q('[data-test="skill-edit-skill-invoice"]') as HTMLButtonElement
    expect(editBtn, '行内编辑入口').toBeTruthy()
    editBtn.click()
    await waitFor(() => q('[data-test="skill-edit-description"]') !== null, '编辑对话框')
    const desc = q('textarea[data-test="skill-edit-description"]') as HTMLTextAreaElement
    expect(desc.getAttribute('maxlength')).toBe('1000')
    expect((desc.closest('.el-form-item') as HTMLElement).querySelector('.el-input__count')?.textContent ?? '').toContain('1000')
  })
})

describe('D5-5 MSW 契约镜像：changelog≤2000（pydantic 同形 400 VALIDATION_ERROR）', () => {
  it('changelog 2001 字 → 400 VALIDATION_ERROR，fields 定位 body.changelog（基线 mock 无校验会放行）', async () => {
    let caught: unknown = null
    try {
      await skillsApi.createVersion('skill-invoice', {
        skill_md: '# ok',
        changelog: 'x'.repeat(2001),
        based_on_version: 2,
      })
    } catch (e) {
      caught = e
    }
    expect(caught, '超限 changelog 应被拒绝').toBeInstanceOf(ApiError)
    const err = caught as ApiError
    expect(err.code).toBe('VALIDATION_ERROR')
    const fields = (err.details as { fields?: { loc: string[]; msg: string }[] }).fields ?? []
    expect(fields.some((f) => f.loc.join('.') === 'body.changelog')).toBe(true)
    expect(fields[0].msg).toContain('2000')
  })

  it('changelog 恰好 2000 字 → 放行（边界不误伤）', async () => {
    const created = await skillsApi.createVersion('skill-invoice', {
      skill_md: '# ok',
      changelog: 'y'.repeat(2000),
      based_on_version: 2,
    })
    expect(created.version).toBe(3)
  })
})