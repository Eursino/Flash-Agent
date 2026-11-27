/**
 * Skill 资源 MSW handlers（v1.1 W2-5）。
 *
 * 逐条镜像后端真实校验与错误码（禁止放宽）：
 * - console/services/skill_service.py（CRUD/版本/发布守卫）
 * - console/services/skill_dependency_service.py（约束/环/风险传递）
 * - console/services/skill_mount_service.py + skill_binding_service.py（挂载/解析）
 * - shared/protocols/skill_artifacts.py（路径/白名单/体积）
 * 契约源：docs/contracts/openapi.json @247b6eff（108 paths/144 ops）。
 * 权限：读 profiles:read / 写 profiles:write（require_global 口径）。
 */
import { http } from 'msw'
import { profiles } from '../db'
import { API, auditFailure, auditSuccess, fail, guarded, ok, okPage, paginate } from '../helpers'
import {
  computeManifest, configSkillSnapshots, initSkillDb, makeFile, skillBindings, skillDependencies,
  skillVersions, skills, utf8Bytes,
  type MockSkill, type MockSkillBinding, type MockSkillFile, type MockSkillVersion,
} from '../skillDb'
import { nowIso, sha256Hex, uuid } from '../db'
import { isBinarySkillScript } from '@/utils/profileInline'
import type { SkillDependencyIn, SkillFileWrite } from '@/api/types'

// ---------------------------------------------------------------------------
// 常量（镜像 skill_service.py / skill_artifacts.py / skill_dependency_service.py）
// ---------------------------------------------------------------------------
const SKILL_NAME_PATTERN = /^[a-z0-9][a-z0-9_-]{1,62}$/
const RISK_LEVELS = ['read_only', 'business_write', 'privileged'] as const
const SKILL_STATUSES = ['active', 'deprecated', 'archived'] as const
const RISK_ORDER: Record<string, number> = { read_only: 0, business_write: 1, privileged: 2 }
const MAX_SKILL_FILES = 64
const MAX_SKILL_FILE_BYTES = 256 * 1024
const MAX_SKILL_VERSION_BYTES = 2 * 1024 * 1024
const MAX_SKILL_PATH_SEGMENTS = 6
// W2-fe-fix M1：镜像契约 ProfileSkillsPut.skills maxItems=64（pydantic Field(max_length=64)，
// schemas.py:1430）——超限属 schema 校验失败，400 VALIDATION_ERROR 同形（非自造业务码）
const MAX_PROFILE_MOUNTS = 64
// W2-fe-fix M2：镜像 SkillCreate/SkillPatch 元数据上限（schemas.py:1321/1331 maxLength/maxItems）
const MAX_SKILL_DISPLAY_NAME_CHARS = 128
const MAX_SKILL_DESCRIPTION_CHARS = 1000
// [FIX-FE2] D5：镜像 SkillVersionCreate.changelog max_length=2000（schemas.py:1420）
const MAX_SKILL_CHANGELOG_CHARS = 2000
const MAX_SKILL_LABELS = 20
const SCRIPT_EXTENSIONS = ['.py', '.sh', '.js', '.mjs']
const CONSTRAINT_RE = /^(exact|>=):([0-9]+)$/
const ENTRY_REL_PATH = 'SKILL.md'

type RiskLevel = (typeof RISK_LEVELS)[number]

/** 后端 ApiError → MSW Response（throw 后由 MSW 直接作为响应） */
function skillError(status: number, code: string, message: string, details?: Record<string, unknown>): Response {
  return fail(status, code, message, details)
}

// ---------------------------------------------------------------------------
// 路径 / 正文校验（镜像 shared/protocols/skill_artifacts.py）
// ---------------------------------------------------------------------------
function pathError(fullPath: string): string | null {
  if (!fullPath) return '技能文件路径不能为空'
  if (fullPath.length > 200) return '技能文件路径过长'
  // eslint-disable-next-line no-control-regex -- 镜像后端 skill_artifacts 控制字符拒绝口径
  if (/[\\\x00-\x1f]/.test(fullPath) || /^[A-Za-z]:/.test(fullPath)) return '技能文件路径不允许反斜杠、盘符或控制字符'
  if (fullPath.startsWith('/')) return '技能文件路径必须是相对路径'
  if (!/^[A-Za-z0-9._/-]+$/.test(fullPath)) return '技能文件路径含不允许的字符'
  const segments = fullPath.split('/')
  if (segments.some((s) => s === '' || s === '.' || s === '..')) return '技能文件路径不允许空片段、. 或 ..'
  if (segments.length > MAX_SKILL_PATH_SEGMENTS) return '技能文件路径层级过深'
  return null
}

function bodyError(body: unknown, relPath = ''): string | null {
  // 镜像后端 validate_skill_file_body：`not text.strip()` —— 纯空白也视为空（禁止放宽）
  if (typeof body !== 'string' || body.trim().length === 0) return '技能文件内容不能为空'
  if (body.includes('\u0000')) return '技能文件内容不允许 NUL 字符（只收文本脚本）'
  if (utf8Bytes(body) > MAX_SKILL_FILE_BYTES) {
    return `技能文件超过 ${MAX_SKILL_FILE_BYTES} 字节上限（实测 ${utf8Bytes(body)}）`
  }
  // W2-fe-fix M5：二进制判定与 utils/profileInline.ts 共用同一函数（脚本后缀 + %PDF- 魔数，
  // 镜像 shared/protocols/skill_artifacts.py），两侧口径不再漂移
  if (isBinarySkillScript(relPath, body)) return '技能脚本必须是文本脚本，不收二进制内容'
  return null
}

function isAllowedScript(relPath: string): boolean {
  return SCRIPT_EXTENSIONS.some((ext) => relPath.toLowerCase().endsWith(ext))
}

// ---------------------------------------------------------------------------
// 技能 / 版本查找与载荷
// ---------------------------------------------------------------------------
function requireSkill(skillId: string): MockSkill {
  const skill = skills.find((s) => s.id === skillId)
  if (!skill) throw skillError(404, 'SKILL_NOT_FOUND', '技能不存在')
  return skill
}

function versionsOf(skillId: string): MockSkillVersion[] {
  return skillVersions.filter((v) => v.skill_id === skillId)
}

function latestVersions(skillId: string): [number | null, number | null] {
  const all = versionsOf(skillId)
  const latest = all.length ? Math.max(...all.map((v) => v.version)) : null
  const published = all.filter((v) => v.status === 'published')
  return [latest, published.length ? Math.max(...published.map((v) => v.version)) : null]
}

function referencesOf(skillId: string) {
  return skillBindings
    .filter((b) => b.skill_id === skillId)
    .map((b) => ({ binding: b, profile: profiles.find((p) => p.id === b.profile_id) }))
    .filter((x): x is { binding: MockSkillBinding; profile: (typeof profiles)[number] } => Boolean(x.profile))
    .sort((a, b) => a.binding.priority - b.binding.priority || a.profile.name.localeCompare(b.profile.name))
    .map(({ binding, profile }) => ({
      binding_id: binding.id,
      profile_id: profile.id,
      profile_name: profile.name,
      profile_slug: profile.slug,
      version_policy: binding.version_policy,
      pinned_version_id: binding.pinned_version_id,
      priority: binding.priority,
      enabled: binding.enabled,
    }))
}

