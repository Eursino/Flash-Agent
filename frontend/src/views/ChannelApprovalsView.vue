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
 */
import { computed, onMounted, reactive, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import { channelsApi } from '@/api/modules/channels'
import { ApiError } from '@/api/client'
import type { ApprovalStatus, Channel, ChannelApproval } from '@/api/types'
import { useAuthStore } from '@/stores/auth'
import { hasGlobalPermission } from '@/utils/permissions'

const route = useRoute()
const router = useRouter()
const auth = useAuthStore()
const channelId = String(route.params.id ?? '')

const channel = ref<Channel | null>(null)
/** 通道加载失败（404 等）→ 页面级错误，不再请求审批列表 */
const channelError = ref<{ code: string; message: string } | null>(null)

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

/** 正在决策的审批 id（防重复提交；请求期间禁用该行按钮） */
const decidingId = ref<string | null>(null)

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

/** 批准/拒绝：确认 → POST approve → 按后端 message 提示 → 刷新状态。
 *  409（已被他处决定/执行中）与 404（审批不存在）提示后同样刷新，保证状态一致。 */
async function decide(row: ChannelApproval, approved: boolean): Promise<void> {
  if (decidingId.value) return
  const action = approved
    ? (row.status === 'failed' ? '重试批准' : '批准')
    : '拒绝'
  try {
    await ElMessageBox.confirm(
      `确认${action}该写任务？\n用户 ${row.user_id} · 会话 ${row.chat_id || row.user_id}\n内容：${row.text}`,
      `${action}写审批`,
      {
        type: approved ? 'warning' : 'info',
        confirmButtonText: action,
        cancelButtonText: '取消',
      },
    )
  } catch {
    return
  }
  decidingId.value = row.id
  try {
    const res = await channelsApi.approve(channelId, {
      approval_id: row.id,
      approved,
    })
    // already_executed 为幂等重放（未重复执行），用 info 区分首次执行成功
    const message = res.message ?? '决策完成'
    if (res.status === 'already_executed') ElMessage.info(message)
    else ElMessage.success(message)
    await load()
  } catch (e) {
    if (e instanceof ApiError) {
      if (e.status === 409) {
        // ALREADY_DECIDED / APPROVAL_IN_PROGRESS：状态已被他处推进，明示并刷新
        ElMessage.warning(`[${e.code}] ${e.message}`)
        await load()
      } else if (e.status === 503) {
        // CHANNEL_RUNTIME_OFFLINE / APPROVAL_RUNNER_UNAVAILABLE：离线明示
        ElMessage.error(`[${e.code}] ${e.message}`)
        listError.value = { code: e.code, message: e.message, status: e.status }
      } else if (e.status === 404) {
        ElMessage.error(`[${e.code}] ${e.message}`)
        await load()
      } else {
        // 403 权限不足 / 502 runner 异常等：明示错误码与文案（降级不静默）
        ElMessage.error(`[${e.code}] ${e.message}`)
      }
    } else {
      ElMessage.error('决策请求失败，请重试')
    }
  } finally {
    decidingId.value = null
  }
}

function formatTime(iso: string | null | undefined): string {
  if (!iso) return '—'
  const d = new Date(iso)
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleString('zh-CN', { hour12: false })
}

function backToChannels(): void {
  void router.push({ name: 'channels' })
}

onMounted(() => {
  void loadChannel().then(() => load())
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
        <el-button data-test="refresh-btn" :loading="loading" @click="void load()">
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
      <!-- 权限不足降级：只读提示（服务端仍是权威，approve 会 403） -->
      <el-alert
        v-if="!canDecide"
        data-test="perm-alert"
        type="info"
        :closable="false"
        show-icon
        style="margin-bottom: 12px"
        title="当前账号无全局范围 channels:write 权限，仅可查看审批列表"
        description="批准/拒绝按钮已禁用；如需决策请联系管理员授予全局范围的 channels:write 权限。"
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
        </div>

        <el-table v-loading="loading" :data="rows" stripe data-test="approval-table">
          <el-table-column label="审批 ID" min-width="150" show-overflow-tooltip>
            <template #default="{ row }">
              <span class="fa-mono">{{ (row as ChannelApproval).id }}</span>
            </template>
          </el-table-column>
          <el-table-column label="用户" min-width="110" show-overflow-tooltip>
            <template #default="{ row }">
              <span class="fa-mono">{{ (row as ChannelApproval).user_id }}</span>
            </template>
          </el-table-column>
          <el-table-column label="会话" min-width="140" show-overflow-tooltip>
            <template #default="{ row }">
              <span class="fa-mono">{{ (row as ChannelApproval).chat_id || (row as ChannelApproval).user_id }}</span>
              <el-tag size="small" type="info" effect="plain" style="margin-left: 6px">
                {{ (row as ChannelApproval).chat_type }}
              </el-tag>
            </template>
          </el-table-column>
          <el-table-column label="写任务内容" min-width="200" show-overflow-tooltip>
            <template #default="{ row }">{{ (row as ChannelApproval).text }}</template>
          </el-table-column>
          <el-table-column label="状态" width="110">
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
          <el-table-column label="提交时间" width="160">
            <template #default="{ row }">{{ formatTime((row as ChannelApproval).created_at) }}</template>
          </el-table-column>
          <el-table-column label="决策人 / 时间" min-width="160">
            <template #default="{ row }">
              <template v-if="(row as ChannelApproval).decided_at">
                <div>{{ (row as ChannelApproval).decided_by || '—' }}</div>
                <div class="fa-muted">{{ formatTime((row as ChannelApproval).decided_at) }}</div>
              </template>
              <span v-else class="fa-muted">—</span>
            </template>
          </el-table-column>
          <el-table-column label="操作" width="150" fixed="right">
            <template #default="{ row }">
              <template v-if="canApprove(row as ChannelApproval) || canReject(row as ChannelApproval)">
                <el-tooltip :disabled="canDecide" content="需要全局范围 channels:write 权限" placement="top">
                  <span>
                    <el-button
                      link
                      type="primary"
                      data-test="approve-btn"
                      :disabled="!canDecide || decidingId !== null"
                      :loading="decidingId === (row as ChannelApproval).id"
                      @click="decide(row as ChannelApproval, true)"
                    >
                      {{ (row as ChannelApproval).status === 'failed' ? '重试批准' : '批准' }}
                    </el-button>
                  </span>
                </el-tooltip>
                <el-tooltip
                  v-if="canReject(row as ChannelApproval)"
                  :disabled="canDecide"
                  content="需要全局范围 channels:write 权限"
                  placement="top"
                >
                  <span>
                    <el-button
                      link
                      type="danger"
                      data-test="reject-btn"
                      :disabled="!canDecide || decidingId !== null"
                      @click="decide(row as ChannelApproval, false)"
                    >
                      拒绝
                    </el-button>
                  </span>
                </el-tooltip>
              </template>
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
    </template>
  </div>
</template>
