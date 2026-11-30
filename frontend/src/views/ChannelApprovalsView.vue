<script setup lang="ts">
/**
 * 通道写操作审批（DEF-015 / WC-006）。
 * 契约源：docs/contracts/openapi.json — GET /channels/{id}/approvals（channels:read，
 * 平铺分页信封，status 五态过滤，最新在前）+ POST /channels/{id}/approve
 * （channels:write 且全局范围；{approval_id, approved}；decided_by 服务端取登录用户名）。
 *
 * 状态机（镜像 Runtime ApprovalStore）：pending → 批准 executed / 拒绝 rejected；
 * 终态不可翻转（再决定 409 ALREADY_DECIDED）；executed 幂等重放 already_executed；
 * 执行失败派生 failed（claim 已释放）→ 可再次批准重试（MAJOR-01 修复语义）。
 * 错误明示：409 ALREADY_DECIDED/APPROVAL_IN_PROGRESS、404 APPROVAL_NOT_FOUND/
 * CHANNEL_NOT_FOUND、503 CHANNEL_RUNTIME_OFFLINE/APPROVAL_RUNNER_UNAVAILABLE、
 * 403 权限不足降级为只读（按钮禁用 + 提示，服务端仍是权威）。
 *
 * D8（v1.1.1）：操作列不再预设立场摆「批准/拒绝」双按钮 —— 点「审批」弹
 * ApprovalDecisionDialog（详情 + 选同意/拒绝 + 确认）；决策成功后记录原位保留
 * 在当前视图（不再被 pending 默认过滤瞬间吞掉），「全部状态」可查历史。
 */
