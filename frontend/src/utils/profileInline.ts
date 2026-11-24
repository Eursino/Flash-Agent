/**
 * Profile 内联下发 —— 前端同源镜像（只读契约镜像，不发任何真实请求）。
 *
 * 逐字镜像后端三处实现（t_e8b3677c / t_0977225d）：
 * - console/services/profile_inline_service.py：发布期把 body.profile 引用
 *   （profile_id/slug）解析成已发布 SOUL/AGENTS/skills/*\/SKILL.md 制品内联块；
 *   manifest 记 kind/path/version/sha256；错误码与中文文案逐字一致
 *   （PROFILE_REFERENCE_INVALID / PROFILE_INLINE_MANUAL / PROFILE_NOT_FOUND 404 /
 *   PROFILE_NO_PUBLISHED_ARTIFACT / PROFILE_TOO_MANY_DOCUMENTS /
 *   PROFILE_ARTIFACT_SHA_MISMATCH 409 / PROFILE_PROMPT_TOO_LONG）。
 * - shared/protocols/profile_prompt.py：SOUL→AGENTS→各 SKILL（同类 path 升序）拼装，
 *   每段前 `<!-- profile: KIND path vN sha256=... -->` 标记行，段间 `\n\n---\n\n`；
 *   末尾模型自述行由 provider 段生成（换模型不改代码）；发布期超限拒绝（含自述行），
 *   运行期兜底截断保留自述行 + TRUNCATION_MARKER。
 * - shared/protocols/providers.py：VENDOR_SPECS.label / normalize_vendor / detect_vendor。
 *
 * 消费方：mocks/handlers/config.ts（validate 预检 / publish 内联 / 生效配置整段替换）
 * 与 vitest 契约用例。真实后端才是裁决方；本镜像仅用于 Mock 演示与契约回归。
 */
import type {
  ConfigBody,
  ConfigProfileBlock,
  Profile,
  ProfileArtifact,
  ProfileDocument,
  ProfileManifestEntry,
} from '@/api/types'

// ---------------------------------------------------------------------------
// 常量（shared/protocols/config_schema.py / profile_prompt.py 同源）
// ---------------------------------------------------------------------------

export const PROFILE_INLINE_KINDS = ['SOUL', 'AGENTS', 'SKILL'] as const
export const MAX_PROFILE_DOCUMENTS = 128
export const PROFILE_PROMPT_MAX_CHARS = 65536
export const SECTION_SEPARATOR = '\n\n---\n\n'
export const DOCUMENT_ORDER = ['SOUL', 'AGENTS', 'SKILL'] as const
export const SKILL_PATH_PREFIX = 'skills/'
export const SKILL_FILE_NAME = 'SKILL.md'
export const TRUNCATION_MARKER = '\n\n…[profile 超出 65536 字符上限，已截断]'
export const UNKNOWN_VENDOR_LABEL = '未知供应商'

/** 内联/预检失败（镜像 ApiError / ProfilePromptError → HTTP 状态码映射）。
 * N-4（t_00ba0de4）：Error 子类（与 ChannelSettingError 风格一致）——
 * instanceof 可判定、保留调用栈；status/code/details 形状不变，消费端无感。 */
export class ProfileInlineError extends Error {
  status: number
  code: string
  details?: Record<string, unknown>
  constructor(status: number, code: string, message: string, details?: Record<string, unknown>) {
    super(message)
    this.name = 'ProfileInlineError'
    this.status = status
    this.code = code
    this.details = details
  }
}

export type Sha256Fn = (text: string) => Promise<string>

/** 真实 SHA-256（crypto.subtle，UTF-8）；不可用时抛错，绝不伪造哈希 */
export async function sha256Hex(text: string): Promise<string> {
  const subtle = globalThis.crypto?.subtle
  if (!subtle) throw new Error('crypto.subtle 不可用：无法计算真实 SHA-256')
  const buf = await subtle.digest('SHA-256', new TextEncoder().encode(text))
  return [...new Uint8Array(buf)].map((b) => b.toString(16).padStart(2, '0')).join('')
}

/** Python `str(x or "")` 语义：None/''/0/False → ''，其余 str() */
function pyStr(v: unknown): string {
  if (v === null || v === undefined || v === '' || v === 0 || v === false) return ''
  return String(v)
}

function isDict(v: unknown): v is Record<string, unknown> {
  return typeof v === 'object' && v !== null && !Array.isArray(v)
}