function dependencyReferencesOf(skillId: string) {
  return skillDependencies
    .filter((d) => d.depends_on_skill_id === skillId)
    .map((d) => {
      const version = skillVersions.find((v) => v.id === d.skill_version_id)
      const owner = version ? skills.find((s) => s.id === version.skill_id) : undefined
      return version && owner
        ? {
            skill_id: owner.id, skill_name: owner.name, skill_version_id: version.id,
            version: version.version, version_constraint: d.version_constraint, optional: d.optional,
          }
        : null
    })
    .filter((x): x is NonNullable<typeof x> => x !== null)
}

function skillPayload(
  skill: MockSkill,
  opts: { latest?: number | null; published?: number | null; bindingCount?: number; references?: ReturnType<typeof referencesOf> | null } = {},
) {
  const [latest, published] = latestVersions(skill.id)
  return {
    id: skill.id, name: skill.name, display_name: skill.display_name, description: skill.description,
    risk_level: skill.risk_level, status: skill.status, labels: [...skill.labels], owner_id: skill.owner_id,
    created_at: skill.created_at, updated_at: skill.updated_at,
    latest_version: opts.latest !== undefined ? opts.latest : latest,
    latest_published_version: opts.published !== undefined ? opts.published : published,
    binding_count: opts.bindingCount ?? skillBindings.filter((b) => b.skill_id === skill.id).length,
    references: opts.references !== undefined ? opts.references : null,
  }
}

function versionPayload(v: MockSkillVersion, includeBody = false, publishedBy: string | null = null) {
  return {
    id: v.id, skill_id: v.skill_id, version: v.version, status: v.status,
    entry_rel_path: v.entry_rel_path, manifest_sha256: v.manifest_sha256,
    file_count: v.file_count, total_bytes: v.total_bytes, changelog: v.changelog,
    based_on_version: v.based_on_version, created_by: v.created_by, created_at: v.created_at,
    published_at: v.published_at,
    // published_by 非持久列：仅回显本次发布请求主体（镜像后端 version_payload）
    published_by: v.status === 'published' ? (publishedBy ?? v.published_by) : null,
    revoked_at: v.revoked_at,
    files: [...v.files].sort((a, b) => a.rel_path.localeCompare(b.rel_path)).map((f) => ({
      rel_path: f.rel_path, sha256: f.sha256, size_bytes: f.size_bytes, content_kind: f.content_kind,
      ...(includeBody ? { body: f.body } : {}),
    })),
  }
}

// ---------------------------------------------------------------------------
// 元数据校验（镜像 skill_service.validate_*）
// ---------------------------------------------------------------------------
function validateSkillName(name: unknown): string {
  const normalized = String(name ?? '')
  if (!SKILL_NAME_PATTERN.test(normalized)) {
    throw skillError(400, 'SKILL_NAME_INVALID', '技能名称必须是小写字母/数字/下划线/连字符，2~63 字符且以字母数字开头', {
      name: normalized, pattern: SKILL_NAME_PATTERN.source,
    })
  }
  return normalized
}

/** W2-fe-fix M2：镜像 SkillCreate/SkillPatch 元数据长度 schema 校验（pydantic maxLength/maxItems，
 * schemas.py:1321/1331）。一次收集全部字段错误，400 VALIDATION_ERROR 与后端
 * RequestValidationError 处理器同形（errors.py:118-126，details.fields[{loc,type,msg}]）。 */
function assertMetadataSchema(body: Record<string, unknown>): void {
  const fields: { loc: string[]; type: string; msg: string }[] = []
  const displayName = body.display_name
  if (typeof displayName === 'string' && displayName.length > MAX_SKILL_DISPLAY_NAME_CHARS) {
    fields.push({
      loc: ['body', 'display_name'], type: 'string_too_long',
      msg: `String should have at most ${MAX_SKILL_DISPLAY_NAME_CHARS} characters`,
    })
  }
  const description = body.description
  if (typeof description === 'string' && description.length > MAX_SKILL_DESCRIPTION_CHARS) {
    fields.push({
      loc: ['body', 'description'], type: 'string_too_long',
      msg: `String should have at most ${MAX_SKILL_DESCRIPTION_CHARS} characters`,
    })
  }
  const labels = body.labels
  if (Array.isArray(labels) && labels.length > MAX_SKILL_LABELS) {
    fields.push({
      loc: ['body', 'labels'], type: 'too_long',
      msg: `List should have at most ${MAX_SKILL_LABELS} items after validation, not ${labels.length}`,
    })
  }
  if (fields.length) throw skillError(400, 'VALIDATION_ERROR', '请求参数校验失败', { fields })
}

function validateRiskLevel(value: unknown): RiskLevel {
  if (!RISK_LEVELS.includes(value as RiskLevel)) {
    throw skillError(400, 'SKILL_RISK_LEVEL_INVALID', `风险级别必须是 ${JSON.stringify(RISK_LEVELS)} 之一`, { risk_level: value })
  }
  return value as RiskLevel
}

function validateStatus(value: unknown): (typeof SKILL_STATUSES)[number] {
  if (!SKILL_STATUSES.includes(value as (typeof SKILL_STATUSES)[number])) {
    throw skillError(400, 'SKILL_STATUS_INVALID', `技能状态必须是 ${JSON.stringify(SKILL_STATUSES)} 之一`, { status: value })
  }
  return value as (typeof SKILL_STATUSES)[number]
}

function publishedVersionsWithScripts(skillId: string): number[] {
  return versionsOf(skillId)
    .filter((v) => v.status === 'published' && v.files.some((f) => f.content_kind === 'script'))
    .map((v) => v.version)
    .sort((a, b) => a - b)
}

// ---------------------------------------------------------------------------
// 文件准备（镜像 skill_service._normalize_rel_path / _prepare_files）
// ---------------------------------------------------------------------------
function normalizeRelPath(skill: MockSkill, relPath: unknown): string {
  let raw = String(relPath ?? '').trim()
  const prefix = `skills/${skill.name}/`
  if (raw.startsWith(prefix)) raw = raw.slice(prefix.length)
  const err = pathError(`${prefix}${raw}`)
  if (err) throw skillError(400, 'SKILL_FILE_PATH_INVALID', `技能文件路径不合规：${err}`, { rel_path: relPath })
  return raw
}

async function prepareFiles(skill: MockSkill, files: SkillFileWrite[]): Promise<MockSkillFile[]> {
  const prepared: MockSkillFile[] = []
  const seen = new Set<string>()
  for (const item of files) {
    const relPath = normalizeRelPath(skill, item.rel_path)
    if (relPath === ENTRY_REL_PATH) {
      throw skillError(400, 'SKILL_FILE_RESERVED_PATH', 'SKILL.md 是入口文档，请用 skill_md 字段提交', { rel_path: relPath })
    }
    if (seen.has(relPath)) {
      throw skillError(400, 'SKILL_FILE_DUPLICATE_PATH', '同一路径在 files[] 中重复', { rel_path: relPath })
    }
    seen.add(relPath)
    if (!isAllowedScript(relPath)) {
      throw skillError(400, 'SKILL_FILE_TYPE_NOT_ALLOWED', '技能附属文件只收白名单文本脚本（.py/.sh/.js/.mjs）', { rel_path: relPath })
    }
    const err = bodyError(item.body, relPath)
    if (err) throw skillError(400, 'SKILL_FILE_INVALID', `技能文件不合规：${err}`, { rel_path: relPath })
    const digest = await sha256Hex(item.body)
    const declared = String(item.sha256 ?? '').trim().toLowerCase()
    if (declared && declared !== digest) {
      throw skillError(400, 'SKILL_FILE_SHA_MISMATCH', '提交的 sha256 与内容不一致', { rel_path: relPath, declared, actual: digest })
    }
    prepared.push({ rel_path: relPath, body: item.body, sha256: digest, size_bytes: utf8Bytes(item.body), content_kind: 'script' })
  }
  return prepared
}

