<script setup lang="ts">
/**
 * D8 统一审批 inbox（高风险审批工作台，v1.1.1 FIX-D8）。
 *
 * 聚合两大审批来源于一处待办视图（按来源标注）：
 *  - SEC-007 高风险确认凭据 GET /confirmations（audit:read，四眼原则）；
 *  - WC-006 通道写审批 GET /channels 列表 + 逐通道 GET /channels/{id}/approvals
 *    （channels:read）——agent 通道审批不再「找不到」。
 * 聚合优先用现有 API；单通道失败（503 离线等）不阻塞整个 inbox，来源级明示。
 * 每源单次最多取 100 条（契约 page_size 上限），超出以来源提示引导筛选/来源页。
 *
 * 决策流：点「审批」→ ApprovalDecisionDialog 展示详情（操作/风险级/参数键名摘要，
 * 参数值永不展示）→ 选「同意/拒绝」→ 确认（替代预设立场的批准/拒绝双按钮）。
 *
 * 批准反馈/历史：决策成功后记录**原位保留**在当前视图（不再被 pending 默认过滤
 * 瞬间吞掉），状态标签即时更新；「刷新」按筛选重拉，「全部状态」可查历史。
 *
 * 安全：本页不展示、不记录任何凭据明文/参数值/执行结果明细；
 * 列表/详情永不回显 confirm_token。
 */
import { computed, onMounted, ref, watch } from 'vue'
import { channelsApi } from '@/api/modules/channels'
import { confirmationsApi } from '@/api/modules/confirmations'
import { ApiError } from '@/api/client'
import type { ApprovalStatus, Channel } from '@/api/types'
import { errorMessage } from '@/composables/useAsyncData'
import { useAuthStore } from '@/stores/auth'
import { hasGlobalPermission } from '@/utils/permissions'
import { CONFIRMATION_ACTION_LABELS } from '@/utils/confirmation'
import { formatDateTime } from '@/utils/format'
import {
  fromChannelApproval,
  fromConfirmation,
  sortInboxItems,
  channelStatusFromApprove,
  type ApprovalDecisionFailure,
  type ApprovalDecisionPayload,
  type ApprovalInboxItem,
  type ApprovalSource,
} from '@/utils/approvalInbox'
import ApprovalDecisionDialog from '@/components/ApprovalDecisionDialog.vue'
import {
  CARD_STATE_LABELS,
  CARD_STATE_TAG_TYPES,
  CARD_STATUS_LINES,
  decisionActorLabel,
  decisionViaLabel,
} from '@/utils/wecomConnection'
import type { ApprovalCardState } from '@/api/types'
import PageState from '@/components/PageState.vue'
import type { ConfirmationAction } from '@/api/types'

const auth = useAuthStore()
const canViewConfirmations = auth.hasPermission('audit:read')
const canViewChannels = auth.hasPermission('channels:read')
/** 通道决策权限：channels:write 且全局范围（镜像后端 require_global） */
const canDecideChannels = computed(() =>
  hasGlobalPermission(auth.user?.grants ?? [], 'channels:write'))

const sourceFilter = ref<'all' | ApprovalSource>('all')
/** 默认看待办（pending）；'all' = 全部状态（历史可见） */
const statusFilter = ref<'pending' | 'all'>('pending')
const actionFilter = ref<ConfirmationAction | ''>('')

const items = ref<ApprovalInboxItem[]>([])
const loading = ref(false)
/** 确认单源失败 → 页面级错误；通道源失败 → 来源提示（不阻塞 inbox） */
const loadError = ref<string | null>(null)
const sourceNotes = ref<string[]>([])
const channelsById = ref<Map<string, Channel>>(new Map())

