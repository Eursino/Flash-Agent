// @vitest-environment jsdom
/**
 * DEF-015 / WC-006 写审批控制面（真实 MSW handlers × 真实 api client × 真实登录）：
 *  - GET approvals：平铺分页信封、wire 字段集（不暴露 claimed/failed_error/channel_id）、
 *    五态派生过滤、reverse（镜像 _approval_items）、page_size 默认 50、Query 校验 400、
 *    404 CHANNEL_NOT_FOUND、409 CHANNEL_RUNTIME_MISMATCH、503 CHANNEL_RUNTIME_OFFLINE、
 *    权限降级（viewer 可读不可写；tester 无 channels:read → 403 文案逐字）。
 *  - POST approve：批准 executed / 拒绝 rejected / 重放 already_executed（业务写仅一次）/
 *    终态不可翻转 409 ALREADY_DECIDED（details 携带 body）/ failed 重试（MAJOR-01）/
 *    404 APPROVAL_NOT_FOUND（含跨通道 id）/ pydantic 校验矩阵 400（空白 approval_id MINOR-04、
 *    strip 语义、approved bool、timeout 1~600）/ decided_by 服务端取登录用户名（防冒名）/
 *    503 离线 / 成功失败均审计 channel.approve。
 */
import { setActivePinia, createPinia } from 'pinia'
import { afterAll, beforeAll, beforeEach, afterEach, describe, expect, it, vi } from 'vitest'
import { setupServer } from 'msw/node'
import { apiGet, apiPost, http, ApiError } from '@/api/client'
import { channelsApi } from '@/api/modules/channels'
import { authHandlers } from '@/mocks/handlers/auth'
import { resourceHandlers } from '@/mocks/handlers/resources'
import { configHandlers } from '@/mocks/handlers/config'
import { opsHandlers } from '@/mocks/handlers/ops'
import { adminHandlers } from '@/mocks/handlers/admin'
import { deviceHandlers } from '@/mocks/handlers/device'
import { auditEvents, channelApprovals, DEMO_PASSWORD, initDb, type MockChannelApproval } from '@/mocks/db'
import type { ChannelApproval } from '@/api/types'

vi.mock('@/views/LoginView.vue', () => ({ default: { render: () => null } }))

const server = setupServer(
  ...authHandlers,
  ...resourceHandlers,
  ...configHandlers,
  ...opsHandlers,
  ...adminHandlers,
  ...deviceHandlers,
)

/** 审批种子深快照：approve 会原地改状态，用例间必须还原 */
let approvalsSnapshot: MockChannelApproval[] = []

async function login(username: string): Promise<void> {
  await apiPost('/auth/login', { username, password: DEMO_PASSWORD })
}

beforeAll(async () => {
  await initDb()
  server.listen({ onUnhandledRequest: 'error' })
  setActivePinia(createPinia())
  await login('admin')
})
afterAll(() => server.close())
beforeEach(() => {
  approvalsSnapshot = JSON.parse(JSON.stringify(channelApprovals)) as MockChannelApproval[]
})
afterEach(async () => {
  channelApprovals.splice(0, channelApprovals.length, ...JSON.parse(JSON.stringify(approvalsSnapshot)))
  await login('admin')
})

async function expectApiError(p: Promise<unknown>, status: number, code: string): Promise<ApiError> {
  const err = (await p.catch((e: unknown) => e)) as ApiError
  expect(err).toBeInstanceOf(ApiError)
  expect(err.status).toBe(status)
  expect(err.code).toBe(code)
  return err
}

const CH = 'chan-wecom'
const OFFLINE_CH = 'chan-wecom-offline'