/** N-3（t_00ba0de4）：Python len()/切片按**码点**计数；JS .length 是 UTF-16 码元
 * （emoji 等增补平面字符算 2）。计数/截断统一走码点，与后端逐字对齐，
 * 且截断绝不切开代理对（不产生 U+FFFD 乱码）。 */
function codePointLength(s: string): number {
  let n = 0
  for (const _ch of s) n++
  return n
}

/** Python s[:n] 的码点版镜像 */
function sliceCodePoints(s: string, n: number): string {
  if (n <= 0) return ''
  return Array.from(s).slice(0, n).join('')
}

// ---------------------------------------------------------------------------
// 供应商标签与自述行（shared/protocols/providers.py + profile_prompt.py 镜像）
// ---------------------------------------------------------------------------

/** VENDOR_SPECS.label 镜像（键为规范 vendor 值） */
export const VENDOR_LABELS: Record<string, string> = {
  llama_cpp: 'llama.cpp (OpenAI 兼容)',
  vllm: 'vLLM (OpenAI 兼容)',
  strata: 'Strata',
  openai_compatible: 'OpenAI 兼容通用端点',
  generic: '通用 OpenAI 兼容',
}

const DETECT_HINTS: Array<[string, string[]]> = [
  ['llama_cpp', ['llama.cpp', 'llamacpp', 'llama-cpp', 'llama_cpp']],
  ['vllm', ['vllm', 'v-llm']],
  ['strata', ['strata']],
]

/** normalize_vendor：strip/lower/`-`→`_`，未知归一 generic */
export function normalizeVendor(value?: string | null): string {
  const candidate = (value ?? '').trim().toLowerCase().replace(/-/g, '_')
  return candidate in VENDOR_LABELS ? candidate : 'generic'
}

/** detect_vendor：显式 hint → base_url/model 关键字 → openai_compatible/generic */
export function detectVendor(opts: { baseUrl?: string; model?: string; hint?: string | null }): string {
  if (opts.hint) return normalizeVendor(opts.hint)
  const haystack = `${opts.baseUrl ?? ''} ${opts.model ?? ''}`.toLowerCase()
  for (const [vendor, needles] of DETECT_HINTS) {
    if (needles.some((n) => haystack.includes(n))) return vendor
  }
  return opts.baseUrl ? 'openai_compatible' : 'generic'
}

/** vendor_label：normalize 后查 VENDOR_SPECS.label（查不到 → 未知供应商） */
export function vendorLabel(vendor?: string | null): string {
  return VENDOR_LABELS[normalizeVendor(vendor)] ?? UNKNOWN_VENDOR_LABEL
}

/** resolve_vendor：显式 vendor（真值）→ normalize；否则 detect_vendor(base_url, model) */
export function resolveVendor(provider: Record<string, unknown> | null | undefined): string {
  const conf = provider ?? {}
  const explicit = conf.vendor
  if (explicit) return normalizeVendor(String(explicit))
  return detectVendor({ baseUrl: pyStr(conf.base_url), model: pyStr(conf.model) })
}

/**
 * 模型自述行（profile_prompt.model_identity_line 逐字镜像）：
 * model 为空 → 空串；base_url 为空 → 「未配置」。
 */
export function modelIdentityLine(opts: { vendor?: string | null; model: string; baseUrl: string }): string {
  if (!opts.model) return ''
  return `你当前使用 ${vendorLabel(opts.vendor)} 的 ${opts.model}（endpoint ${opts.baseUrl || '未配置'}）；被问到用什么模型时如实回答这个标识。`
}

// ---------------------------------------------------------------------------
// 拼装（profile_prompt.assemble_documents / build_system_prompt 镜像）
// ---------------------------------------------------------------------------

/** is_skill_prompt_path：skills/<name>/SKILL.md（name 非空）才注入对话 */
export function isSkillPromptPath(path: unknown): boolean {
  const candidate = pyStr(path)
  if (!candidate.startsWith(SKILL_PATH_PREFIX) || !candidate.endsWith(SKILL_FILE_NAME)) return false
  const middle = candidate.slice(SKILL_PATH_PREFIX.length, candidate.length - SKILL_FILE_NAME.length)
  return middle.endsWith('/') && middle.replace(/\/+$/, '').length > 0
}

/** is_prompt_document：SOUL/AGENTS 恒注入；SKILL 仅 skills/*\/SKILL.md；USER/MEMORY/OTHER 不注入 */
export function isPromptDocument(document: Record<string, unknown>): boolean {
  const kind = pyStr(document.kind).trim().toUpperCase()
  if (kind === 'SOUL' || kind === 'AGENTS') return true
  if (kind === 'SKILL') return isSkillPromptPath(document.path)
  return false
}

