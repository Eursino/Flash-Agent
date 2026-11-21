/**
 * URL 宿主策略（DEF-007）—— 逐条镜像后端 console/services/url_policy.py。
 *
 * 后端口径：仅指定 scheme、必须带 host、拒绝内嵌凭据；Provider Base URL
 * （validate_outbound_url）额外拒绝 query/fragment；channel 端点
 * （validate_channel_endpoint_url）允许 query/fragment 但仍拒凭据；
 * 统一拦截链路本地/云元数据地址（SSRF）。**不再按公网/内网区分 HTTPS
 * 强制**——docker 服务名（http://mock-llm:8090/v1）与公网 HTTP 均为后端
 * 接受的合法部署形态，前端不得抢先拒绝。错误文案与后端逐字一致：
 * - scheme 文案：Provider Base URL（validate_outbound_url）固定 `http(s)`；
 *   channel 端点（validate_channel_endpoint_url）按 spec schemes 以 `/` 拼装；
 * - 解析失败分支镜像 urlparse 宽松语义：空串/无 scheme/有 scheme 无 host 走
 *   scheme 分支文案，仅畸形端口/IPv6 等 ValueError 才报「不是合法 URL」；
 * - SSRF 文案中的 host 取原始字面量（urlparse.hostname 口径：小写、去方括号
 *   与端口，不做 WHATWG 的 ::ffff:a9fe:a9fe 重序列化）。
 * 已知例外（复审 INFO-01，非缺陷）：无方括号 IPv6 字面量（wss://fe80::1/ws）
 * WHATWG URL 直接拒绝、后端 urlparse 宽松放行——前端更严格、拒绝侧更安全，
 * 收紧属后端范围，前端不放宽。
 */

/** 后端 MAX_URL_LENGTH */
export const MAX_URL_LENGTH = 500

/** 后端 BLOCKED_HOSTNAMES（云元数据端点，不区分大小写、允许尾随点） */
const BLOCKED_METADATA_HOSTS = new Set([
  'metadata',
  'metadata.google.internal',
  'metadata.goog',
  'metadata.azure.com',
  'instance-data',
  'instance-data.ec2.internal',
])

/** IPv4 链路本地 169.254.0.0/16（含元数据地址 169.254.169.254） */
function isLinkLocalIpv4(host: string): boolean {
  return /^169\.254\.\d{1,3}\.\d{1,3}$/.test(host)
}

/**
 * 镜像后端 _host_is_blocked：strip → strip('[]') → rstrip('.') → lower，
 * metadata 主机名 + IPv4 169.254.0.0/16 + IPv6 fe80::/10（含 IPv4-mapped）。
 * 域名不做 DNS 解析（与后端一致：内网域名是本地模型的正常用法）。
 */
export function isBlockedUrlHost(rawHost: string): boolean {
  const host = rawHost
    .trim()
    .replace(/^[[\]]+|[[\]]+$/g, '')
    .replace(/\.+$/, '')
    .toLowerCase()
  if (!host) return true
  if (BLOCKED_METADATA_HOSTS.has(host)) return true
  if (isLinkLocalIpv4(host)) return true
  // IPv6 链路本地 fe80::/10 → 首组落在 fe80~febf
  if (/^fe[89ab][0-9a-f]:/.test(host)) return true
  // IPv4-mapped IPv6（WHATWG URL 序列化为 ::ffff:a9fe:a9fe 或点分形式）
  const mappedIdx = host.lastIndexOf('::ffff:')
  if (mappedIdx >= 0) {
    const mapped = host.slice(mappedIdx + '::ffff:'.length)
    if (isLinkLocalIpv4(mapped)) return true
    const hex = /^([0-9a-f]{1,4}):([0-9a-f]{1,4})$/.exec(mapped)
    if (hex && parseInt(hex[1], 16) === 0xa9fe) return true
  }
  return false
}

