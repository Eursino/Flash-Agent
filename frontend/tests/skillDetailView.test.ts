// @vitest-environment jsdom
/**
 * W2-5 技能详情视图效果级测试（真实 SFC × Element Plus × 真实 MSW handlers）。
 * 覆盖：详情加载/版本历史 desc/默认选中最新、SKILL.md 预览、版本切换、
 * 版本间本地 Diff、发布（普通确认 / privileged 风险确认 + 取消不发布）、
 * 新建草稿（基于版本预填 + 脚本白名单校验）、usage 引用面、依赖只读口径、
 * viewer 只读、元数据编辑（slug 不可改）。
 * 挂载范式与 secretsViewReferrers.test.ts 一致：createApp + 真实路由 + 真实登录。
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
import { skillsApi } from '@/api/modules/skills'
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
function qa(sel: string): HTMLElement[] {
  return [...host.querySelectorAll(sel)] as HTMLElement[]
}
function text(sel: string): string {
  return q(sel)?.textContent?.trim() ?? ''
}

function setInputValue(input: HTMLInputElement | HTMLTextAreaElement, value: string): void {
  const proto = input instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype
  Object.getOwnPropertyDescriptor(proto, 'value')!.set!.call(input, value)
  input.dispatchEvent(new Event('input', { bubbles: true }))
}

async function click(sel: string): Promise<void> {
  const el = q(sel)
  expect(el, `元素 ${sel} 应存在`).toBeTruthy()
  el!.click()
  await flush()
}

async function mountDetail(skillId: string, username = 'admin'): Promise<void> {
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
  for (const [name, component] of Object.entries(ElementPlusIconsVue)) {
    app.component(name, component)
  }
  app.mount(host)
  await flush()
}

async function clickTab(label: string): Promise<void> {
  const tab = qa('.el-tabs__item').find((t) => t.textContent?.trim() === label)
  expect(tab, `应有「${label}」页签`).toBeTruthy()
  tab!.click()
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

function messageBoxText(): string {
  const boxes = document.body.querySelectorAll('.el-message-box')
  return boxes[boxes.length - 1]?.textContent ?? ''
}

function lastMessage(): string {
  const msgs = document.body.querySelectorAll('.el-message')
  return msgs[msgs.length - 1]?.textContent ?? ''
}

/** MSW 响应跨多个宏任务：轮询等待目标消息出现（避免时序抖动） */
async function waitForMessage(substr: string): Promise<string> {
  for (let i = 0; i < 25; i++) {
    const texts = [...document.body.querySelectorAll('.el-message')].map((m) => m.textContent ?? '')
    if (texts.some((t) => t.includes(substr))) return texts.join('|')
    await flush()
  }
  return [...document.body.querySelectorAll('.el-message')].map((m) => m.textContent ?? '').join('|')
}

function versionRow(versionId: string): string {
  const no = q(`[data-test="version-no-${versionId}"]`)
  expect(no, `版本行 ${versionId} 应存在`).toBeTruthy()
  return no!.closest('tr')?.textContent ?? ''
}

describe('SkillDetailView —— 加载 / 版本历史 / 内容预览', () => {
  it('标题/slug 渲染；版本历史降序；默认选中最新版并渲染 SKILL.md 预览', async () => {
    await mountDetail('skill-invoice')
    expect(text('[data-test="skill-detail-title"]')).toBe('发票查询技能')
    expect(text('[data-test="skill-detail-name"]')).toBe('invoice-lookup')
    const rows = qa('[data-test="version-table"] .el-table__row')
    expect(rows).toHaveLength(2)
    expect(rows[0].textContent).toContain('v2') // 降序：最新在前
    expect(text('[data-test="version-content-panel"]')).toContain('v2 内容')
    expect(text('[data-test="skill-md-preview"]')).toContain('批量查询（v2 新增）')
  })

  it('切换查看已发布 v1：正文随之切换', async () => {
    await mountDetail('skill-invoice')
    await click('[data-test="version-view-skv-invoice-1"]')
    expect(text('[data-test="version-content-panel"]')).toContain('v1 内容')
    expect(text('[data-test="skill-md-preview"]')).not.toContain('批量查询')
  })

  it('版本间 Diff：默认旧=最新已发布、新=最新；本地计算渲染变更行', async () => {
    await mountDetail('skill-invoice')
    await clickTab('版本对比')
    expect(text('[data-test="diff-file-chip-0"]')).toBe('SKILL.md（变更）')
    expect(text('[data-test="version-diff-viewer"]')).toContain('批量查询（v2 新增）')
    expect(host.textContent).toContain('Diff 由前端取两版正文本地计算')
  })
})

describe('SkillDetailView —— 发布（draft→published）', () => {
  it('普通技能：确认后发布成功，版本状态与提示如实更新', async () => {
    await mountDetail('skill-invoice')
    await click('[data-test="version-publish-skv-invoice-2"]')
    expect(messageBoxText()).toContain('发布版本')
    expect(messageBoxText()).toContain('发布后版本内容不可变')
    await clickMessageBoxButton('确认发布')
    expect(await waitForMessage('v2 已发布')).toContain('v2 已发布')
    await flush()
    expect(versionRow('skv-invoice-2')).toContain('已发布')
    // 发布按钮消失（已发布版本不可再发布）
    expect(q('[data-test="version-publish-skv-invoice-2"]')).toBeNull()
  })

  it('privileged 技能：风险确认文案；取消不发布；确认后发布', async () => {
    // 先造一个 triage 草稿 v2（种子只有已发布 v1）；mock 生成 id 为随机 skv-*，取返回值
    const created = await skillsApi.createVersion('skill-triage', {
      skill_md: '# ticket-triage v2\n\n草稿。',
      changelog: '测试草稿',
      based_on_version: 1,
    })
    await mountDetail('skill-triage')
    await click(`[data-test="version-publish-${created.id}"]`)
    expect(messageBoxText()).toContain('特权技能发布确认')
    expect(messageBoxText()).toContain('特权（privileged）技能')
    await clickMessageBoxButton('取消')
    expect(versionRow(created.id)).toContain('草稿')

    await click(`[data-test="version-publish-${created.id}"]`)
    await clickMessageBoxButton('确认发布')
    expect(await waitForMessage('v2 已发布')).toContain('v2 已发布')
    await flush()
    expect(versionRow(created.id)).toContain('已发布')
  })
})

