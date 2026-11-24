/**
 * t_70312917：Provider vision 能力声明 + 双 provider 组合的前端契约镜像。
 * 单一契约源 = 后端分支 t_fd917460（505f93a feat(vision)）：
 * - shared/protocols/providers.py::parse_vision / resolve_vision_route / vision_contract
 * - shared/protocols/config_schema.py::provider.vision + 顶层 providers
 * golden 探针逐字对齐见 tests/visionContract.test.ts（真实后端函数求值）。
 *
 * 语义边界（如实表达，禁止让用户以为发了就能看）：
 * - vision 声明在生效配置 body.provider.vision，**不在 Provider 预设 API**（openapi 无此字段）；
 * - 发布期校验 = 纯 JSON Schema（configSchema.ts 镜像）；「绑定/内联互斥、绑定缺失」是
 *   运行期 fail-closed（resolve_vision_route），UI 做前置预览提示，不假装发布期会拒绝；
 * - 纯文本模型（未声明 vision / enabled=false）→ 明示「该模型不支持图片输入」，
 *   图片仅落盘 /workspace/media/，回复如实说明未解析。
 */
import { pyRepr } from './configSchema'

export type VisionMode = 'disabled' | 'native' | 'delegated'

/** 镜像 providers.py::VISION_OPTION_FIELDS */
export const VISION_OPTION_FIELDS = ['enabled', 'max_images', 'max_bytes', 'provider', 'base_url', 'model', 'api_key_ref'] as const
/** 镜像 providers.py::PROVIDER_ENTRY_FIELDS */
export const PROVIDER_ENTRY_FIELDS = ['name', 'label', 'base_url', 'model', 'vendor', 'api_key_ref'] as const
export const VISION_MODES: VisionMode[] = ['disabled', 'native', 'delegated']
export const VISION_MAX_IMAGES_RANGE: [number, number] = [1, 10]
export const VISION_MAX_BYTES_RANGE: [number, number] = [1024, 20 * 1024 * 1024]
export const VISION_MAX_IMAGES_DEFAULT = 4
export const VISION_MAX_BYTES_DEFAULT = 10 * 1024 * 1024
/** 镜像 providers.py::MAX_PROVIDERS */
export const MAX_PROVIDERS = 8

/** 逐字镜像 providers.py::vision_contract()（供 UI 绑定的字段范围/默认值/三模式语义） */
export const VISION_CONTRACT = {
  option: 'vision',
  fields: {
    enabled: { type: 'boolean', default: false },
    max_images: { type: 'integer', default: VISION_MAX_IMAGES_DEFAULT, minimum: 1, maximum: 10 },
    max_bytes: { type: 'integer', default: VISION_MAX_BYTES_DEFAULT, minimum: 1024, maximum: 20971520 },
    provider: { type: 'string', description: '绑定 body.providers 里的视觉 provider' },
    base_url: { type: 'string', description: '内联视觉端点（与 provider 二选一）' },
    model: { type: 'string' },
    api_key_ref: { type: 'string', description: 'SecretRef 名称，非明文' },
  },
  modes: VISION_MODES,
  modes_explained: {
    disabled: '不支持图片输入：附件落盘，回复如实说明未解析',
    native: '主模型原生多模态：content 走 image_url + data:base64',
    delegated: '双 provider：看图走视觉模型，对话走主模型',
  } as Record<VisionMode, string>,
  providers_option: 'providers',
  provider_entry_fields: PROVIDER_ENTRY_FIELDS,
  max_providers: MAX_PROVIDERS,
} as const

/** 纯文本模型警示（任务第 2 点：禁止让用户以为发了就能看） */
export const TEXT_ONLY_IMAGE_WARNING = '该模型不支持图片输入'
/** 警示补充说明（与后端 runtime/media_context.py 的如实回执同源） */
export const TEXT_ONLY_IMAGE_NOTE =
  '发送的图片不会被模型解析：附件仅保存至工作区（/workspace/media/<会话>/），回复会如实说明未解析' +
  '（企微回执原文：「已收到图片，当前模型不支持视觉解析，已保存至工作区」）。' +
  '如需看图，请在 Runtime 生效配置声明 provider.vision：主模型原生多模态，或绑定视觉 provider（看图走视觉模型，对话走主模型）。'

