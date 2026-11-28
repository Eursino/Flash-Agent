/**
 * v1.2 F1 provisioning 前端纯逻辑（设计 01_node_provisioning.md）。
 * [WIRE] 与后端 dc9f660 同源：
 *  - shared/protocols/provisioning.py（能力常量 / 错误码 / manual_fallback）
 *  - shared/protocols/enrollment.py（容器/卷命名 + teardown 命令）
 *  - console/services/provision_service.py / deprovision_service.py（前置闸）
 *  - node/provisioner.py PHASE_ORDER（阶段序列，UI 逐字对齐）
 * 本模块只做纯函数推导，不发请求、不依赖 Vue —— 供向导/MSW/单测三方共用。
 */
import type { DeprovisionCreate, ManualFallback, NodeInfo, ProvisionCreate } from '@/api/types'

// --- 能力与就绪常量（镜像 shared/protocols/provisioning.py） -------------------

/** [WIRE] provisioning 能力位：旧 Node 无此能力 → NODE_PROVISION_UNSUPPORTED */
export const CAPABILITY_CONTAINER_PROVISION = 'container_provision'

/** [WIRE] NODE_BASE_CAPABILITIES（不含 container_provision 的旧能力集） */
export const NODE_BASE_CAPABILITIES: readonly string[] = ['docker_api', 'supervisor', 'labels']

/** [WIRE] provision_service.READY_NODE_STATUSES：online/degraded 才可下发 */
export const READY_NODE_STATUSES: readonly string[] = ['online', 'degraded']

/** [WIRE] settings.node_default_capacity 缺省 3（一 Node 多 Runtime，D4） */
export const DEFAULT_NODE_CAPACITY = 3

/** [WIRE] deprovision_service.ALLOWED_RUNTIME_STATUSES（online/degraded 须先软注销） */
export const DEPROVISIONABLE_RUNTIME_STATUSES: readonly string[] = ['pending', 'revoked', 'offline']

/** [WIRE] provision BODY_KEYS（extra=allow，未知键 → 400 PROVISION_PARAMS_INVALID） */
export const PROVISION_BODY_KEYS: readonly string[] = ['image', 'timeout_seconds', 'idempotency_key']

/** [WIRE] deprovision BODY_KEYS（未知键 → 400 DEPROVISION_PARAMS_INVALID） */
export const DEPROVISION_BODY_KEYS: readonly string[] = ['remove_volumes', 'volume_names', 'idempotency_key']

/** [WIRE] 在途操作状态（assert_no_open_operation → 409 OPERATION_IN_PROGRESS） */
export const OPEN_OPERATION_STATUSES: readonly string[] = ['queued', 'accepted', 'running', 'unknown']

/** [WIRE] 容器存在性判定：provision 处于这些状态视为「容器可能在」 */
export const CONTAINER_PRESENT_STATUSES: readonly string[] = ['succeeded', 'unknown', 'reconcile_required']

// --- 阶段序列（镜像 node/provisioner.py PHASE_ORDER，UI 逐字对齐） -------------

/** [WIRE] provision 主干阶段（无卷时 volume_* 报 skipped；image_pulling 仅
 * image_pull_policy != Never 时出现，D14 默认 Never 不拉取）。 */
export const PROVISION_PHASE_ORDER: readonly string[] = [
  'accepted',
  'image_present',
  'volume_preparing',
  'volume_initializing',
  'container_creating',
  'container_starting',
  'health_checking',
  'online',
]

/** [WIRE] deprovision 阶段（node/supervisor.py PHASE_DEPROVISIONING/DEPROVISIONED） */
export const DEPROVISION_PHASE_ORDER: readonly string[] = ['accepted', 'deprovisioning', 'deprovisioned']

/** 阶段中文文案（展示层；未知阶段原样回退，M-04） */
export const PROVISION_PHASE_LABELS: Record<string, string> = {
  accepted: '已接受',
  image_present: '镜像就绪',
  image_pulling: '拉取镜像',
  volume_preparing: '准备数据卷',
  volume_initializing: '初始化数据卷',
  container_creating: '创建容器',
  container_starting: '启动容器',
  health_checking: '健康检查',
  online: '上线完成',
  deprovisioning: '清理容器',
  deprovisioned: '清理完成',
  failed: '失败',
  reconcile_required: '待对账',
}

