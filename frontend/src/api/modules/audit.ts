/** 审计 / 备份 API（§7.3；审计无删除——SEC-005）—— 导出为 GET /audit-events/export；
 * 备份校验为 GET /backups/{id}/verify；恢复端点未实现（M-12）。 */
import { apiGet, apiList, apiPost, CapabilityUnavailableError } from '../client'
import type { AuditEvent, AuditQuery, Backup, PageQuery } from '../types'

/** 审计导出结果（format=json 信封；镜像 governance.py export_audit_events：
 * 服务端脱敏 + 哈希链版本；format=csv 时为裸 CSV 文本，前端默认走 json 自行落盘） */
export interface AuditExportResult {
  items: Record<string, unknown>[]
  count: number
  masked: boolean
  chain_version: string
}

export const auditApi = {
  list: (query: AuditQuery = {}) => apiList<AuditEvent>('/audit-events', { ...query }),
  /** 真实端点：GET /audit-events/export（format/limit 查询参数；默认 json 信封） */
  export: (query: { action?: string; outcome?: string; limit?: number; format?: string } = {}) =>
    apiGet<AuditExportResult>('/audit-events/export', { ...query }),
}

export const backupsApi = {
  list: (query: PageQuery = {}) => apiList<Backup>('/backups', { ...query }),
  create: () => apiPost<Backup>('/backups'),
  /** 真实端点：GET /backups/{id}/verify */
  verify: (id: string) => apiGet<Record<string, unknown>>(`/backups/${id}/verify`),
  /** [NOT_IMPLEMENTED] 后端无 /backups/{id}:restore —— 显式降级（M-12） */
  restore: async (_id: string): Promise<never> => {
    throw new CapabilityUnavailableError('备份恢复 /backups/{id}:restore')
  },
}