export interface VisionSpec {
  enabled: boolean
  mode: VisionMode
  max_images: number
  max_bytes: number
  provider: string
  base_url: string
  model: string
  api_key_ref: string
}

export interface VisionRoute {
  enabled: boolean
  mode: VisionMode
  max_images: number
  max_bytes: number
  /** delegated 时的视觉端点名（绑定名或 inline:<model>）；disabled/native 为 '' */
  name: string
  base_url: string
  model: string
  api_key_ref: string
  /** 非法配置 fail-closed / 绑定缺失时的原因（逐字镜像后端） */
  error?: string
}

function isPlainObject(v: unknown): v is Record<string, unknown> {
  return typeof v === 'object' && v !== null && !Array.isArray(v)
}

/** 镜像 str(value or "")：None/0/False/'' → ''，其余 str()（JSON 可表达值域内） */
function strOrEmpty(v: unknown): string {
  return v ? String(v) : ''
}

/** 镜像 _coerce_bool：bool 原样；字符串 true/false/1/0（strip+lower）；其余 fail-closed */
function coerceBool(v: unknown): boolean {
  if (typeof v === 'boolean') return v
  if (typeof v === 'string') {
    const s = v.trim().toLowerCase()
    if (s === 'true' || s === '1') return true
    if (s === 'false' || s === '0') return false
  }
  throw new Error('vision.enabled 必须是布尔值')
}

/** 镜像 _coerce_int：null/undefined 取默认；bool/非整数拒绝；范围闭区间 */
function coerceInt(v: unknown, field: 'max_images' | 'max_bytes', bounds: [number, number], dflt: number): number {
  if (v === null || v === undefined) return dflt
  if (typeof v === 'boolean' || typeof v !== 'number' || !Number.isInteger(v)) {
    throw new Error(`vision.${field} 必须是整数`)
  }
  const [low, high] = bounds
  if (v < low || v > high) {
    throw new Error(`vision.${field} 必须在 ${low}~${high} 之间（当前 ${v}）`)
  }
  return v
}

/**
 * 逐字镜像 providers.py::parse_vision（t_fd917460）。
 * 未知键 / 类型 / 范围 / 绑定与内联互斥 fail-closed，错误文案与后端 ProviderSpecError 一致。
 */
export function parseVision(value: unknown): VisionSpec {
  if (value === null || value === undefined) {
    return {
      enabled: false, mode: 'disabled',
      max_images: VISION_MAX_IMAGES_DEFAULT, max_bytes: VISION_MAX_BYTES_DEFAULT,
      provider: '', base_url: '', model: '', api_key_ref: '',
    }
  }
  if (!isPlainObject(value)) throw new Error('provider.vision 必须是对象')
  const unknown = Object.keys(value).filter((k) => !(VISION_OPTION_FIELDS as readonly string[]).includes(k)).sort()
  if (unknown.length > 0) {
    // python sorted list repr：['alpha', 'zeta']（pyRepr 数组镜像）
    throw new Error(`provider.vision 含未知键: ${pyRepr(unknown)}`)
  }
  // python value.get("enabled", False)：键缺失取 False；键存在但为 null 仍走 _coerce_bool 报错
  const enabled = 'enabled' in value ? coerceBool(value.enabled) : false
  const maxImages = coerceInt(value.max_images, 'max_images', VISION_MAX_IMAGES_RANGE, VISION_MAX_IMAGES_DEFAULT)
  const maxBytes = coerceInt(value.max_bytes, 'max_bytes', VISION_MAX_BYTES_RANGE, VISION_MAX_BYTES_DEFAULT)
  const provider = strOrEmpty(value.provider)
  const baseUrl = strOrEmpty(value.base_url)
  const model = strOrEmpty(value.model)
  const apiKeyRef = strOrEmpty(value.api_key_ref)
  if (provider && baseUrl) {
    throw new Error('vision.provider 与 vision.base_url 只能二选一（绑定或内联）')
  }
  if (baseUrl && !model) {
    throw new Error('vision 内联端点必须同时给 model')
  }
  const mode: VisionMode = !enabled ? 'disabled' : (provider || baseUrl ? 'delegated' : 'native')
  return { enabled, mode, max_images: maxImages, max_bytes: maxBytes, provider, base_url: baseUrl, model, api_key_ref: apiKeyRef }
}