export function provisionPhaseLabel(phase: string): string {
  return PROVISION_PHASE_LABELS[phase] ?? phase
}

// --- Node 约束提示（人工选择 + 容量/能力约束，设计 §6.1） ----------------------

export interface NodeProvisionSupport {
  /** 是否可下发 provisioning（所有硬约束通过） */
  supported: boolean
  /** 不可用/降级原因（逐条展示给操作人；空 = 完全就绪） */
  reasons: string[]
  /** 容量提示：已用/上限（活跃受管口径：同 Node 非 revoked Runtime 行，排除待供给目标） */
  used: number
  capacity: number
}

/**
 * 容量上限单一事实源（MAJOR-2 收敛 capacityOf/nodeCapacity 两份实现）：契约 NodeOut
 * 无容量字段，上限由服务端 settings.FA_NODE_MAX_RUNTIMES 配置（缺省 DEFAULT_NODE_CAPACITY=3）。
 * 前端不读契约外 runtime_slots 能力位；视图与 mock handler 共用本函数，避免漂移。
 */
export function nodeCapacity(_node: NodeInfo): number {
  return DEFAULT_NODE_CAPACITY
}

/**
 * [WIRE] 镜像 backend 45eb61d provision_service.managed_runtime_count（P2-2a）：
 * 同 Node 且 status != revoked 的 Runtime 行数，排除待供给目标自身。
 * **活跃受管口径的单一事实源**：NodeOut.runtime_count/runtime_ids 是服务端全量行
 * 派生统计（含已注销/历史），只作展示参考，不得用于容量判定（P3-1「6/5/3」漂移根因）。
 * GET /runtimes 列表即此 population（后端 list_runtimes 默认排除 revoked，前端再显式
 * 过滤一次兜底旧 mock/缓存数据）。
 */
export function activeManagedCount(
  rows: ReadonlyArray<{ id?: string | null; node_id?: string | null; status?: string | null }>,
  nodeId: string,
  excludeRuntimeId?: string | null,
): number {
  return rows.filter(
    (r) =>
      r.node_id === nodeId &&
      r.status !== 'revoked' &&
      (!excludeRuntimeId || r.id !== excludeRuntimeId),
  ).length
}

/**
 * 评估 Node 是否可承接 provisioning。镜像 provision_service.ensure_node_ready
 * 的判定顺序：状态就绪 → 能力位 → Docker TLS（OBS-N1）→ 容量。
 * degraded 状态本身可下发（READY_NODE_STATUSES 含 degraded），但 docker_tls
 * 降级（degraded=true / state != ok 且已配置）时容器动作 fail-closed，需提示。
 */
export function nodeProvisionSupport(node: NodeInfo, managedCount: number, capacity = DEFAULT_NODE_CAPACITY): NodeProvisionSupport {
  const reasons: string[] = []
  const caps = node.capabilities ?? []
  // W4-FIX P3-1（镜像 45eb61d ensure_capacity）：managedCount 由调用方以
  // activeManagedCount（活跃 Runtime 行，非 revoked，排除待供给目标）计算传入；
  // 不再读 NodeOut.runtime_count/runtime_ids（全量行含已注销/历史 → 口径漂移）。
  const used = Math.max(0, managedCount)
  if (!READY_NODE_STATUSES.includes(node.status)) {
    reasons.push(`Node 状态为 ${node.status}，仅 online/degraded 可下发`)
  }
  if (!caps.includes(CAPABILITY_CONTAINER_PROVISION)) {
    reasons.push('旧版 Node：缺少 container_provision 能力，需人工部署命令回退')
  }
  const tls = node.docker_tls
  if (node.degraded || (tls && tls.degraded)) {
    reasons.push('Node 处于降级态（degraded），容器动作可能被 fail-closed 拒绝')
  }
  if (tls && tls.state !== 'ok' && tls.state !== 'not_configured') {
    reasons.push(`Docker TLS 摘要异常（${tls.state}）：${tls.detail || '请检查 Node 证书配置'}`)
  }
  if (used >= capacity) {
    reasons.push(`容量已满（${used}/${capacity}），请先清理或选择其他 Node`)
  }
  return { supported: reasons.length === 0, reasons, used, capacity }
}