describe('GET /channels/:id/approvals（真实 handlers × 真实 client）', () => {
  it('平铺分页信封 + wire 字段集 + reverse（镜像 _approval_items）+ page_size 默认 50', async () => {
    const res = await channelsApi.approvals(CH)
    // apiList 规范化后的 Page 形状（B-01 平铺信封解包，无 data 嵌套）
    expect(Object.keys(res).sort()).toEqual(['items', 'page', 'page_size', 'total'].sort())
    // wire 层原始信封含 request_id（http 直读，不经 apiGet 的 data 解包）
    const raw = (await http.get(`/channels/${CH}/approvals`)).data as Record<string, unknown>
    expect(Object.keys(raw).sort()).toEqual(['items', 'page', 'page_size', 'request_id', 'total'].sort())
    expect(res.total).toBe(7)
    expect(res.page).toBe(1)
    expect(res.page_size).toBe(50)
    // reverse：种子数组 [001..007] → [007,006,005,004,003,002,001]
    expect(res.items.map((a) => a.id)).toEqual([
      'apr-wecom-007', 'apr-wecom-006', 'apr-wecom-005', 'apr-wecom-004',
      'apr-wecom-003', 'apr-wecom-002', 'apr-wecom-001',
    ])
    // wire 字段集逐字镜像 approval_payload（v1.3.1 F3 P1：+decided_*/card_*/AUD 字段；
    // v1.3.1 fe-align 契约 394b7223…：+executed_at）：内部标记不对外暴露
    const wireKeys = Object.keys(res.items[0]).sort()
    expect(wireKeys).toEqual([
      'approval_reason', 'card_recipients', 'card_sent_at', 'card_state', 'card_updated_at',
      'chat_id', 'chat_type', 'created_at', 'decided_actor', 'decided_at', 'decided_by',
      'decided_by_verified', 'decided_via', 'executed', 'executed_at', 'executed_tool_calls', 'expires_at',
      'id', 'msg_id', 'pending_tool_calls', 'result', 'risk_level', 'session_key',
      'status', 'text', 'tool_calls', 'user_id',
    ].sort())
    expect(res.items[0]).not.toHaveProperty('claimed')
    expect(res.items[0]).not.toHaveProperty('failed_error')
    expect(res.items[0]).not.toHaveProperty('channel_id')
    // 派生状态：executed > failed > 存储状态
    const byId = Object.fromEntries(res.items.map((a) => [a.id, a]))
    expect(byId['apr-wecom-001'].status).toBe('pending')
    expect(byId['apr-wecom-003'].status).toBe('executed')
    expect(byId['apr-wecom-004'].status).toBe('rejected')
    expect(byId['apr-wecom-005'].status).toBe('failed')
    // v1.3.1 F3 P1：决策来源全状态历史（wecom_card 与 wecom_command 并列）
    expect(byId['apr-wecom-006'].status).toBe('executed')
    expect(byId['apr-wecom-006'].decided_via).toBe('wecom_card')
    expect(byId['apr-wecom-006'].decided_actor).toBe('li.si')
    expect(byId['apr-wecom-003'].decided_via).toBe('wecom_command')
    // v1.3.1 fe-align（P3-2）：Console 决策真实落库 decided_via='console'（不再 null 推断）
    expect(byId['apr-wecom-004'].decided_via).toBe('console')
    // 四眼自批拒绝态：决策不落库（仍 pending），卡片刷新为 self_forbidden
    expect(byId['apr-wecom-007'].status).toBe('pending')
    expect(byId['apr-wecom-007'].card_state).toBe('self_forbidden')
    expect(byId['apr-wecom-007'].decided_at).toBeNull()
    expect(byId['apr-wecom-007'].decided_by).toBeNull()
    // 任务列表必备四字段
    const p = byId['apr-wecom-001']
    expect(p.user_id).toBe('zhang.san')
    expect(p.chat_id).toBe('finance-group-01')
    expect(p.text).toContain('报销汇总')
    expect(p.created_at).toBeTruthy()
  })

  it('五态派生过滤', async () => {
    const pending = await channelsApi.approvals(CH, { status: 'pending' })
    expect(pending.items.map((a) => a.id)).toEqual(['apr-wecom-007', 'apr-wecom-002', 'apr-wecom-001'])
    const executed = await channelsApi.approvals(CH, { status: 'executed' })
    expect(executed.items.map((a) => a.id)).toEqual(['apr-wecom-006', 'apr-wecom-003'])
    const rejected = await channelsApi.approvals(CH, { status: 'rejected' })
    expect(rejected.items.map((a) => a.id)).toEqual(['apr-wecom-004'])
    const failed = await channelsApi.approvals(CH, { status: 'failed' })
    expect(failed.items.map((a) => a.id)).toEqual(['apr-wecom-005'])
    const approved = await channelsApi.approvals(CH, { status: 'approved' })
    expect(approved.items).toEqual([]) // 005 存储 approved 但派生 failed
  })

  it('分页窗口（先过滤后分页，total 为过滤后总数）', async () => {
    const p1 = await channelsApi.approvals(CH, { page: 1, page_size: 2 })
    expect(p1.items.map((a) => a.id)).toEqual(['apr-wecom-007', 'apr-wecom-006'])
    expect(p1.total).toBe(7)
    const p3 = await channelsApi.approvals(CH, { page: 3, page_size: 2 })
    expect(p3.items.map((a) => a.id)).toEqual(['apr-wecom-003', 'apr-wecom-002'])
    const p4 = await channelsApi.approvals(CH, { page: 4, page_size: 2 })
    expect(p4.items.map((a) => a.id)).toEqual(['apr-wecom-001'])
    const p5 = await channelsApi.approvals(CH, { page: 5, page_size: 2 })
    expect(p5.items).toEqual([])
  })

  it('未知通道 → 404 CHANNEL_NOT_FOUND', async () => {
    const err = await expectApiError(channelsApi.approvals('chan-nope'), 404, 'CHANNEL_NOT_FOUND')
    expect(err.message).toBe('Channel 不存在')
  })

  it('Query 校验 400：status pattern / page ge=1 / page_size 1~100（先于权限与通道查找）', async () => {
    const bad = await expectApiError(channelsApi.approvals(CH, { status: 'bogus' as never }), 400, 'VALIDATION_ERROR')
    expect(bad.message).toBe('请求参数校验失败')
    const fields = (bad.details as { fields: { loc: (string | number)[]; type: string }[] }).fields
    expect(fields[0].loc).toEqual(['query', 'status'])
    expect(fields[0].type).toBe('string_pattern_mismatch')
    await expectApiError(channelsApi.approvals(CH, { page: 0 }), 400, 'VALIDATION_ERROR')
    await expectApiError(channelsApi.approvals(CH, { page_size: 0 }), 400, 'VALIDATION_ERROR')
    // page_size>100：apiList 客户端截断（B-12 既有语义），wire 层约束用 apiGet 直测
    const over = await expectApiError(apiGet(`/channels/${CH}/approvals?page_size=101`), 400, 'VALIDATION_ERROR')
    const overFields = (over.details as { fields: { type: string }[] }).fields
    expect(overFields.some((f) => f.type === 'less_than_equal')).toBe(true)
  })

  it('离线通道 → 503 CHANNEL_RUNTIME_OFFLINE（文案逐字）', async () => {
    const err = await expectApiError(channelsApi.approvals(OFFLINE_CH), 503, 'CHANNEL_RUNTIME_OFFLINE')
    expect(err.message).toBe('Runtime rt-sup-02 控制连接不可用，无法下发通道命令')
  })

  it('runtime_id 显式指定：不存在 404 / 与通道归属不符 409', async () => {
    const nf = await expectApiError(
      channelsApi.approvals(CH, { runtime_id: 'rt-nope' }), 404, 'RUNTIME_NOT_FOUND')
    expect(nf.message).toBe('Runtime 不存在')
    const mm = await expectApiError(
      channelsApi.approvals(CH, { runtime_id: 'rt-sup-02' }), 409, 'CHANNEL_RUNTIME_MISMATCH')
    expect(mm.message).toContain('通道归属 Runtime')
  })

  it('权限降级：viewer 可读（channels:read）；tester 无 channels:read → 403 文案逐字', async () => {
    await login('viewer')
    const res = await channelsApi.approvals(CH, { status: 'pending' })
    expect(res.items.length).toBe(3)
    await login('tester')
    const err = await expectApiError(channelsApi.approvals(CH), 403, 'FORBIDDEN')
    expect(err.message).toBe('缺少权限: channels:read')
  })
})