function disabledRoute(base: { base_url?: string; model?: string; api_key_ref?: string }, error?: string): VisionRoute {
  const route: VisionRoute = {
    enabled: false, mode: 'disabled',
    max_images: VISION_MAX_IMAGES_DEFAULT, max_bytes: VISION_MAX_BYTES_DEFAULT,
    name: '',
    base_url: strOrEmpty(base.base_url), model: strOrEmpty(base.model), api_key_ref: strOrEmpty(base.api_key_ref),
  }
  if (error !== undefined) route.error = error
  return route
}

/**
 * 逐字镜像 providers.py::resolve_vision_route(provider, providers)（t_fd917460）：
 * - disabled/native → 路由到主模型端点；
 * - delegated 绑定 → 按名字取 body.providers 首个匹配条目（缺失 fail-closed disabled + error）；
 * - delegated 内联 → name=inline:<model>，密钥缺省回退主模型 api_key_ref；
 * - 非法 vision 配置 → disabled 默认值 + error（运行期不猜测、不静默放行）。
 */
export function resolveVisionRoute(provider: unknown, providers: unknown): VisionRoute {
  if (!isPlainObject(provider)) return disabledRoute({})
  let spec: VisionSpec
  try {
    spec = parseVision(provider.vision)
  } catch (e) {
    return disabledRoute({}, e instanceof Error ? e.message : String(e))
  }
  if (!spec.enabled || spec.mode !== 'delegated') {
    return {
      enabled: spec.enabled, mode: spec.mode,
      max_images: spec.max_images, max_bytes: spec.max_bytes,
      name: '',
      base_url: strOrEmpty(provider.base_url), model: strOrEmpty(provider.model), api_key_ref: strOrEmpty(provider.api_key_ref),
    }
  }
  if (spec.base_url) {
    return {
      enabled: true, mode: 'delegated',
      max_images: spec.max_images, max_bytes: spec.max_bytes,
      name: `inline:${spec.model}`,
      base_url: spec.base_url, model: spec.model,
      api_key_ref: spec.api_key_ref || strOrEmpty(provider.api_key_ref),
    }
  }
  const entries = Array.isArray(providers) ? providers : []
  for (const entry of entries) {
    if (isPlainObject(entry) && strOrEmpty(entry.name) === spec.provider) {
      return {
        enabled: true, mode: 'delegated',
        max_images: spec.max_images, max_bytes: spec.max_bytes,
        name: spec.provider,
        base_url: strOrEmpty(entry.base_url), model: strOrEmpty(entry.model), api_key_ref: strOrEmpty(entry.api_key_ref),
      }
    }
  }
  return disabledRoute(provider, `vision.provider ${pyRepr(spec.provider)} 未在 body.providers 中声明`)
}

/** 从配置 body（模板/版本/生效层均可）解析视觉路由；缺失 provider 段按 disabled 如实表达 */
export function visionRouteFromBody(body: unknown): VisionRoute {
  if (!isPlainObject(body)) return disabledRoute({})
  return resolveVisionRoute(body.provider, body.providers)
}

/** 模式中文标签（与 vision_contract().modes_explained 语义一致） */
export function visionModeLabel(mode: VisionMode): string {
  switch (mode) {
    case 'disabled': return '不支持图片输入'
    case 'native': return '原生多模态'
    case 'delegated': return '双 provider 委托'
  }
}

/** 路由一句话摘要（通道/配置界面如实展示看图走哪个端点） */
export function visionRouteSummary(route: VisionRoute): string {
  if (route.error) return `视觉配置无效（已按不支持图片处理）：${route.error}`
  if (!route.enabled) return TEXT_ONLY_IMAGE_WARNING
  if (route.mode === 'native') {
    return `原生多模态：看图走主模型 ${route.model}（image_url + data:base64），对话同端点`
  }
  return `双 provider：看图走视觉模型 ${route.model}（${route.base_url}），对话走主模型`
}

/** 字节数可读化（MiB，保留 1 位小数；用于上限展示） */
export function formatBytesMiB(bytes: number): string {
  return `${(bytes / (1024 * 1024)).toFixed(1)} MiB`
}
