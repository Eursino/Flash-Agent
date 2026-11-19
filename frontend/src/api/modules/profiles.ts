/** Agent Profile / SOUL / AGENTS / Skill API（§7.3） */
import { apiGet, apiPost } from '../client'
import type {
  CreateArtifactRequest,
  CreateProfileRequest,
  Page,
  PageQuery,
  Profile,
  ProfileArtifact,
} from '../types'

export const profilesApi = {
  list: (query: PageQuery = {}) => apiGet<Page<Profile>>('/profiles', { ...query }),
  get: (id: string) => apiGet<Profile>(`/profiles/${id}`),
  create: (body: CreateProfileRequest) => apiPost<Profile>('/profiles', body),
  artifacts: (profileId: string) =>
    apiGet<Page<ProfileArtifact>>(`/profiles/${profileId}/artifacts`, { page_size: 200 }),
  createArtifact: (profileId: string, body: CreateArtifactRequest) =>
    apiPost<ProfileArtifact>(`/profiles/${profileId}/artifacts`, body),
  publishArtifact: (profileId: string, artifactId: string) =>
    apiPost<ProfileArtifact>(`/profiles/${profileId}/artifacts/${artifactId}:publish`),
}