// ---------------------------------------------------------------------------
// 依赖（镜像 skill_dependency_service.py）
// ---------------------------------------------------------------------------
function parseConstraint(value: unknown): [string, number] {
  const raw = String(value ?? '').trim()
  const match = CONSTRAINT_RE.exec(raw)
  if (!match) {
    throw skillError(400, 'SKILL_DEPENDENCY_CONSTRAINT_INVALID', '版本约束必须是 exact:<n> 或 >=:<n>（n 为正整数）', { version_constraint: raw })
  }
  return [match[1], Number(match[2])]
}

function satisfyingVersion(skillId: string, constraint: string): MockSkillVersion | null {
  const [kind, n] = parseConstraint(constraint)
  const hits = versionsOf(skillId).filter(
    (v) => v.status === 'published' && (kind === 'exact' ? v.version === n : v.version >= n),
  )
  return hits.length ? hits.reduce((a, b) => (a.version > b.version ? a : b)) : null
}

/** 当前版本：优先最新已发布，其次最新任意版本（风险传递用） */
function currentVersion(skillId: string): MockSkillVersion | null {
  const all = versionsOf(skillId)
  const published = all.filter((v) => v.status === 'published')
  const pool = published.length ? published : all
  return pool.length ? pool.reduce((a, b) => (a.version > b.version ? a : b)) : null
}

/** 编号最大的版本（不论状态）——环检测看最新声明的依赖图（含草稿边） */
function latestAnyVersion(skillId: string): MockSkillVersion | null {
  const all = versionsOf(skillId)
  return all.length ? all.reduce((a, b) => (a.version > b.version ? a : b)) : null
}

function dependencyRows(versionId: string) {
  return skillDependencies
    .filter((d) => d.skill_version_id === versionId)
    .sort((a, b) => a.depends_on_skill_id.localeCompare(b.depends_on_skill_id))
}

function effectiveRiskLevel(skill: MockSkill, seen: Set<string> = new Set()): RiskLevel {
  if (seen.has(skill.id)) return skill.risk_level
  seen.add(skill.id)
  let level: RiskLevel = skill.risk_level
  const version = currentVersion(skill.id)
  if (!version || seen.size >= 64) return level
  for (const dep of dependencyRows(version.id)) {
    const target = skills.find((s) => s.id === dep.depends_on_skill_id)
    if (!target) continue
    const targetLevel = effectiveRiskLevel(target, seen)
    if (RISK_ORDER[targetLevel] > RISK_ORDER[level]) level = targetLevel
  }
  return level
}

function assertNoCycle(skill: MockSkill, proposedTargets: string[]): void {
  const stack = proposedTargets.map((t) => ({ id: t, depth: 0 }))
  const visited = new Set<string>()
  while (stack.length) {
    const { id: current, depth } = stack.pop()!
    if (current === skill.id) {
      throw skillError(400, 'SKILL_DEPENDENCY_CYCLE', `依赖成环：技能「${skill.name}」的依赖链回到自身`, { skill_id: skill.id, slug: skill.name })
    }
    if (visited.has(current) || depth >= 64) continue
    visited.add(current)
    const version = latestAnyVersion(current)
    if (!version) continue
    for (const dep of dependencyRows(version.id)) stack.push({ id: dep.depends_on_skill_id, depth: depth + 1 })
  }
}

function dependencyPayload(dep: { depends_on_skill_id: string; version_constraint: string; optional: boolean }) {
  const target = skills.find((s) => s.id === dep.depends_on_skill_id) ?? null
  let resolved: MockSkillVersion | null = null
  if (target) {
    try {
      resolved = satisfyingVersion(dep.depends_on_skill_id, dep.version_constraint)
    } catch {
      resolved = null // 历史脏约束：GET 不炸，按不满足呈现
    }
  }
  return {
    depends_on_skill_id: dep.depends_on_skill_id,
    depends_on_skill_name: target?.name ?? '',
    version_constraint: dep.version_constraint,
    optional: dep.optional,
    resolved_version: resolved?.version ?? null,
    resolved_version_id: resolved?.id ?? null,
    satisfied: resolved !== null,
    risk_level: target?.risk_level ?? 'read_only',
    effective_risk_level: target ? effectiveRiskLevel(target) : 'read_only',
  }
}

function versionOr404(skill: MockSkill, version: number | null): MockSkillVersion {
  if (version === null) {
    const row = currentVersion(skill.id)
    if (!row) throw skillError(404, 'SKILL_VERSION_NOT_FOUND', '技能还没有任何版本，无法声明依赖', { skill_id: skill.id })
    return row
  }
  const row = versionsOf(skill.id).find((v) => v.version === version)
  if (!row) throw skillError(404, 'SKILL_VERSION_NOT_FOUND', '技能版本不存在', { skill_id: skill.id, version })
  return row
}

function listDependenciesPayload(skill: MockSkill, version: number | null) {
  const row = versionOr404(skill, version)
  const dependencies = dependencyRows(row.id).map(dependencyPayload)
  let level: RiskLevel = skill.risk_level
  for (const item of dependencies) {
    if (RISK_ORDER[item.effective_risk_level] > RISK_ORDER[level]) level = item.effective_risk_level as RiskLevel
  }
  return {
    skill_id: skill.id, slug: skill.name, version: row.version, version_id: row.id,
    version_status: row.status, effective_risk_level: level, dependencies,
  }
}

function normalizeDependencies(skill: MockSkill, items: SkillDependencyIn[]) {
  const normalized: { depends_on_skill_id: string; version_constraint: string; optional: boolean }[] = []
  const seen = new Set<string>()
  for (const raw of items) {
    const targetId = String(raw.depends_on_skill_id ?? '').trim()
    if (!targetId) throw skillError(400, 'SKILL_DEPENDENCY_TARGET_REQUIRED', 'depends_on_skill_id 不能为空')
    if (targetId === skill.id) {
      throw skillError(400, 'SKILL_DEPENDENCY_SELF', '技能不能依赖自身', { skill_id: skill.id, slug: skill.name })
    }
    if (seen.has(targetId)) {
      throw skillError(400, 'SKILL_DEPENDENCY_DUPLICATE', '同一版本内重复声明同一依赖（(skill_version_id, depends_on_skill_id) 唯一）', { depends_on_skill_id: targetId })
    }
    seen.add(targetId)
    const target = skills.find((s) => s.id === targetId)
    if (!target) {
      throw skillError(404, 'SKILL_NOT_FOUND', '被依赖的技能不存在', { skill_id: skill.id, depends_on_skill_id: targetId })
    }
    const constraint = String(raw.version_constraint ?? '').trim()
    parseConstraint(constraint)
    const optional = Boolean(raw.optional ?? false)
    if (!optional && !satisfyingVersion(targetId, constraint)) {
      throw skillError(400, 'SKILL_DEPENDENCY_UNSATISFIED', `依赖「${target.name}」没有满足 ${constraint} 的已发布版本（非可选依赖必须可满足）`, {
        depends_on_skill_id: targetId, version_constraint: constraint,
      })
    }
    normalized.push({ depends_on_skill_id: targetId, version_constraint: constraint, optional })
  }
  return normalized
}