async function load(): Promise<void> {
  loading.value = true
  loadError.value = null
  sourceNotes.value = []
  const merged: ApprovalInboxItem[] = []
  const pendingOnly = statusFilter.value === 'pending'

  // 来源 1：SEC-007 确认凭据
  if (canViewConfirmations) {
    try {
      const page = await confirmationsApi.list({
        page: 1,
        page_size: 100,
        ...(pendingOnly ? { status: 'pending' } : {}),
      })
      merged.push(...page.items.map(fromConfirmation))
      if (page.total > page.items.length) {
        sourceNotes.value.push(
          `确认凭据共 ${page.total} 条，已载入前 ${page.items.length} 条；其余请用状态筛选或到审计页查看`,
        )
      }
    } catch (e) {
      loadError.value = errorMessage(e)
    }
  }

  // 来源 2：WC-006 通道写审批（遍历通道列表；单通道失败仅来源提示）
  if (canViewChannels) {
    try {
      const chPage = await channelsApi.list({ page: 1, page_size: 100 })
      channelsById.value = new Map(chPage.items.map((c) => [c.id, c]))
      const results = await Promise.all(chPage.items.map(async (ch) => {
        try {
          const ap = await channelsApi.approvals(ch.id, {
            page: 1,
            page_size: 100,
            ...(pendingOnly ? { status: 'pending' as ApprovalStatus } : {}),
          })
          return {
            items: ap.items.map((a) => fromChannelApproval(a, ch)),
            note: ap.total > ap.items.length
              ? `通道「${ch.name}」写审批共 ${ap.total} 条，已载入前 ${ap.items.length} 条`
              : null,
          }
        } catch (e) {
          const msg = e instanceof ApiError ? `[${e.code}] ${e.message}` : errorMessage(e)
          return { items: [] as ApprovalInboxItem[], note: `通道「${ch.name}」写审批未载入：${msg}` }
        }
      }))
      for (const r of results) {
        merged.push(...r.items)
        if (r.note) sourceNotes.value.push(r.note)
      }
    } catch (e) {
      sourceNotes.value.push(`通道列表未载入：${errorMessage(e)}`)
    }
  }

  items.value = sortInboxItems(merged)
  loading.value = false
}

/** 客户端过滤：来源 + 确认单动作（动作筛选仅作用于确认单源） */
const visibleItems = computed(() => items.value.filter((i) =>
  (sourceFilter.value === 'all' || i.source === sourceFilter.value)
  && (actionFilter.value === ''
    || (i.source === 'confirmation' && i.confirmation?.action === actionFilter.value))))

// 客户端分页（聚合视图跨源合并后统一分页）
const page = ref(1)
const pageSize = ref(20)
const pagedItems = computed(() =>
  visibleItems.value.slice((page.value - 1) * pageSize.value, page.value * pageSize.value))

watch(statusFilter, () => { page.value = 1; void load() })
watch([sourceFilter, actionFilter], () => { page.value = 1 })

const pendingCount = computed(() => visibleItems.value.filter((i) => i.actionable).length)
const isEmpty = computed(() => !loading.value && loadError.value === null && visibleItems.value.length === 0)

// --- 决策框（D8：先审批 → 选同意/拒绝 → 确认） ---
const decisionItem = ref<ApprovalInboxItem | null>(null)
function openDecision(item: ApprovalInboxItem): void {
  decisionItem.value = item
}

/** R1 MINOR-5（t_84b0d9fa）：终态行只读详情入口 —— executed_at 正向分支可达。
 *  复用决策框 readonly 态，仅展示落库真值，无任何写路径。 */
const detailItem = ref<ApprovalInboxItem | null>(null)
function openDetail(item: ApprovalInboxItem): void {
  detailItem.value = item
}

/** 成功回执：原位更新记录并保留可见（不再 reload 致 pending 过滤吞掉已决策行） */
function onDecided(payload: ApprovalDecisionPayload): void {
  const idx = items.value.findIndex(
    (i) => i.source === payload.item.source && i.id === payload.item.id)
  if (idx < 0) return
  if (payload.confirmation) {
    items.value.splice(idx, 1, fromConfirmation(payload.confirmation))
    return
  }
  const res = payload.approveResult
  const old = items.value[idx]
  if (res && old.approval) {
    const updated = res.approval ?? {
      ...old.approval,
      status: channelStatusFromApprove(res.status),
      executed: res.status === 'executed' || res.status === 'already_executed',
      decided_by: auth.user?.id ?? old.approval.decided_by,
      decided_at: new Date().toISOString(),
    }
    const ch = channelsById.value.get(old.channelId ?? '')
      ?? { id: old.channelId ?? '', name: old.channelName ?? '' }
    items.value.splice(idx, 1, fromChannelApproval(updated, ch))
  }
}

/** 409/404：状态已被他处推进 → 重拉保持一致 */
function onStale(): void {
  void load()
}

/** 503 等来源错误：明示（不阻塞其余来源） */
function onFailed(payload: ApprovalDecisionFailure): void {
  const name = payload.item.channelName ?? payload.item.channelId ?? ''
  sourceNotes.value.push(`通道「${name}」决策失败：[${payload.code}] ${payload.message}`)
}

onMounted(() => {
  if (canViewConfirmations || canViewChannels) void load()
})
</script>