/** prompt_order_key：SOUL=0 / AGENTS=1 / SKILL=2（kind strip+upper），同类按 path 升序 */
export function promptOrderKey(document: { kind?: unknown; path?: unknown }): [number, string] {
  const kind = pyStr(document.kind).trim().toUpperCase()
  const rank = (DOCUMENT_ORDER as readonly string[]).indexOf(kind)
  return [rank === -1 ? DOCUMENT_ORDER.length : rank, pyStr(document.path)]
}

function compareOrder(a: { kind?: unknown; path?: unknown }, b: { kind?: unknown; path?: unknown }): number {
  const [ra, pa] = promptOrderKey(a)
  const [rb, pb] = promptOrderKey(b)
  if (ra !== rb) return ra - rb
  return pa < pb ? -1 : pa > pb ? 1 : 0
}

/** prompt_documents：过滤参与拼装的文档并按序排列（稳定排序） */
export function promptDocuments(profile: unknown): Array<Record<string, unknown>> {
  if (!isDict(profile)) return []
  const documents = profile.documents
  if (!Array.isArray(documents)) return []
  return documents.filter((d): d is Record<string, unknown> => isDict(d) && isPromptDocument(d)).sort(compareOrder)
}

function documentBody(document: Record<string, unknown>): string {
  return typeof document.body === 'string' ? document.body : ''
}

/** document_header：`<!-- profile: KIND path vN sha256=... -->`（逐字镜像） */
export function documentHeader(document: Record<string, unknown>): string {
  const kind = pyStr(document.kind).trim().toUpperCase()
  const path = pyStr(document.path)
  const version = Number(document.version || 0)
  const sha256 = pyStr(document.sha256)
  return `<!-- profile: ${kind} ${path} v${version} sha256=${sha256} -->`
}

/** assemble_documents：标记行 + 原文（不 trim），空正文跳过，段间分隔行 */
export function assembleDocuments(profile: unknown): string {
  const sections: string[] = []
  for (const document of promptDocuments(profile)) {
    const body = documentBody(document)
    if (!body) continue
    sections.push(`${documentHeader(document)}\n${body}`)
  }
  return sections.join(SECTION_SEPARATOR)
}

/** prompt_char_count：文档段字符数（不含自述行），供 manifest 展示。
 * N-3：按码点计数（镜像 Python len()），emoji 算 1 而非 UTF-16 的 2。 */
export function promptCharCount(profile: unknown): number {
  return codePointLength(assembleDocuments(profile))
}

/**
 * build_system_prompt 镜像：
 * - truncate=false（Console 发布校验）：超限抛 PROFILE_PROMPT_TOO_LONG（400）；
 * - truncate=true（Runtime 兜底）：截断文档段 + TRUNCATION_MARKER，自述行永远保留。
 */
export function buildSystemPrompt(
  profile: ConfigProfileBlock | Record<string, unknown> | null | undefined,
  provider?: Record<string, unknown> | null,
  opts: { maxChars?: number; truncate?: boolean } = {},
): string {
  const maxChars = opts.maxChars ?? PROFILE_PROMPT_MAX_CHARS
  const truncate = opts.truncate ?? false
  const conf = provider ?? {}
  const documentsText = assembleDocuments(profile)
  const identity = modelIdentityLine({
    vendor: resolveVendor(conf),
    model: pyStr(conf.model),
    baseUrl: pyStr(conf.base_url),
  })
  const prompt = [documentsText, identity].filter((p) => p).join(SECTION_SEPARATOR)
  // N-3：上限判定/报错计数/截断一律按码点（镜像 Python len() 与 s[:budget]）
  const promptChars = codePointLength(prompt)
  if (promptChars <= maxChars) return prompt
  if (!truncate) {
    throw new ProfileInlineError(
      400,
      'PROFILE_PROMPT_TOO_LONG',
      `Profile 拼装后 ${promptChars} 字符，超过 system_prompt 上限 ${maxChars}（请精简 SOUL/AGENTS/Skills 或拆分 profile）`,
      { chars: promptChars, limit: maxChars },
    )
  }
  // _truncate_prompt：自述行完整保留
  if (!documentsText) return sliceCodePoints(identity, maxChars)
  const budget =
    maxChars - codePointLength(identity) - codePointLength(SECTION_SEPARATOR) - codePointLength(TRUNCATION_MARKER)
  if (budget <= 0) return sliceCodePoints(identity, maxChars)
  return `${sliceCodePoints(documentsText, budget)}${TRUNCATION_MARKER}${SECTION_SEPARATOR}${identity}`
}