function assertRiskNotUnderstated(
  skill: MockSkill,
  normalized: { depends_on_skill_id: string }[],
  statusCode: number,
): void {
  const own = RISK_ORDER[skill.risk_level] ?? 0
  for (const item of normalized) {
    const target = skills.find((s) => s.id === item.depends_on_skill_id)
    if (!target) continue
    const targetLevel = effectiveRiskLevel(target)
    if (RISK_ORDER[targetLevel] > own) {
      throw skillError(statusCode, 'SKILL_RISK_UNDERSTATED',
        `技能「${skill.name}」依赖了风险级别更高的技能「${target.name}」（${targetLevel}），自身 risk_level 必须先提升到 ${targetLevel}`, {
          skill_id: skill.id, depends_on_skill_id: target.id, depends_on_skill: target.name,
          risk_level: skill.risk_level, required_risk_level: targetLevel,
        })
    }
  }
}

/** 发布期依赖复核（设计 §4.2 不变量 7）；optional 的目标缺失/不满足不阻塞 */
function assertDependenciesPublishable(skill: MockSkill, version: MockSkillVersion): void {
  const rows = dependencyRows(version.id)
  for (const row of rows) {
    const target = skills.find((s) => s.id === row.depends_on_skill_id)
    if (!target) {
      if (row.optional) continue
      throw skillError(409, 'SKILL_DEPENDENCY_TARGET_MISSING', '依赖的技能不存在（非可选依赖禁止发布）', {
        skill_id: skill.id, version: version.version, depends_on_skill_id: row.depends_on_skill_id,
      })
    }
    let hit: MockSkillVersion | null
    try {
      hit = satisfyingVersion(row.depends_on_skill_id, row.version_constraint)
    } catch {
      throw skillError(409, 'SKILL_DEPENDENCY_CONSTRAINT_INVALID',
        `依赖「${target.name}」的版本约束非法：版本约束必须是 exact:<n> 或 >=:<n>（n 为正整数）`, {
          skill_id: skill.id, version: version.version, depends_on_skill_id: row.depends_on_skill_id,
          version_constraint: row.version_constraint,
        })
    }
    if (!hit) {
      if (row.optional) continue
      throw skillError(409, 'SKILL_DEPENDENCY_UNSATISFIED',
        `依赖「${target.name}」没有满足 ${row.version_constraint} 的已发布版本，禁止发布`, {
          skill_id: skill.id, version: version.version, depends_on_skill_id: row.depends_on_skill_id,
          version_constraint: row.version_constraint,
        })
    }
  }
  try {
    assertNoCycle(skill, rows.map((r) => r.depends_on_skill_id))
  } catch {
    throw skillError(409, 'SKILL_DEPENDENCY_CYCLE', `依赖成环，禁止发布：依赖链回到技能「${skill.name}」自身`, {
      skill_id: skill.id, version: version.version,
    })
  }
  assertRiskNotUnderstated(skill, rows.map((r) => ({ depends_on_skill_id: r.depends_on_skill_id })), 409)
}

// ---------------------------------------------------------------------------
// 挂载（镜像 skill_mount_service.py / skill_binding_service.py；W2-6 面板禁做，仅数据层）
// ---------------------------------------------------------------------------
function requireProfile(profileId: string) {
  const profile = profiles.find((p) => p.id === profileId)
  if (!profile) throw skillError(404, 'PROFILE_NOT_FOUND', 'Profile 不存在', { profile_id: profileId })
  return profile
}

interface NormalizedMount {
  skill_id: string
  version_mode: 'latest' | 'pinned'
  pinned_version: number | null
  sort_order: number
  enabled: boolean
}

function normalizeMounts(items: Record<string, unknown>[]): NormalizedMount[] {
  // W2-fe-fix M1：pydantic schema 校验先于服务层守卫 —— 列表长度超限直接 400 VALIDATION_ERROR
  //（details.fields[{loc,type,msg}] 与后端 RequestValidationError 处理器同形，errors.py:118-126）
  if (items.length > MAX_PROFILE_MOUNTS) {
    throw skillError(400, 'VALIDATION_ERROR', '请求参数校验失败', {
      fields: [{
        loc: ['body', 'skills'],
        type: 'too_long',
        msg: `List should have at most ${MAX_PROFILE_MOUNTS} items after validation, not ${items.length}`,
      }],
    })
  }
  const normalized: NormalizedMount[] = []
  const seen = new Set<string>()
  const orders: number[] = []
  let allOrdered = true
  let noneOrdered = true
  items.forEach((raw, index) => {
    const skillId = String(raw.skill_id ?? '').trim()
    if (!skillId) throw skillError(400, 'SKILL_MOUNT_SKILL_ID_REQUIRED', 'skill_id 不能为空')
    if (seen.has(skillId)) {
      throw skillError(409, 'SKILL_DUPLICATE_MOUNT', '同一 Profile 内重复挂载同一技能（(profile_id, skill_id) 唯一）', { skill_id: skillId })
    }
    seen.add(skillId)
    const mode = raw.version_mode ?? 'latest'
    if (mode !== 'latest' && mode !== 'pinned') {
      throw skillError(400, 'SKILL_VERSION_MODE_INVALID', 'version_mode 必须是 latest 或 pinned', { skill_id: skillId, version_mode: mode })
    }
    const pinned = raw.pinned_version ?? null
    if (mode === 'pinned' && pinned === null) {
      throw skillError(400, 'SKILL_PINNED_VERSION_REQUIRED', 'version_mode=pinned 必须提供 pinned_version', { skill_id: skillId })
    }
    if (mode === 'latest' && pinned !== null) {
      throw skillError(400, 'SKILL_PINNED_VERSION_NOT_APPLICABLE', 'version_mode=latest 不接受 pinned_version', { skill_id: skillId })
    }
    const order = raw.sort_order ?? null
    if (order === null) {
      allOrdered = false
      orders.push((index + 1) * 10)
    } else {
      noneOrdered = false
      orders.push(Number(order))
    }
    normalized.push({
      skill_id: skillId, version_mode: mode, pinned_version: pinned === null ? null : Number(pinned),
      sort_order: order === null ? (index + 1) * 10 : Number(order), enabled: raw.enabled !== false,
    })
  })
  if (!allOrdered && !noneOrdered) {
    throw skillError(400, 'SKILL_MOUNT_ORDER_INVALID', 'sort_order 必须全给或全不给', { sort_orders: orders })
  }
  if (!noneOrdered) {
    if (new Set(orders).size !== orders.length) {
      throw skillError(400, 'SKILL_MOUNT_ORDER_INVALID', 'sort_order 不能重复', { sort_orders: orders })
    }
    const sorted = [...orders].sort((a, b) => a - b)
    if (orders.some((o, i) => o !== sorted[i]) || sorted.some((o, i) => i > 0 && o <= sorted[i - 1])) {
      throw skillError(400, 'SKILL_MOUNT_ORDER_INVALID', 'sort_order 必须与数组顺序一致且严格递增', { sort_orders: orders })
    }
  }
  return normalized
}

