// @vitest-environment jsdom
/**
 * W2-fe-fix-R1（t_1481f7bb）M6 回归：校验结果对话框展示 issues[].code + legacy 回填命令复制入口。
 *
 * R1 缺陷（code_review_report_v11_w2_fe_r1.md §5 MINOR-6）：ValidationOut.issues[].code 已随
 * 响应下发（与发布期 ApiError.code 同源），但「校验结果」对话框仅逐条渲染 errors[] 文本，
 * 用户看不到错误码，legacy 场景也没有可复制的回填命令。
 *
 * 修复后行为（真实 SFC × Element Plus × API spy 替身，与 configPublishDef017 同范式）：
 *  V1. 每条错误行前缀 el-tag 展示对应 issues[].code（按 message 同源匹配，含 profile: 前缀形态）；
 *  V2. 无结构化 issue 的行不虚构错误码（占位 —）；
 *  V3. SKILL_LEGACY_BACKFILL_REQUIRED 行提供「复制回填命令」→ clipboard 写入
 *      `python scripts/backfill_skill_model.py`（与 legacy 引导文案同源）。
 */
import { createApp, nextTick, type App } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { createRouter, createMemoryHistory, type Router } from 'vue-router'
import ElementPlus from 'element-plus'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import * as ElementPlusIconsVue from '@element-plus/icons-vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import ConfigPublishView from '@/views/ConfigPublishView.vue'
import { configApi } from '@/api/modules/config'
import { runtimesApi } from '@/api/modules/runtimes'
import { providersApi } from '@/api/modules/providers'
import { profilesApi } from '@/api/modules/profiles'
import { useAuthStore } from '@/stores/auth'
import { defaultRuntimeConfig } from '@/utils/configSchema'
import type { ConfigTemplate, ConfigVersion, Profile, ProviderPreset, RuntimeInfo, ValidateResult } from '@/api/types'

class ResizeObserverStub {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}
vi.stubGlobal('ResizeObserver', ResizeObserverStub)

const TS = '2026-11-25T00:00:00Z'
const VALID_BODY = defaultRuntimeConfig()

const TEMPLATES: ConfigTemplate[] = [{
  id: 'tpl-1', name: '全局基线', scope_type: 'global', scope_id: '', schema_version: '1.0',
  body: VALID_BODY as ConfigTemplate['body'],
  created_at: TS, updated_at: TS, created_by: 'admin',
} as ConfigTemplate]

const VERSIONS: ConfigVersion[] = [{
  id: 'ver-1', template_id: 'tpl-1', version_no: 1, status: 'draft',
  change_summary: 'legacy 回填场景', body: VALID_BODY as ConfigVersion['body'],
  body_sha256: 'sha256:mock', etag: '"e1"', apply_status: 'pending',
  created_at: TS, created_by: 'admin', published_at: null,
} as ConfigVersion]

const LEGACY_MESSAGE = 'Profile「财务助手」仍有 1 条 legacy kind=\'SKILL\' 制品（已发布 1 条）：'
  + 'v1.1 起技能只从绑定解析下发，legacy 行不再参与内联；'
  + '请先运行 scripts/backfill_skill_model.py 完成回填（migrate + delete）后重新发布'

/** 与真实 MSW validate 同形：errors 带 profile: 前缀，issues[].message 无前缀（同源双写） */
const VALIDATE_OUT: ValidateResult = {
  valid: false,
  errors: [`profile: ${LEGACY_MESSAGE}`, 'runner: 未知顶层键 preset_ref'],
  issues: [{
    code: 'SKILL_LEGACY_BACKFILL_REQUIRED',
    message: LEGACY_MESSAGE,
    details: { profile_id: 'prof-finance', slug: 'finance-assistant', legacy_rows: 1, legacy_published_rows: 1, backfill: 'scripts/backfill_skill_model.py' },
  }],
}

function page<T>(items: T[]) {
  return { items, total: items.length, page: 1, page_size: 100, request_id: 'req-m6' }
}

let app: App<Element> | null = null
let host: HTMLDivElement
let router: Router
let writeText: ReturnType<typeof vi.fn>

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

function q(selector: string): Element | null {
  return document.body.querySelector(selector)
}
function qa(selector: string): Element[] {
  return [...document.body.querySelectorAll(selector)]
}

