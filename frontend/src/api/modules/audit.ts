/** 审计 / 备份 API（§7.3；审计无删除接口——SEC-005） */
import { apiGet, apiPost } from '../client'
import type { AuditEvent, AuditQuery, Backup, Page, PageQuery } from '../types'

export const auditApi = {
  list: (query: AuditQuery = {}) => apiGet<Page<AuditEvent>>('/audit-events', { ...query }),
}

export const backupsApi = {
  list: (query: PageQuery = {}) => apiGet<Page<Backup>>('/backups', { ...query }),
  create: () => apiPost<Backup>('/backups'),
  restore: (id: string) => apiPost<Backup>(`/backups/${id}:restore`),
}