function validateMountTargets(profileId: string, mounts: NormalizedMount[]): void {
  for (const mount of mounts) {
    const skill = skills.find((s) => s.id === mount.skill_id)
    if (!skill) {
      throw skillError(404, 'SKILL_NOT_FOUND', '挂载引用的技能不存在', { skill_id: mount.skill_id, profile_id: profileId })
    }
    if (!mount.enabled) continue // enabled=false 只校验存在性
    if (skill.status === 'archived') {
      throw skillError(409, 'SKILL_ARCHIVED', `技能「${skill.name}」已归档，不能挂载`, { skill_id: skill.id, slug: skill.name })
    }
    if (mount.version_mode === 'pinned') {
      const version = versionsOf(skill.id).find((v) => v.version === mount.pinned_version)
      if (!version) {
        throw skillError(400, 'SKILL_VERSION_NOT_FOUND', '固定的技能版本不存在', { skill_id: skill.id, version: mount.pinned_version })
      }
      if (version.status === 'revoked') {
        throw skillError(400, 'SKILL_VERSION_REVOKED', `固定的技能版本 v${version.version} 已下架`, { skill_id: skill.id, version: version.version })
      }
      if (version.status !== 'published') {
        throw skillError(400, 'SKILL_VERSION_NOT_PUBLISHED', `固定的技能版本 v${version.version} 不是已发布版本`, { skill_id: skill.id, version: version.version, status: version.status })
      }
    } else {
      const [, published] = latestVersions(skill.id)
      if (published === null) {
        throw skillError(409, 'SKILL_NO_PUBLISHED_VERSION', '挂载策略 latest 但该技能没有任何已发布版本（不会下发草稿内容）', { skill_id: skill.id, slug: skill.name })
      }
    }
  }
}

/** 绑定解析（镜像 skill_binding_service.resolve_binding_version，fail-closed） */
function resolveBinding(binding: MockSkillBinding): { version: MockSkillVersion | null; error: { code: string; message: string } | null } {
  const skill = skills.find((s) => s.id === binding.skill_id)
  if (!skill) return { version: null, error: { code: 'SKILL_NOT_FOUND', message: '绑定引用的技能不存在' } }
  if (binding.version_policy === 'pinned') {
    const version = skillVersions.find((v) => v.id === binding.pinned_version_id && v.skill_id === skill.id)
    if (!version) {
      return { version: null, error: { code: 'SKILL_VERSION_NOT_FOUND', message: `绑定 ${binding.id} 固定的技能版本不存在或不属于该技能` } }
    }
    if (version.status === 'revoked') {
      return { version: null, error: { code: 'SKILL_VERSION_REVOKED', message: `绑定固定的技能版本 v${version.version} 已下架（revoked），拒绝发布` } }
    }
    if (version.status !== 'published') {
      return { version: null, error: { code: 'SKILL_VERSION_NOT_PUBLISHED', message: `绑定固定的技能版本 v${version.version} 不是已发布版本（status=${version.status}）` } }
    }
    return { version, error: null }
  }
  if (binding.version_policy !== 'follow_published') {
    return { version: null, error: { code: 'SKILL_BINDING_POLICY_INVALID', message: `未知的绑定策略 ${binding.version_policy}（只支持 pinned / follow_published）` } }
  }
  const published = versionsOf(skill.id).filter((v) => v.status === 'published')
  if (!published.length) {
    return { version: null, error: { code: 'SKILL_NO_PUBLISHED_VERSION', message: '绑定策略 follow_published 但该技能没有任何已发布版本，拒绝发布（不会下发草稿内容）' } }
  }
  return { version: published.reduce((a, b) => (a.version > b.version ? a : b)), error: null }
}

function mountOut(binding: MockSkillBinding) {
  const skill = skills.find((s) => s.id === binding.skill_id)
  const { version, error } = resolveBinding(binding)
  return {
    binding_id: binding.id,
    skill_id: binding.skill_id,
    slug: skill?.name ?? '',
    name: skill?.name ?? '',
    display_name: skill?.display_name ?? '',
    description: skill?.description ?? '',
    risk_level: skill?.risk_level ?? 'read_only',
    skill_status: skill?.status ?? 'active',
    version_mode: binding.version_policy === 'pinned' ? 'pinned' : 'latest',
    pinned_version: binding.version_policy === 'pinned' && version ? version.version : null,
    pinned_version_id: binding.pinned_version_id,
    sort_order: binding.priority,
    enabled: binding.enabled,
    resolved_version: version?.version ?? null,
    resolved_version_id: version?.id ?? null,
    resolvable: error === null,
    resolution_error: error,
  }
}

