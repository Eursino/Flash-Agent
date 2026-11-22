/**
 * 状态机单测（需求 §7.6 / §6.3）：
 * - 操作状态五态展示：已接受/进行中/成功/失败/未知
 * - 合法迁移与终态；unknown/reconcile_required 不得显示为成功
 * - 高风险操作清单（重启确认对话框依赖）
 */
import { describe, expect, it } from 'vitest'
import type { ConfigVersionStatus, DeviceStatus, OperationStatus, TestStatus } from '@/api/types'
import {
  APPLY_TRANSITIONS,
  CONFIG_VERSION_DISPLAY,
  CONFIG_VERSION_TRANSITIONS,
  DEVICE_STATUS_DISPLAY,
  DEVICE_TRANSITIONS,
  HIGH_RISK_OPERATIONS,
  OPERATION_DISPLAY,
  OPERATION_TERMINAL,
  OPERATION_TRANSITIONS,
  OPERATION_TYPE_LABELS,
  RECONCILE_DISPLAY,
  TEST_DISPLAY,
  TEST_TERMINAL,
  TEST_TRANSITIONS,
  canTransition,
  isTerminalOperation,
  isTerminalTest,
  isUncertainOperation,
  phaseLabel,
} from '@/utils/stateMachine'

describe('Runtime/Node 设备状态机', () => {
  it('展示标签覆盖全部五态', () => {
    const statuses: DeviceStatus[] = ['pending', 'online', 'degraded', 'offline', 'revoked']
    for (const s of statuses) {
      expect(DEVICE_STATUS_DISPLAY[s].label).toBeTruthy()
      expect(['success', 'warning', 'danger', 'info', 'primary']).toContain(DEVICE_STATUS_DISPLAY[s].tag)
    }
    expect(DEVICE_STATUS_DISPLAY.online.tag).toBe('success')
    expect(DEVICE_STATUS_DISPLAY.offline.tag).toBe('danger')
    expect(DEVICE_STATUS_DISPLAY.degraded.tag).toBe('warning')
  })
  it('pending 可上线；revoked 为终态', () => {
    expect(canTransition(DEVICE_TRANSITIONS, 'pending', 'online')).toBe(true)
    expect(canTransition(DEVICE_TRANSITIONS, 'offline', 'online')).toBe(true)
    expect(DEVICE_TRANSITIONS.revoked).toEqual([])
    expect(canTransition(DEVICE_TRANSITIONS, 'revoked', 'online')).toBe(false)
  })
  it('online 不能退回 pending', () => {
    expect(canTransition(DEVICE_TRANSITIONS, 'online', 'pending')).toBe(false)
  })
})

describe('配置版本生命周期（draft→validated→published；retired 为 DB CHECK 终态，无 API 驱动迁移）', () => {
  it('草稿不能直接发布（必须先校验）', () => {
    expect(canTransition(CONFIG_VERSION_TRANSITIONS, 'draft', 'published')).toBe(false)
    expect(canTransition(CONFIG_VERSION_TRANSITIONS, 'draft', 'validated')).toBe(true)
    expect(canTransition(CONFIG_VERSION_TRANSITIONS, 'validated', 'published')).toBe(true)
  })
  it('published 派生生命周期（BUG-R4-001：version_lifecycle 产出 applying/applied/failed/rolled_back）', () => {
    expect(CONFIG_VERSION_TRANSITIONS.published).toEqual(['applying'])
    expect(canTransition(CONFIG_VERSION_TRANSITIONS, 'published', 'draft')).toBe(false)
    expect(canTransition(CONFIG_VERSION_TRANSITIONS, 'applying', 'applied')).toBe(true)
    expect(canTransition(CONFIG_VERSION_TRANSITIONS, 'applying', 'failed')).toBe(true)
    expect(canTransition(CONFIG_VERSION_TRANSITIONS, 'applied', 'rolled_back')).toBe(true)
    expect(canTransition(CONFIG_VERSION_TRANSITIONS, 'failed', 'rolled_back')).toBe(true)
    expect(canTransition(CONFIG_VERSION_TRANSITIONS, 'rolled_back', 'applying')).toBe(true)
  })
  it('retired 为 DB CHECK 终态（models.py status IN draft/validated/published/retired），无迁移', () => {
    expect(CONFIG_VERSION_TRANSITIONS.retired).toEqual([])
    expect(canTransition(CONFIG_VERSION_TRANSITIONS, 'published', 'retired')).toBe(false)
  })
  it('展示标签：八态全覆盖（含 applied=已应用，消除「未知」回退）', () => {
    const labels = (Object.keys(CONFIG_VERSION_DISPLAY) as ConfigVersionStatus[]).map(
      (s) => CONFIG_VERSION_DISPLAY[s].label,
    )
    expect(labels).toEqual(['草稿', '已校验', '已发布', '应用中', '已应用', '应用失败', '已回滚', '已停用'])
    expect(CONFIG_VERSION_DISPLAY.applied.tag).toBe('success')
  })
})

