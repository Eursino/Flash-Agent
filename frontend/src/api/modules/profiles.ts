/** Agent Profile / Artifact API（§7.3）—— Artifact 发布端点未实现（M-11），显式降级。 */
import { apiDelete, apiGet, apiList, apiPatch, apiPost, CapabilityUnavailableError } from '../client'
import type {
  CreateArtifactRequest,
  CreateProfileRequest,
  PageQuery,
  Profile,
  ProfileArtifact,
} from '../types'

export const profilesApi = {
  list: (query: PageQuery = {}) => apiList<Profile>('/profiles', { ...query }),
  get: (id: string) => apiGet<Profile>(`/profiles/${id}`),
  create: (body: CreateProfileRequest) => apiPost<Profile>('/profiles', body),
  update: (id: string, body: Partial<CreateProfileRequest>) => apiPatch<Profile>(`/profiles/${id}`, body),
  remove: (id: string) => apiDelete<{ ok: boolean }>(`/profiles/${id}`),
  artifacts: (profileId: string, query: PageQuery & { kind?: string; include_body?: boolean } = {}) =>
    apiList<ProfileArtifact>(`/profiles/${profileId}/artifacts`, { page_size: 200, ...query }),
  getArtifact: (artifactId: string) => apiGet<ProfileArtifact>(`/profile-artifacts/${artifactId}`),
  createArtifact: (profileId: string, body: CreateArtifactRequest) =>
    apiPost<ProfileArtifact>(`/profiles/${profileId}/artifacts`, body),
  /** [NOT_IMPLEMENTED] 后端无 artifacts/{id}:publish —— 显式降级（M-11） */
  publishArtifact: async (_profileId: string, _artifactId: string): Promise<never> => {
    throw new CapabilityUnavailableError('Artifact 发布 artifacts/{id}:publish')
  },
}