// ---------------------------------------------------------------------------
// handlers
// ---------------------------------------------------------------------------
export const skillHandlers = [
  // ---- GET /skills（q/status/risk_level；name 升序；平铺分页信封） ----
  http.get(`${API}/skills`, guarded('profiles:read', ({ requestId }, { request }) => {
    const url = new URL(request.url)
    const q = url.searchParams.get('q')
    if (q !== null && q.length > 100) {
      throw fail(400, 'VALIDATION_ERROR', '请求参数校验失败', {
        fields: [{ loc: ['query', 'q'], type: 'string_too_long', msg: 'String should have at most 100 characters' }],
      })
    }
    const status = url.searchParams.get('status')
    const risk = url.searchParams.get('risk_level')
    if (status !== null) validateStatus(status)
    if (risk !== null) validateRiskLevel(risk)
    const keyword = q ? q.trim().toLowerCase() : ''
    const page = paginate(skills, url, {
      filter: (s) =>
        (!keyword || [s.name, s.display_name, s.description].some((f) => f.toLowerCase().includes(keyword))) &&
        (!status || s.status === status) &&
        (!risk || s.risk_level === risk),
      sortFields: { name: (s) => s.name },
      defaultSort: 'name',
    })
    // 后端列表按 name 升序固定排序（不受 sort_order 参数影响）
    page.items = [...page.items].sort((a, b) => a.name.localeCompare(b.name))
    return okPage({ ...page, items: page.items.map((s) => skillPayload(s)) }, requestId)
  })),

  // ---- POST /skills（201；name 全局唯一；dependencies 字段路由层忽略） ----
  http.post(`${API}/skills`, guarded('profiles:write', async (ctx, { request }) => {
    const body = (await request.json()) as Record<string, unknown>
    // W2-fe-fix M2：schema 长度校验先于服务层守卫（pydantic 口径）
    assertMetadataSchema(body)
    const name = validateSkillName(body.name)
    const risk = validateRiskLevel(body.risk_level ?? 'read_only')
    if (skills.some((s) => s.name === name)) {
      auditFailure(ctx, 'skill.create', 'skill', name, { error: 'SKILL_NAME_TAKEN' })
      throw skillError(409, 'SKILL_NAME_TAKEN', '技能名称已存在（全局唯一）', { name })
    }
    const now = nowIso()
    const skill: MockSkill = {
      id: `skill-${uuid().slice(0, 8)}`, name,
      display_name: String(body.display_name ?? ''), description: String(body.description ?? ''),
      risk_level: risk, status: 'active',
      labels: Array.isArray(body.labels) ? (body.labels as unknown[]).map(String) : [],
      owner_id: ctx.user.id, created_at: now, updated_at: now,
    }
    skills.push(skill)
    const out = skillPayload(skill, { latest: null, published: null })
    auditSuccess(ctx, 'skill.create', 'skill', skill.id, { after: out }, skill.name)
    return ok(out, ctx.requestId, { status: 201 })
  })),

  // ---- GET /skills/{id}（references 随详情返回） ----
  http.get(`${API}/skills/:skillId`, guarded('profiles:read', ({ requestId }, { params }) => {
    const skill = requireSkill(String(params.skillId))
    return ok(skillPayload(skill, { references: referencesOf(skill.id) }), requestId)
  })),

  // ---- PATCH /skills/{id}（空 PATCH 400；改名守卫；风险降级守卫） ----
  http.patch(`${API}/skills/:skillId`, guarded('profiles:write', async (ctx, { request, params }) => {
    const skill = requireSkill(String(params.skillId))
    const body = (await request.json()) as Record<string, unknown>
    // W2-fe-fix M2：schema 长度校验先于空 PATCH/改名守卫（pydantic 口径；null=未提供，后端同形）
    assertMetadataSchema(body)
    const fields = ['name', 'display_name', 'description', 'labels', 'risk_level', 'status'] as const
    if (fields.every((f) => body[f] === undefined || body[f] === null)) {
      throw skillError(400, 'SKILL_UPDATE_EMPTY', 'PATCH 未提供任何可更新字段')
    }
    if (body.name !== undefined && body.name !== null && body.name !== skill.name) {
      const normalized = validateSkillName(body.name)
      const [, published] = latestVersions(skill.id)
      if (published !== null) {
        throw skillError(409, 'SKILL_NAME_IMMUTABLE', '技能已有已发布版本，名称不可修改（display_name 可改）', {
          name: skill.name, latest_published_version: published,
        })
      }
      if (skills.some((s) => s.name === normalized && s.id !== skill.id)) {
        throw skillError(409, 'SKILL_NAME_TAKEN', '技能名称已存在（全局唯一）', { name: normalized })
      }
      skill.name = normalized
    }
    if (body.display_name !== undefined && body.display_name !== null) skill.display_name = String(body.display_name)
    if (body.description !== undefined && body.description !== null) skill.description = String(body.description)
    if (body.labels !== undefined && body.labels !== null) skill.labels = (body.labels as unknown[]).map(String)
    if (body.risk_level !== undefined && body.risk_level !== null) {
      const risk = validateRiskLevel(body.risk_level)
      if (risk !== 'privileged') {
        const scripted = publishedVersionsWithScripts(skill.id)
        if (scripted.length) {
          throw skillError(409, 'SKILL_RISK_UNDERSTATED', '已发布版本包含脚本，风险级别必须保持 privileged', {
            versions: scripted, risk_level: risk,
          })
        }
      }
      skill.risk_level = risk
    }
    if (body.status !== undefined && body.status !== null) skill.status = validateStatus(body.status)
    skill.updated_at = nowIso()
    const out = skillPayload(skill, { references: referencesOf(skill.id) })
    auditSuccess(ctx, 'skill.update', 'skill', skill.id, { after: out }, skill.name)
    return ok(out, ctx.requestId)
  })),

  // ---- DELETE /skills/{id}（409 SKILL_IN_USE / SKILL_PUBLISHED_IMMUTABLE） ----
  http.delete(`${API}/skills/:skillId`, guarded('profiles:write', (ctx, { params }) => {
    const skill = requireSkill(String(params.skillId))
    const references = referencesOf(skill.id)
    const dependencies = dependencyReferencesOf(skill.id)
    if (references.length || dependencies.length) {
      auditFailure(ctx, 'skill.delete', 'skill', skill.id, { error: 'SKILL_IN_USE' })
      throw skillError(409, 'SKILL_IN_USE', '技能仍被 Profile 挂载或被其他技能依赖，禁止删除', { references, dependencies })
    }
    const publishedVersions = versionsOf(skill.id)
      .filter((v) => v.status === 'published')
      .sort((a, b) => a.version - b.version)
      .map((v) => ({ version_id: v.id, version: v.version, published_at: v.published_at }))
    const configVersions = configSkillSnapshots
      .filter((s) => s.skill_id === skill.id)
      .map((s) => ({
        config_version_id: s.config_version_id, template_id: '', version_no: 0,
        status: '', skill_version_id: s.skill_version_id,
      }))
    if (publishedVersions.length || configVersions.length) {
      auditFailure(ctx, 'skill.delete', 'skill', skill.id, { error: 'SKILL_PUBLISHED_IMMUTABLE' })
      throw skillError(409, 'SKILL_PUBLISHED_IMMUTABLE',
        '技能存在已发布版本或被配置版本快照引用，历史不可物理删除（设计 02 §4.3）：下架请改用 PATCH status=archived / revoked', {
          skill_id: skill.id, skill_name: skill.name,
          published_versions: publishedVersions, config_versions: configVersions,
          replacement: { method: 'PATCH', path: `/api/v1/skills/${skill.id}` },
        })
    }
    const out = skillPayload(skill)
    // 删除顺序硬约束（0012 FK RESTRICT）：文件 → 依赖 → 版本 → 技能
    const versionIds = new Set(versionsOf(skill.id).map((v) => v.id))
    for (let i = skillDependencies.length - 1; i >= 0; i--) {
      if (versionIds.has(skillDependencies[i].skill_version_id)) skillDependencies.splice(i, 1)
    }
    for (let i = skillVersions.length - 1; i >= 0; i--) {
      if (skillVersions[i].skill_id === skill.id) skillVersions.splice(i, 1)
    }
    skills.splice(skills.indexOf(skill), 1)
    auditSuccess(ctx, 'skill.delete', 'skill', skill.id, { before: out }, skill.name)
    return ok(out, ctx.requestId)
  })),

  // ---- GET /skills/{id}/versions（version 降序；include_body 按需） ----
  http.get(`${API}/skills/:skillId/versions`, guarded('profiles:read', ({ requestId }, { request, params }) => {
    const skill = requireSkill(String(params.skillId))
    const url = new URL(request.url)
    const includeBody = url.searchParams.get('include_body') === 'true'
    const page = paginate(versionsOf(skill.id), url, {
      sortFields: { version: (v) => v.version },
      defaultSort: 'version',
    })
    return okPage({ ...page, items: page.items.map((v) => versionPayload(v, includeBody)) }, requestId)
  })),

  // ---- POST /skills/{id}/versions（201 草稿；archived/体积/数量/based_on 守卫） ----
  http.post(`${API}/skills/:skillId/versions`, guarded('profiles:write', async (ctx, { request, params }) => {
    const skill = requireSkill(String(params.skillId))
    const body = (await request.json()) as Record<string, unknown>
    // [FIX-FE2] D5：changelog schema 校验（pydantic max_length=2000）。
    // [FIX-FE2-FOLLOWUP MINOR-4] 上移至所有服务层守卫（archived/entryErr/体积…）之前：
    // 后端 pydantic 在路由处理前校验请求体，schema 错误必须先于业务错误返回。
    if (typeof body.changelog === 'string' && body.changelog.length > MAX_SKILL_CHANGELOG_CHARS) {
      throw skillError(400, 'VALIDATION_ERROR', '请求参数校验失败', {
        fields: [{
          loc: ['body', 'changelog'], type: 'string_too_long',
          msg: `String should have at most ${MAX_SKILL_CHANGELOG_CHARS} characters`,
        }],
      })
    }
    if (skill.status === 'archived') {
      throw skillError(409, 'SKILL_ARCHIVED', '技能已归档，不能再新建版本', { skill_id: skill.id, slug: skill.name })
    }
    const entryErr = bodyError(body.skill_md, ENTRY_REL_PATH)
    if (entryErr) {
      throw skillError(400, 'SKILL_ENTRY_INVALID', `SKILL.md 不合规：${entryErr}`, { rel_path: ENTRY_REL_PATH })
    }
    const files = await prepareFiles(skill, (body.files ?? []) as SkillFileWrite[])
    const fileCount = 1 + files.length
    if (fileCount > MAX_SKILL_FILES) {
      throw skillError(400, 'SKILL_TOO_MANY_FILES', `技能文件数 ${fileCount} 超过上限 ${MAX_SKILL_FILES}`, { file_count: fileCount, limit: MAX_SKILL_FILES })
    }
    const entry = await makeFile(ENTRY_REL_PATH, String(body.skill_md), 'doc')
    const allFiles = [entry, ...files]
    const totalBytes = allFiles.reduce((sum, f) => sum + f.size_bytes, 0)
    if (totalBytes > MAX_SKILL_VERSION_BYTES) {
      throw skillError(400, 'SKILL_VERSION_TOO_LARGE', `版本总体积 ${totalBytes} 超过上限 ${MAX_SKILL_VERSION_BYTES}`, { total_bytes: totalBytes, limit: MAX_SKILL_VERSION_BYTES })
    }
    const basedOn = body.based_on_version ?? null
    if (basedOn !== null && !versionsOf(skill.id).some((v) => v.version === Number(basedOn))) {
      throw skillError(404, 'SKILL_VERSION_NOT_FOUND', 'based_on_version 引用的版本不存在', { skill_id: skill.id, version: Number(basedOn) })
    }
    const all = versionsOf(skill.id)
    const nextVersion = all.length ? Math.max(...all.map((v) => v.version)) + 1 : 1
    const version: MockSkillVersion = {
      id: `skv-${uuid().slice(0, 8)}`, skill_id: skill.id, version: nextVersion, status: 'draft',
      entry_rel_path: ENTRY_REL_PATH, manifest_sha256: await computeManifest(allFiles),
      file_count: fileCount, total_bytes: totalBytes,
      changelog: String(body.changelog ?? ''), based_on_version: basedOn === null ? null : Number(basedOn),
      created_by: ctx.user.id, created_at: nowIso(),
      published_at: null, published_by: null, revoked_at: null, files: allFiles,
    }
    skillVersions.push(version)
    skill.updated_at = nowIso()
    auditSuccess(ctx, 'skill.version.create', 'skill_version', version.id, {
      skill_id: skill.id, version: version.version, status: version.status,
      manifest_sha256: version.manifest_sha256, file_count: fileCount, total_bytes: totalBytes,
    })
    return ok(versionPayload(version), ctx.requestId, { status: 201 })
  })),

  // ---- POST /skills/{id}/versions/{version}/publish（11 类 409 + 依赖复核） ----
  http.post(`${API}/skills/:skillId/versions/:version/publish`, guarded('profiles:write', async (ctx, { params }) => {
    const skill = requireSkill(String(params.skillId))
    const versionNo = Number(params.version)
    const version = versionsOf(skill.id).find((v) => v.version === versionNo)
    if (!version) throw skillError(404, 'SKILL_VERSION_NOT_FOUND', '技能版本不存在', { skill_id: skill.id, version: versionNo })
    if (version.status === 'published') {
      throw skillError(409, 'SKILL_VERSION_ALREADY_PUBLISHED', `版本 v${version.version} 已发布`, { skill_id: skill.id, version: version.version })
    }
    if (version.status === 'revoked') {
      throw skillError(409, 'SKILL_VERSION_REVOKED', '版本已下架，不能重新发布', { skill_id: skill.id, version: version.version })
    }
    if (skill.status === 'archived') {
      throw skillError(409, 'SKILL_ARCHIVED', '技能已归档，不能发布版本', { skill_id: skill.id, slug: skill.name })
    }
    const entry = version.files.find((f) => f.rel_path === ENTRY_REL_PATH)
    if (!entry) {
      throw skillError(409, 'SKILL_ENTRY_MISSING', '版本缺少入口文档 SKILL.md', { skill_id: skill.id, version: version.version })
    }
    if (!entry.body.trim()) {
      throw skillError(409, 'SKILL_ENTRY_EMPTY', '入口文档 SKILL.md 不能为空', { skill_id: skill.id, version: version.version })
    }
    if (version.files.length > MAX_SKILL_FILES) {
      throw skillError(409, 'SKILL_TOO_MANY_FILES', `技能文件数 ${version.files.length} 超过上限 ${MAX_SKILL_FILES}`, { file_count: version.files.length, limit: MAX_SKILL_FILES })
    }
    for (const file of version.files) {
      const err = bodyError(file.body, file.rel_path)
      if (err) throw skillError(409, 'SKILL_FILE_INVALID', `技能文件不合规：${err}`, { version: version.version, rel_path: file.rel_path })
      if (file.content_kind === 'script' && !isAllowedScript(file.rel_path)) {
        throw skillError(409, 'SKILL_FILE_TYPE_NOT_ALLOWED', '技能附属文件只收白名单文本脚本（.py/.sh/.js/.mjs）', { version: version.version, rel_path: file.rel_path })
      }
      if (file.size_bytes !== utf8Bytes(file.body) || file.size_bytes > MAX_SKILL_FILE_BYTES) {
        throw skillError(409, 'SKILL_FILE_SIZE_MISMATCH', '文件体积与入库记录不一致或超过单文件上限', { version: version.version, rel_path: file.rel_path })
      }
      const digest = await sha256Hex(file.body)
      if (digest !== file.sha256) {
        throw skillError(409, 'SKILL_FILE_SHA_MISMATCH', '文件 sha256 与入库记录不一致', { version: version.version, rel_path: file.rel_path, expected: file.sha256, actual: digest })
      }
    }
    const totalBytes = version.files.reduce((sum, f) => sum + f.size_bytes, 0)
    if (totalBytes > MAX_SKILL_VERSION_BYTES) {
      throw skillError(409, 'SKILL_VERSION_TOO_LARGE', `版本总体积 ${totalBytes} 超过上限 ${MAX_SKILL_VERSION_BYTES}`, { total_bytes: totalBytes, limit: MAX_SKILL_VERSION_BYTES })
    }
    const manifest = await computeManifest(version.files)
    if (manifest !== version.manifest_sha256) {
      throw skillError(409, 'SKILL_MANIFEST_MISMATCH', '文件集 manifest 与版本记录不一致（版本被绕过服务层篡改）', { version: version.version, expected: version.manifest_sha256, actual: manifest })
    }
    const hasScripts = version.files.some((f) => f.content_kind === 'script')
    if (hasScripts && skill.risk_level !== 'privileged') {
      throw skillError(409, 'SKILL_RISK_UNDERSTATED', '版本包含脚本，技能风险级别必须先提升为 privileged', { version: version.version, risk_level: skill.risk_level })
    }
    assertDependenciesPublishable(skill, version)
    // 状态翻转（此前全部校验通过 = 零变更承诺）
    version.status = 'published'
    version.published_at = nowIso()
    version.published_by = ctx.user.id
    version.file_count = version.files.length
    version.total_bytes = totalBytes
    version.manifest_sha256 = manifest
    skill.updated_at = nowIso()
    auditSuccess(ctx, 'skill.version.publish', 'skill_version', version.id, {
      skill_id: skill.id, version: version.version, manifest_sha256: manifest,
      privileged: skill.risk_level === 'privileged' || hasScripts,
    })
    return ok(versionPayload(version, false, ctx.user.id), ctx.requestId)
  })),

  // ---- GET /skills/{id}/dependencies（不传 version 取当前版本） ----
  http.get(`${API}/skills/:skillId/dependencies`, guarded('profiles:read', ({ requestId }, { request, params }) => {
    const skill = requireSkill(String(params.skillId))
    const raw = new URL(request.url).searchParams.get('version')
    return ok(listDependenciesPayload(skill, raw === null ? null : Number(raw)), requestId)
  })),

  // ---- PUT /skills/{id}/versions/{version}/dependencies（仅草稿可改） ----
  http.put(`${API}/skills/:skillId/versions/:version/dependencies`, guarded('profiles:write', async (ctx, { request, params }) => {
    const skill = requireSkill(String(params.skillId))
    const versionNo = Number(params.version)
    const row = versionOr404(skill, versionNo)
    if (row.status !== 'draft') {
      throw skillError(409, 'SKILL_VERSION_IMMUTABLE',
        `版本 v${row.version} 状态为 ${row.status}，依赖声明只能在草稿上修改（已发布版本不可变，请新建版本）`, {
          skill_id: skill.id, version: row.version, status: row.status,
        })
    }
    if (skill.status === 'archived') {
      throw skillError(409, 'SKILL_ARCHIVED', `技能「${skill.name}」已归档，不能修改依赖`, { skill_id: skill.id, slug: skill.name })
    }
    const body = (await request.json()) as { dependencies?: SkillDependencyIn[] }
    const normalized = normalizeDependencies(skill, body.dependencies ?? [])
    assertNoCycle(skill, normalized.map((d) => d.depends_on_skill_id))
    assertRiskNotUnderstated(skill, normalized, 409)
    for (let i = skillDependencies.length - 1; i >= 0; i--) {
      if (skillDependencies[i].skill_version_id === row.id) skillDependencies.splice(i, 1)
    }
    for (const item of normalized) {
      skillDependencies.push({ id: `skd-${uuid().slice(0, 8)}`, skill_version_id: row.id, ...item })
    }
    skill.updated_at = nowIso()
    const out = listDependenciesPayload(skill, row.version)
    auditSuccess(ctx, 'skill.dependency.set', 'skill_version', `${skill.id}:${row.version}`, { dependency_count: out.dependencies.length })
    return ok(out, ctx.requestId)
  })),

  // ---- GET /skills/{id}/usage（引用方清单，删除守卫同源） ----
  http.get(`${API}/skills/:skillId/usage`, guarded('profiles:read', ({ requestId }, { params }) => {
    const skill = requireSkill(String(params.skillId))
    const profileRows = skillBindings
      .filter((b) => b.skill_id === skill.id)
      .map((b) => ({ binding: b, profile: profiles.find((p) => p.id === b.profile_id) }))
      .filter((x): x is { binding: MockSkillBinding; profile: (typeof profiles)[number] } => Boolean(x.profile))
      .sort((a, b) => a.binding.priority - b.binding.priority)
      .map(({ binding, profile }) => {
        const { version } = resolveBinding(binding)
        return {
          binding_id: binding.id, profile_id: profile.id, profile_name: profile.name, profile_slug: profile.slug,
          version_mode: binding.version_policy === 'pinned' ? 'pinned' : 'latest',
          pinned_version: binding.version_policy === 'pinned' && version ? version.version : null,
          resolved_version: version?.version ?? null, sort_order: binding.priority, enabled: binding.enabled,
        }
      })
    const configRows = configSkillSnapshots
      .filter((s) => s.skill_id === skill.id)
      .map((s) => ({
        config_version_id: s.config_version_id, template_id: '', version_no: 0, status: '',
        skill_version_id: s.skill_version_id, resolved_at: nowIso(),
      }))
    return ok({
      skill_id: skill.id, slug: skill.name, name: skill.display_name || skill.name,
      profile_count: profileRows.length, profiles: profileRows,
      config_version_count: configRows.length, config_versions: configRows,
      runtime_count: 0, runtimes: [],
    }, requestId)
  })),

  // ---- GET /profiles/{id}/skills（解析诊断不抛错，resolvable=false 呈现） ----
  http.get(`${API}/profiles/:profileId/skills`, guarded('profiles:read', ({ requestId }, { params }) => {
    const profile = requireProfile(String(params.profileId))
    const mounts = skillBindings
      .filter((b) => b.profile_id === profile.id)
      .sort((a, b) => a.priority - b.priority)
      .map(mountOut)
    return ok({
      profile_id: profile.id, profile_slug: profile.slug,
      resolvable: mounts.every((m) => m.resolvable), skills: mounts,
    }, requestId)
  })),

  // ---- PUT /profiles/{id}/skills（全量替换；严格校验，镜像 mount_service） ----
  http.put(`${API}/profiles/:profileId/skills`, guarded('profiles:write', async (ctx, { request, params }) => {
    const profile = requireProfile(String(params.profileId))
    const body = (await request.json()) as { skills?: Record<string, unknown>[] }
    const normalized = normalizeMounts(body.skills ?? [])
    validateMountTargets(profile.id, normalized)
    const before = skillBindings.filter((b) => b.profile_id === profile.id)
    const beforeIds = new Set(before.map((b) => b.skill_id))
    const afterIds = new Set(normalized.map((m) => m.skill_id))
    const added = normalized.filter((m) => !beforeIds.has(m.skill_id)).map((m) => m.skill_id)
    const removed = before.filter((b) => !afterIds.has(b.skill_id)).map((b) => b.skill_id)
    const updated = normalized
      .filter((m) => beforeIds.has(m.skill_id))
      .filter((m) => {
        const old = before.find((b) => b.skill_id === m.skill_id)!
        const policy = m.version_mode === 'pinned' ? 'pinned' : 'follow_published'
        const pinnedId = m.version_mode === 'pinned'
          ? versionsOf(m.skill_id).find((v) => v.version === m.pinned_version)?.id ?? null
          : null
        return old.version_policy !== policy || old.pinned_version_id !== pinnedId ||
          old.priority !== m.sort_order || old.enabled !== m.enabled
      })
      .map((m) => m.skill_id)
    for (let i = skillBindings.length - 1; i >= 0; i--) {
      if (skillBindings[i].profile_id === profile.id) skillBindings.splice(i, 1)
    }
    for (const mount of normalized) {
      const pinnedId = mount.version_mode === 'pinned'
        ? versionsOf(mount.skill_id).find((v) => v.version === mount.pinned_version)?.id ?? null
        : null
      skillBindings.push({
        id: `skb-${uuid().slice(0, 8)}`, profile_id: profile.id, skill_id: mount.skill_id,
        version_policy: mount.version_mode === 'pinned' ? 'pinned' : 'follow_published',
        pinned_version_id: pinnedId, priority: mount.sort_order, enabled: mount.enabled,
      })
    }
    const mounts = skillBindings
      .filter((b) => b.profile_id === profile.id)
      .sort((a, b) => a.priority - b.priority)
      .map(mountOut)
    for (const skillId of added) auditSuccess(ctx, 'profile.skills.mount', 'mount', `${profile.id}:${skillId}`, { skill_id: skillId })
    for (const skillId of removed) auditSuccess(ctx, 'profile.skills.unmount', 'unmount', `${profile.id}:${skillId}`, { skill_id: skillId })
    for (const skillId of updated) auditSuccess(ctx, 'profile.skills.reorder', 'reorder', `${profile.id}:${skillId}`, { skill_id: skillId })
    return ok({
      profile_id: profile.id, profile_slug: profile.slug,
      resolvable: mounts.every((m) => m.resolvable), skills: mounts, added, removed, updated,
    }, ctx.requestId)
  })),
]

/** dev 启动时由 browser.ts 调用；测试在 beforeEach 显式 await */
export { initSkillDb }