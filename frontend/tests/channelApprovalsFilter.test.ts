// @vitest-environment jsdom
/**
 * UI-01（R3 P3）：ChannelApprovalsView 状态筛选「全部状态」哨兵值 'all'。
 * 视图级挂载（真实 SFC × Element Plus zhCn × 真实下拉交互），聚焦 v-model↔query 映射与回显：
 *  - 选中「全部状态」后输入框如实显示标签，不回退「请选择」占位符（原 value="" 缺陷）；
 *  - 'all' 哨兵不下发 status（全部状态）；五态值原样透传，列表过滤行为不变；
 *  - 空态文案三分支：pending / all / 单状态。
 * 挂载口径镜像 main.ts：ElementPlus(zhCn) + 全量图标 + pinia + router。
 * API 层以 spy 替身（视图级焦点是映射与回显；wire 契约/信封由 channelApprovals.test.ts
 * 的「真实 MSW handlers × 真实 api client」覆盖，两层互补）。
 */
import { createApp, nextTick, type App } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { createRouter, createMemoryHistory, type Router } from 'vue-router'
import ElementPlus from 'element-plus'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import * as ElementPlusIconsVue from '@element-plus/icons-vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import ChannelApprovalsView from '@/views/ChannelApprovalsView.vue'
import { channelsApi } from '@/api/modules/channels'
import type { ApprovalStatus, Channel, ChannelApproval } from '@/api/types'

/** jsdom 无 ResizeObserver（el-table/el-select 依赖）——最小替身 */
class ResizeObserverStub {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}
vi.stubGlobal('ResizeObserver', ResizeObserverStub)

const CH_ID = 'ch-ui01'

function mkApproval(id: string, status: ApprovalStatus, seq: number): ChannelApproval {
  return {
    id,
    msg_id: `msg-${id}`,
    user_id: `user-${seq}`,
    chat_id: '',
    chat_type: 'single',
    text: `写任务 ${id}`,
    status,
    executed: status === 'executed',
    created_at: new Date(Date.UTC(2026, 10, 22, 0, 0, seq)).toISOString(),
    decided_at: status === 'pending' || status === 'approved' ? null : new Date(Date.UTC(2026, 10, 22, 1, 0, seq)).toISOString(),
    decided_by: status === 'pending' || status === 'approved' ? null : 'admin',
  } as ChannelApproval
}

/** 六条种子覆盖五态（pending×2）；created_at 递增，最新在前镜像后端排序 */
const SEED: ChannelApproval[] = [
  mkApproval('apr-u1', 'pending', 1),
  mkApproval('apr-u2', 'pending', 2),
  mkApproval('apr-u3', 'approved', 3),
  mkApproval('apr-u4', 'rejected', 4),
  mkApproval('apr-u5', 'executed', 5),
  mkApproval('apr-u6', 'failed', 6),
]

/** 平铺分页信封（镜像后端 page()）；按 status 过滤 + 最新在前 + 分页 */
function fakePage(params: { page?: number; page_size?: number; status?: ApprovalStatus }) {
  const filtered = params.status ? SEED.filter((r) => r.status === params.status) : [...SEED]
  filtered.sort((a, b) => String(b.created_at).localeCompare(String(a.created_at)))
  const page = params.page ?? 1
  const pageSize = params.page_size ?? 50
  return {
    items: filtered.slice((page - 1) * pageSize, page * pageSize),
    total: filtered.length,
    page,
    page_size: pageSize,
    request_id: `req-ui01-${page}`,
  }
}

let app: App<Element> | null = null
let host: HTMLDivElement
let router: Router
/** approvals 调用参数逐次记录（wire 口径断言用） */
let calls: Array<Record<string, unknown>> = []

async function flush(): Promise<void> {
  await nextTick()
  await new Promise((r) => setTimeout(r, 0))
  await nextTick()
  await new Promise((r) => setTimeout(r, 0))
}

/** setupState（script setup 绑定代理，ref 自动解包）——视图内部状态只读断言用 */
function setupState(): Record<string, any> {
  return (app as any)._instance.setupState as Record<string, any>
}

function selectText(): string {
  return host.querySelector('[data-test="status-filter"]')?.textContent ?? ''
}

/** 真实用户路径：mousedown 打开下拉（EP select 以 mousedown 触发）→ 点选目标选项 */
async function chooseOption(label: string): Promise<void> {
  const wrapper = host.querySelector('[data-test="status-filter"] .el-select__wrapper') as HTMLElement
  expect(wrapper).toBeTruthy()
  wrapper.dispatchEvent(new MouseEvent('mousedown', { bubbles: true }))
  await flush()
  const items = [...document.querySelectorAll('.el-select-dropdown__item')] as HTMLElement[]
  const target = items.find((el) => el.textContent?.trim() === label)
  expect(target, `下拉选项「${label}」应可见（候选：${items.map((i) => i.textContent?.trim()).join('|')}）`).toBeTruthy()
  target!.click()
  await flush()
}