describe('SkillDetailView —— 新建草稿版本（编辑+预览/脚本白名单）', () => {
  it('基于选中版本预填；非法脚本后缀阻断；合法提交创建 v3 草稿', async () => {
    await mountDetail('skill-invoice')
    await click('[data-test="create-version-btn"]')
    expect(q('[data-test="create-version-dialog"]')).toBeTruthy()
    // W2-fe-fix M3：上限文案与后端一致（版本合计 2MB、64 个文件含 SKILL.md）
    expect(text('[data-test="create-version-dialog"]')).toContain('单文件 ≤256KB、版本合计 ≤2MB、≤64 个文件（SKILL.md 计入）')
    // 预填当前选中版本（v2）的 SKILL.md
    // el-input inheritAttrs=false：data-test 落在内部 <textarea> 本身
    const md = q('[data-test="cv-skill-md"]') as HTMLTextAreaElement
    expect(md.value).toContain('批量查询')

    // 脚本文件白名单校验：.exe 拒收
    await click('[data-test="cv-add-file"]')
    expect(q('[data-test="file-editor-dialog"]')).toBeTruthy()
    setInputValue(q('[data-test="fe-rel-path"]') as HTMLInputElement, 'scripts/run.exe')
    await flush()
    expect(q('[data-test="file-editor-dialog"] .field-error')).toBeTruthy()
    // 保存按钮不禁用：非法路径点击时被 saveFileEditor 拒收并警告（弹窗不关闭、文件未入表）
    await click('[data-test="fe-submit"]')
    expect(await waitForMessage('请填写合法的脚本路径')).toContain('请填写合法的脚本路径')
    expect(q('[data-test="file-editor-dialog"]')).toBeTruthy()

    setInputValue(q('[data-test="fe-rel-path"]') as HTMLInputElement, 'scripts/new.py')
    setInputValue(q('[data-test="fe-body"]') as HTMLTextAreaElement, 'print(1)')
    await flush()
    await click('[data-test="fe-submit"]')
    expect(text('[data-test="cv-files-table"]')).toContain('scripts/new.py')

    await click('[data-test="cv-submit"]')
    expect(await waitForMessage('草稿 v3 已创建')).toContain('草稿 v3 已创建')
    await flush()
    expect(qa('[data-test="version-table"] .el-table__row')).toHaveLength(3)
    expect(text('[data-test="version-content-panel"]')).toContain('v3 内容')
  })
})

describe('SkillDetailView —— 引用面 / 依赖 / 权限 / 元数据', () => {
  it('usage：Profile 挂载计数与列表（跟随最新发布 → 解析 v1）', async () => {
    await mountDetail('skill-invoice')
    await clickTab('引用面')
    expect(text('[data-test="usage-profile-count"]')).toContain('1')
    const table = q('[data-test="usage-profiles-table"]')!
    expect(table).toBeTruthy()
    expect(table.textContent).toContain('跟随最新发布')
    expect(table.textContent).toContain('v1')
  })

  it('依赖声明：已发布版本只读（无编辑入口），依赖行如实渲染', async () => {
    await mountDetail('skill-triage')
    await clickTab('依赖声明')
    const table = q('[data-test="deps-table"]')!
    expect(table.textContent).toContain('invoice-lookup')
    expect(table.textContent).toContain('>=:1')
    expect(q('[data-test="deps-edit-btn"]')).toBeNull()
    expect(host.textContent).toContain('仅草稿版本可编辑依赖')
  })

  it('viewer 只读：无新建草稿/发布/编辑元数据入口，仍可查看', async () => {
    await mountDetail('skill-invoice', 'viewer')
    expect(q('[data-test="create-version-btn"]')).toBeNull()
    expect(q('[data-test="version-publish-skv-invoice-2"]')).toBeNull()
    expect(q('[data-test="skill-edit-metadata-btn"]')).toBeNull()
    expect(q('[data-test="version-view-skv-invoice-1"]')).toBeTruthy()
    expect(text('[data-test="skill-md-preview"]')).toContain('批量查询')
  })

  it('元数据编辑：slug 输入禁用；保存后标题更新', async () => {
    await mountDetail('skill-invoice')
    await click('[data-test="skill-edit-metadata-btn"]')
    const dialog = q('[data-test="skill-edit-dialog"]')!
    expect(dialog).toBeTruthy()
    expect(dialog.querySelector('input[disabled]')).toBeTruthy()
    setInputValue(dialog.querySelector('[data-test="skill-edit-display-name"]') as HTMLInputElement, '发票查询（新）')
    await flush()
    const submit = dialog.querySelector('[data-test="skill-edit-submit"]') as HTMLButtonElement
    submit.click()
    await flush()
    expect(text('[data-test="skill-detail-title"]')).toBe('发票查询（新）')
    expect(lastMessage()).toContain('技能元数据已更新')
  })
})
