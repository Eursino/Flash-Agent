/**
 * [v1.1][W2-5] 技能库展示映射（SKILL-005）。
 * 状态/风险等级/版本策略/文件类型的中文标签与 Tag 色集中在此，
 * 供 SkillsView / SkillDetailView 与单测复用（口径镜像后端枚举，不新增状态）。
 */
import type {
  SkillContentKind,
  SkillRiskLevel,
  SkillStatus,
  SkillVersionPolicy,
  SkillVersionStatus,
} from '@/api/types'
import type { StatusDisplay } from '@/utils/stateMachine'

export const SKILL_STATUS_DISPLAY: Record<SkillStatus, StatusDisplay> = {
  active: { label: '启用', tag: 'success' },
  deprecated: { label: '已弃用', tag: 'warning' },
  archived: { label: '已归档', tag: 'info' },
}

export const SKILL_VERSION_STATUS_DISPLAY: Record<SkillVersionStatus, StatusDisplay> = {
  draft: { label: '草稿', tag: 'warning' },
  published: { label: '已发布', tag: 'success' },
  revoked: { label: '已撤销', tag: 'info' },
}

export const SKILL_RISK_DISPLAY: Record<SkillRiskLevel, StatusDisplay> = {
  read_only: { label: '只读', tag: 'info' },
  business_write: { label: '业务写', tag: 'warning' },
  privileged: { label: '特权', tag: 'danger' },
}

export const SKILL_RISK_HINT: Record<SkillRiskLevel, string> = {
  read_only: '只读技能：仅查询/阅读类指令，不产生业务写入。',
  business_write: '业务写技能：可执行业务写入操作，发布前请确认指令边界。',
  privileged: '特权技能：可执行高权限操作（local_exec 等），发布与挂载需二次确认，风险最高。',
}

export const SKILL_VERSION_POLICY_LABEL: Record<SkillVersionPolicy, string> = {
  pinned: '固定版本',
  follow_published: '跟随最新发布',
}

export const SKILL_CONTENT_KIND_LABEL: Record<SkillContentKind, string> = {
  doc: '文档',
  script: '脚本',
  asset: '资产',
}

/** 附属脚本白名单（镜像 skill_service.SCRIPT_SUFFIXES；SKILL.md 为保留入口） */
export const SKILL_SCRIPT_SUFFIXES = ['.py', '.sh', '.js', '.mjs'] as const

export const SKILL_NAME_PATTERN = /^[a-z0-9][a-z0-9-]{0,62}[a-z0-9]$/

/**
 * [v1.1.1][FIX-FE2] D5：技能字段上限——逐字镜像后端（console/api/schemas.py +
 * shared/protocols/skill_artifacts.py），前端不得宽于后端（夹缝文本提交即 422），
 * 也不得静默裁剪（受限字段一律 show-word-limit 可见计数器）。
 */
export const SKILL_MAX_CHANGELOG_CHARS = 2000 // pydantic SkillVersionCreate.changelog
export const SKILL_MAX_DESCRIPTION_CHARS = 1000 // pydantic SkillCreate/SkillPatch.description
export const SKILL_MAX_DISPLAY_NAME_CHARS = 128 // pydantic display_name
export const SKILL_MAX_FILE_BYTES = 256 * 1024 // skill_artifacts.MAX_SKILL_FILE_BYTES（单文件，含 SKILL.md）
export const SKILL_MAX_VERSION_BYTES = 2 * 1024 * 1024 // skill_service.MAX_SKILL_VERSION_BYTES（版本合计）

/** UTF-8 字节数（后端口径：len(body.encode('utf-8'))；字符数 ≤ 字节数，字节守卫同时覆盖 pydantic 262144 字符上限） */
export function utf8ByteLength(text: string): number {
  return new TextEncoder().encode(text).length
}

export function skillStatusDisplay(status: string | null | undefined): StatusDisplay {
  return SKILL_STATUS_DISPLAY[status as SkillStatus] ?? { label: '未知', tag: 'info' }
}

export function skillVersionStatusDisplay(status: string | null | undefined): StatusDisplay {
  return SKILL_VERSION_STATUS_DISPLAY[status as SkillVersionStatus] ?? { label: '未知', tag: 'info' }
}

export function skillRiskDisplay(risk: string | null | undefined): StatusDisplay {
  return SKILL_RISK_DISPLAY[risk as SkillRiskLevel] ?? { label: '未知', tag: 'info' }
}

/** 版本号展示：v3；空值 → — */
export function formatSkillVersion(version: number | null | undefined): string {
  return version === null || version === undefined ? '—' : `v${version}`
}
