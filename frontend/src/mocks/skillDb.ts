/**
 * Skill 资源 mock 数据（v1.1 W2-5）。
 *
 * 独立于 db.ts 的模块：避免与并行卡（W2-6 挂载面板等）在 db.ts 上碰撞。
 * 状态形状镜像后端 0012_skill_model：fa_skills / fa_skill_versions / fa_skill_files /
 * fa_config_skill_bindings / fa_skill_dependencies / fa_config_skill_snapshots。
 * 校验与错误码一律在 handlers/skills.ts 镜像后端服务层，禁止放宽。
 */
import { hoursAgo, nowIso, sha256Hex } from './db'

export interface MockSkillFile {
  rel_path: string
  sha256: string
  size_bytes: number
  content_kind: 'doc' | 'script' | 'asset'
  body: string
}

export interface MockSkillVersion {
  id: string
  skill_id: string
  version: number
  status: 'draft' | 'published' | 'revoked'
  entry_rel_path: string
  manifest_sha256: string
  file_count: number
  total_bytes: number
  changelog: string
  based_on_version: number | null
  created_by: string
  created_at: string
  published_at: string | null
  /** 非持久列：发布响应回显请求主体（镜像后端 version_payload 注释） */
  published_by: string | null
  revoked_at: string | null
  files: MockSkillFile[]
}

export interface MockSkill {
  id: string
  /** 全局唯一 slug（契约无独立 slug 字段，name 即 slug） */
  name: string
  display_name: string
  description: string
  risk_level: 'read_only' | 'business_write' | 'privileged'
  status: 'active' | 'deprecated' | 'archived'
  labels: string[]
  owner_id: string | null
  created_at: string
  updated_at: string
}

/** fa_config_skill_bindings：Profile × Skill 挂载（W2-6 面板的数据层） */
export interface MockSkillBinding {
  id: string
  profile_id: string
  skill_id: string
  version_policy: 'pinned' | 'follow_published'
  pinned_version_id: string | null
  priority: number
  enabled: boolean
}

/** fa_skill_dependencies：版本级依赖声明 */
export interface MockSkillDependency {
  id: string
  skill_version_id: string
  depends_on_skill_id: string
  version_constraint: string
  optional: boolean
}

/** fa_config_skill_snapshots：配置版本发布时冻结的技能版本快照（删除守卫第三类） */
export interface MockConfigSkillSnapshot {
  config_version_id: string
  skill_id: string
  skill_version_id: string
}

export const skills: MockSkill[] = []
export const skillVersions: MockSkillVersion[] = []
export const skillBindings: MockSkillBinding[] = []
export const skillDependencies: MockSkillDependency[] = []
export const configSkillSnapshots: MockConfigSkillSnapshot[] = []

/** W2-6：privileged ack 三列（Console 内部记录，不进 wire —— ADR-002）；versionId → {by, at, sha256} */
export const configPrivilegedAcks = new Map<string, { by: string; at: string; sha256: string }>()

export function utf8Bytes(text: string): number {
  return new TextEncoder().encode(text).length
}

/** manifest_sha256 = sha256(join(sorted(f"{rel}\0{digest}\n")))（镜像 skill_service.manifest） */
export async function computeManifest(files: Pick<MockSkillFile, 'rel_path' | 'sha256'>[]): Promise<string> {
  const payload = [...files]
    .sort((a, b) => (a.rel_path < b.rel_path ? -1 : a.rel_path > b.rel_path ? 1 : 0))
    .map((f) => `${f.rel_path}\u0000${f.sha256}\n`)
    .join('')
  return sha256Hex(payload)
}

export async function makeFile(relPath: string, body: string, kind: MockSkillFile['content_kind']): Promise<MockSkillFile> {
  return { rel_path: relPath, sha256: await sha256Hex(body), size_bytes: utf8Bytes(body), content_kind: kind, body }
}

const INVOICE_V1 = `# invoice-lookup — 发票查询技能

## 用途
根据发票号/订单号查询发票状态与金额，供财务助手 Profile 引用。

## 使用步骤
1. 调用 MCP 工具 \`query_invoice\`，传入发票号。
2. 金额保留两位小数并注明币种；禁止编造数据。
`

const INVOICE_V2 = `# invoice-lookup — 发票查询技能

## 用途
根据发票号/订单号查询发票状态与金额，供财务助手 Profile 引用。

## 使用步骤
1. 调用 MCP 工具 \`query_invoice\`，传入发票号。
2. 金额保留两位小数并注明币种；禁止编造数据。

## 批量查询（v2 新增）
支持一次传入最多 20 个发票号，逐条返回并汇总异常条目。
`

const TRIAGE_V1 = `# ticket-triage — 工单分诊技能

## 用途
对售后工单做优先级分诊，输出处理建议。含本地脚本，风险级别 privileged。

## 脚本
- \`scripts/triage.py\`：按关键词与金额计算优先级（local_exec 需人工审批）。
`

const TRIAGE_PY = `#!/usr/bin/env python3
"""工单分诊：按关键词与金额输出优先级建议（只读计算，不改工单状态）。"""
import sys

KEYWORDS = {"退款": 2, "投诉": 3, "破损": 2}

def triage(text: str, amount: float) -> str:
    score = sum(w for k, w in KEYWORDS.items() if k in text)
    if amount > 1000:
        score += 2
    return "P1" if score >= 4 else "P2" if score >= 2 else "P3"

if __name__ == "__main__":
    print(triage(sys.argv[1], float(sys.argv[2])))
`

