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
/** MAX_PROFILE_SKILL_FILES（config_schema.py:24）：单 Profile 解析出的技能文件上限 */
export const MAX_PROFILE_SKILL_FILES = 64
/** SKILL_SCRIPT_EXTENSIONS（skill_artifacts.py）：脚本白名单，含脚本 ⇒ privileged */
export const SKILL_SCRIPT_EXTENSIONS = ['.py', '.sh', '.js', '.mjs'] as const
/** MAX_SKILL_FILE_BYTES（skill_artifacts.py）：单文件 256KB */
export const MAX_SKILL_FILE_BYTES = 262144
/** MAX_SKILL_PATH_SEGMENTS（skill_artifacts.py）：路径层级上限 */
export const MAX_SKILL_PATH_SEGMENTS = 6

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
  deepseek: 'DeepSeek',
  openai_compatible: 'OpenAI 兼容通用端点',
  generic: '通用 OpenAI 兼容',
}

const DETECT_HINTS: Array<[string, string[]]> = [
  ['llama_cpp', ['llama.cpp', 'llamacpp', 'llama-cpp', 'llama_cpp']],
  ['vllm', ['vllm', 'v-llm']],
  ['strata', ['strata']],
  // 必须排在 generic/openai_compatible 兜底之前（镜像后端 _DETECT_HINTS，诊断 §9.3）
  ['deepseek', ['api.deepseek.com', 'deepseek-']],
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
// 技能绑定解析（v1.1 W2-6 / D3：镜像 skill_binding_service.resolve_profile_skills）
// 技能内容一律来自 fa_config_skill_bindings → 已发布 SkillVersion；
// 草稿 / revoked 绝不进入线上配置（fail-closed）。
// ---------------------------------------------------------------------------

/** fa_config_skill_bindings 行（结构类型，与 mocks/skillDb.ts 兼容） */
export interface SkillBindingLike {
  id: string
  profile_id: string
  skill_id: string
  version_policy: string
  pinned_version_id: string | null
  priority: number
  enabled: boolean
}

/** fa_skills 行 */
export interface SkillLike {
  id: string
  name: string
  status: string
  risk_level: string
}

/** fa_skill_files 行 */
export interface SkillFileLike {
  rel_path: string
  sha256: string
  body: string
}

/** fa_skill_versions 行 */
export interface SkillVersionLike {
  id: string
  skill_id: string
  version: number
  status: string
  manifest_sha256: string
  published_at?: string | null
  files: SkillFileLike[]
}

/** 线协议 skill_files[] 条目（config_schema：path/version/sha256/body，只收白名单脚本） */
export interface ProfileSkillFileEntry {
  path: string
  version: number
  sha256: string
  body: string
}

/** ResolvedSkill.summary() 逐字镜像（privileged ack 门禁与快照的数据源） */
export interface ResolvedSkillSummary {
  skill_id: string
  slug: string
  version: number
  version_id: string
  manifest_sha256: string
  version_policy: string
  priority: number
  path: string
  sha256: string
  file_count: number
  risk_level: string
  privileged: boolean
}

/** ProfileSkillInline（解析产物） */
export interface ProfileSkillInline {
  profile_id: string
  profile_slug: string
  documents: ProfileDocument[]
  skill_files: ProfileSkillFileEntry[]
  manifest: ProfileManifestEntry[]
  skills: ResolvedSkillSummary[]
  resolved_at: string
}

/** 脚本白名单判定（镜像 is_allowed_skill_script 的扩展名部分） */
export function isSkillScriptPath(path: string): boolean {
  const dot = path.lastIndexOf('.')
  if (dot < 0) return false
  return (SKILL_SCRIPT_EXTENSIONS as readonly string[]).includes(path.slice(dot).toLowerCase())
}

/** W2-fe-fix M5：二进制判定唯一口径（镜像 shared/protocols/skill_artifacts.py）：
 * 脚本后缀 + 前 8 字符含 %PDF- 魔数。mocks/handlers/skills.ts 与本文件共用此函数，
 * 禁止两侧各自维护判定逻辑（R1 MINOR-5：C0 控制字符正则与后端漂移，已删除）。 */
export function isBinarySkillScript(relPath: string, body: string): boolean {
  return isSkillScriptPath(relPath) && body.slice(0, 8).includes('%PDF-')
}

/** validate_skill_file_path 可观测子集（错误文案逐字镜像 skill_artifacts.py） */
export function validateSkillFilePathMirror(path: string): string {
  if (!path) throw new Error('技能文件路径不能为空')
  if (path.length > 200) throw new Error('技能文件路径过长')
  // eslint-disable-next-line no-control-regex -- 逐字镜像后端控制字符校验
  if (path.includes('\\') || /[\x00-\x1f]/.test(path) || /^[A-Za-z]:/.test(path)) {
    throw new Error('技能文件路径不允许反斜杠/盘符/控制字符')
  }
  if (path.startsWith('/')) throw new Error('技能文件路径必须是相对路径')
  if (!/^[A-Za-z0-9._/-]+$/.test(path)) throw new Error('技能文件路径含不允许的字符')
  const parts = path.split('/')
  if (parts.some((p) => p === '' || p === '.' || p === '..')) {
    throw new Error('技能文件路径不允许空片段、. 或 ..')
  }
  if (parts.length > MAX_SKILL_PATH_SEGMENTS) throw new Error('技能文件路径层级过深')
  return path
}

/** validate_skill_file_body 可观测子集（只收文本脚本） */
export function validateSkillFileBodyMirror(path: string, body: string): string {
  if (!body.trim()) throw new Error('技能文件内容不能为空')
  if (body.includes('\u0000')) throw new Error('技能文件内容不允许 NUL 字符（只收文本脚本）')
  const size = new TextEncoder().encode(body).length
  if (size > MAX_SKILL_FILE_BYTES) {
    throw new Error(`技能文件超过 ${MAX_SKILL_FILE_BYTES} 字节上限（实测 ${size}）`)
  }
  // W2-fe-fix M5：与 mocks/handlers/skills.ts 共用 isBinarySkillScript（脚本后缀 + %PDF- 魔数）
  if (isBinarySkillScript(path, body)) {
    throw new Error('技能脚本必须是文本脚本，不收二进制内容')
  }
  return body
}

/** manifest_sha256 = sha256(join(sorted(f"{rel}\0{digest}\n")))（镜像 _manifest_sha256） */
export async function skillManifestSha256(
  files: { rel_path: string; sha256: string }[],
  hash: Sha256Fn,
): Promise<string> {
  const payload = [...files]
    .sort((a, b) => (a.rel_path < b.rel_path ? -1 : a.rel_path > b.rel_path ? 1 : 0))
    .map((f) => `${f.rel_path}\u0000${f.sha256}\n`)
    .join('')
  return hash(payload)
}

/** 绑定策略 → 具体已发布版本（镜像 resolve_binding_version，fail-closed） */
export function resolveBindingVersionMirror(
  binding: SkillBindingLike,
  versions: SkillVersionLike[],
): SkillVersionLike {
  const policy = String(binding.version_policy ?? '').trim()
  const ofSkill = versions.filter((v) => v.skill_id === binding.skill_id)
  if (policy === 'pinned') {
    const version = ofSkill.find((v) => v.id === binding.pinned_version_id)
    if (!version) {
      throw new ProfileInlineError(409, 'SKILL_VERSION_NOT_FOUND',
        `绑定 ${binding.id} 固定的技能版本不存在或不属于该技能`,
        { binding_id: binding.id, skill_id: binding.skill_id, pinned_version_id: binding.pinned_version_id })
    }
    if (version.status === 'revoked') {
      throw new ProfileInlineError(409, 'SKILL_VERSION_REVOKED',
        `绑定固定的技能版本 v${version.version} 已下架（revoked），拒绝发布`,
        { binding_id: binding.id, skill_id: binding.skill_id, version: version.version, version_id: version.id })
    }
    if (version.status !== 'published') {
      throw new ProfileInlineError(409, 'SKILL_VERSION_NOT_PUBLISHED',
        `绑定固定的技能版本 v${version.version} 不是已发布版本（status=${version.status}）`,
        { binding_id: binding.id, skill_id: binding.skill_id, version: version.version, version_id: version.id, status: version.status })
    }
    return version
  }
  if (policy !== 'follow_published') {
    throw new ProfileInlineError(409, 'SKILL_BINDING_POLICY_INVALID',
      `未知的绑定策略 '${policy}'（只支持 pinned / follow_published）`,
      { binding_id: binding.id, skill_id: binding.skill_id, version_policy: policy })
  }
  const published = ofSkill.filter((v) => v.status === 'published')
  if (!published.length) {
    throw new ProfileInlineError(409, 'SKILL_NO_PUBLISHED_VERSION',
      '绑定策略 follow_published 但该技能没有任何已发布版本，拒绝发布（不会下发草稿内容）',
      { binding_id: binding.id, skill_id: binding.skill_id })
  }
  return published.reduce((best, v) => (v.version > best.version ? v : best))
}

/** 单绑定解析（镜像 resolve_binding + _resolved_files）；失败抛 ProfileInlineError */
async function resolveBindingMirror(
  binding: SkillBindingLike,
  skill: SkillLike,
  versions: SkillVersionLike[],
  hash: Sha256Fn,
): Promise<{ document: ProfileDocument; files: ProfileSkillFileEntry[]; version: SkillVersionLike }> {
  if (skill.status !== 'active') {
    throw new ProfileInlineError(409, 'SKILL_ARCHIVED',
      `技能「${skill.name}」已归档，不可被 Profile 绑定解析`,
      { profile_id: binding.profile_id, binding_id: binding.id, skill_id: skill.id, status: skill.status })
  }
  const version = resolveBindingVersionMirror(binding, versions)
  const rows = version.files ?? []
  if (!rows.length) {
    throw new ProfileInlineError(409, 'SKILL_VERSION_NO_FILES',
      `技能「${skill.name}」v${version.version} 没有文件集，拒绝发布`,
      { skill_id: skill.id, slug: skill.name, version: version.version, version_id: version.id })
  }
  let document: ProfileDocument | null = null
  const files: ProfileSkillFileEntry[] = []
  for (const row of rows) {
    const wirePath = `${SKILL_PATH_PREFIX}${skill.name}/${row.rel_path}`
    let normalized: string
    let bodyText: string
    try {
      normalized = validateSkillFilePathMirror(wirePath)
      bodyText = validateSkillFileBodyMirror(normalized, row.body ?? '')
    } catch (exc) {
      throw new ProfileInlineError(409, 'SKILL_FILE_INVALID',
        `技能「${skill.name}」v${version.version} 的文件 ${row.rel_path} 不合法：${(exc as Error).message}`,
        { skill_id: skill.id, slug: skill.name, version: version.version, rel_path: row.rel_path })
    }
    const digest = await hash(bodyText)
    if (row.sha256 && row.sha256 !== digest) {
      throw new ProfileInlineError(409, 'SKILL_FILE_SHA_MISMATCH',
        `技能「${skill.name}」v${version.version} 的文件 ${row.rel_path} sha256 与内容不符，拒绝内联（请重新发布该版本）`,
        { skill_id: skill.id, slug: skill.name, version: version.version, rel_path: row.rel_path, stored_sha256: row.sha256, computed_sha256: digest })
    }
    if (row.rel_path === SKILL_FILE_NAME) {
      document = { kind: 'SKILL', path: normalized, version: version.version, sha256: digest, body: bodyText }
    } else if (isSkillScriptPath(normalized)) {
      files.push({ path: normalized, version: version.version, sha256: digest, body: bodyText })
    }
    // 非脚本附件不下发（与 legacy 口径一致）
  }
  if (!document) {
    throw new ProfileInlineError(409, 'SKILL_ENTRY_MISSING',
      `技能「${skill.name}」v${version.version} 缺少入口文档 ${SKILL_FILE_NAME}，拒绝发布`,
      { skill_id: skill.id, slug: skill.name, version: version.version })
  }
  files.sort((a, b) => (a.path < b.path ? -1 : a.path > b.path ? 1 : 0))
  const computedManifest = await skillManifestSha256(
    rows.map((r) => ({ rel_path: r.rel_path, sha256: r.sha256 })), hash,
  )
  if (version.manifest_sha256 && version.manifest_sha256 !== computedManifest) {
    throw new ProfileInlineError(409, 'SKILL_MANIFEST_SHA_MISMATCH',
      `技能「${skill.name}」v${version.version} 的 manifest_sha256 与文件集不符，拒绝发布（版本不可变性被破坏）`,
      { skill_id: skill.id, slug: skill.name, version: version.version, version_id: version.id, stored: version.manifest_sha256, computed: computedManifest })
  }
  return { document, files, version }
}

/**
 * Profile 启用绑定 → 技能文档/文件/摘要（镜像 resolve_profile_skills）。
 * 排序 (priority ASC, skill.name ASC)；工作区路径（文档+文件）冲突 409；数量超限 400。
 */
export async function resolveProfileSkillsMirror(
  profile: { id: string; slug: string },
  bindings: SkillBindingLike[],
  skills: SkillLike[],
  versions: SkillVersionLike[],
  hash: Sha256Fn,
  now: () => string = () => new Date().toISOString(),
): Promise<ProfileSkillInline> {
  const active = bindings
    .filter((b) => b.profile_id === profile.id && b.enabled)
    .map((b) => ({ binding: b, skill: skills.find((s) => s.id === b.skill_id) }))
    .filter((x): x is { binding: SkillBindingLike; skill: SkillLike } => x.skill !== undefined)
    .sort((a, b) => a.binding.priority - b.binding.priority
      || (a.skill.name < b.skill.name ? -1 : a.skill.name > b.skill.name ? 1 : 0))
  const documents: ProfileDocument[] = []
  const skillFiles: ProfileSkillFileEntry[] = []
  const manifest: ProfileManifestEntry[] = []
  const summaries: ResolvedSkillSummary[] = []
  const seenPaths = new Map<string, string>()
  for (const { binding, skill } of active) {
    const resolved = await resolveBindingMirror(binding, skill, versions, hash)
    const paths = [resolved.document.path, ...resolved.files.map((f) => f.path)]
    for (const path of paths) {
      const owner = seenPaths.get(path)
      if (owner !== undefined) {
        throw new ProfileInlineError(409, 'SKILL_PATH_CONFLICT',
          `Profile「${profile.slug}」解析后的工作区路径重复：${path}（已由技能 ${owner} 占用，冲突技能 ${skill.name}）`,
          { profile_id: profile.id, path, existing_skill: owner, skill: skill.name })
      }
      seenPaths.set(path, skill.name)
    }
    documents.push(resolved.document)
    skillFiles.push(...resolved.files)
    manifest.push({ kind: 'SKILL', path: resolved.document.path, version: resolved.version.version, sha256: resolved.document.sha256 })
    summaries.push({
      skill_id: skill.id,
      slug: skill.name,
      version: resolved.version.version,
      version_id: resolved.version.id,
      manifest_sha256: resolved.version.manifest_sha256,
      version_policy: binding.version_policy,
      priority: binding.priority,
      path: resolved.document.path,
      sha256: resolved.document.sha256,
      file_count: resolved.files.length + 1,
      risk_level: skill.risk_level,
      privileged: skill.risk_level === 'privileged' || resolved.files.length > 0,
    })
  }
  if (documents.length > MAX_PROFILE_DOCUMENTS) {
    throw new ProfileInlineError(400, 'PROFILE_TOO_MANY_DOCUMENTS',
      `Profile「${profile.slug}」绑定解析出 ${documents.length} 篇技能文档，超过上限 ${MAX_PROFILE_DOCUMENTS}`,
      { profile_id: profile.id, count: documents.length })
  }
  if (skillFiles.length > MAX_PROFILE_SKILL_FILES) {
    throw new ProfileInlineError(400, 'PROFILE_TOO_MANY_SKILL_FILES',
      `Profile「${profile.slug}」绑定解析出 ${skillFiles.length} 个技能文件，超过上限 ${MAX_PROFILE_SKILL_FILES}`,
      { profile_id: profile.id, count: skillFiles.length })
  }
  documents.sort(compareOrder)
  manifest.sort(compareOrder)
  skillFiles.sort((a, b) => (a.path < b.path ? -1 : a.path > b.path ? 1 : 0))
  return {
    profile_id: profile.id, profile_slug: profile.slug,
    documents, skill_files: skillFiles, manifest, skills: summaries,
    resolved_at: now(),
  }
}

/**
 * 绑定解析结果合并进内联 profile（镜像 merge_inlined_profile，纯函数）。
 * 非 SKILL 文档逐字保留；技能部分以 resolved 为准；重算 assembled_sha256/prompt_chars。
 */
export async function mergeInlinedProfileMirror(
  inlined: ConfigProfileBlock,
  resolved: ProfileSkillInline,
  hash: Sha256Fn,
): Promise<ConfigProfileBlock> {
  const baseDocuments = (inlined.documents ?? []).filter((d) => d.kind !== 'SKILL')
  const baseManifest = (inlined.manifest ?? []).filter((m) => m.kind !== 'SKILL')
  const documents = [...baseDocuments, ...resolved.documents]
  const manifest = [...baseManifest, ...resolved.manifest]
  if (documents.length > MAX_PROFILE_DOCUMENTS) {
    throw new ProfileInlineError(400, 'PROFILE_TOO_MANY_DOCUMENTS',
      `Profile「${resolved.profile_slug}」合并后 ${documents.length} 篇文档，超过上限 ${MAX_PROFILE_DOCUMENTS}`,
      { profile_id: resolved.profile_id, count: documents.length })
  }
  documents.sort(compareOrder)
  manifest.sort(compareOrder)
  const assembled = assembleDocuments({ documents })
  const promptChars = codePointLength(assembled)
  const merged: ConfigProfileBlock = {
    ...inlined,
    documents,
    manifest,
    skill_files: [...resolved.skill_files],
    assembled_sha256: await hash(assembled),
    prompt_chars: promptChars,
    prompt_limit: PROFILE_PROMPT_MAX_CHARS,
  }
  if (promptChars > PROFILE_PROMPT_MAX_CHARS) {
    throw new ProfileInlineError(400, 'PROFILE_PROMPT_TOO_LONG',
      `Profile「${resolved.profile_slug}」合并后 ${promptChars} 字符，超过 system_prompt 上限 ${PROFILE_PROMPT_MAX_CHARS}`,
      { profile_id: resolved.profile_id, chars: promptChars, limit: PROFILE_PROMPT_MAX_CHARS })
  }
  return merged
}

/**
 * privileged ack 技能集摘要（镜像 config_service.privileged_ack_digest）：
 * sorted(f"{skill_id}\0{version_id}\0{manifest_sha256}") join '\n' → sha256。
 * 只记 Console 列（privileged_ack_sha256），不进线协议（ADR-002）。
 */
export async function privilegedAckDigest(
  skills: { skill_id: string; version_id: string; manifest_sha256: string }[],
  hash: Sha256Fn,
): Promise<string> {
  const lines = skills
    .map((s) => `${s.skill_id}\u0000${s.version_id}\u0000${s.manifest_sha256}`)
    .sort()
  return hash(lines.join('\n'))
}

// ---------------------------------------------------------------------------
// 发布期内联（profile_inline_service.inline_profile_for_publish 镜像）
// ---------------------------------------------------------------------------

export interface ProfileInlineContext {
  profiles: Profile[]
  artifacts: ProfileArtifact[]
  /** 默认 crypto.subtle 真实哈希；Mock 可注入 db.sha256Hex（含旧浏览器降级） */
  sha256?: Sha256Fn
  /** D3（v1.1 W2-6）：技能绑定解析数据源（缺省视为空集 —— 无挂载即无技能文档） */
  skillBindings?: SkillBindingLike[]
  skills?: SkillLike[]
  skillVersions?: SkillVersionLike[]
  /** resolved_at 时间源（默认 new Date().toISOString()） */
  now?: () => string
}

export interface ProfileInlineResult {
  /** 内联后的 body（未引用 profile 或出错时为原 body，绝不伪造内联） */
  body: ConfigBody
  inlined: ConfigProfileBlock | null
  error: ProfileInlineError | null
  /** 本次解析到的技能摘要（privileged ack 门禁与快照的数据源；无技能时空数组） */
  skills?: ResolvedSkillSummary[]
  /** 技能解析时间（快照 resolved_at；无技能时 null） */
  resolved_at?: string | null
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
): Promise<{ body: ConfigBody; inlined: ConfigProfileBlock | null; error: ProfileInlineError | null; skills?: ResolvedSkillSummary[]; resolved_at?: string | null }> {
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

  // D3（v1.1 W2-6）：legacy SKILL 无读兼容 —— 任何残留行（含草稿）fail-closed，引导回填
  const legacyRows = ctx.artifacts.filter((a) => a.profile_id === profile.id && a.kind === 'SKILL')
  if (legacyRows.length > 0) {
    const legacyPublished = legacyRows.filter((a) => a.status === 'published').length
    return {
      body,
      inlined: null,
      error: new ProfileInlineError(
        409,
        'SKILL_LEGACY_BACKFILL_REQUIRED',
        `Profile「${profile.name}」仍有 ${legacyRows.length} 条 legacy kind='SKILL' 制品` +
        `（已发布 ${legacyPublished} 条）：v1.1 起技能只从绑定解析下发，legacy 行不再参与内联；` +
        '请先运行 scripts/backfill_skill_model.py 完成回填（migrate + delete）后重新发布',
        { profile_id: profile.id, slug: profile.slug, legacy_rows: legacyRows.length, legacy_published_rows: legacyPublished, backfill: 'scripts/backfill_skill_model.py' },
      ),
    }
  }
  const hash = ctx.sha256 ?? sha256Hex
  // D3：documents 只来自 SOUL/AGENTS 已发布制品；技能段一律以绑定解析为准（唯一解析点）
  const artifacts = effectivePublishedArtifacts(ctx.artifacts.filter((a) => a.kind !== 'SKILL'), profile.id)
  const resolved = await resolveProfileSkillsMirror(
    { id: profile.id, slug: profile.slug },
    ctx.skillBindings ?? [], ctx.skills ?? [], ctx.skillVersions ?? [], hash,
    ctx.now ?? (() => new Date().toISOString()),
  )
  if (artifacts.length === 0 && resolved.documents.length === 0) {
    return {
      body,
      inlined: null,
      error: new ProfileInlineError(
        400,
        'PROFILE_NO_PUBLISHED_ARTIFACT',
        `Profile「${profile.name}」没有任何已发布的 SOUL/AGENTS/Skills，发布后不会生效于对话；请先在 Profile 编辑器发布制品或挂载已发布技能`,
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
  let inlined: ConfigProfileBlock = {
    profile_id: profile.id,
    profile_slug: profile.slug,
    profile_name: profile.name,
    manifest,
    documents,
    skill_files: [],
    assembled_sha256: await hash(documentsText),
    prompt_chars: codePointLength(documentsText),
    prompt_limit: PROFILE_PROMPT_MAX_CHARS,
  }
  let resolvedSkills: ResolvedSkillSummary[] = []
  let resolvedAt: string | null = null
  if (resolved.documents.length > 0) {
    // 技能段只以绑定解析结果为准（D3：没有 legacy 叠加/回退分支）
    inlined = await mergeInlinedProfileMirror(inlined, resolved, hash)
    resolvedSkills = resolved.skills
    resolvedAt = resolved.resolved_at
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
  return { body: { ...body, profile: inlined }, inlined, error: null, skills: resolvedSkills, resolved_at: resolvedAt }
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
): Promise<{ prompt: string | null; error: string | null; issue?: { code: string; message: string; details: Record<string, unknown> } | null }> {
  const res = await resolveInline(body, ctx)
  if (res.error) {
    // MINOR-2：保留与发布期同一 code，errors + issues 双写
    return { prompt: null, error: res.error.message, issue: { code: res.error.code, message: res.error.message, details: res.error.details ?? {} } }
  }
  if (!res.inlined) return { prompt: null, error: null, issue: null }
  const provider = isDict((body as Record<string, unknown>).provider)
    ? ((body as Record<string, unknown>).provider as Record<string, unknown>)
    : {}
  try {
    return { prompt: buildSystemPrompt(res.inlined, provider), error: null, issue: null }
  } catch (e) {
    const err = e as ProfileInlineError
    return { prompt: null, error: err.message, issue: { code: err.code ?? 'PROFILE_PROMPT_TOO_LONG', message: err.message, details: err.details ?? {} } }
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