// ---------------------------------------------------------------------------
// 发布期内联（profile_inline_service.inline_profile_for_publish 镜像）
// ---------------------------------------------------------------------------

export interface ProfileInlineContext {
  profiles: Profile[]
  artifacts: ProfileArtifact[]
  /** 默认 crypto.subtle 真实哈希；Mock 可注入 db.sha256Hex（含旧浏览器降级） */
  sha256?: Sha256Fn
}

export interface ProfileInlineResult {
  /** 内联后的 body（未引用 profile 或出错时为原 body，绝不伪造内联） */
  body: ConfigBody
  inlined: ConfigProfileBlock | null
  error: ProfileInlineError | null
}

/** _prompt_kind：SOUL/AGENTS 任意 path；SKILL 仅 skills/*\/SKILL.md（大小写敏感，与后端一致） */
function isPromptKind(kind: unknown, path: unknown): boolean {
  if (kind === 'SOUL' || kind === 'AGENTS') return true
  if (kind === 'SKILL') return isSkillPromptPath(path)
  return false
}

/** effective_published_artifacts：published 制品按 (kind,path) 取 (published_at, version) 最大，按 (kind,path) 排序 */
function effectivePublishedArtifacts(artifacts: ProfileArtifact[], profileId: string): ProfileArtifact[] {
  const best = new Map<string, ProfileArtifact>()
  for (const a of artifacts) {
    if (a.profile_id !== profileId || a.status !== 'published') continue
    if (!isPromptKind(a.kind, a.path)) continue
    const key = `${a.kind}\u0000${a.path}`
    const cur = best.get(key)
    // _published_order = (published_at or "", version or 0)：元组比较（先时间后版本数值）
    const ta = a.published_at ?? ''
    const va = Number(a.version || 0)
    if (!cur) {
      best.set(key, a)
    } else {
      const tc = cur.published_at ?? ''
      const vc = Number(cur.version || 0)
      if (ta > tc || (ta === tc && va > vc)) best.set(key, a)
    }
  }
  return [...best.values()].sort((x, y) => {
    const kx = `${x.kind}\u0000${x.path}`
    const ky = `${y.kind}\u0000${y.path}`
    return kx < ky ? -1 : kx > ky ? 1 : 0
  })
}

