/** Agent Profile / Artifact API（§7.3）——
 * 2026-11-19 契约新增 artifacts/{id}:publish（草稿→active，旧 active 归档）与
 * artifacts/{id} PATCH（If-Match 乐观锁）；列表支持 status/latest_only/effective_only。 */
import { apiDelete, apiGet, apiList, apiPatch, apiPost } from '../client'
import type {
  ArtifactQuery,
  CreateArtifactRequest,
  CreateProfileRequest,
  PageQuery,
  Profile,
  ProfileArtifact,
} from '../types'
import type { RequestOptions } from '../client'

export const profilesApi = {
  list: (query: PageQuery = {}) => apiList<Profile>('/profiles', { ...query }),
  get: (id: string) => apiGet<Profile>(`/profiles/${id}`),
  create: (body: CreateProfileRequest) => apiPost<Profile>('/profiles', body),
  update: (id: string, body: Partial<CreateProfileRequest>) => apiPatch<Profile>(`/profiles/${id}`, body),
  remove: (id: string) => apiDelete<{ ok: boolean }>(`/profiles/${id}`),
  artifacts: (profileId: string, query: ArtifactQuery = {}) =>
    apiList<ProfileArtifact>(`/profiles/${profileId}/artifacts`, { page_size: 200, ...query }),
  getArtifact: (artifactId: string) => apiGet<ProfileArtifact>(`/profile-artifacts/${artifactId}`),
  createArtifact: (profileId: string, body: CreateArtifactRequest) =>
    apiPost<ProfileArtifact>(`/profiles/${profileId}/artifacts`, body),
  /** Artifact 发布（POST /profile-artifacts/{id}:publish，2026-11-19 契约新增，M-11 解除降级） */
  publishArtifact: (_profileId: string, artifactId: string, opts?: RequestOptions) =>
    apiPost<ProfileArtifact>(`/profile-artifacts/${artifactId}:publish`, undefined, opts),
  /** Artifact 草稿编辑（PATCH /profile-artifacts/{id}，If-Match=body_sha256） */
  updateArtifact: (artifactId: string, body: { body_json?: Record<string, unknown>; body_sha256?: string }, etag: string) =>
    apiPatch<ProfileArtifact>(`/profile-artifacts/${artifactId}`, body, { ifMatch: etag }),
}