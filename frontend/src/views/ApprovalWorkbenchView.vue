<script setup lang="ts">
/**
 * SEC-007 高风险操作审批工作台（四眼原则可选通道）。
 * 列出确认凭据（GET /confirmations，需 audit:read），另一位管理员可对 pending
 * 凭据执行「空 body 确认」→ confirm_method=approver（后端强制 approver ≠ 发起人；
 * 发起人本人空 body 确认会被 403 拒绝，文案原样展示）。
 * 安全：列表/详情永不回显 confirm_token；本页不展示、不记录任何凭据明文。
 */
import { computed, onMounted, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { confirmationsApi } from '@/api/modules/confirmations'
import { useAsyncData, errorMessage } from '@/composables/useAsyncData'
import { useAuthStore } from '@/stores/auth'
import {
  CONFIRMATION_ACTION_LABELS,
  CONFIRMATION_TARGET_LABELS,
} from '@/utils/confirmation'
import { formatDateTime } from '@/utils/format'
import PageState from '@/components/PageState.vue'
import type { Confirmation, ConfirmationAction, ConfirmationStatus, ConfirmationTargetType, Page } from '@/api/types'

const auth = useAuthStore()
const canView = auth.hasPermission('audit:read')

const statusFilter = ref<ConfirmationStatus | ''>('pending')
const actionFilter = ref<ConfirmationAction | ''>('')
const page = ref(1)
const pageSize = ref(20)

const list = useAsyncData<Page<Confirmation>>(
  () => confirmationsApi.list({
    page: page.value,
    page_size: pageSize.value,
    status: statusFilter.value || undefined,
    action: actionFilter.value || undefined,
  }),
  (p) => p.items.length === 0,
)

watch([statusFilter, actionFilter], () => { page.value = 1; void list.reload() })

const STATUS_LABEL: Record<ConfirmationStatus, string> = {
  pending: '待确认',
  confirmed: '已确认（待执行）',
  consumed: '已执行',
  expired: '已过期',
  cancelled: '已取消',
}
const STATUS_TAG: Record<ConfirmationStatus, 'warning' | 'success' | 'info' | 'danger'> = {
  pending: 'warning',
  confirmed: 'success',
  consumed: 'info',
  expired: 'danger',
  cancelled: 'info',
}

/** pending 但已过期 → 展示为已过期（后端惰性标记，执行/确认时才落库） */
function effectiveStatus(c: Confirmation): ConfirmationStatus {
  if (c.status === 'pending' && c.expires_at && new Date(c.expires_at).getTime() <= Date.now()) {
    return 'expired'
  }
  return c.status as ConfirmationStatus
}

function actionLabel(action: string): string {
  return CONFIRMATION_ACTION_LABELS[action as ConfirmationAction] ?? action
}
function targetLabel(c: Confirmation): string {
  const t = CONFIRMATION_TARGET_LABELS[c.target_type as ConfirmationTargetType] ?? c.target_type
  return `${t}：${c.target_id}`
}
const isExpiredPending = (c: Confirmation): boolean => effectiveStatus(c) === 'expired'
const canApprove = (c: Confirmation): boolean => c.status === 'pending' && !isExpiredPending(c)

const approvingId = ref<string | null>(null)
async function approve(c: Confirmation): Promise<void> {
  try {
    await ElMessageBox.confirm(
      `将以审批人身份确认「${actionLabel(c.action)}」（目标 ${c.target_id}）。`
      + '后端要求审批人必须不是发起人本人；确认后发起人即可执行该高风险操作。',
      '审批高风险操作',
      { type: 'warning', confirmButtonText: '批准', cancelButtonText: '取消' },
    )
  } catch { return }
  approvingId.value = c.id
  try {
    // 空 body = approver 通道（区别于发起人本人持 token 确认）
    const updated = await confirmationsApi.confirm(c.id, {})
    ElMessage.success(`已批准（确认人 ${updated.confirmed_by ?? auth.user?.id ?? '—'}）`)
    await list.reload()
  } catch (e) {
    // SELF_APPROVAL_FORBIDDEN / TOKEN_REQUIRED / EXPIRED 等文案原样展示
    ElMessage.error(errorMessage(e))
  } finally {
    approvingId.value = null
  }
}

const pendingCount = computed(() =>
  (list.data.value?.items ?? []).filter((c) => canApprove(c)).length)

onMounted(async () => {
  if (canView) await list.reload()
})
</script>

<template>
  <div class="fa-page">
    <div class="fa-page-header">
      <div>
        <h2 class="fa-page-title">高风险审批工作台</h2>
        <p class="fa-page-desc">SEC-007 二次确认凭据（四眼原则）：另一位管理员可批准待确认凭据；凭据明文永不回显</p>
      </div>
      <el-button :loading="list.loading.value" @click="list.reload()">刷新</el-button>
    </div>

    <el-alert v-if="!canView" type="warning" title="当前角色无审计查看权限（audit:read）" :closable="false" />
    <template v-else>
      <el-alert
        type="info"
        :closable="false"
        style="margin-bottom: 12px"
        title="发起人本人须持一次性 token 自行确认；此处「批准」走审批人通道，后端强制审批人 ≠ 发起人。凭据默认 5 分钟有效、一次性使用。"
      />
      <div class="fa-toolbar">
        <el-select v-model="statusFilter" clearable placeholder="状态" style="width: 160px" data-test="confirmation-status-filter">
          <el-option v-for="(label, s) in STATUS_LABEL" :key="s" :label="label" :value="s" />
        </el-select>
        <el-select v-model="actionFilter" clearable placeholder="动作" style="width: 240px" data-test="confirmation-action-filter">
          <el-option v-for="(label, a) in CONFIRMATION_ACTION_LABELS" :key="a" :label="label" :value="a" />
        </el-select>
        <span class="fa-muted">本页可批准 {{ pendingCount }} 条</span>
      </div>

      <PageState :loading="list.loading.value" :error="list.error.value" :empty="list.isEmpty.value" empty-text="暂无确认凭据" @retry="list.reload()">
        <el-table :data="list.data.value?.items ?? []" border stripe size="small" data-test="confirmations-table">
          <el-table-column label="发起时间" width="170">
            <template #default="{ row }">{{ formatDateTime(row.requested_at) }}</template>
          </el-table-column>
          <el-table-column label="动作" min-width="180">
            <template #default="{ row }">{{ actionLabel(row.action) }}</template>
          </el-table-column>
          <el-table-column label="目标" min-width="180">
            <template #default="{ row }"><span class="fa-mono">{{ targetLabel(row as Confirmation) }}</span></template>
          </el-table-column>
          <el-table-column label="发起人" width="130">
            <template #default="{ row }"><span class="fa-mono">{{ row.requested_by }}</span></template>
          </el-table-column>
          <el-table-column prop="reason" label="原因" min-width="160" show-overflow-tooltip />
          <el-table-column label="状态" width="140">
            <template #default="{ row }">
              <el-tag :type="STATUS_TAG[effectiveStatus(row as Confirmation)]" size="small">
                {{ STATUS_LABEL[effectiveStatus(row as Confirmation)] }}
              </el-tag>
            </template>
          </el-table-column>
          <el-table-column label="过期时间" width="170">
            <template #default="{ row }">{{ formatDateTime(row.expires_at) }}</template>
          </el-table-column>
          <el-table-column label="确认人" width="150">
            <template #default="{ row }">
              <template v-if="row.confirmed_by">
                <span class="fa-mono">{{ row.confirmed_by }}</span>
                <el-tag size="small" type="info" style="margin-left: 4px">
                  {{ row.confirm_method === 'approver' ? '他人审批' : '本人确认' }}
                </el-tag>
              </template>
              <span v-else class="fa-muted">—</span>
            </template>
          </el-table-column>
          <el-table-column label="操作" width="90" fixed="right">
            <template #default="{ row }">
              <el-button
                v-if="canApprove(row as Confirmation)"
                link
                type="primary"
                :loading="approvingId === row.id"
                data-test="confirmation-approve"
                @click="approve(row as Confirmation)"
              >
批准
</el-button>
              <span v-else class="fa-muted">—</span>
            </template>
          </el-table-column>
        </el-table>
        <el-pagination
          v-model:current-page="page"
          v-model:page-size="pageSize"
          :total="list.data.value?.total ?? 0"
          layout="total, sizes, prev, pager, next"
          style="margin-top: 12px; justify-content: flex-end"
          @current-change="list.reload()"
          @size-change="page = 1; list.reload()"
        />
      </PageState>
    </template>
  </div>
</template>