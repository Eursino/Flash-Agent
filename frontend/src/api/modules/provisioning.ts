/**
 * v1.2 F1 provisioning API（D5 两步：POST /runtimes 登记 + :provision 建容器）。
 * [WIRE] 契约镜像 backend dc9f660：
 *  - POST /runtimes/{id}:provision（ProvisionCreate，Idempotency-Key 必填，
 *    二次确认 runtime.provision，D8-1 与 recreate 同级）
 *  - POST /runtimes/{id}:deprovision（DeprovisionCreate，D8 卷默认保留；
 *    remove_volumes=true 时二次确认 runtime.deprovision）
 * 物理删除 :purge 见 runtimes.ts（force 仅超管 + runtime.purge_force 确认）。
 * 幂等键/确认头统一走 client.buildConfig（RequestOptions），不重复造轮子。
 */
import { apiPost, type RequestOptions } from '../client'
import type { DeprovisionCreate, Operation, ProvisionCreate } from '../types'

export const provisioningApi = {
  /**
   * 第二步：对已登记（pending）的 Runtime 下发 Node 建容器。
   * 202 → Operation（operation_type=provision）；幂等重放 200 返回原 Operation。
   * 前置闸（先于确认闸）：RUNTIME_REVOKED 409 / NODE_NOT_FOUND / NODE_NOT_ONLINE /
   * NODE_PROVISION_UNSUPPORTED（details.manual_command）/ PROVISION_CAPACITY_EXCEEDED 409。
   * opts.confirmation 必选（SEC-007 runtime.provision）；opts.idempotencyKey 必填。
   */
  provision: (runtimeId: string, body: ProvisionCreate, opts: RequestOptions) =>
    apiPost<Operation>(`/runtimes/${runtimeId}:provision`, body, opts),

  /**
   * 容器清理（不删 Runtime 记录）：pending/revoked/offline 可执行；
   * online/degraded 须先软注销（409 RUNTIME_NOT_REVOKED）。
   * D8：remove_volumes 缺省 false 保留卷；显式 true + volume_names 才删卷
   * （此时 opts.confirmation 必选，SEC-007 runtime.deprovision）。
   * 旧 Node/无 Node → 400 + details.manual_command（人工清理命令，UI 降级出口）。
   */
  deprovision: (runtimeId: string, body: DeprovisionCreate, opts: RequestOptions) =>
    apiPost<Operation>(`/runtimes/${runtimeId}:deprovision`, body, opts),
}