describe('POST /channels/:id/approve（真实 handlers × 真实 client）', () => {
  it('批准 pending → executed：只执行一次、decided_by 取登录用户名（body 冒名不采信）', async () => {
    const res = await channelsApi.approve(CH, {
      approval_id: 'apr-wecom-001', approved: true, decided_by: 'impostor',
    })
    expect(res.status).toBe('executed')
    expect(res.executed).toBe(true)
    expect(res.message).toBe('审批通过，任务已执行（只执行一次）')
    expect(res.approval!.status).toBe('executed')
    expect(res.approval!.decided_by).toBe('admin')
    expect(res.approval!.result?.reply).toContain('报销汇总')
    expect(res.delivery?.ok).toBe(true)
    // 列表状态同步刷新为 executed
    const list = await channelsApi.approvals(CH, { status: 'executed' })
    expect(list.items.map((a) => a.id)).toContain('apr-wecom-001')
  })

  it('重复批准 executed → 200 already_executed 幂等重放（业务写不重复）', async () => {
    const first = await channelsApi.approve(CH, { approval_id: 'apr-wecom-001', approved: true })
    const replay = await channelsApi.approve(CH, { approval_id: 'apr-wecom-001', approved: true })
    expect(replay.status).toBe('already_executed')
    expect(replay.executed).toBe(true)
    expect(replay.message).toBe('该审批此前已执行，本次未重复执行')
    expect(replay.approval!.result).toEqual(first.approval!.result)
  })

  it('拒绝 pending → rejected；再拒绝/再批准均 409 ALREADY_DECIDED（终态不可翻转，details 携带 body）', async () => {
    const rej = await channelsApi.approve(CH, { approval_id: 'apr-wecom-002', approved: false })
    expect(rej.status).toBe('rejected')
    expect(rej.executed).toBe(false)
    expect(rej.message).toBe('已拒绝该写任务，未执行业务写')
    const again = await expectApiError(
      channelsApi.approve(CH, { approval_id: 'apr-wecom-002', approved: false }), 409, 'ALREADY_DECIDED')
    expect(again.message).toBe('该审批已被决策，本次未改变状态')
    expect((again.details as { status: string }).status).toBe('already_decided')
    await expectApiError(
      channelsApi.approve(CH, { approval_id: 'apr-wecom-002', approved: true }), 409, 'ALREADY_DECIDED')
    // 拒绝后列表派生 rejected，且未产生 result（未执行业务写）
    const list = await channelsApi.approvals(CH, { status: 'rejected' })
    const item = list.items.find((a) => a.id === 'apr-wecom-002') as ChannelApproval
    expect(item.result).toBeNull()
  })

  it('failed 项可再次批准重试（MAJOR-01）；failed 项拒绝 → 409 ALREADY_DECIDED', async () => {
    const retry = await channelsApi.approve(CH, { approval_id: 'apr-wecom-005', approved: true })
    expect(retry.status).toBe('executed')
    expect(retry.approval!.status).toBe('executed')
    expect(retry.approval!.result?.reply).toContain('发票明细')
    // 还原快照后验证 failed 拒绝分支
    channelApprovals.splice(0, channelApprovals.length, ...JSON.parse(JSON.stringify(approvalsSnapshot)))
    await expectApiError(
      channelsApi.approve(CH, { approval_id: 'apr-wecom-005', approved: false }), 409, 'ALREADY_DECIDED')
  })

  it('未知 approval_id / 跨通道 id → 404 APPROVAL_NOT_FOUND（details.result.error_code）', async () => {
    const err = await expectApiError(
      channelsApi.approve(CH, { approval_id: 'apr-nope', approved: true }), 404, 'APPROVAL_NOT_FOUND')
    expect(err.message).toBe('通道命令失败')
    expect((err.details as { result: { error_code: string } }).result.error_code).toBe('APPROVAL_NOT_FOUND')
    // apr-offline-001 属于离线通道，不属于 chan-wecom
    await expectApiError(
      channelsApi.approve(CH, { approval_id: 'apr-offline-001', approved: true }), 404, 'APPROVAL_NOT_FOUND')
  })

  it('pydantic 校验矩阵 400（空白 approval_id MINOR-04 / bool / timeout 边界）', async () => {
    const cases: [Record<string, unknown>, string][] = [
      [{ approved: true }, 'missing'],                                        // approval_id 缺失
      [{ approval_id: 'apr-wecom-001' }, 'missing'],                          // approved 缺失
      [{ approval_id: '', approved: true }, 'string_too_short'],
      [{ approval_id: '   ', approved: true }, 'value_error'],                // 空白串（MINOR-04）
      [{ approval_id: 'x'.repeat(65), approved: true }, 'string_too_long'],
      [{ approval_id: 'apr-wecom-001', approved: 'true' }, 'bool_type'],
      [{ approval_id: 'apr-wecom-001', approved: true, timeout_seconds: 0 }, 'greater_than_equal'],
      [{ approval_id: 'apr-wecom-001', approved: true, timeout_seconds: 601 }, 'less_than_equal'],
    ]
    for (const [body, type] of cases) {
      const err = await expectApiError(
        apiPost(`/channels/${CH}/approve`, body), 400, 'VALIDATION_ERROR')
      const fields = (err.details as { fields: { type: string }[] }).fields
      expect(fields.some((f) => f.type === type), JSON.stringify(body)).toBe(true)
    }
    // 空白 approval_id 的 value_error 文案逐字
    const blank = await expectApiError(
      apiPost(`/channels/${CH}/approve`, { approval_id: '  ', approved: true }), 400, 'VALIDATION_ERROR')
    const blankFields = (blank.details as { fields: { msg: string }[] }).fields
    expect(blankFields.some((f) => f.msg === 'Value error, approval_id 不能为空白字符串')).toBe(true)
  })

  it('approval_id strip 语义：两端空白合法值 → 200 executed', async () => {
    const res = await channelsApi.approve(CH, { approval_id: ' apr-wecom-001 ', approved: true })
    expect(res.status).toBe('executed')
    expect(res.approval_id).toBe('apr-wecom-001')
  })

  it('离线通道批准 → 503 CHANNEL_RUNTIME_OFFLINE；runtime_id 不符 → 409', async () => {
    const err = await expectApiError(
      channelsApi.approve(OFFLINE_CH, { approval_id: 'apr-offline-001', approved: true }),
      503, 'CHANNEL_RUNTIME_OFFLINE')
    expect(err.message).toBe('Runtime rt-sup-02 控制连接不可用，无法下发通道命令')
    await expectApiError(
      apiPost(`/channels/${CH}/approve?runtime_id=rt-sup-02`, { approval_id: 'apr-wecom-001', approved: true }),
      409, 'CHANNEL_RUNTIME_MISMATCH')
  })

  it('权限降级：viewer 批准 → 403「需要全局范围权限: channels:write」（文案逐字）', async () => {
    await login('viewer')
    const err = await expectApiError(
      channelsApi.approve(CH, { approval_id: 'apr-wecom-001', approved: true }), 403, 'FORBIDDEN')
    expect(err.message).toBe('需要全局范围权限: channels:write')
    // 状态未被改变
    const list = await channelsApi.approvals(CH, { status: 'pending' })
    expect(list.items.map((a) => a.id)).toContain('apr-wecom-001')
  })

  it('审计：成功/失败决策均留痕 channel.approve（含 channel_id + approval_id）', async () => {
    const before = auditEvents.filter((e) => e.action === 'channel.approve').length
    await channelsApi.approve(CH, { approval_id: 'apr-wecom-001', approved: true })
    await channelsApi.approve(CH, { approval_id: 'apr-wecom-002', approved: false }).catch(() => undefined)
    await expectApiError(
      channelsApi.approve(CH, { approval_id: 'apr-nope', approved: true }), 404, 'APPROVAL_NOT_FOUND')
    const events = auditEvents.filter((e) => e.action === 'channel.approve')
    expect(events.length).toBe(before + 3)
    const outcomes = events.slice(0, 3).map((e) => e.outcome)
    expect(outcomes).toContain('success')
    expect(outcomes).toContain('failure')
    for (const e of events.slice(0, 3)) {
      const detail = e.detail as { channel_id: string; approval_id: string }
      expect(detail.channel_id).toBe(CH)
      expect(detail.approval_id).toBeTruthy()
    }
  })
})