beforeEach(async () => {
  calls = []
  vi.spyOn(channelsApi, 'get').mockResolvedValue({
    id: CH_ID,
    name: 'UI-01 通道',
    channel_type: 'wecom',
  } as Channel)
  vi.spyOn(channelsApi, 'approvals').mockImplementation(async (_id: string, params?: any) => {
    calls.push({ ...(params ?? {}) })
    return fakePage(params ?? {})
  })
  setActivePinia(createPinia())
  router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/channels', name: 'channels', component: { render: () => null } },
      { path: '/channels/:id/approvals', name: 'channel-approvals', component: { render: () => null } },
    ],
  })
  await router.push(`/channels/${CH_ID}/approvals`)
  await router.isReady()
  host = document.createElement('div')
  document.body.appendChild(host)
  app = createApp(ChannelApprovalsView)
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

describe('UI-01 状态筛选哨兵值（视图级）', () => {
  it('默认 pending：回显「待审批（pending）」且 wire 下发 status=pending', () => {
    expect(selectText()).toContain('待审批（pending）')
    expect(calls.at(-1)).toEqual({ page: 1, page_size: 20, status: 'pending' })
    expect(setupState().rows.map((r: ChannelApproval) => r.id)).toEqual(['apr-u2', 'apr-u1'])
  })

  it('选中「全部状态」：输入框如实显示标签（不回退「请选择」），wire 不下发 status，列表为全量', async () => {
    await chooseOption('全部状态')
    // 核心回归断言：非空哨兵 → 回显标签而非占位符
    expect(selectText()).toContain('全部状态')
    expect(selectText()).not.toContain('请选择')
    // 'all' 绝不能出现在 wire（后端 status pattern 仅五态，下发即 400）
    expect(calls.at(-1)).toEqual({ page: 1, page_size: 20 })
    expect(Object.prototype.hasOwnProperty.call(calls.at(-1), 'status')).toBe(false)
    expect(setupState().rows.map((r: ChannelApproval) => r.id)).toEqual([
      'apr-u6', 'apr-u5', 'apr-u4', 'apr-u3', 'apr-u2', 'apr-u1',
    ])
    expect(host.querySelector('.fa-muted')?.textContent ?? '').toBeTruthy()
    expect(host.textContent).toContain('共 6 条')
  })

  it.each([
    ['待审批（pending）', 'pending', ['apr-u2', 'apr-u1']],
    ['已批准（approved）', 'approved', ['apr-u3']],
    ['已拒绝（rejected）', 'rejected', ['apr-u4']],
    ['已执行（executed）', 'executed', ['apr-u5']],
    ['执行失败（failed）', 'failed', ['apr-u6']],
  ] as Array<[string, ApprovalStatus, string[]]>)(
    '选中「%s」：回显标签、wire status=%s、列表过滤行为不变',
    async (label, status, expectedIds) => {
      await chooseOption(label)
      expect(selectText()).toContain(label)
      expect(selectText()).not.toContain('请选择')
      expect(calls.at(-1)).toEqual({ page: 1, page_size: 20, status })
      expect(setupState().rows.map((r: ChannelApproval) => r.id)).toEqual(expectedIds)
      expect(host.textContent).toContain(`共 ${expectedIds.length} 条`)
    },
  )

  it('全部状态 ↔ 单状态往返切换：query 映射始终正确（先 all 后 executed 再 all）', async () => {
    await chooseOption('全部状态')
    await chooseOption('已执行（executed）')
    expect(calls.at(-1)).toEqual({ page: 1, page_size: 20, status: 'executed' })
    await chooseOption('全部状态')
    expect(calls.at(-1)).toEqual({ page: 1, page_size: 20 })
    expect(selectText()).toContain('全部状态')
    expect(setupState().rows).toHaveLength(6)
  })

  it('空态文案三分支：all→暂无审批记录 / 单状态→该状态下暂无审批记录 / pending→暂无待审批的写任务', async () => {
    vi.mocked(channelsApi.approvals).mockImplementation(async (_id: string, params?: any) => {
      calls.push({ ...(params ?? {}) })
      return { items: [], total: 0, page: 1, page_size: 20, request_id: 'req-empty' }
    })
    await chooseOption('全部状态')
    expect(host.textContent).toContain('暂无审批记录')
    await chooseOption('已执行（executed）')
    expect(host.textContent).toContain('该状态下暂无审批记录')
    await chooseOption('待审批（pending）')
    expect(host.textContent).toContain('暂无待审批的写任务')
  })
})