export interface UrlPolicyOptions {
  /** 允许的协议，默认 http/https（channel 长连接为 ws/wss） */
  schemes?: string[]
  /** 是否允许 query/fragment：Provider Base URL 拒绝；channel 端点允许（?bot_id=） */
  allowQuery?: boolean
  /** 错误消息字段名（后端：base_url / channel endpoint） */
  fieldLabel?: string
  /** 内嵌凭据提示语（后端：base_url→secret_ref_id；channel→secret_env） */
  userinfoHint?: string
  /**
   * scheme 错误文案中的协议标签。后端两条路径口径不同：
   * validate_outbound_url 固定 `http(s)`；validate_channel_endpoint_url
   * 按 spec schemes 以 `/` 拼装（默认）。Provider Base URL 调用方须传 'http(s)'。
   */
  schemeLabel?: string
}

/**
 * SSRF 错误文案中的 host 字面量，镜像 urlparse.hostname：保留输入原始形态
 * （WHATWG 会把 [::ffff:169.254.169.254] 重序列化为 [::ffff:a9fe:a9fe]、
 * 且 hostname 带方括号），仅小写化并去掉方括号/端口。调用点在凭据检查之后，
 * authority 不含 userinfo。
 */
function hostLabelForMessage(trimmed: string, url: URL): string {
  const authority = trimmed.replace(/^[a-zA-Z][a-zA-Z0-9+.-]*:\/\//, '').split(/[/?#]/, 1)[0]
  if (authority.startsWith('[')) {
    const end = authority.indexOf(']')
    if (end > 0) return authority.slice(1, end).toLowerCase()
  }
  const host = authority.replace(/:\d+$/, '')
  return (host || url.hostname).toLowerCase()
}

/**
 * 对**非空** URL 执行后端同款策略校验；通过返回 null，否则返回与后端
 * 逐字一致的错误文案。空值语义由调用方决定（Base URL 必填；channel
 * 端点空=不做长连接/走长连接回帧）。
 */
export function validateUrlPolicy(value: string, opts: UrlPolicyOptions = {}): string | null {
  const schemes = opts.schemes ?? ['http', 'https']
  const allowQuery = opts.allowQuery ?? false
  const field = opts.fieldLabel ?? 'URL'
  const schemeMessage = `${field} 必须是 ${opts.schemeLabel ?? schemes.join('/')} URL`
  const trimmed = value.trim()
  if (trimmed.length > MAX_URL_LENGTH) return `${field} 过长`
  let url: URL
  try {
    url = new URL(trimmed)
  } catch {
    // 镜像后端 urlparse 宽松语义（MINOR-01）：空串/无 scheme 前缀/有 scheme
    // 但无 host（如 `http://`）urlparse 均不抛错，随后走 scheme 分支文案；
    // 仅畸形端口/未闭合 IPv6 方括号等 ValueError 才对应「不是合法 URL」。
    const authority = /^[a-zA-Z][a-zA-Z0-9+.-]*:\/\/([^/?#]*)/.exec(trimmed)?.[1]
    if (authority === undefined) return schemeMessage
    const hostPart = authority.startsWith('[')
      ? authority.slice(1, authority.indexOf(']') > 0 ? authority.indexOf(']') : authority.length)
      : authority.replace(/:[^:]*$/, '')
    if (!hostPart) return schemeMessage
    return `${field} 不是合法 URL`
  }
  const scheme = url.protocol.replace(/:$/, '').toLowerCase()
  if (!schemes.includes(scheme) || !url.hostname) {
    return schemeMessage
  }
  if (url.username || url.password) {
    return `${field} 不允许内嵌用户名/密码，请使用 ${opts.userinfoHint ?? 'secret_ref_id'}`
  }
  if (!allowQuery && (url.search || url.hash)) {
    return `${field} 不允许携带查询参数或片段（? / #），请填写到版本段为止（如 https://host/v1）`
  }
  if (isBlockedUrlHost(url.hostname)) {
    return `${field} 指向链路本地/云元数据地址（${hostLabelForMessage(trimmed, url)}），已拒绝`
  }
  return null
}