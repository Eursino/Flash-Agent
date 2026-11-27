<script setup lang="ts">
/** UI-18 审计与备份：审计事件只读检索（SEC-005：无删除/修改入口）；
 *  备份列表、创建备份（确认）、恢复演练（高危二次确认）。 */
import { computed, onMounted, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { auditApi, backupsApi } from '@/api/modules/audit'
import { useAsyncData, errorMessage } from '@/composables/useAsyncData'
import { useAuthStore } from '@/stores/auth'
import { auditConfirmation } from '@/utils/confirmation'
import { formatDateTime } from '@/utils/format'
import PageState from '@/components/PageState.vue'
import type { AuditConfirmationDetail, AuditEvent, AuditOutcome, Backup, Page } from '@/api/types'

const auth = useAuthStore()
const canViewAudit = auth.hasPermission('audit:read')
const canViewBackup = auth.hasPermission('backups:read')
const canCreateBackup = auth.hasPermission('backups:write')

const activeTab = ref<'audit' | 'backup'>('audit')

// --- 审计 -------------------------------------------------------------------
// t_59fa6533（v1.2 F2 W1-4）：action/outcome/runtime_id/target_type/target_id/start/end
// 走服务端过滤（GET /audit-events 契约）；keyword 后端无此参数，仍为当前页本地过滤。
const keyword = ref('')
const actionFilter = ref('')
const outcomeFilter = ref<AuditOutcome | ''>('')
const targetFilter = ref('')
const runtimeFilter = ref('')
const toolFilter = ref<'' | 'http_request' | 'http_request_write'>('')
const dateRange = ref<[Date, Date] | null>(null)
const auditPage = ref(1)
const auditPageSize = ref(20)

/** 工具过滤 = target_type=tool + target_id=工具名（后端 ops.py 口径） */
const effectiveTargetType = computed(() => (toolFilter.value ? 'tool' : targetFilter.value))

const auditList = useAsyncData<Page<AuditEvent>>(
  () => auditApi.list({
    page: auditPage.value, page_size: auditPageSize.value,
    action: actionFilter.value || undefined,
    outcome: outcomeFilter.value || undefined,
    runtime_id: runtimeFilter.value.trim() || undefined,
    target_type: effectiveTargetType.value || undefined,
    target_id: toolFilter.value || undefined,
    start: dateRange.value?.[0] ? dateRange.value[0].toISOString() : undefined,
    end: dateRange.value?.[1] ? dateRange.value[1].toISOString() : undefined,
  }),
  (p) => p.items.length === 0,
)

const filteredAudit = computed(() => {
  let items = auditList.data.value?.items ?? []
  const kw = keyword.value.trim().toLowerCase()
  if (kw) {
    items = items.filter(
      (e) => e.action.toLowerCase().includes(kw) || (e.target_id ?? '').toLowerCase().includes(kw),
    )
  }
  return items
})

watch([outcomeFilter, actionFilter, targetFilter, toolFilter, dateRange], () => {
  auditPage.value = 1
  void auditList.reload()
})

function searchAudit(): void {
  auditPage.value = 1
  void auditList.reload()
}

function resetAuditFilters(): void {
  keyword.value = ''
  actionFilter.value = ''
  outcomeFilter.value = ''
  targetFilter.value = ''
  runtimeFilter.value = ''
  toolFilter.value = ''
  dateRange.value = null
  auditPage.value = 1
  void auditList.reload()
}

const OUTCOME_TAG: Record<AuditOutcome, 'success' | 'danger' | 'warning'> = {
  allowed: 'success', success: 'success', denied: 'danger', failure: 'warning',
}
const OUTCOME_LABEL: Record<AuditOutcome, string> = {
  allowed: '允许', success: '成功', denied: '拒绝', failure: '失败',
}

const detailVisible = ref(false)
const detailEvent = ref<AuditEvent | null>(null)
function openDetail(e: AuditEvent): void {
  detailEvent.value = e
  detailVisible.value = true
}

// --- SEC-007：高风险操作审计携带 detail.confirmation（确认人/方式/凭据 ID/意图摘要） ---
function confirmerOf(e: AuditEvent): AuditConfirmationDetail | null {
  return auditConfirmation(e.detail)
}
const CONFIRM_METHOD_LABEL: Record<string, string> = {
  token: '本人确认',
  approver: '他人审批',
}

// --- t_59fa6533（v1.2 F2）：HTTP 工具审计结构化展示（detail = TOOL_AUDIT 21 字段，
// 敏感头仅 sha256:16hex 指纹；明文 token/Authorization 永不出现，设计包 §12） ---
const TOOL_AUDIT_ACTION = 'tool.http_request'
const RISK_LABEL: Record<string, string> = {
  read_only: '只读', business_write: '业务写', privileged: '特权（需人工审批）',
}
interface ToolAuditDetail {
  tool?: string; risk_level?: string; approval_id?: string | null
  method?: string; url?: string; host?: string; port?: number
  status?: number | null; bytes_read?: number; duration_ms?: number
  redirects?: number; truncated?: boolean
  sensitive_headers?: Record<string, string>
  budget?: { sequence?: number; used?: number; limit?: number }
  error_code?: string | null; blocked_reason?: string | null
}
const toolDetail = computed<ToolAuditDetail | null>(() => {
  const e = detailEvent.value
  if (!e || e.action !== TOOL_AUDIT_ACTION) return null
  return (e.detail ?? {}) as ToolAuditDetail
})
const sensitiveFingerprints = computed<Array<[string, string]>>(() =>
  Object.entries(toolDetail.value?.sensitive_headers ?? {}),
)

// --- M-13：审计导出（GET /audit-events/export，服务端脱敏 + 哈希链版本） ------
const exportingAudit = ref(false)
async function exportAudit(): Promise<void> {
  exportingAudit.value = true
  try {
    // format=json 信封 {items,count,masked,chain_version}；CSV 由前端基于导出数据生成
    const res = await auditApi.export({ outcome: outcomeFilter.value || undefined, limit: 5000 })
    const columns = [
      'id', 'created_at', 'actor_id', 'actor_type', 'action', 'target_type',
      'target_id', 'outcome', 'request_id', 'ip_address', 'detail', 'chain_hash',
    ]
    const esc = (v: unknown): string => {
      const s = v === null || v === undefined ? '' : typeof v === 'object' ? JSON.stringify(v) : String(v)
      return /[",\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s
    }
    const lines = [
      columns.join(','),
      ...res.items.map((row) => columns.map((c) => esc(row[c])).join(',')),
    ]
    const blob = new Blob([`\ufeff${lines.join('\n')}`], { type: 'text/csv;charset=utf-8' })
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = `audit-export-${new Date().toISOString().slice(0, 10)}.csv`
    a.click()
    URL.revokeObjectURL(url)
    ElMessage.success(`已导出 ${res.count} 条审计事件（服务端脱敏，哈希链 ${res.chain_version}）`)
  } catch (e) {
    ElMessage.error(errorMessage(e))
  } finally {
    exportingAudit.value = false
  }
}

// --- 备份 -------------------------------------------------------------------
const backupPage = ref(1)
const backupList = useAsyncData<Page<Backup>>(
  () => backupsApi.list({ page: backupPage.value, page_size: 20 }),
  (p) => p.items.length === 0,
)
const creatingBackup = ref(false)

/** BackupOut.status 为自由 string：安全查表，未知值原样展示（M-08） */
function backupStatusDisplay(status: string): { label: string; tag: 'info' | 'success' | 'danger' | 'warning' } {
  switch (status) {
    case 'running': return { label: '进行中', tag: 'info' }
    case 'succeeded': return { label: '成功', tag: 'success' }
    case 'failed': return { label: '失败', tag: 'danger' }
    default: return { label: status, tag: 'warning' }
  }
}

function formatSize(bytes: number | null): string {
  if (bytes === null) return '—'
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / 1024 / 1024).toFixed(2)} MB`
}

async function createBackup(): Promise<void> {
  try {
    await ElMessageBox.confirm(
      '将创建一份新的 SQLite 快照备份（含校验和）。备份期间控制台可正常使用，确认创建？',
      '创建备份',
      { type: 'info', confirmButtonText: '创建', cancelButtonText: '取消' },
    )
  } catch { return }
  creatingBackup.value = true
  try {
    const b = await backupsApi.create()
    ElMessage.success(`备份完成：${b.file_path}`)
    await backupList.reload()
  } catch (e) {
    ElMessage.error(errorMessage(e))
  } finally {
    creatingBackup.value = false
  }
}

/** 备份校验（真实端点 GET /backups/{id}/verify） */
async function verifyBackup(b: Backup): Promise<void> {
  try {
    const result = await backupsApi.verify(b.id)
    await ElMessageBox.alert(
      `校验结果：\n${JSON.stringify(result, null, 2)}`,
      `备份校验：${b.file_path}`,
      { confirmButtonText: '关闭' },
    )
  } catch (e) {
    ElMessage.error(errorMessage(e))
  }
}

// 恢复演练：后端无 /backups/{id}:restore（M-12 显式降级）——按钮禁用，禁止 mock 假装

onMounted(async () => {
  if (canViewAudit) await auditList.reload()
  if (canViewBackup) await backupList.reload()
})
</script>

<template>
  <div class="fa-page">
    <div class="fa-page-header">
      <div>
        <h2 class="fa-page-title">审计与备份</h2>
        <p class="fa-page-desc">审计事件只读、不可删除（SEC-005）；备份创建与恢复演练（UI-18，BKP-001～003）</p>
      </div>
      <el-button v-if="canCreateBackup && activeTab === 'backup'" type="primary" :loading="creatingBackup" @click="createBackup">创建备份</el-button>
      <el-tooltip
        v-if="canViewAudit && activeTab === 'audit'"
        content="GET /audit-events/export：服务端脱敏导出（含哈希链版本），最多 5000 条，按当前结果筛选"
        placement="bottom"
      >
        <el-button :loading="exportingAudit" @click="exportAudit">导出审计</el-button>
      </el-tooltip>
    </div>

    <el-tabs v-model="activeTab">
      <el-tab-pane label="审计事件" name="audit">
        <el-alert v-if="!canViewAudit" type="warning" title="当前角色无审计查看权限（audit:read）" :closable="false" />
        <template v-else>
          <div class="fa-toolbar">
            <el-input v-model="keyword" placeholder="动作 / 目标 ID（当前页过滤）" style="width: 200px" clearable @keyup.enter="searchAudit" />
            <el-select v-model="actionFilter" clearable filterable allow-create placeholder="动作" style="width: 190px" data-test="audit-action-filter">
              <el-option label="tool.http_request（HTTP 工具）" value="tool.http_request" />
              <el-option label="config.publish" value="config.publish" />
              <el-option label="config.apply" value="config.apply" />
              <el-option label="runtime.restart" value="runtime.restart" />
              <el-option label="secret.rotate" value="secret.rotate" />
              <el-option label="user.login" value="user.login" />
              <el-option label="mcp.test_tool" value="mcp.test_tool" />
              <el-option label="backup.create" value="backup.create" />
            </el-select>
            <el-select v-model="outcomeFilter" clearable placeholder="结果" style="width: 110px">
              <el-option v-for="(label, o) in OUTCOME_LABEL" :key="o" :label="label" :value="o" />
            </el-select>
            <el-input v-model="runtimeFilter" placeholder="Runtime ID（服务端）" style="width: 170px" clearable data-test="audit-runtime-filter" @keyup.enter="searchAudit" @clear="searchAudit" />
            <el-select v-model="toolFilter" clearable placeholder="HTTP 工具" style="width: 180px" data-test="audit-tool-filter">
              <el-option label="http_request（只读）" value="http_request" />
              <el-option label="http_request_write（写）" value="http_request_write" />
            </el-select>
            <el-select v-model="targetFilter" clearable placeholder="目标类型" style="width: 140px" :disabled="!!toolFilter">
              <el-option label="runtime" value="runtime" />
              <el-option label="node" value="node" />
              <el-option label="config_version" value="config_version" />
              <el-option label="provider" value="provider" />
              <el-option label="mcp_server" value="mcp_server" />
              <el-option label="channel" value="channel" />
              <el-option label="secret" value="secret" />
              <el-option label="user" value="user" />
              <el-option label="backup" value="backup" />
              <el-option label="test_run" value="test_run" />
              <el-option label="tool" value="tool" />
            </el-select>
            <el-date-picker
              v-model="dateRange"
              type="datetimerange"
              range-separator="至"
              start-placeholder="开始时间"
              end-placeholder="结束时间"
              style="width: 360px"
            />
            <el-button @click="searchAudit">搜索</el-button>
            <el-button @click="resetAuditFilters">重置</el-button>
          </div>
          <p class="fa-muted" style="margin: 4px 0 8px; font-size: 12px">
            动作 / 结果 / Runtime / 工具 / 目标类型 / 时间范围均为服务端过滤（GET /audit-events，v1.2 F2）；关键字为当前页本地过滤。
          </p>
          <PageState :loading="auditList.loading.value" :error="auditList.error.value" :empty="auditList.isEmpty.value" empty-text="暂无审计事件" @retry="auditList.reload()">
            <el-table :data="filteredAudit" border stripe size="small">
              <el-table-column label="时间" width="170">
                <template #default="{ row }">{{ formatDateTime(row.created_at) }}</template>
              </el-table-column>
              <el-table-column prop="actor_name" label="操作者" width="110" />
              <!-- t_59fa6533（v1.2 F2）：Runtime 归属列（工具/设备审计按 runtime_id 过滤） -->
              <el-table-column label="Runtime" width="110">
                <template #default="{ row }">
                  <span v-if="row.runtime_id" class="fa-mono" data-test="audit-runtime-cell">{{ row.runtime_id }}</span>
                  <span v-else class="fa-muted">—</span>
                </template>
              </el-table-column>
              <!-- SEC-007：确认人可追溯（detail.confirmation；无确认凭据的事件显示 —） -->
              <el-table-column label="确认人" width="150">
                <template #default="{ row }">
                  <template v-if="confirmerOf(row as AuditEvent)">
                    <span data-test="audit-confirmer">{{ confirmerOf(row as AuditEvent)?.confirmed_by ?? '—' }}</span>
                    <el-tag size="small" type="info" style="margin-left: 4px">
                      {{ CONFIRM_METHOD_LABEL[confirmerOf(row as AuditEvent)?.confirm_method ?? ''] ?? '—' }}
                    </el-tag>
                  </template>
                  <span v-else class="fa-muted">—</span>
                </template>
              </el-table-column>
              <el-table-column prop="action" label="动作" min-width="150" />
              <el-table-column label="目标" min-width="160">
                <template #default="{ row }">
                  <span class="fa-muted">{{ row.target_type }}</span>
                  {{ row.target_id }}
                </template>
              </el-table-column>
              <el-table-column label="结果" width="80">
                <template #default="{ row }">
                  <el-tag :type="OUTCOME_TAG[row.outcome as AuditOutcome]" size="small">
                    {{ OUTCOME_LABEL[row.outcome as AuditOutcome] }}
                  </el-tag>
                </template>
              </el-table-column>
              <el-table-column prop="ip_address" label="来源 IP" width="130" />
              <el-table-column label="操作" width="80" fixed="right">
                <template #default="{ row }">
                  <el-button link type="primary" @click="openDetail((row as AuditEvent))">详情</el-button>
                </template>
              </el-table-column>
            </el-table>
            <el-pagination
              v-model:current-page="auditPage"
              v-model:page-size="auditPageSize"
              :total="auditList.data.value?.total ?? 0"
              layout="total, sizes, prev, pager, next"
              style="margin-top: 12px; justify-content: flex-end"
              @current-change="auditList.reload()"
              @size-change="auditPage = 1; auditList.reload()"
            />
          </PageState>
        </template>
      </el-tab-pane>

      <el-tab-pane label="备份" name="backup">
        <el-alert v-if="!canViewBackup" type="warning" title="当前角色无备份查看权限（backups:read）" :closable="false" />
        <template v-else>
          <PageState :loading="backupList.loading.value" :error="backupList.error.value" :empty="backupList.isEmpty.value" empty-text="暂无备份" @retry="backupList.reload()">
            <el-table :data="backupList.data.value?.items ?? []" border stripe>
              <el-table-column prop="file_path" label="文件路径" min-width="280">
                <template #default="{ row }"><span class="fa-mono">{{ row.file_path }}</span></template>
              </el-table-column>
              <el-table-column label="状态" width="110">
                <template #default="{ row }">
                  <el-tag :type="backupStatusDisplay(row.status).tag" size="small">
                    {{ backupStatusDisplay(row.status).label }}
                  </el-tag>
                </template>
              </el-table-column>
              <el-table-column label="大小" width="100">
                <template #default="{ row }">{{ formatSize(row.size_bytes) }}</template>
              </el-table-column>
              <el-table-column label="校验和" width="150">
                <template #default="{ row }"><span class="fa-mono">{{ row.checksum ?? '—' }}</span></template>
              </el-table-column>
              <el-table-column label="开始时间" width="170">
                <template #default="{ row }">{{ formatDateTime(row.started_at) }}</template>
              </el-table-column>
              <el-table-column label="完成时间" width="170">
                <template #default="{ row }">{{ formatDateTime(row.completed_at) }}</template>
              </el-table-column>
              <el-table-column v-if="canCreateBackup" label="操作" width="170" fixed="right">
                <template #default="{ row }">
                  <el-button link type="primary" @click="verifyBackup((row as Backup))">校验</el-button>
                  <!-- M-12 显式降级：恢复端点未实现 -->
                  <el-tooltip content="后端能力未就绪：/backups/{id}:restore 未实现（M-12）" placement="top">
                    <el-button link type="danger" disabled>恢复演练</el-button>
                  </el-tooltip>
                </template>
              </el-table-column>
            </el-table>
            <el-pagination
              v-model:current-page="backupPage"
              :total="backupList.data.value?.total ?? 0"
              layout="total, prev, pager, next"
              style="margin-top: 12px; justify-content: flex-end"
              @current-change="backupList.reload()"
            />
          </PageState>
        </template>
      </el-tab-pane>
    </el-tabs>

    <!-- 审计详情（只读） -->
    <el-dialog v-model="detailVisible" title="审计事件详情（只读）" width="640px" destroy-on-close>
      <template v-if="detailEvent">
        <el-descriptions :column="1" border size="small">
          <el-descriptions-item label="事件 ID">{{ detailEvent.id }}</el-descriptions-item>
          <el-descriptions-item label="时间">{{ formatDateTime(detailEvent.created_at) }}</el-descriptions-item>
          <el-descriptions-item label="操作者">{{ detailEvent.actor_name ?? detailEvent.actor_id ?? '系统' }}</el-descriptions-item>
          <el-descriptions-item label="Runtime 归属">{{ detailEvent.runtime_id ?? '—' }}</el-descriptions-item>
          <el-descriptions-item label="动作">{{ detailEvent.action }}</el-descriptions-item>
          <el-descriptions-item label="目标">{{ detailEvent.target_type }} / {{ detailEvent.target_id }}</el-descriptions-item>
          <el-descriptions-item label="结果">{{ OUTCOME_LABEL[detailEvent.outcome as AuditOutcome] ?? detailEvent.outcome }}</el-descriptions-item>
          <el-descriptions-item label="来源 IP">{{ detailEvent.ip_address ?? '—' }}</el-descriptions-item>
          <el-descriptions-item label="请求 ID">{{ detailEvent.request_id ?? '—' }}</el-descriptions-item>
          <el-descriptions-item v-if="confirmerOf(detailEvent)" label="确认凭据">
            <span class="fa-mono">{{ confirmerOf(detailEvent)?.confirmation_id }}</span>
          </el-descriptions-item>
          <el-descriptions-item v-if="confirmerOf(detailEvent)" label="确认人">
            {{ confirmerOf(detailEvent)?.confirmed_by ?? '—' }}
            （{{ CONFIRM_METHOD_LABEL[confirmerOf(detailEvent)?.confirm_method ?? ''] ?? confirmerOf(detailEvent)?.confirm_method }}）
          </el-descriptions-item>
        </el-descriptions>
        <!-- t_59fa6533（v1.2 F2）：HTTP 工具调用审计结构化摘要（脱敏：敏感头仅指纹） -->
        <template v-if="toolDetail">
          <el-divider content-position="left">HTTP 调用摘要（TOOL_AUDIT）</el-divider>
          <el-descriptions :column="2" border size="small" data-test="audit-tool-summary">
            <el-descriptions-item label="工具">{{ toolDetail.tool ?? '—' }}</el-descriptions-item>
            <el-descriptions-item label="风险级别">
              <el-tag :type="toolDetail.risk_level === 'privileged' ? 'danger' : 'info'" size="small">
                {{ RISK_LABEL[toolDetail.risk_level ?? ''] ?? toolDetail.risk_level ?? '—' }}
              </el-tag>
            </el-descriptions-item>
            <el-descriptions-item label="请求">{{ toolDetail.method ?? '—' }} {{ toolDetail.url ?? '—' }}</el-descriptions-item>
            <el-descriptions-item label="主机 / 端口">{{ toolDetail.host ?? '—' }} : {{ toolDetail.port ?? '—' }}</el-descriptions-item>
            <el-descriptions-item label="HTTP 状态">{{ toolDetail.status ?? '—（未发出/被拦截）' }}</el-descriptions-item>
            <el-descriptions-item label="响应字节 / 耗时">{{ toolDetail.bytes_read ?? 0 }} B / {{ toolDetail.duration_ms ?? 0 }} ms</el-descriptions-item>
            <el-descriptions-item label="重定向 / 截断">{{ toolDetail.redirects ?? 0 }} 跳 / {{ toolDetail.truncated ? '是' : '否' }}</el-descriptions-item>
            <el-descriptions-item label="出网预算">
              {{ toolDetail.budget?.used ?? '—' }} / {{ toolDetail.budget?.limit ?? '—' }}（第 {{ toolDetail.budget?.sequence ?? '—' }} 次）
            </el-descriptions-item>
            <el-descriptions-item v-if="toolDetail.approval_id" label="审批凭据">
              <span class="fa-mono">{{ toolDetail.approval_id }}</span>
            </el-descriptions-item>
            <el-descriptions-item v-if="toolDetail.error_code" label="错误码">
              <span class="fa-mono">{{ toolDetail.error_code }}</span>
            </el-descriptions-item>
            <el-descriptions-item v-if="toolDetail.blocked_reason" label="拦截原因" :span="2">
              {{ toolDetail.blocked_reason }}
            </el-descriptions-item>
          </el-descriptions>
          <div v-if="sensitiveFingerprints.length" style="margin-top: 8px" data-test="audit-tool-fingerprints">
            <span class="fa-muted">敏感头指纹（仅 sha256 前 16 位，明文不落审计）：</span>
            <el-tag v-for="[name, fp] in sensitiveFingerprints" :key="name" size="small" type="info" style="margin: 2px 4px 2px 0">
              <span class="fa-mono">{{ name }}: {{ fp }}</span>
            </el-tag>
          </div>
        </template>
        <pre class="fa-mono" style="margin-top: 12px; background: var(--el-fill-color-lighter); padding: 12px; border-radius: 6px; font-size: 12px; white-space: pre-wrap">{{ JSON.stringify(detailEvent.detail, null, 2) }}</pre>
        <p class="fa-muted">审计事件不可修改或删除（SEC-005）。</p>
      </template>
    </el-dialog>
  </div>
</template>