import { computed, onMounted, reactive, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { channelsApi } from '@/api/modules/channels'
import { ApiError } from '@/api/client'
import type { ApprovalStatus, Channel, ChannelApproval } from '@/api/types'
import { useAuthStore } from '@/stores/auth'
import { hasGlobalPermission } from '@/utils/permissions'
import {
  fromChannelApproval,
  channelStatusFromApprove,
  type ApprovalDecisionFailure,
  type ApprovalDecisionPayload,
  type ApprovalInboxItem,
} from '@/utils/approvalInbox'
import ApprovalDecisionDialog from '@/components/ApprovalDecisionDialog.vue'
import WecomConnectionBanner from '@/components/WecomConnectionBanner.vue'
import { useWecomConnection } from '@/composables/useWecomConnection'
import {
  CARD_STATE_LABELS,
  CARD_STATE_TAG_TYPES,
  CARD_STATUS_LINES,
  DEFAULT_APPROVAL_TTL_SECONDS,
  approvalTtlWindow,
  decisionActorLabel,
  decisionViaLabel,
} from '@/utils/wecomConnection'
import type { ApprovalCardState } from '@/api/types'

const route = useRoute()
const router = useRouter()
const auth = useAuthStore()
const channelId = String(route.params.id ?? '')

const channel = ref<Channel | null>(null)
/** 通道加载失败（404 等）→ 页面级错误，不再请求审批列表 */
const channelError = ref<{ code: string; message: string } | null>(null)

/** v1.3.1 F3 P1：企微长连接运行态（仅 wecom 通道请求 /status；其他通道不臆造状态）。
 *  offline/kicked → 醒目横幅「企微离线，卡片点击可能丢失」（取证约束4），重连刷新即恢复。 */
const conn = useWecomConnection(() =>
  channel.value?.channel_type === 'wecom' ? channelId : null)
const wecomOffline = computed(() => conn.attention.value?.alert === true)
/** 卡片时效 TTL：通道 settings.approval_ttl_seconds（契约默认 900） */
const ttlSeconds = computed(() => {
  const v = Number(channel.value?.settings?.approval_ttl_seconds)
  return Number.isFinite(v) && v > 0 ? v : DEFAULT_APPROVAL_TTL_SECONDS
})
function cardState(row: ChannelApproval): ApprovalCardState | null {
  return (row.card_state as ApprovalCardState | undefined) ?? null
}
function ttlText(row: ChannelApproval): string {
  return approvalTtlWindow(row, ttlSeconds.value)
}

const loading = ref(false)
const rows = ref<ChannelApproval[]>([])
const total = ref(0)
const query = reactive({ page: 1, page_size: 20 })
/** 默认看待办（pending）；'all' = 全部状态。
 *  UI-01：哨兵值替代空串——el-select 对 '' 显示 placeholder，
 *  选中「全部状态」后输入框会回退为「请选择」；'all' 非空可如实回显标签。 */
const statusFilter = ref<ApprovalStatus | 'all'>('pending')
/** 列表加载错误（503 离线 / 403 权限等明示，可重试） */
const listError = ref<{ code: string; message: string; status: number } | null>(null)

/** 决策权限：channels:write 且全局范围（镜像后端 require_global）。
 *  不足 → 只读降级：按钮禁用 + 提示；服务端仍会 403 兜底。 */
const canDecide = computed(() =>
  hasGlobalPermission(auth.user?.grants ?? [], 'channels:write'))

/** D8 决策框：当前打开的审批项（null=关闭）；请求期间其余行按钮禁用 */
const decisionItem = ref<ApprovalInboxItem | null>(null)
const decidingId = computed(() => decisionItem.value?.id ?? null)

function openDecision(row: ChannelApproval): void {
  if (!channel.value) return
  decisionItem.value = fromChannelApproval(row, channel.value)
}

/** R1 MINOR-5（t_84b0d9fa）：终态行只读详情入口 —— executed_at 正向分支可达。
 *  复用决策框 readonly 态，仅展示落库真值，无任何写路径。 */
const detailItem = ref<ApprovalInboxItem | null>(null)
function openDetail(row: ChannelApproval): void {
  if (!channel.value) return
  detailItem.value = fromChannelApproval(row, channel.value)
}

/** D8 成功回执：原位更新该行并保留可见 —— 不再自动 reload（pending 过滤会吞掉已决策记录）。
 *  明确的结果反馈（已执行/已拒绝/幂等重放）由决策框按后端 message 提示；历史切「全部状态」。 */
function onDecided(payload: ApprovalDecisionPayload): void {
  const res = payload.approveResult
  if (!res) return
  const idx = rows.value.findIndex((r) => r.id === payload.item.id)
  if (idx < 0) return
  const old = rows.value[idx]
  const updated: ChannelApproval = res.approval ?? {
    ...old,
    status: channelStatusFromApprove(res.status),
    executed: res.status === 'executed' || res.status === 'already_executed',
    decided_by: auth.user?.id ?? old.decided_by,
    decided_at: new Date().toISOString(),
  }
  rows.value.splice(idx, 1, updated)
}

/** 409（已被他处决定/执行中）/404（审批不存在）：重拉保证状态一致 */
function onStale(): void {
  void load()
}

/** 503 离线等来源错误：页面级明示（决策框已提示错误码文案） */
function onFailed(payload: ApprovalDecisionFailure): void {
  if (payload.status === 503) {
    listError.value = { code: payload.code, message: payload.message, status: payload.status }
  }
}

const STATUS_LABELS: Record<ApprovalStatus, string> = {
  pending: '待审批',
  approved: '已批准',
  rejected: '已拒绝',
  executed: '已执行',
  failed: '执行失败',
}
const STATUS_TAGS: Record<ApprovalStatus, 'primary' | 'success' | 'warning' | 'info' | 'danger'> = {
  pending: 'warning',
  approved: 'primary',
  rejected: 'info',
  executed: 'success',
  failed: 'danger',
}

/** 可批准：pending（首次）/ approved（领取执行）/ failed（失败重试，MAJOR-01） */
function canApprove(row: ChannelApproval): boolean {
  return row.status === 'pending' || row.status === 'approved' || row.status === 'failed'
}
/** 可拒绝：仅 pending（failed/executed/rejected 再拒绝 → 409 ALREADY_DECIDED） */
function canReject(row: ChannelApproval): boolean {
  return row.status === 'pending'
}

async function loadChannel(): Promise<void> {
  try {
    channel.value = await channelsApi.get(channelId)
  } catch (e) {
    channelError.value = e instanceof ApiError
      ? { code: e.code, message: e.message }
      : { code: 'UNKNOWN', message: '通道信息加载失败' }
  }
}

async function load(): Promise<void> {
  if (channelError.value) return
  loading.value = true
  listError.value = null
  try {
    const page = await channelsApi.approvals(channelId, {
      page: query.page,
      page_size: query.page_size,
      // 'all' 哨兵不下发 status（全部状态）；五态值原样透传（过滤行为不变）
      ...(statusFilter.value !== 'all' ? { status: statusFilter.value } : {}),
    })
    rows.value = page.items
    total.value = page.total
  } catch (e) {
    rows.value = []
    total.value = 0
    listError.value = e instanceof ApiError
      ? { code: e.code, message: e.message, status: e.status }
      : { code: 'UNKNOWN', message: '审批列表加载失败', status: 0 }
  } finally {
    loading.value = false
  }
}

function onFilterChange(): void {
  query.page = 1
  void load()
}

function formatTime(iso: string | null | undefined): string {
  if (!iso) return '—'
  const d = new Date(iso)
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleString('zh-CN', { hour12: false })
}

/** R1 MINOR-1：日期/时刻拆两行（pre-line 渲染），窄列不再截断时间戳。 */
function formatTimeSplit(iso: string | null | undefined): string {
  return formatTime(iso).replace(' ', '\n')
}

function backToChannels(): void {
  void router.push({ name: 'channels' })
}

onMounted(() => {
  void loadChannel().then(() => {
    void load()
    void conn.refresh()
  })
})
</script>

<template>
  <div>
    <div class="fa-page-head">
      <div>
        <div class="fa-page-title">
          写操作审批
          <span v-if="channel" class="fa-muted" style="font-size: 14px; margin-left: 8px">
            {{ channel.name }}（{{ channel.channel_type }}）
          </span>
        </div>
        <div class="fa-page-desc">
          通道写任务人工审批（WC-006）：批准后由 Runtime 执行且只执行一次；拒绝不执行业务写。
          执行失败的审批可再次批准重试；终态（已执行/已拒绝）不可翻转。
        </div>
      </div>
      <div>
        <el-button data-test="back-btn" @click="backToChannels">
          <el-icon style="margin-right: 4px"><Back /></el-icon>返回通道列表
        </el-button>
        <el-button data-test="refresh-btn" :loading="loading" @click="void load(); void conn.refresh()">
          <el-icon style="margin-right: 4px"><Refresh /></el-icon>刷新
        </el-button>
      </div>
    </div>

    <!-- 通道不存在/加载失败：页面级错误 -->
    <el-alert
      v-if="channelError"
      data-test="channel-error"
      type="error"
      :closable="false"
      show-icon
      style="margin-bottom: 12px"
      :title="`[${channelError.code}] ${channelError.message}`"
    >
      <el-button size="small" style="margin-top: 8px" @click="backToChannels">返回通道列表</el-button>
    </el-alert>

    <template v-else>
      <!-- v1.3.1 F3 P1（取证约束4）：企微离线/被踢醒目标识。
           R1 MINOR-4：单一数据源 —— 状态由本页唯一 conn 经 props 下发，
           横幅「刷新/重试」emit 回同一实例，挂载/刷新各只消费一次 /status。 -->
      <WecomConnectionBanner
        v-if="channel?.channel_type === 'wecom'"
        :attention="conn.attention.value"
        :error="conn.error.value"
        :error-code="conn.errorCode.value"
        :loading="conn.loading.value"
        @refresh="void conn.refresh()"
      />

      <!-- 权限不足降级：只读提示（服务端仍是权威，approve 会 403） -->
      <el-alert
        v-if="!canDecide"
        data-test="perm-alert"
        type="info"
        :closable="false"
        show-icon
        style="margin-bottom: 12px"
        title="当前账号无全局范围 channels:write 权限，仅可查看审批列表"
        description="审批操作已禁用；如需决策请联系管理员授予全局范围的 channels:write 权限。"
      />

      <!-- 列表错误明示：503 离线（warning）/ 其他（error），可重试 -->
      <el-alert
        v-if="listError"
        data-test="list-error"
        :type="listError.status === 503 ? 'warning' : 'error'"
        :closable="false"
        show-icon
        style="margin-bottom: 12px"
        :title="`[${listError.code}] ${listError.message}`"
        :description="listError.status === 503
          ? 'Runtime 控制连接不可用（离线或审批执行器未就绪），恢复后点击重试。'
          : '审批列表加载失败，可点击重试；若持续失败请检查权限或联系管理员。'"
      >
        <el-button size="small" style="margin-top: 8px" data-test="retry-btn" @click="void load()">重试</el-button>
      </el-alert>

      <div class="fa-card">
        <div style="display: flex; align-items: center; gap: 12px; margin-bottom: 12px">
          <span class="fa-muted">状态筛选</span>
          <el-select
            v-model="statusFilter"
            data-test="status-filter"
            style="width: 180px"
            @change="onFilterChange"
          >
            <el-option label="待审批（pending）" value="pending" />
            <el-option label="已批准（approved）" value="approved" />
            <el-option label="已拒绝（rejected）" value="rejected" />
            <el-option label="已执行（executed）" value="executed" />
            <el-option label="执行失败（failed）" value="failed" />
            <el-option label="全部状态" value="all" />
          </el-select>
          <span class="fa-muted">共 {{ total }} 条</span>
          <span class="fa-muted" data-test="retention-hint">
            决策后记录保留在当前视图；点「刷新」按筛选重拉，「全部状态」可查历史
          </span>
        </div>

        <!-- R1 MINOR-1：列宽压缩至总和 ≤1136（1440 视宽容器实测），取消 fixed 操作列
             （固定列悬浮覆盖「卡片时效」是截断根因）；时效列 min-width + 自然换行完整可读；
             时间戳拆两行。1280 视宽下时效/提交时间仍完整可见，余列 el-table 原生横滚承接。 -->
        <el-table v-loading="loading" :data="rows" stripe data-test="approval-table">
          <el-table-column label="审批 ID" min-width="120" show-overflow-tooltip>
            <template #default="{ row }">
              <span class="fa-mono">{{ (row as ChannelApproval).id }}</span>
            </template>
          </el-table-column>
          <el-table-column label="用户" min-width="90" show-overflow-tooltip>
            <template #default="{ row }">
              <span class="fa-mono">{{ (row as ChannelApproval).user_id }}</span>
            </template>
          </el-table-column>
          <el-table-column label="会话" min-width="104" show-overflow-tooltip>
            <template #default="{ row }">
              <span class="fa-mono">{{ (row as ChannelApproval).chat_id || (row as ChannelApproval).user_id }}</span>
              <el-tag size="small" type="info" effect="plain" style="margin-left: 6px">
                {{ (row as ChannelApproval).chat_type }}
              </el-tag>
            </template>
          </el-table-column>
          <el-table-column label="写任务内容" min-width="120" show-overflow-tooltip>
            <template #default="{ row }">{{ (row as ChannelApproval).text }}</template>
          </el-table-column>
          <el-table-column label="状态" width="90">
            <template #default="{ row }">
              <!-- failed_error 后端不对外暴露；failed 语义=最近执行失败已释放领取权，可重试 -->
              <el-tooltip
                :disabled="(row as ChannelApproval).status !== 'failed'"
                content="最近一次执行尝试失败，领取权已释放；可再次批准重试（只执行一次）"
                placement="top"
              >
                <el-tag
                  size="small"
                  :type="STATUS_TAGS[(row as ChannelApproval).status]"
                  :data-test="`status-${(row as ChannelApproval).id}`"
                >
                  {{ STATUS_LABELS[(row as ChannelApproval).status] }}
                </el-tag>
              </el-tooltip>
            </template>
          </el-table-column>
          <!-- v1.3.1 F3 P1：决策来源（wecom_card / wecom_command / Console）+ 决策人 userid。
               R1 MINOR-3：空态按 decided_at 门控 —— 未决策展示「—」，不误标 Console 审批。
               v1.3.1 fe-align（P3-2）：来源标签据后端落库真值展示（含 console）；
               userid 行仅企微来源（wecom_card/wecom_command）展示，Console 决策人
               在「决策人 / 时间」列以登录名展示 -->
          <el-table-column label="决策来源" min-width="110">
            <template #default="{ row }">
              <div :data-test="`via-${(row as ChannelApproval).id}`">
                {{ decisionViaLabel((row as ChannelApproval).decided_via, (row as ChannelApproval).decided_at) }}
              </div>
              <div
                v-if="(row as ChannelApproval).decided_via === 'wecom_card' || (row as ChannelApproval).decided_via === 'wecom_command'"
                class="fa-muted fa-mono"
                :data-test="`actor-${(row as ChannelApproval).id}`"
              >
                {{ decisionActorLabel(row as ChannelApproval) }}
              </div>
            </template>
          </el-table-column>
          <!-- v1.3.1 F3 P1：卡片运行态（9 态；四眼自批拒绝 self_forbidden 醒目 danger） -->
          <el-table-column label="卡片状态" width="92">
            <template #default="{ row }">
              <el-tooltip
                v-if="cardState(row as ChannelApproval)"
                :content="CARD_STATUS_LINES[cardState(row as ChannelApproval)!]"
                placement="top"
              >
                <el-tag
                  size="small"
                  :type="CARD_STATE_TAG_TYPES[cardState(row as ChannelApproval)!]"
                  :data-test="`card-${(row as ChannelApproval).id}`"
                >
                  {{ CARD_STATE_LABELS[cardState(row as ChannelApproval)!] }}
                </el-tag>
              </el-tooltip>
              <span v-else class="fa-muted">—</span>
            </template>
          </el-table-column>
          <!-- v1.3.1 F3 P1：卡片时效（镜像 build_approval_card 窗口文案）+ 离线不可点提示。
               R1 MINOR-1：min-width 承接剩余宽度，窗口文案 keep-all 整词换行，离线提示自然换行 -->
          <el-table-column label="卡片时效" min-width="128">
            <template #default="{ row }">
              <template v-if="(row as ChannelApproval).status === 'pending'">
                <div class="ttl-window" :data-test="`ttl-${(row as ChannelApproval).id}`">
                  {{ ttlText(row as ChannelApproval) }}
                </div>
                <div
                  v-if="wecomOffline"
                  class="fa-muted"
                  style="color: var(--el-color-danger)"
                  data-test="offline-card-hint"
                >
                  企微离线，卡片点击可能丢失；请在此决策
                </div>
              </template>
              <span v-else class="fa-muted">—</span>
            </template>
          </el-table-column>
          <el-table-column label="提交时间" width="100">
            <template #default="{ row }">
              <span class="time-split">{{ formatTimeSplit((row as ChannelApproval).created_at) }}</span>
            </template>
          </el-table-column>
          <el-table-column label="决策人 / 时间" min-width="104">
            <template #default="{ row }">
              <template v-if="(row as ChannelApproval).decided_at">
                <div>{{ decisionActorLabel(row as ChannelApproval) }}</div>
                <div class="fa-muted time-split">{{ formatTimeSplit((row as ChannelApproval).decided_at) }}</div>
                <!-- v1.3.1 fe-align（契约 394b7223… +executed_at）：执行时间据后端
                     真实落库值展示；未执行/拒绝/失败（executed_at=null）不渲染本行 -->
                <div
                  v-if="(row as ChannelApproval).executed_at"
                  class="fa-muted time-split"
                  :data-test="`executed-at-${(row as ChannelApproval).id}`"
                >
                  执行 {{ formatTimeSplit((row as ChannelApproval).executed_at) }}
                </div>
              </template>
              <span v-else class="fa-muted">—</span>
            </template>
          </el-table-column>
          <el-table-column label="操作" width="76">
            <template #default="{ row }">
              <!-- D8：不再预设立场摆「批准/拒绝」双按钮 —— 点「审批」弹决策框选同意/拒绝 -->
              <template v-if="canApprove(row as ChannelApproval) || canReject(row as ChannelApproval)">
                <el-tooltip :disabled="canDecide" content="需要全局范围 channels:write 权限" placement="top">
                  <span>
                    <el-button
                      link
                      type="primary"
                      data-test="decide-btn"
                      :disabled="!canDecide || decidingId !== null"
                      :loading="decidingId === (row as ChannelApproval).id"
                      @click="openDecision(row as ChannelApproval)"
                    >
                      审批
                    </el-button>
                  </span>
                </el-tooltip>
              </template>
              <!-- R1 MINOR-5（t_84b0d9fa）：executed/rejected 终态行补只读「详情」入口
                   → 决策框 executed_at 正向分支可达（无写路径） -->
              <el-button
                v-else-if="(row as ChannelApproval).status === 'executed' || (row as ChannelApproval).status === 'rejected'"
                link
                type="primary"
                :data-test="`detail-btn-${(row as ChannelApproval).id}`"
                @click="openDetail(row as ChannelApproval)"
              >
                详情
              </el-button>
              <span v-else class="fa-muted">终态</span>
            </template>
          </el-table-column>
          <template #empty>
            <el-empty
              :description="statusFilter === 'pending'
                ? '暂无待审批的写任务'
                : statusFilter === 'all' ? '暂无审批记录' : '该状态下暂无审批记录'"
              :image-size="80"
            />
          </template>
        </el-table>

        <el-pagination
          v-model:current-page="query.page"
          v-model:page-size="query.page_size"
          :total="total"
          :page-sizes="[10, 20, 50]"
          layout="total, sizes, prev, pager, next"
          style="margin-top: 14px; justify-content: flex-end"
          @current-change="void load()"
          @size-change="query.page = 1; void load()"
        />
      </div>

      <!-- D8 审批决策框：详情 + 选同意/拒绝 + 确认（替代预设立场双按钮） -->
      <ApprovalDecisionDialog
        :item="decisionItem"
        :offline="wecomOffline"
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
    </template>
  </div>
</template>

<style scoped lang="scss">
/* R1 MINOR-1：时间戳两行渲染（日期/时刻），窄列不截断 */
.time-split {
  white-space: pre-line;
}
/* 时效窗口文案整词换行（「约 15 分钟内有效」不拆散数字与量词）；
   离线提示为纯 CJK，沿用 .cell 默认 break-all 自然换行 */
.ttl-window {
  word-break: keep-all;
}
</style>