// --- 命名派生（镜像 shared/protocols/enrollment.py，逐字同源） -----------------

/** [WIRE] _short_id：runtime_id 小写后取前 8 个字母数字 */
export function runtimeShortId(runtimeId: string): string {
  return runtimeId.toLowerCase().replace(/[^a-z0-9]/g, '').slice(0, 8)
}

/** [WIRE] runtime_container_name：fa-runtime-<id8> */
export function runtimeContainerName(runtimeId: string): string {
  return `fa-runtime-${runtimeShortId(runtimeId)}`
}

/** [WIRE] runtime_volume_names：fa-rt-<id8>-data / fa-rt-<id8>-workspace */
export function runtimeVolumeNames(runtimeId: string): [string, string] {
  const short = runtimeShortId(runtimeId)
  return [`fa-rt-${short}-data`, `fa-rt-${short}-workspace`]
}

/**
 * [WIRE] runtime_teardown_command：人工清理命令（deprovision 降级出口）。
 * 卷默认保留（D8）；remove_volumes=true 时追加 `docker volume rm`（显式列出卷名）。
 */
export function runtimeTeardownCommand(
  runtimeId: string,
  opts: { removeVolumes?: boolean; volumeNames?: readonly string[] } = {},
): string {
  const container = runtimeContainerName(runtimeId)
  let cmd = `docker rm -f ${container}`
  if (opts.removeVolumes) {
    const names = opts.volumeNames?.length ? opts.volumeNames : runtimeVolumeNames(runtimeId)
    cmd += ` && docker volume rm ${names.join(' ')}`
  }
  return cmd
}

// --- 失败人工出口（result_json.manual_fallback / details.manual_command） ------

/**
 * 从 Operation.result 解析结构化人工出口（设计 §4.7）。
 * 后端 manual_fallback() 形状：{code, operation_type, endpoint, message, command}。
 * 非法/缺失一律返回 null（展示层回退到通用错误文案，不崩溃）。
 */
export function parseManualFallback(result: Record<string, unknown> | null | undefined): ManualFallback | null {
  const raw = result?.manual_fallback
  if (!raw || typeof raw !== 'object') return null
  const fb = raw as Record<string, unknown>
  if (typeof fb.code !== 'string' || typeof fb.message !== 'string') return null
  return {
    code: fb.code,
    operation_type: typeof fb.operation_type === 'string' ? fb.operation_type : '',
    endpoint: typeof fb.endpoint === 'string' ? fb.endpoint : '',
    message: fb.message,
    command: typeof fb.command === 'string' ? fb.command : '',
  }
}

/** 从 ApiError.details 取人工命令（NODE_NOT_FOUND / NODE_NOT_ONLINE /
 * NODE_PROVISION_UNSUPPORTED 的 details.manual_command，deprovision 降级出口）。 */
export function manualCommandFromDetails(details: Record<string, unknown> | null | undefined): string | null {
  const cmd = details?.manual_command
  return typeof cmd === 'string' && cmd.trim() ? cmd : null
}

// --- 容器存在性（镜像 deprovision_service.container_state，操作账本口径） ------

export type ContainerPresence = 'provisioned' | 'deprovisioned' | 'never_provisioned' | 'provision_failed'

export interface ContainerStateLike {
  presence: ContainerPresence
  container_name: string
  may_exist: boolean
}

/** 最小操作账本行（purge 存在性判定只需要这四个字段） */
export interface LedgerOperation {
  operation_type: string
  status: string
  created_at: string
}

/**
 * [WIRE] 从操作账本推断容器存在性（不依赖 Node 在线）：
 * 无 provision → never_provisioned；最近 deprovision 成功且不早于 provision →
 * deprovisioned；provision 处于 succeeded/unknown/reconcile_required → provisioned；
 * failed → provision_failed；在途（queued/accepted/running）保守按 provisioned。
 */
