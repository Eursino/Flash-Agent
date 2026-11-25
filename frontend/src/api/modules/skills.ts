/**
 * Skill 资源 API（v1.1 W2-5，设计 02_skill_model.md）。
 *
 * 契约源：docs/contracts/openapi.json（108 paths/144 ops @247b6eff）。
 * 权限口径：读 profiles:read / 写 profiles:write（v1.1 不新增权限码）。
 * 版本正文按需拉取：列表/详情默认不带 body，编辑器与版本 Diff 显式 include_body=true。
 * 契约无「版本间 Diff」端点 —— Diff 由前端取两版 files[].body 本地计算（utils/diff.ts）。
 */
import { apiDelete, apiGet, apiList, apiPatch, apiPost, apiPut } from '../client'
import type {
  PageQuery,
  ProfileSkills,
  ProfileSkillsPut,
  ProfileSkillsWriteResult,
  Skill,
  SkillCreate,
  SkillDependencies,
  SkillDependenciesPut,
  SkillPatch,
  SkillRiskLevel,
  SkillStatus,
  SkillUsage,
  SkillVersion,
  SkillVersionCreate,
  SkillVersionWithBody,
} from '../types'

export interface SkillQuery extends PageQuery {
  /** 按 name/display_name/description 模糊搜索（≤100 字符） */
  q?: string
  status?: SkillStatus
  risk_level?: SkillRiskLevel
}

export interface SkillVersionQuery extends PageQuery {
  /** 是否返回文件正文（SKILL.md/脚本）；编辑器与 Diff 需要 true */
  include_body?: boolean
}

export const skillsApi = {
  list: (q: SkillQuery = {}) => apiList<Skill>('/skills', { ...q }),
  get: (id: string) => apiGet<Skill>(`/skills/${id}`),
  create: (body: SkillCreate) => apiPost<Skill>('/skills', body),
  update: (id: string, body: SkillPatch) => apiPatch<Skill>(`/skills/${id}`, body),
  /** 删除守卫：409 SKILL_IN_USE / SKILL_PUBLISHED_IMMUTABLE（details 含引用方） */
  remove: (id: string) => apiDelete<Skill>(`/skills/${id}`),

  listVersions: (id: string, q: SkillVersionQuery = {}) =>
    apiList<SkillVersionWithBody>(`/skills/${id}/versions`, { ...q }),
  createVersion: (id: string, body: SkillVersionCreate) =>
    apiPost<SkillVersion>(`/skills/${id}/versions`, body),
  /** draft→published；privileged 风险确认由视图层承担，后端复核文件集/依赖 */
  publishVersion: (id: string, version: number) =>
    apiPost<SkillVersion>(`/skills/${id}/versions/${version}/publish`),

  /** 不传 version 取当前（最新）版本的依赖声明 */
  listDependencies: (id: string, version?: number) =>
    apiGet<SkillDependencies>(`/skills/${id}/dependencies`, version ? { version } : undefined),
  setVersionDependencies: (id: string, version: number, body: SkillDependenciesPut) =>
    apiPut<SkillDependencies>(`/skills/${id}/versions/${version}/dependencies`, body),

  /** 引用该技能的 Profile / 配置版本 / Runtime 清单（删除守卫同源） */
  usage: (id: string) => apiGet<SkillUsage>(`/skills/${id}/usage`),
}

/**
 * Profile 技能挂载（W2-6 面板的数据层；本卡只提供 API + mock 镜像，不做挂载 UI）。
 * PUT 为全量替换：409 SKILL_DUPLICATE_MOUNT / 409 SKILL_NO_PUBLISHED_VERSION 等。
 */
export const profileSkillsApi = {
  list: (profileId: string) => apiGet<ProfileSkills>(`/profiles/${profileId}/skills`),
  replace: (profileId: string, body: ProfileSkillsPut) =>
    apiPut<ProfileSkillsWriteResult>(`/profiles/${profileId}/skills`, body),
}