describe('配置应用对账状态（desired/applied）', () => {
  it('pending→applying→applied/failed', () => {
    expect(canTransition(APPLY_TRANSITIONS, 'pending', 'applying')).toBe(true)
    expect(canTransition(APPLY_TRANSITIONS, 'applying', 'applied')).toBe(true)
    expect(canTransition(APPLY_TRANSITIONS, 'applying', 'failed')).toBe(true)
    expect(canTransition(APPLY_TRANSITIONS, 'pending', 'applied')).toBe(false)
  })
  it('applied/failed 可回滚或重新应用', () => {
    expect(canTransition(APPLY_TRANSITIONS, 'applied', 'rolled_back')).toBe(true)
    expect(canTransition(APPLY_TRANSITIONS, 'failed', 'applying')).toBe(true)
    expect(canTransition(APPLY_TRANSITIONS, 'rolled_back', 'applying')).toBe(true)
  })
  it('对账展示含漂移与未知（不虚假实时）', () => {
    expect(RECONCILE_DISPLAY.drift.tag).toBe('warning')
    expect(RECONCILE_DISPLAY.unknown.label).toBe('未知')
    expect(RECONCILE_DISPLAY.in_sync.tag).toBe('success')
  })
})

describe('Operation 状态机（§6.3 操作五态 + OPS-002）', () => {
  it('五态展示标签：已接受/进行中/成功/失败/未知', () => {
    expect(OPERATION_DISPLAY.accepted.label).toBe('已接受')
    expect(OPERATION_DISPLAY.running.label).toBe('进行中')
    expect(OPERATION_DISPLAY.succeeded.label).toBe('成功')
    expect(OPERATION_DISPLAY.failed.label).toBe('失败')
    expect(OPERATION_DISPLAY.unknown.label).toBe('未知')
  })
  it('正常路径 queued→accepted→running→succeeded', () => {
    expect(canTransition(OPERATION_TRANSITIONS, 'queued', 'accepted')).toBe(true)
    expect(canTransition(OPERATION_TRANSITIONS, 'accepted', 'running')).toBe(true)
    expect(canTransition(OPERATION_TRANSITIONS, 'running', 'succeeded')).toBe(true)
  })
  it('running 可进入 unknown（网络中断），unknown 需对账', () => {
    expect(canTransition(OPERATION_TRANSITIONS, 'running', 'unknown')).toBe(true)
    expect(canTransition(OPERATION_TRANSITIONS, 'unknown', 'reconcile_required')).toBe(true)
    expect(canTransition(OPERATION_TRANSITIONS, 'reconcile_required', 'succeeded')).toBe(true)
  })
  it('非法迁移被拒绝（queued 不能直接 succeeded）', () => {
    expect(canTransition(OPERATION_TRANSITIONS, 'queued', 'succeeded')).toBe(false)
    expect(canTransition(OPERATION_TRANSITIONS, 'accepted', 'succeeded')).toBe(false)
  })
  it('终态集合正确且无出边', () => {
    expect([...OPERATION_TERMINAL].sort()).toEqual(['cancelled', 'failed', 'succeeded', 'timed_out'])
    for (const s of OPERATION_TERMINAL) {
      expect(OPERATION_TRANSITIONS[s]).toEqual([])
      expect(isTerminalOperation(s)).toBe(true)
    }
    expect(isTerminalOperation('running')).toBe(false)
    expect(isTerminalOperation('unknown')).toBe(false)
  })
  it('unknown/reconcile_required 属于不确定态，不得显示为成功（OPS-007）', () => {
    expect(isUncertainOperation('unknown')).toBe(true)
    expect(isUncertainOperation('reconcile_required')).toBe(true)
    expect(isUncertainOperation('succeeded')).toBe(false)
    expect(isUncertainOperation('failed')).toBe(false)
    expect(OPERATION_DISPLAY.unknown.tag).not.toBe('success')
    expect(OPERATION_DISPLAY.reconcile_required.tag).not.toBe('success')
  })
  it('高风险操作需要二次确认（重启/重建/升级/停止/回滚）', () => {
    for (const op of ['restart', 'recreate', 'upgrade', 'stop', 'rollback']) {
      expect(HIGH_RISK_OPERATIONS).toContain(op)
      expect(OPERATION_TYPE_LABELS[op]).toBeTruthy()
    }
    expect(HIGH_RISK_OPERATIONS).not.toContain('config_apply')
  })
  it('阶段标签含健康检查（重启成功判定依赖）', () => {
    expect(phaseLabel('health_check')).toBe('健康检查')
    expect(phaseLabel('draining')).toBe('排空在途任务')
    expect(phaseLabel('')).toBe('等待调度')
    expect(phaseLabel('custom_phase')).toBe('custom_phase')
  })
})

describe('Test 状态机（L1~L5）', () => {
  it('queued→running→终态', () => {
    expect(canTransition(TEST_TRANSITIONS, 'queued', 'running')).toBe(true)
    expect(canTransition(TEST_TRANSITIONS, 'running', 'succeeded')).toBe(true)
    expect(canTransition(TEST_TRANSITIONS, 'running', 'timed_out')).toBe(true)
    expect(canTransition(TEST_TRANSITIONS, 'queued', 'succeeded')).toBe(false)
  })
  it('终态集合与判断', () => {
    const terminals: TestStatus[] = ['succeeded', 'failed', 'timed_out', 'cancelled']
    expect([...TEST_TERMINAL].sort()).toEqual([...terminals].sort())
    for (const s of terminals) {
      expect(isTerminalTest(s)).toBe(true)
      expect(TEST_TRANSITIONS[s]).toEqual([])
    }
    expect(isTerminalTest('running')).toBe(false)
  })
  it('展示标签完整', () => {
    expect(TEST_DISPLAY.running.label).toBe('进行中')
    expect(TEST_DISPLAY.succeeded.tag).toBe('success')
    expect(TEST_DISPLAY.failed.tag).toBe('danger')
  })
})

describe('canTransition 通用防御', () => {
  it('未知源状态返回 false 而不是抛错', () => {
    expect(canTransition(OPERATION_TRANSITIONS, 'bogus' as OperationStatus, 'running')).toBe(false)
  })
})