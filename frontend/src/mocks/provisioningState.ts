/**
 * v1.2 F1 provisioning Mock 共享状态（W2-9-UI 补齐：前卡基础层只落了契约/纯逻辑，
 * MSW :provision/:deprovision handlers 实测缺失，本卡按后端真源补齐供 UI 证伪）。
 * [WIRE] 镜像 backend t_67cac4db：
 *  - console/services/provision_service.py（Node 前置闸 / 容量预检 / 拒绝审计）
 *  - console/services/deprovision_service.py（container_state 操作账本口径 /
 *    ensure_node_ready 人工回退 / ensure_force_purge_allowed 超管闸）
 *  - shared/protocols/enrollment.py（teardown 命令，不含令牌）
 * 判定顺序与错误码/文案逐字同源；纯逻辑推导复用 src/utils/provisioning.ts（禁重做）。
 */
import type { NodeInfo } from '@/api/types'
import {
  CAPABILITY_CONTAINER_PROVISION,
  DEFAULT_NODE_CAPACITY,
  READY_NODE_STATUSES,
  containerPresenceFromLedger,
  runtimeTeardownCommand,
  type ContainerStateLike,
} from '@/utils/provisioning'
import { nodes, operations, runtimes } from './db'

/** 容量上限：mock 以 Node 能力位 runtime_slots:N 表达（种子 node-a/b=8），
 *  无能力位时回落 settings.node_default_capacity 缺省 3（与后端一致）。 */
export function nodeCapacity(node: NodeInfo): number {
  const slot = (node.capabilities ?? []).find((c) => c.startsWith('runtime_slots:'))
  const n = slot ? Number(slot.split(':')[1]) : NaN
  return Number.isFinite(n) && n > 0 ? n : DEFAULT_NODE_CAPACITY
}

/** [WIRE] provision_service.managed_runtime_count：同 Node 且未注销的 Runtime 行数 */
export function managedRuntimeCount(nodeId: string, excludeRuntimeId?: string): number {
  return runtimes.filter(
    (r) => r.node_id === nodeId && r.status !== 'revoked' && r.id !== excludeRuntimeId,
  ).length
}

export interface ContainerStateFull extends ContainerStateLike {
  provision_operation_id: string | null
  provision_status: string | null
  deprovision_operation_id: string | null
  deprovision_status: string | null
}

/** [WIRE] deprovision_service.container_state：操作账本推断，不依赖 Node 在线 */
export function containerStateFor(runtimeId: string): ContainerStateFull {
  const ledger = operations.filter((o) => o.runtime_id === runtimeId)
  const base = containerPresenceFromLedger(runtimeId, ledger)
  const rows = ledger
    .filter((o) => o.operation_type === 'provision' || o.operation_type === 'deprovision')
    .sort((a, b) => (a.created_at < b.created_at ? 1 : -1))
  const provision = rows.find((o) => o.operation_type === 'provision')
  const deprovision = rows.find((o) => o.operation_type === 'deprovision')
  return {
    ...base,
    provision_operation_id: provision?.id ?? null,
    provision_status: provision?.status ?? null,
    deprovision_operation_id: deprovision?.id ?? null,
    deprovision_status: deprovision?.status ?? null,
  }
}

export interface GateFailure {
  status: number
  code: string
  message: string
  details?: Record<string, unknown>
}

/** [WIRE] provision_service.ensure_node_ready：存在→在线→能力位（容量在路由层预检）。
 *  provision 拒绝 details 不含 manual_command（后端同口径：人工部署走注册令牌页）。 */
export function nodeGateForProvision(node: NodeInfo | undefined): GateFailure | null {
  if (!node) {
    return { status: 400, code: 'NODE_NOT_FOUND', message: 'Runtime 未绑定 Node，无法自动 provisioning' }
  }
  if (!READY_NODE_STATUSES.includes(node.status)) {
    return {
      status: 400,
      code: 'NODE_NOT_ONLINE',
      message: `Node 不在线，无法 provisioning（不排队等上线，避免令牌过期）`,
      details: { node_id: node.id, status: node.status },
    }
  }
  if (!(node.capabilities ?? []).includes(CAPABILITY_CONTAINER_PROVISION)) {
    return {
      status: 400,
      code: 'NODE_PROVISION_UNSUPPORTED',
      message: 'Node 未声明 container_provision 能力（旧 Node）：请改用人工部署命令',
      details: { node_id: node.id, capabilities: node.capabilities ?? [] },
    }
  }
  return null
}

/** [WIRE] deprovision_service.ensure_node_ready：拒绝时 details.manual_command
 *  与自动 provisioning 的容器名/卷名同源（teardown 命令不含任何令牌）。 */
export function nodeGateForDeprovision(
  node: NodeInfo | undefined,
  runtimeId: string,
  removeVolumes: boolean,
  volumeNames: readonly string[],
): GateFailure | null {
  const fallback = runtimeTeardownCommand(runtimeId, {
    removeVolumes,
    volumeNames: volumeNames.length ? volumeNames : undefined,
  })
  if (!node) {
    return {
      status: 400,
      code: 'NODE_NOT_FOUND',
      message: 'Runtime 未绑定 Node，无法自动 deprovision：请在目标主机执行 manual_command',
      details: { manual_command: fallback },
    }
  }
  if (!READY_NODE_STATUSES.includes(node.status)) {
    return {
      status: 400,
      code: 'NODE_NOT_ONLINE',
      message: `Node 不在线（${node.status}），无法自动 deprovision：请在目标主机执行 manual_command`,
      details: { node_id: node.id, status: node.status, manual_command: fallback },
    }
  }
  if (!(node.capabilities ?? []).includes(CAPABILITY_CONTAINER_PROVISION)) {
    return {
      status: 400,
      code: 'NODE_PROVISION_UNSUPPORTED',
      message:
        'Node 未声明 container_provision 能力（旧 Node），无法自动 deprovision：请在目标主机执行 manual_command',
      details: { node_id: node.id, capabilities: node.capabilities ?? [], manual_command: fallback },
    }
  }
  return null
}

/** [WIRE] deprovision_service.ensure_force_purge_allowed：force 仅 system_admin */
export function forcePurgeGate(roles: readonly string[]): GateFailure | null {
  if (!roles.includes('system_admin')) {
    return {
      status: 403,
      code: 'PURGE_FORCE_FORBIDDEN',
      message: '强制物理删除（force=true）仅限系统管理员：容器可能仍在运行，需要有人为后果负责',
      details: { required_role: 'system_admin' },
    }
  }
  return null
}

/** 失败人工出口（设计 §4.7 result_json.manual_fallback 形状；FE parseManualFallback 同源） */
export function manualFallback(
  runtimeId: string,
  operationType: 'provision' | 'deprovision',
  code: string,
  message: string,
  command: string,
): Record<string, unknown> {
  return {
    code,
    operation_type: operationType,
    endpoint: `POST /api/v1/runtimes/${runtimeId}:${operationType}`,
    message,
    command,
  }
}

export { nodes }