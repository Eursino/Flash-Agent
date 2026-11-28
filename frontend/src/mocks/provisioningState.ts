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
  READY_NODE_STATUSES,
  containerPresenceFromLedger,
  runtimeTeardownCommand,
  type ContainerStateLike,
} from '@/utils/provisioning'
import { nodes, operations, runtimes } from './db'

/** 容量上限单一事实源 = utils/provisioning.nodeCapacity（MAJOR-2 收敛：契约 NodeOut
 *  无容量字段，上限服务端配置默认 3；不读契约外 runtime_slots 假象能力位）。 */
export { nodeCapacity } from '@/utils/provisioning'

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

/** W4-FIX 镜像对齐：逐字镜像 backend 45eb61d shared/protocols/provisioning.py::manual_fallback。
 *  - provision：endpoint=/runtimes/{id}/enrollment，command="" 刻意（message 引导去
 *    enrollment 取 docker run 命令，MAJOR-3 不渲染空命令框）；
 *  - deprovision：endpoint 同为 /runtimes/{id}/enrollment（MANUAL_FALLBACK_ENDPOINT 恒定），command=runtime_teardown_command
 *    （默认保留卷；删卷需显式卷名）——复用 utils 同源派生，不再由调用方传命令字符串；
 *  - code 空/纯空白 → NODE_PROVISION_UNSUPPORTED（后端 (error_code or "").strip() or …）；
 *  - reason = str(detail).strip()[:300]，空 reason 回退 code；
 *  - runtime_id 空 → endpoint 保留 {runtime_id} 模板占位（后端同行为）。 */
export function manualFallback(
  runtimeId: string | null | undefined,
  operationType: 'provision' | 'deprovision',
  code: string,
  detail: string,
  opts?: { removeVolumes?: boolean; volumeNames?: string[] | null },
): Record<string, unknown> {
  const isProvision = operationType === 'provision'
  // 后端 endpoint=MANUAL_FALLBACK_ENDPOINT 恒定（两种 operation_type 均 /enrollment；
  // deprovision 分支只改 command/message）；契约无 /deprovision 路径（真实为 :deprovision 动作式）
  const endpoint = `/api/v1/runtimes/${runtimeId || '{runtime_id}'}/enrollment`
  const resolvedCode = code.trim() || 'NODE_PROVISION_UNSUPPORTED'
  const oldNode = resolvedCode === 'NODE_PROVISION_UNSUPPORTED'
  const reason = detail.trim().slice(0, 300)
  const prefix = reason || resolvedCode
  const command = isProvision
    ? ''
    : runtimeId
      ? runtimeTeardownCommand(runtimeId, {
          removeVolumes: opts?.removeVolumes === true,
          volumeNames: opts?.volumeNames ?? undefined,
        })
      : ''
  // 旧 Node（code==NODE_PROVISION_UNSUPPORTED）专门文案，不拼 detail（后端 old_node 分支）
  const message = isProvision
    ? oldNode
      ? `Node 未声明 container_provision 能力（旧 Node），无法自动 provisioning：请改用人工部署命令（POST ${endpoint} 获取 docker run 命令），Runtime 注册流不受影响`
      : `自动 provisioning 失败（${prefix}）：可在 Console 重试 provisioning，或改用人工部署命令（POST ${endpoint} 获取 docker run 命令），Runtime 注册流不受影响`
    : oldNode
      ? 'Node 未声明 container_provision 能力（旧 Node），无法自动 deprovision：请在目标主机执行人工清理命令（默认保留数据卷）'
      : `自动 deprovision 失败（${prefix}）：请在目标主机执行人工清理命令（默认保留数据卷；删卷需显式 remove_volumes=true 并二次确认）`
  return { operation_type: operationType, endpoint, code: resolvedCode, message, command }
}

export { nodes }