export function containerPresenceFromLedger(runtimeId: string, ledger: readonly LedgerOperation[]): ContainerStateLike {
  const rows = ledger
    .filter((o) => o.operation_type === 'provision' || o.operation_type === 'deprovision')
    .sort((a, b) => (a.created_at < b.created_at ? 1 : -1))
  const provision = rows.find((o) => o.operation_type === 'provision')
  const deprovision = rows.find((o) => o.operation_type === 'deprovision')
  let presence: ContainerPresence
  if (!provision) {
    presence = 'never_provisioned'
  } else if (
    deprovision &&
    deprovision.status === 'succeeded' &&
    (deprovision.created_at || '') >= (provision.created_at || '')
  ) {
    presence = 'deprovisioned'
  } else if (CONTAINER_PRESENT_STATUSES.includes(provision.status)) {
    presence = 'provisioned'
  } else if (provision.status === 'failed') {
    presence = 'provision_failed'
  } else {
    presence = 'provisioned'
  }
  return {
    presence,
    container_name: runtimeContainerName(runtimeId),
    may_exist: presence === 'provisioned',
  }
}

/** 容器存在性中文文案（purge 409 提示 / 确认框展示） */
export const CONTAINER_PRESENCE_LABELS: Record<string, string> = {
  provisioned: '容器可能存在（provisioning 账本证据）',
  deprovisioned: '容器已清理（deprovision 成功）',
  never_provisioned: '从未 provisioning（人工部署或待注册）',
  provision_failed: 'provisioning 失败（容器可能残留）',
}

// --- deprovision 请求体校验（镜像 deprovision_service.normalize_body，D8） -----

/** deprovision 请求体规范化结果（[WIRE] DeprovisionIntent 语义字段） */
export interface NormalizedDeprovision {
  remove_volumes: boolean
  volume_names: string[]
}

/**
 * [WIRE] deprovision_service.normalize_body 逐字镜像（未知键 / 类型 / D8 / 卷归属）：
 *  - 未知键 → DEPROVISION_PARAMS_INVALID「deprovision 请求含未授权字段」{unknown, allowed}
 *  - remove_volumes 非 bool → 400；volume_names 非数组 / 非非空字符串 → 400
 *  - 卷名 strip + 去重（与后端同序）
 *  - remove_volumes=false 却给卷名 → 400（语义歧义明确拒绝，不猜）
 *  - remove_volumes=true 必须显式给出 volume_names（删卷不做隐含推导）
 *  - 只能删本 Runtime 自己的两个卷（fa-state-{id}/fa-workspace-{id}），
 *    外部卷 → DEPROVISION_VOLUME_NOT_OWNED {not_owned, owned}
 *  - idempotency_key 非字符串 → 400
 */
export function normalizeDeprovisionBody(
  runtimeId: string,
  body: Record<string, unknown>,
): { ok: true; value: NormalizedDeprovision } | { ok: false; code: string; message: string; details?: Record<string, unknown> } {
  const invalid = (message: string, details?: Record<string, unknown>) =>
    ({ ok: false as const, code: 'DEPROVISION_PARAMS_INVALID', message, ...(details ? { details } : {}) })
  const unknown = Object.keys(body)
    .filter((k) => !(DEPROVISION_BODY_KEYS as readonly string[]).includes(k))
    .sort()
  if (unknown.length > 0) {
    return invalid('deprovision 请求含未授权字段', {
      unknown,
      allowed: [...DEPROVISION_BODY_KEYS].sort(),
    })
  }
  let removeVolumes = body.remove_volumes ?? false
  if (removeVolumes === null) removeVolumes = false
  if (typeof removeVolumes !== 'boolean') return invalid('remove_volumes 必须是布尔值')
  const rawNames = body.volume_names
  if (rawNames !== undefined && rawNames !== null && !Array.isArray(rawNames)) {
    return invalid('volume_names 必须是数组')
  }
  const names: string[] = []
  for (const item of (rawNames as unknown[] | null | undefined) ?? []) {
    if (typeof item !== 'string' || !item.trim()) return invalid('volume_names 只能是非空字符串')
    const name = item.trim()
    if (!names.includes(name)) names.push(name)
  }
  if (!removeVolumes && names.length > 0) {
    return invalid(
      'remove_volumes=false 时不得给出 volume_names（D8：卷默认保留；要删卷请显式 remove_volumes=true 并二次确认）',
      { volume_names: names },
    )
  }
  if (removeVolumes && names.length === 0) {
    return invalid('remove_volumes=true 必须显式给出 volume_names（删卷不做隐含推导）')
  }
  if (names.length > 0) {
    const owned = runtimeVolumeNames(runtimeId)
    const foreign = names.filter((n) => !owned.includes(n))
    if (foreign.length > 0) {
      return {
        ok: false,
        code: 'DEPROVISION_VOLUME_NOT_OWNED',
        message: '只能删除本 Runtime 自己的数据卷（拒绝任意卷删除原语）',
        details: { not_owned: foreign, owned: [...owned] },
      }
    }
  }
  if (body.idempotency_key != null && typeof body.idempotency_key !== 'string') {
    return invalid('idempotency_key 必须是字符串')
  }
  return { ok: true, value: { remove_volumes: removeVolumes, volume_names: names } }
}