function installSpies(): void {
  vi.spyOn(configApi.templates, 'list').mockImplementation(async () => page([...TEMPLATES]))
  vi.spyOn(configApi.versions, 'list').mockImplementation(async () => page([...VERSIONS]))
  vi.spyOn(configApi.versions, 'validate').mockImplementation(async () => ({ ...VALIDATE_OUT }))
  vi.spyOn(runtimesApi, 'listAll').mockResolvedValue([{ id: 'rt-1', name: 'runtime-甲', status: 'online' }] as RuntimeInfo[])
  vi.spyOn(runtimesApi.groups, 'list').mockImplementation(async () => page([]))
  vi.spyOn(providersApi, 'list').mockImplementation(async () => page([] as ProviderPreset[]))
  vi.spyOn(profilesApi, 'list').mockImplementation(async () => page([{ id: 'prof-finance', name: '财务助手', slug: 'finance-assistant' }] as Profile[]))
}

async function mountView(): Promise<void> {
  const pinia = createPinia()
  setActivePinia(pinia)
  useAuthStore().permissions = ['configs:read', 'configs:write', 'configs:publish', 'runtimes:read']
  router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/config-publish', name: 'config-publish', component: { render: () => null } },
      { path: '/profiles', name: 'profiles', component: { render: () => null } },
    ],
  })
  // ?version=ver-1：onMounted 对 draft 版本自动 runValidate（真实用户从版本列表「校验」进入同一路径）
  await router.push('/config-publish?version=ver-1')
  await router.isReady()
  host = document.createElement('div')
  document.body.appendChild(host)
  app = createApp(ConfigPublishView)
  app.use(pinia)
  app.use(router)
  app.use(ElementPlus, { locale: zhCn })
  for (const [name, component] of Object.entries(ElementPlusIconsVue)) {
    app.component(name, component)
  }
  app.mount(host)
  await waitFor(() => q('[data-test="validate-issue-code"]') !== null, '校验结果对话框渲染错误码')
}

beforeEach(() => {
  writeText = vi.fn().mockResolvedValue(undefined)
  Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true })
  installSpies()
})
afterEach(() => {
  app?.unmount()
  app = null
  host?.remove()
  document.body.innerHTML = ''
  vi.restoreAllMocks()
})

describe('ConfigPublishView —— M6 校验结果错误码 + 回填命令复制', () => {
  it('V1/V2：legacy 行 el-tag 展示 SKILL_LEGACY_BACKFILL_REQUIRED；无 issue 行不虚构错误码', async () => {
    await mountView()
    const tags = qa('[data-test="validate-issue-code"]')
    expect(tags).toHaveLength(1)
    expect(tags[0].textContent).toContain('SKILL_LEGACY_BACKFILL_REQUIRED')
    // 错误文案逐字保留（含 profile: 前缀）
    const dialog = q('.el-dialog')
    expect(dialog?.textContent).toContain(`profile: ${LEGACY_MESSAGE}`)
    expect(dialog?.textContent).toContain('runner: 未知顶层键 preset_ref')
    // 两行错误：仅 legacy 行有 code tag，另一行占位 —（不虚构）
    const rows = qa('.el-dialog .el-table__row')
    expect(rows).toHaveLength(2)
    expect(rows[1].textContent).toContain('—')
    expect(rows[1].querySelector('[data-test="validate-issue-code"]')).toBeNull()
  })

  it('V3：legacy 行「复制回填命令」→ clipboard 写入 python scripts/backfill_skill_model.py', async () => {
    await mountView()
    const copyBtn = q('[data-test="copy-backfill-cmd"]') as HTMLButtonElement
    expect(copyBtn, 'legacy 行应有「复制回填命令」入口').toBeTruthy()
    expect(copyBtn.textContent).toContain('复制回填命令')
    copyBtn.click()
    await flush()
    expect(writeText).toHaveBeenCalledTimes(1)
    expect(writeText).toHaveBeenCalledWith('python scripts/backfill_skill_model.py')
    // 非 legacy 行无复制入口
    const rows = qa('.el-dialog .el-table__row')
    expect(rows[1].querySelector('[data-test="copy-backfill-cmd"]')).toBeNull()
  })
})