<template>
  <div class="fa-page">
    <div class="fa-page-header">
      <div>
        <h2 class="fa-page-title">高风险审批工作台</h2>
        <p class="fa-page-desc">
          统一审批 inbox：聚合 SEC-007 确认凭据（四眼原则）与 WC-006 通道写审批（含 agent 通道）；
          点「审批」查看详情并选择同意/拒绝；凭据明文与参数值永不展示
        </p>
      </div>
      <el-button :loading="loading" data-test="inbox-refresh" @click="load()">刷新</el-button>
    </div>

    <el-alert
      v-if="!canViewConfirmations && !canViewChannels"
      type="warning"
      title="当前角色无审计查看权限（audit:read）或通道查看权限（channels:read）"
      :closable="false"
    />
    <template v-else>
      <el-alert
        type="info"
        :closable="false"
        style="margin-bottom: 12px"
        title="确认凭据：发起人本人须持一次性 token 自行确认；此处「审批」走审批人通道，后端强制审批人 ≠ 发起人，凭据默认 5 分钟有效、一次性使用。通道写审批：同意后由 Runtime 执行且只执行一次。"
      />
      <el-alert
        v-if="canViewConfirmations && !canViewChannels"
        type="info"
        :closable="false"
        style="margin-bottom: 12px"
        title="通道写审批未载入：当前角色缺少 channels:read 权限（仅展示确认凭据）"
      />
      <el-alert
        v-for="(note, i) in sourceNotes"
        :key="i"
        type="warning"
        :closable="false"
        show-icon
        style="margin-bottom: 8px"
        :title="note"
        data-test="inbox-source-notes"
      />

      <div class="fa-toolbar">
        <el-select v-model="sourceFilter" style="width: 170px" data-test="inbox-source-filter">
          <el-option label="全部来源" value="all" />
          <el-option label="高风险确认单（SEC-007）" value="confirmation" />
          <el-option label="通道写审批（WC-006）" value="channel" />
        </el-select>
        <el-select v-model="statusFilter" style="width: 150px" data-test="inbox-status-filter">
          <el-option label="待办（pending）" value="pending" />
          <el-option label="全部状态" value="all" />
        </el-select>
        <el-select v-model="actionFilter" clearable placeholder="确认单动作" style="width: 240px" data-test="confirmation-action-filter">
          <el-option v-for="(label, a) in CONFIRMATION_ACTION_LABELS" :key="a" :label="label" :value="a" />
        </el-select>
        <span class="fa-muted">本页可审批 {{ pendingCount }} 条</span>
        <span class="fa-muted" data-test="retention-hint">
          决策后记录保留在当前视图；「刷新」按筛选重拉，切换「全部状态」可查历史
        </span>
      </div>

      <PageState
        :loading="loading"
        :error="loadError"
        :empty="isEmpty"
        :empty-text="statusFilter === 'pending' ? '暂无待办审批' : '暂无审批记录'"
        @retry="load()"
      >
        <!-- R1 MINOR-4（t_84b0d9fa，既存缺陷）：取消右侧固定操作列（悬浮覆盖「决策人」列根因），
             列宽压缩至声明合计 976 ≤1115（1440 视宽容器），与 f3-card-fe-fix 审批列表同口径。 -->
        <el-table :data="pagedItems" border stripe size="small" data-test="inbox-table">
          <el-table-column label="来源" width="120">
            <template #default="{ row }">
              <el-tag
                size="small"
                :type="(row as ApprovalInboxItem).source === 'confirmation' ? 'danger' : 'warning'"
                effect="plain"
              >
                {{ (row as ApprovalInboxItem).source === 'confirmation' ? '确认单' : '通道写审批' }}
              </el-tag>
              <div v-if="(row as ApprovalInboxItem).channelName" class="fa-muted" style="font-size: 12px">
                {{ (row as ApprovalInboxItem).channelName }}
              </div>
              <!-- v1.3.1 F3 P1：决策来源（wecom_card / wecom_command / Console） -->
              <div
                v-if="(row as ApprovalInboxItem).source === 'channel' && (row as ApprovalInboxItem).approval"
                class="fa-muted"
                style="font-size: 12px"
                :data-test="`inbox-via-${(row as ApprovalInboxItem).id}`"
              >
                {{ decisionViaLabel((row as ApprovalInboxItem).approval!.decided_via, (row as ApprovalInboxItem).approval!.decided_at) }}
              </div>
            </template>
          </el-table-column>
          <el-table-column label="操作" min-width="160" show-overflow-tooltip>
            <template #default="{ row }">{{ (row as ApprovalInboxItem).title }}</template>
          </el-table-column>
          <el-table-column label="目标" min-width="150" show-overflow-tooltip>
            <template #default="{ row }">
              <span class="fa-mono">{{ (row as ApprovalInboxItem).targetLabel }}</span>
            </template>
          </el-table-column>
          <el-table-column label="发起人 / 用户" width="110">
            <template #default="{ row }">
              <span class="fa-mono">{{ (row as ApprovalInboxItem).actor }}</span>
            </template>
          </el-table-column>
          <el-table-column label="状态" width="120">
            <template #default="{ row }">
              <el-tooltip
                :disabled="!((row as ApprovalInboxItem).source === 'confirmation' && (row as ApprovalInboxItem).expiresAt)"
                :content="`凭据有效期至 ${formatDateTime((row as ApprovalInboxItem).expiresAt)}`"
                placement="top"
              >
                <el-tag size="small" :type="(row as ApprovalInboxItem).statusTag">
                  {{ (row as ApprovalInboxItem).statusLabel }}
                </el-tag>
              </el-tooltip>
              <!-- v1.3.1 F3 P1：卡片运行态（四眼自批拒绝 self_forbidden 醒目 danger） -->
              <el-tooltip
                v-if="(row as ApprovalInboxItem).source === 'channel' && (row as ApprovalInboxItem).approval?.card_state"
                :content="CARD_STATUS_LINES[(row as ApprovalInboxItem).approval!.card_state as ApprovalCardState]"
                placement="top"
              >
                <el-tag
                  size="small"
                  style="margin-top: 4px"
                  :type="CARD_STATE_TAG_TYPES[(row as ApprovalInboxItem).approval!.card_state as ApprovalCardState]"
                  :data-test="`inbox-card-${(row as ApprovalInboxItem).id}`"
                >
                  {{ CARD_STATE_LABELS[(row as ApprovalInboxItem).approval!.card_state as ApprovalCardState] }}
                </el-tag>
              </el-tooltip>
            </template>
          </el-table-column>
          <el-table-column label="提交时间" width="150">
            <template #default="{ row }">{{ formatDateTime((row as ApprovalInboxItem).createdAt) }}</template>
          </el-table-column>
          <el-table-column label="决策人" width="110">
            <template #default="{ row }">
              <!-- v1.3.1 F3 P1：企微决策展示真实 userid（decided_actor），Console 决策展示登录名 -->
              <span
                v-if="(row as ApprovalInboxItem).source === 'channel' && (row as ApprovalInboxItem).approval?.decided_at"
                class="fa-mono"
              >
                {{ decisionActorLabel((row as ApprovalInboxItem).approval!) }}
              </span>
              <span v-else-if="(row as ApprovalInboxItem).decidedBy" class="fa-mono">
                {{ (row as ApprovalInboxItem).decidedBy }}
              </span>
              <span v-else class="fa-muted">—</span>
            </template>
          </el-table-column>
          <!-- R1 MINOR-4：取消右侧固定列（悬浮覆盖决策人列根因）；
               R1 MINOR-5：终态行补只读「详情」入口 → executed_at 正向分支可达 -->
          <el-table-column label="操作" width="76">
            <template #default="{ row }">
              <template v-if="(row as ApprovalInboxItem).actionable">
                <el-tooltip
                  :disabled="(row as ApprovalInboxItem).source !== 'channel' || canDecideChannels"
                  content="需要全局范围 channels:write 权限"
                  placement="top"
                >
                  <span>
                    <el-button
                      link
                      type="primary"
                      data-test="inbox-decide"
                      :disabled="(row as ApprovalInboxItem).source === 'channel' && !canDecideChannels"
                      @click="openDecision(row as ApprovalInboxItem)"
                    >
                      审批
                    </el-button>
                  </span>
                </el-tooltip>
              </template>
              <el-button
                v-else-if="(row as ApprovalInboxItem).source === 'channel'
                  && ((row as ApprovalInboxItem).status === 'executed' || (row as ApprovalInboxItem).status === 'rejected')"
                link
                type="primary"
                :data-test="`inbox-detail-${(row as ApprovalInboxItem).id}`"
                @click="openDetail(row as ApprovalInboxItem)"
              >
                详情
              </el-button>
              <span v-else class="fa-muted">—</span>
            </template>
          </el-table-column>
        </el-table>
        <el-pagination
          v-model:current-page="page"
          v-model:page-size="pageSize"
          :total="visibleItems.length"
          layout="total, sizes, prev, pager, next"
          style="margin-top: 12px; justify-content: flex-end"
          @size-change="page = 1"
        />
      </PageState>
    </template>

    <ApprovalDecisionDialog
      :item="decisionItem"
      @close="decisionItem = null"
      @decided="onDecided"
      @stale="onStale"
      @failed="onFailed"
    />

    <!-- R1 MINOR-5：终态行只读详情框（executed_at 正向分支可达；无写路径） -->
    <ApprovalDecisionDialog
      :item="detailItem"
      readonly
      @close="detailItem = null"
    />
  </div>
</template>