// --- 镜像引用校验（镜像 shared/protocols/images.py，Console/Node 共用） --------

/**
 * [WIRE] validate_image 逐字镜像：`[registry[:port]/]repo[:tag][@sha256:digest]`，
 * 只接受固定 tag 或 digest；latest / 无 tag 裸引用 fail-closed 拒绝。
 * 返回错误消息（null = 通过）；调用方包成 400 PROVISION_IMAGE_REJECTED
 * 「镜像引用被拒绝: {消息}」（provision_service.validate_public_image 同文案）。
 */
export function validateImageRef(image: string): string | null {
  const value = (image ?? '').trim()
  if (!value || value.length > 300) return '镜像引用为空或过长'
  const pattern =
    /^(?:[a-z0-9][a-z0-9._-]*(?::\d{1,5})?\/)?[a-z0-9][a-z0-9._/-]*(?::[A-Za-z0-9._-]{1,64})?(?:@sha256:[a-f0-9]{64})?$/
  if (!pattern.test(value)) return '镜像引用格式非法（只允许固定 tag 或 sha256 digest）'
  // 只看最后一段：registry:5000/repo 的 :5000 是端口，不是 tag
  const lastSegment = value.split('/').pop() ?? value
  if (value.endsWith(':latest') || (!lastSegment.includes('@') && !lastSegment.includes(':'))) {
    return '必须使用固定 tag 或 sha256 digest（禁止 latest）'
  }
  return null
}

// --- 二次确认摘要输入（镜像 *.as_intent()，执行请求可原样重算） ----------------

/**
 * [WIRE] ProvisionIntent.as_intent()：只含客户端**显式给**的语义字段
 * （None 省略——服务端默认镜像/默认 120s 不进摘要，否则「只给镜像」与
 * 「镜像+显式默认超时」会算出不同摘要）。执行闸门包裹为 {"params": …}。
 */
export function provisionIntent(body: ProvisionCreate): Record<string, unknown> {
  const intent: Record<string, unknown> = {}
  if (body.image != null) intent.image = body.image
  if (body.timeout_seconds != null) intent.timeout_seconds = body.timeout_seconds
  return intent
}

/**
 * [WIRE] DeprovisionIntent.as_intent()：remove_volumes 恒在；volume_names
 * 仅删卷时给出（防「确认删一个卷、执行删两个」）。
 */
export function deprovisionIntent(body: DeprovisionCreate): Record<string, unknown> {
  const removeVolumes = body.remove_volumes ?? false
  const intent: Record<string, unknown> = { remove_volumes: removeVolumes }
  if (removeVolumes) intent.volume_names = [...(body.volume_names ?? [])]
  return intent
}

/**
 * [WIRE] ops.py::_resolve_provision_key：Idempotency-Key 头与请求体二选一；
 * 同时给且不一致 → 400 IDEMPOTENCY_KEY_MISMATCH；都缺 → 400 IDEMPOTENCY_KEY_REQUIRED；
 * key 截断 128（operation_service.IDEMPOTENCY_KEY_MAX_LENGTH）。
 */
export function resolveIdempotencyKey(
  headerValue: string | null | undefined,
  bodyValue: string | null | undefined,
): { key: string } | { code: string; message: string } {
  const header = (headerValue ?? '').trim()
  const body = (bodyValue ?? '').trim()
  if (header && body && header !== body) {
    return {
      code: 'IDEMPOTENCY_KEY_MISMATCH',
      message: 'Idempotency-Key 头与请求体 idempotency_key 不一致（只允许一种事实源）',
    }
  }
  const key = header || body
  if (!key) return { code: 'IDEMPOTENCY_KEY_REQUIRED', message: '写操作必须携带 Idempotency-Key' }
  return { key: key.slice(0, 128) }
}