/**
 * MSW 演示层「部署命令」镜像（R6-P3-2 / R6-FE-2）。
 *
 * 逐字镜像 backend shared/protocols/enrollment.py（backend main@36d4899）：
 * shlex.quote 转义、_short_id 收敛、容器/卷名派生、docker 命令行拼装与 notes。
 * 事实源只在后端协议一处；本文件仅供 MSW 演示路径产出同形 deployment 段，
 * 生产路径直接消费后端 /runtimes|/nodes/{id}/enrollment 响应，不经此处。
 *
 * 安全口径与后端一致：令牌只内联在 command 一处；审计 detail 只记 token_id/expires_at，
 * 命令不进日志（auditSuccess 调用方不得把 command 放进 detail）。
 */
import type { DeploymentCommand } from '@/api/types'

// --- 部署默认值（镜像 console/config.py L62–76 的演示默认） -------------------
export const DEMO_DEPLOYMENT = {
  consoleUrl: 'http://console:8000',
  runtimeImage: 'flash-agent-runtime:latest',
  nodeImage: 'flash-agent-node:latest',
  network: 'flash-agent_default',
  providerBaseUrl: 'http://mock-llm:8090/v1',
  providerModel: 'mock-small',
  /** 未知 runtime_id 时的回落容器名（跨主机/未登记场景） */
  runtimeContainerFallback: 'flash-agent-runtime',
} as const

const RUNTIME_STATE_DIR = '/data'
const RUNTIME_WORKSPACE_DIR = '/workspace'
const NODE_STATE_DIR = '/data'
const NODE_SERVICE_CMD = 'uvicorn node.service:app --host 0.0.0.0 --port 8092'

/** shlex.quote 镜像：安全字符集 [\w@%+=:,./-]（ASCII \w）原样；否则单引号包裹，
 * 内部单引号替换为 '"'"'（闭合-双引号包单引号-重开）。空串 → ''。 */
export function shlexQuote(value: string): string {
  const s = String(value)
  if (s.length === 0) return "''"
  if (!/[^\w@%+=:,./-]/.test(s)) return s
  return `'${s.replace(/'/g, `'\"'\"'`)}'`
}

/** _short_id 镜像：lower 后保留字母数字（Python isalnum 为 Unicode 口径），取前 8，兜底 reg */
export function shortId(targetId: string): string {
  const cleaned = [...(targetId || '').toLowerCase()]
    .filter((ch) => /[\p{L}\p{N}]/u.test(ch))
    .join('')
  return cleaned.slice(0, 8) || 'reg'
}

/** 容器名唯一派生规则（R6-BE-fix MINOR-4）：Runtime --name 与 Node FA_NODE_RUNTIME_CONTAINER 同源 */
export function runtimeContainerName(runtimeId: string): string {
  return `fa-runtime-${shortId(runtimeId)}`
}

export interface RuntimeCommandInput {
  runtimeId: string
  runtimeName: string
  enrollmentToken: string
  expiresAt?: string
  nodeId?: string | null
  consoleUrl?: string
  image?: string
  network?: string
  providerBaseUrl?: string
  providerModel?: string
}

/** runtime_deployment_command 镜像（docs/deployment/05_runtime.md §3.3 服务端版本） */
export function runtimeDeploymentCommand(input: RuntimeCommandInput): DeploymentCommand {
  const {
    runtimeId, runtimeName, enrollmentToken,
    expiresAt = '', nodeId = null,
    consoleUrl = DEMO_DEPLOYMENT.consoleUrl,
    image = DEMO_DEPLOYMENT.runtimeImage,
    network = DEMO_DEPLOYMENT.network,
    providerBaseUrl = DEMO_DEPLOYMENT.providerBaseUrl,
    providerModel = DEMO_DEPLOYMENT.providerModel,
  } = input
  const short = shortId(runtimeId)
  const container = runtimeContainerName(runtimeId)
  const stateVolume = `fa-rt-${short}-data`
  const workspaceVolume = `fa-rt-${short}-workspace`
  const labels = [
    '--label com.flashagent.managed=true',
    `--label com.flashagent.runtime_id=${shlexQuote(runtimeId)}`,
  ]
  if (nodeId) labels.splice(1, 0, `--label com.flashagent.node_id=${shlexQuote(nodeId)}`)
  const env = [
    `-e FA_RUNTIME_ID=${shlexQuote(runtimeId)}`,
    `-e FA_RUNTIME_NAME=${shlexQuote(runtimeName)}`,
    `-e FA_CONSOLE_URL=${shlexQuote(consoleUrl)}`,
    `-e FA_ENROLLMENT_TOKEN=${shlexQuote(enrollmentToken)}`,
    `-e FA_RUNTIME_STATE_DIR=${RUNTIME_STATE_DIR}`,
    `-e FA_RUNTIME_WORKSPACE=${RUNTIME_WORKSPACE_DIR}`,
    // 管理口口令由目标主机现场生成，绝不由 Console 下发
    '-e FA_RUNTIME_INTERNAL_TOKEN=$(openssl rand -hex 32)',
  ]
  if (providerBaseUrl) env.push(`-e FA_PROVIDER_BASE_URL=${shlexQuote(providerBaseUrl)}`)
  if (providerModel) env.push(`-e FA_PROVIDER_MODEL=${shlexQuote(providerModel)}`)
  const lines = [
    `docker volume create ${stateVolume}`,
    `docker volume create ${workspaceVolume}`,
    `docker run --rm -u root -v ${stateVolume}:${RUNTIME_STATE_DIR} --entrypoint sh ${image} \\`,
    `  -c 'chown -R 10001:10001 ${RUNTIME_STATE_DIR}'`,
    `docker run -d --name ${container} --network ${shlexQuote(network)} \\`,
    ...labels.map((item) => `  ${item} \\`),
    ...env.map((item) => `  ${item} \\`),
    `  -v ${stateVolume}:${RUNTIME_STATE_DIR} \\`,
    `  -v ${workspaceVolume}:${RUNTIME_WORKSPACE_DIR} \\`,
    `  ${image}`,
  ]
  const notes = [
    `容器名固定为 ${container}；若由 Node 托管，Node 的 FA_NODE_RUNTIME_CONTAINER 必须等于该名字。`,
    `令牌只在本响应出现一次（${expiresAt || '默认 1 小时'} 过期）；成功后凭证落盘，`
      + '后续重启不再需要 FA_ENROLLMENT_TOKEN。',
  ]
  return {
    device_type: 'runtime',
    shell: 'bash',
    command: lines.join('\n'),
    image,
    console_url: consoleUrl,
    token_env: 'FA_ENROLLMENT_TOKEN',
    expires_at: expiresAt,
    notes,
  }
}