const REPORT_V1 = `# report-gen — 报表生成技能（草稿）

## 用途
按模板生成周报/月报摘要。尚未发布，挂载 latest 会被拒绝（SKILL_NO_PUBLISHED_VERSION）。
`

const LEGACY_V1 = `# legacy-helper — 历史技能（已归档）

## 用途
v1.0 遗留技能，已归档下架；保留已发布历史，不可物理删除。
`

let initialized = false

/** 幂等种子（镜像 db.initDb 模式）：测试可直接改数组构造边界场景 */
export async function initSkillDb(): Promise<void> {
  if (initialized) return
  skills.push(
    {
      id: 'skill-invoice', name: 'invoice-lookup', display_name: '发票查询技能',
      description: '按发票号/订单号查询发票状态与金额（财务域）',
      risk_level: 'read_only', status: 'active', labels: ['finance', 'mcp'],
      owner_id: 'usr-editor', created_at: hoursAgo(24 * 6), updated_at: hoursAgo(2),
    },
    {
      id: 'skill-triage', name: 'ticket-triage', display_name: '工单分诊技能',
      description: '售后工单优先级分诊，含本地脚本（privileged）',
      risk_level: 'privileged', status: 'active', labels: ['support'],
      owner_id: 'usr-editor', created_at: hoursAgo(24 * 5), updated_at: hoursAgo(8),
    },
    {
      id: 'skill-report', name: 'report-gen', display_name: '报表生成技能',
      description: '按模板生成周报/月报摘要（仅草稿，未发布）',
      risk_level: 'business_write', status: 'active', labels: [],
      owner_id: 'usr-editor', created_at: hoursAgo(24), updated_at: hoursAgo(24),
    },
    {
      id: 'skill-legacy', name: 'legacy-helper', display_name: '历史遗留技能',
      description: 'v1.0 遗留技能，已归档；历史不可物理删除',
      risk_level: 'read_only', status: 'archived', labels: ['legacy'],
      owner_id: 'usr-admin', created_at: hoursAgo(24 * 30), updated_at: hoursAgo(24 * 10),
    },
  )

  const inv1 = await makeFile('SKILL.md', INVOICE_V1, 'doc')
  const inv2 = await makeFile('SKILL.md', INVOICE_V2, 'doc')
  const tri1 = await makeFile('SKILL.md', TRIAGE_V1, 'doc')
  const triPy = await makeFile('scripts/triage.py', TRIAGE_PY, 'script')
  const rep1 = await makeFile('SKILL.md', REPORT_V1, 'doc')
  const leg1 = await makeFile('SKILL.md', LEGACY_V1, 'doc')

  const mkVersion = async (
    id: string, skillId: string, version: number, status: MockSkillVersion['status'],
    files: MockSkillFile[], extra: Partial<MockSkillVersion> = {},
  ): Promise<MockSkillVersion> => ({
    id, skill_id: skillId, version, status,
    entry_rel_path: 'SKILL.md',
    manifest_sha256: await computeManifest(files),
    file_count: files.length,
    total_bytes: files.reduce((sum, f) => sum + f.size_bytes, 0),
    changelog: '', based_on_version: null,
    created_by: 'usr-editor', created_at: hoursAgo(24 * 4),
    published_at: null, published_by: null, revoked_at: null,
    files, ...extra,
  })

  skillVersions.push(
    await mkVersion('skv-invoice-1', 'skill-invoice', 1, 'published', [inv1], {
      changelog: '首个发布版本', created_at: hoursAgo(24 * 5),
      published_at: hoursAgo(48), published_by: 'usr-admin',
    }),
    await mkVersion('skv-invoice-2', 'skill-invoice', 2, 'draft', [inv2], {
      changelog: '新增批量查询说明', based_on_version: 1, created_at: hoursAgo(2),
    }),
    await mkVersion('skv-triage-1', 'skill-triage', 1, 'published', [tri1, triPy], {
      changelog: '含分诊脚本的首个发布版本', created_at: hoursAgo(24 * 4),
      published_at: hoursAgo(40), published_by: 'usr-admin',
    }),
    await mkVersion('skv-report-1', 'skill-report', 1, 'draft', [rep1], {
      changelog: '初始草稿', created_at: hoursAgo(24),
    }),
    await mkVersion('skv-legacy-1', 'skill-legacy', 1, 'published', [leg1], {
      changelog: '历史版本', created_at: hoursAgo(24 * 30),
      published_at: hoursAgo(24 * 29), published_by: 'usr-admin',
    }),
  )

  skillBindings.push(
    { id: 'skb-fin-invoice', profile_id: 'prof-finance', skill_id: 'skill-invoice', version_policy: 'follow_published', pinned_version_id: null, priority: 10, enabled: true },
    { id: 'skb-sup-triage', profile_id: 'prof-support', skill_id: 'skill-triage', version_policy: 'pinned', pinned_version_id: 'skv-triage-1', priority: 20, enabled: true },
  )

  skillDependencies.push(
    { id: 'skd-triage-invoice', skill_version_id: 'skv-triage-1', depends_on_skill_id: 'skill-invoice', version_constraint: '>=:1', optional: false },
  )

  initialized = true
}

/** 测试用：重置种子（initSkillDb 幂等，跨文件测试需要显式重置时用） */
export function resetSkillDb(): void {
  skills.length = 0
  skillVersions.length = 0
  skillBindings.length = 0
  skillDependencies.length = 0
  configSkillSnapshots.length = 0
  initialized = false
}

export { nowIso }