async function resolveInline(
  body: ConfigBody,
  ctx: ProfileInlineContext,
): Promise<{ body: ConfigBody; inlined: ConfigProfileBlock | null; error: ProfileInlineError | null }> {
  const candidate = (body as Record<string, unknown>).profile
  if (candidate === null || candidate === undefined) return { body, inlined: null, error: null }
  if (!isDict(candidate)) {
    return { body, inlined: null, error: new ProfileInlineError(400, 'PROFILE_REFERENCE_INVALID', 'body.profile 必须是对象') }
  }
  if (Object.keys(candidate).length === 0) return { body, inlined: null, error: null }

  const pid = pyStr(candidate.profile_id).trim()
  const slug = pyStr(candidate.slug).trim()
  if (!pid && !slug) {
    return {
      body,
      inlined: null,
      error: new ProfileInlineError(
        400,
        'PROFILE_INLINE_MANUAL',
        'body.profile 只能引用 profile_id / slug；内联内容由发布期按已发布制品生成，不接受手写 documents/manifest',
      ),
    }
  }
  const profile = pid
    ? ctx.profiles.find((p) => p.id === pid)
    : ctx.profiles.find((p) => p.slug === slug)
  if (!profile) {
    return {
      body,
      inlined: null,
      error: new ProfileInlineError(
        404,
        'PROFILE_NOT_FOUND',
        '配置 body.profile 引用的 Profile 不存在',
        { profile_id: pid || null, slug: slug || null },
      ),
    }
  }

  const artifacts = effectivePublishedArtifacts(ctx.artifacts, profile.id)
  if (artifacts.length === 0) {
    return {
      body,
      inlined: null,
      error: new ProfileInlineError(
        400,
        'PROFILE_NO_PUBLISHED_ARTIFACT',
        `Profile「${profile.name}」没有任何已发布的 SOUL/AGENTS/Skills，发布后不会生效于对话；请先在 Profile 编辑器发布制品`,
        { profile_id: profile.id, slug: profile.slug },
      ),
    }
  }
  if (artifacts.length > MAX_PROFILE_DOCUMENTS) {
    return {
      body,
      inlined: null,
      error: new ProfileInlineError(
        400,
        'PROFILE_TOO_MANY_DOCUMENTS',
        `Profile 已发布制品 ${artifacts.length} 条超过上限 ${MAX_PROFILE_DOCUMENTS}`,
        { profile_id: profile.id, count: artifacts.length },
      ),
    }
  }

  const hash = ctx.sha256 ?? sha256Hex
  const documents: ProfileDocument[] = []
  const manifest: ProfileManifestEntry[] = []
  for (const artifact of artifacts) {
    const bodyText = artifact.body ?? ''
    const digest = await hash(bodyText)
    if (artifact.sha256 && artifact.sha256 !== digest) {
      return {
        body,
        inlined: null,
        error: new ProfileInlineError(
          409,
          'PROFILE_ARTIFACT_SHA_MISMATCH',
          `制品 ${artifact.kind}:${artifact.path} v${artifact.version} 的 sha256 与内容不符，拒绝内联（请重新发布该制品）`,
          { artifact_id: artifact.id, stored_sha256: artifact.sha256, computed_sha256: digest },
        ),
      }
    }
    const kind = (PROFILE_INLINE_KINDS as readonly string[]).includes(String(artifact.kind))
      ? (artifact.kind as ProfileManifestEntry['kind'])
      : ('' as ProfileManifestEntry['kind'])
    const entry = { kind, path: String(artifact.path), version: Number(artifact.version || 0), sha256: digest }
    documents.push({ ...entry, body: bodyText })
    manifest.push({ ...entry })
  }
  documents.sort(compareOrder)
  manifest.sort(compareOrder)

  const documentsText = assembleDocuments({ documents })
  const inlined: ConfigProfileBlock = {
    profile_id: profile.id,
    profile_slug: profile.slug,
    profile_name: profile.name,
    manifest,
    documents,
    assembled_sha256: await hash(documentsText),
    prompt_chars: codePointLength(documentsText),
    prompt_limit: PROFILE_PROMPT_MAX_CHARS,
  }
  // 发布校验期拒绝超长：用该版本自己的 provider 段算自述行，逐字拼一次（含自述行）
  const provider = isDict((body as Record<string, unknown>).provider)
    ? ((body as Record<string, unknown>).provider as Record<string, unknown>)
    : {}
  try {
    buildSystemPrompt(inlined, provider)
  } catch (e) {
    return { body, inlined: null, error: e as ProfileInlineError }
  }
  return { body: { ...body, profile: inlined }, inlined, error: null }
}

/**
 * 发布期内联（inline_profile_for_publish 镜像）：
 * 出错时返回原 body + error，绝不写入假内联；成功时 profile 整段替换为内联块。
 */
export async function inlineProfileForPublish(body: ConfigBody, ctx: ProfileInlineContext): Promise<ProfileInlineResult> {
  return resolveInline(body, ctx)
}

/**
 * 校验期预检（profile_prompt_preview 镜像）：返回 (拼装结果, 错误文案)，不抛异常。
 * config_service.validate_version 以 `profile: {error}` 前缀聚合进校验错误。
 */
export async function profilePromptPreview(
  body: ConfigBody,
  ctx: ProfileInlineContext,
): Promise<{ prompt: string | null; error: string | null }> {
  const res = await resolveInline(body, ctx)
  if (res.error) return { prompt: null, error: res.error.message }
  if (!res.inlined) return { prompt: null, error: null }
  const provider = isDict((body as Record<string, unknown>).provider)
    ? ((body as Record<string, unknown>).provider as Record<string, unknown>)
    : {}
  try {
    return { prompt: buildSystemPrompt(res.inlined, provider), error: null }
  } catch (e) {
    return { prompt: null, error: (e as ProfileInlineError).message }
  }
}

/**
 * 三级继承的 profile 整段替换（effective_config_detail 镜像）：
 * 低层 id + 高层 documents 不做深合并；取最高含 profile 层的整段。
 */
export function effectiveProfileFromLayers(layers: Array<{ body?: ConfigBody | null }>): ConfigProfileBlock | undefined {
  let result: ConfigProfileBlock | undefined
  for (const layer of layers) {
    const p = layer.body?.profile
    if (isDict(p) && Object.keys(p).length > 0) result = p as ConfigProfileBlock
  }
  return result
}