export interface NodeCommandInput {
  nodeId: string
  nodeName: string
  enrollmentToken: string
  expiresAt?: string
  /** 该 Node 上最早创建的 Runtime id（_node_runtime_id 镜像）；已知则容器名同源派生 */
  runtimeId?: string | null
  consoleUrl?: string
  image?: string
  network?: string
  runtimeContainer?: string
}

/** node_deployment_command 镜像（docs/deployment/04_node_supervisor.md §3.3 服务端版本） */
export function nodeDeploymentCommand(input: NodeCommandInput): DeploymentCommand {
  const {
    nodeId, nodeName, enrollmentToken,
    expiresAt = '', runtimeId = null,
    consoleUrl = DEMO_DEPLOYMENT.consoleUrl,
    image = DEMO_DEPLOYMENT.nodeImage,
    network = DEMO_DEPLOYMENT.network,
    runtimeContainer = DEMO_DEPLOYMENT.runtimeContainerFallback,
  } = input
  const short = shortId(nodeId)
  const container = `fa-node-${short}`
  const stateVolume = `fa-node-${short}-data`
  const runtimeContainerNameResolved = runtimeId
    ? runtimeContainerName(runtimeId)
    : runtimeContainer
  const env = [
    `-e FA_NODE_ID=${shlexQuote(nodeId)}`,
    `-e FA_NODE_NAME=${shlexQuote(nodeName)}`,
    `-e FA_CONSOLE_URL=${shlexQuote(consoleUrl)}`,
    `-e FA_NODE_ENROLLMENT_TOKEN=${shlexQuote(enrollmentToken)}`,
    `-e FA_NODE_STATE_DIR=${NODE_STATE_DIR}`,
    '-e FA_NODE_ACTION_TOKEN=$(openssl rand -hex 32)',
    `-e FA_NODE_RUNTIME_CONTAINER=${shlexQuote(runtimeContainerNameResolved)}`,
    '-e FA_NODE_RUNTIME_HEALTH_URL=http://runtime:8080/health',
  ]
  const lines = [
    `docker volume create ${stateVolume}`,
    `docker run --rm -u root -v ${stateVolume}:${NODE_STATE_DIR} --entrypoint sh ${image} \\`,
    `  -c 'chown -R 10001:10001 ${NODE_STATE_DIR}'`,
    `docker run -d --name ${container} --network ${shlexQuote(network)} \\`,
    ...env.map((item) => `  ${item} \\`),
    `  -v ${stateVolume}:${NODE_STATE_DIR} \\`,
    `  ${image} ${NODE_SERVICE_CMD}`,
  ]
  const notes = [
    `FA_NODE_RUNTIME_CONTAINER=${runtimeContainerNameResolved} 必须与 Runtime 容器的 --name 逐字一致`
      + '（Node 只做精确名查找，名字不符则 restart/start/stop 全部 404）。',
    `令牌只在本响应出现一次（${expiresAt || '默认 1 小时'} 过期）；注册成功后 ${stateVolume} `
      + '里的 credential.json（0600）长期有效。',
  ]
  return {
    device_type: 'node',
    shell: 'bash',
    command: lines.join('\n'),
    image,
    console_url: consoleUrl,
    token_env: 'FA_NODE_ENROLLMENT_TOKEN',
    expires_at: expiresAt,
    notes,
  }
}