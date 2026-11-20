/**
 * Profile / SOUL / Skill / Artifact API（UI-07；需求 §6.4）
 * - SOUL / Skills 在 artifact 内联编辑（无独立端点）
 * - 契约 M-09：artifact 仅 GET /profile-artifacts/{id}，无 PATCH 端点（编辑=新建草稿）
 * - 发布端点（B-11 修复）：POST /profiles/{pid}/artifacts/{aid}:publish —— 契约唯一发布路径；
 *   draft→published，重复发布已发布版本幂等（刷新 published_at）；
 *   旧实现误用 /profile-artifacts/{id}:publish（契约不存在 → 真实后端 405）
 */
import { apiDelete, apiGet, apiList, apiListAll, apiPatch, apiPost, MAX_PAGE_SIZE } from '../client'
import type { Page, PageQuery, Profile, ProfileArtifact } from '../types'

export interface ProfileQuery extends PageQuery {
  keyword?: string
  status?: string
}

export interface ArtifactQuery extends PageQuery {
  include_body?: boolean
  latest_only?: boolean
}

export const profilesApi = {
  list: (query: ProfileQuery = {}) => apiList<Profile>('/profiles', { ...query }),
  get: (id: string) => apiGet<Profile>(`/profiles/${id}`),
  create: (body: Record<string, unknown>) => apiPost<Profile>('/profiles', body),
  update: (id: string, body: Record<string, unknown>) => apiPatch<Profile>(`/profiles/${id}`, body),
  remove: (id: string) => apiDelete<void>(`/profiles/${id}`),
  /**
   * artifact 版本列表（B-12）：按契约上限 page_size=100 全量分页取回所有版本，
   * 避免单页截断；返回聚合 Page 形状保持调用方兼容。
   * R3-m3：合成 Page 的 page_size 固定为 MAX_PAGE_SIZE（契约语义=单页容量上限），
   * 不再用 items.length（可能 0 或 >100，与契约 page_size 语义不符）。
   */
  artifacts: async (profileId: string, query: ArtifactQuery = {}): Promise<Page<ProfileArtifact>> => {
    const items = await apiListAll<ProfileArtifact>(`/profiles/${profileId}/artifacts`, { ...query })
    return { items, total: items.length, page: 1, page_size: MAX_PAGE_SIZE }
  },
  getArtifact: (id: string) => apiGet<ProfileArtifact>(`/profile-artifacts/${id}`),
  createArtifact: (profileId: string, body: Record<string, unknown>) =>
    apiPost<ProfileArtifact>(`/profiles/${profileId}/artifacts`, body),
  /**
   * 发布 artifact（B-11）：POST /profiles/{pid}/artifacts/{aid}:publish，无请求体。
   * 后端语义：draft→published；重复发布幂等（刷新 published_at）；
   * profile 不匹配/artifact 不存在 → 404；无草稿内容校验以外的前置状态限制。
   */
  publishArtifact: (profileId: string, artifactId: string) =>
    apiPost<ProfileArtifact>(`/profiles/${profileId}/artifacts/${artifactId}:publish`),
}