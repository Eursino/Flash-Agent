<script setup lang="ts">
/**
 * UI-03 Runtime 列表：搜索 / 筛选 / 分组 / 排序 / 分页 / 批量操作。
 * 契约对齐（M-04/B-04/M-06）：
 * - GET /runtimes 的 keyword/status/group 为**当前页本地过滤**，
 *   排序为当前页本地排序，UI 明示「当前页」。
 * - P2-1（v1.2 W4-R2，t_9307e9af）例外：状态筛选「已注销」为**服务端过滤**
 *   （?status=revoked，fleet.py 筛选即查看意图）——软注销后由此进入详情执行
 *   「清理容器 / 物理删除」（设计 01_node_provisioning.md:288 先软注销再 deprovision）。
 *   默认口径不变：不带参数后端隐藏 revoked（FIX-BE-D1b）+ 前端兜底过滤（D1）。
 * - CM-006 / R6-P3-1：?tag= 为**服务端 AND 过滤**（重复键，跨页交集，大小写不敏感），
 *   由详情页标签点击或标签列点击进入；RuntimeOut 含 tags/model。
 * - 重启负载 OperationCreate{operation_type,params}；写操作 Idempotency-Key（B-10）。
 * 危险操作走确认对话框 → 创建 Job → 跳转运维中心跟踪。
 */
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import { runtimesApi } from '@/api/modules/runtimes'
import { runtimeTagsApi } from '@/api/modules/runtime-tags'
import { operationsApi } from '@/api/modules/operations'
import { useAsyncData, errorMessage } from '@/composables/useAsyncData'
import { useHighRiskConfirmation } from '@/composables/useHighRiskConfirmation'
import { useAuthStore } from '@/stores/auth'
import { DEVICE_STATUS_DISPLAY, deviceStatusDisplay } from '@/utils/stateMachine'
import { isConfirmationCancelled } from '@/utils/confirmation'
import { formatDateTime, newIdempotencyKey, relativeTime, shortSha } from '@/utils/format'
import PageState from '@/components/PageState.vue'
import StatusTag from '@/components/StatusTag.vue'
import OperationConfirmDialog from '@/components/OperationConfirmDialog.vue'
import HighRiskConfirmDialog from '@/components/HighRiskConfirmDialog.vue'
import TokenOnceDialog from '@/components/TokenOnceDialog.vue'
import type {
  DeviceStatus,
  EnrollmentCreated,
  Page,
  RuntimeGroup,
  RuntimeInfo,
} from '@/api/types'

const router = useRouter()
const route = useRoute()
const auth = useAuthStore()
/** SEC-007：recreate 统一二次确认（执行者优先；restart/start/stop 不受影响） */
const hr = useHighRiskConfirmation()

const page = ref(1)
const pageSize = ref(20)
/** 本地过滤/排序状态（后端 GET /runtimes 仅分页，M-04） */
const filters = reactive({
  keyword: '',
  status: (route.query.status as DeviceStatus) || undefined,
  group_id: undefined as string | undefined,
  sort_by: 'created_at' as string | undefined,
  sort_order: 'desc' as 'asc' | 'desc',
})

/** CM-006 / R6-P3-1：路由 ?tag= → 服务端 AND 过滤（重复键；多标签 = 交集） */
const routeTags = computed<string[]>(() => {
  const q = route.query.tag
  if (!q) return []
  return (Array.isArray(q) ? q : [q]).filter(
    (t): t is string => typeof t === 'string' && t.trim() !== '',
  )
})

/** P2-1（t_9307e9af）：仅选中「已注销」时上送服务端 status=revoked（fleet.py 筛选即
 *  查看意图，与 include_revoked=true 互不依赖、total 同口径）；其余状态仍为当前页
 *  本地过滤（M-04），默认口径不上送 status/include_revoked（后端默认隐藏 revoked）。 */
const serverStatusQuery = computed(() =>
  filters.status === 'revoked' ? { status: 'revoked' as const } : {},
)

const list = useAsyncData<Page<RuntimeInfo>>(
  () =>
    routeTags.value.length > 0
      ? runtimeTagsApi.listByTags(routeTags.value, { page: page.value, page_size: pageSize.value, ...serverStatusQuery.value })
      : runtimesApi.list({ page: page.value, page_size: pageSize.value, ...serverStatusQuery.value }),
  (p) => p.items.length === 0,
)
// 标签筛选变化（详情页跳入/增删筛选芯片）→ 回第 1 页重拉（服务端过滤）
watch(
  () => route.query.tag,
  () => {
    page.value = 1
    void list.reload()
  },
)
// P2-1：跨越「已注销」边界（选中/取消/清空）→ 服务端口径变化 → 回第 1 页重拉；
// 其余状态之间切换仍为当前页本地过滤（M-04），不触发请求。
watch(
  () => filters.status,
  (next, prev) => {
    if ((next === 'revoked') !== (prev === 'revoked')) {
      page.value = 1
      void list.reload()
    }
  },
)

/** 追加标签筛选（大小写不敏感去重；保持其余 query 不变） */
function addTagFilter(tag: string): void {
  const cur = routeTags.value
  if (cur.some((t) => t.toLowerCase() === tag.toLowerCase())) return
  const next = [...cur, tag]
  void router.replace({ query: { ...route.query, tag: next.length === 1 ? next[0] : next } })
}

/** 移除单个标签筛选芯片 */
function clearTagFilter(tag: string): void {
  const next = routeTags.value.filter((t) => t.toLowerCase() !== tag.toLowerCase())
  const query = { ...route.query }
  if (next.length === 0) delete query.tag
  else query.tag = next.length === 1 ? next[0] : next
  void router.replace({ query })
}
const groups = ref<RuntimeGroup[]>([])
const selection = ref<RuntimeInfo[]>([])

/** 当前页本地过滤 + 排序（keyword/group/非 revoked 状态，M-04） */
const filteredItems = computed(() => {
  // D1（v1.1.1）：默认口径已注销 Runtime 不再展示——后端 GET /runtimes 默认排除 revoked
  // （FIX-BE-D1b）；前端兜底过滤，旧后端过渡期仍返回 revoked 行时也保证列表不显示。
  // P2-1（t_9307e9af）：显式选中「已注销」筛选时不再剔除——服务端已按 status=revoked
  // 过滤（筛选即查看意图），这些行正是清理容器/物理删除的入口对象。
  const viewingRevoked = filters.status === 'revoked'
  let items = list.data.value?.items ?? []
  if (!viewingRevoked) items = items.filter((r) => r.status !== 'revoked')
  const kw = filters.keyword.trim().toLowerCase()
  if (kw) items = items.filter((r) => r.name.toLowerCase().includes(kw) || r.id.toLowerCase().includes(kw))
  if (filters.status) items = items.filter((r) => r.status === filters.status)
  if (filters.group_id) items = items.filter((r) => (r.group_ids ?? []).includes(filters.group_id as string))
  const by = filters.sort_by
  if (by) {
    const dir = filters.sort_order === 'asc' ? 1 : -1
    items = [...items].sort((a, b) => {
      const av = (a as unknown as Record<string, unknown>)[by]
      const bv = (b as unknown as Record<string, unknown>)[by]
      return String(av ?? '').localeCompare(String(bv ?? '')) * dir
    })
  }
  return items
})

/** P2-1（t_9307e9af）推翻 D1 旧限制：状态筛选恢复「已注销」选项——选中时以服务端
 *  status=revoked 拉列表（见 serverStatusQuery），软注销后可由此进入详情清理容器/物理删除。
 *  默认口径（未选中）仍不出 revoked 死行，D1 语义不变。 */
const statusFilterOptions = computed(() => DEVICE_STATUS_DISPLAY)

onMounted(async () => {
  await list.reload()
  try {
    groups.value = (await runtimesApi.groups.list()).items
  } catch {
    groups.value = []
  }
})

function search(): void {
  page.value = 1
  void list.reload()
}

function onSort({ prop, order }: { prop: string | null; order: string | null }): void {
  if (!order) return
  filters.sort_by = prop ?? undefined
  filters.sort_order = order === 'ascending' ? 'asc' : 'desc'
}

// --- 注册凭证（一次性） ---
const tokenVisible = ref(false)
const enrollment = ref<EnrollmentCreated | null>(null)
async function issueToken(row: RuntimeInfo): Promise<void> {
  try {
    enrollment.value = await runtimesApi.createEnrollment(row.id)
    tokenVisible.value = true
  } catch (e) {
    ElMessage.error(errorMessage(e))
  }
}

// --- 危险操作：确认 → Job → 跳转 ---
const confirmVisible = ref(false)
const confirmTarget = ref<RuntimeInfo | null>(null)
const batchMode = ref(false)
/** SEC-007：确认失败/取消时复位 OperationConfirmDialog 的 submitting（避免按钮卡 loading） */
const opDialogRef = ref<{ finish: () => void } | null>(null)
/** BUG-R4-004：确认对话框承载的操作类型（restart / recreate），复用同一高风险确认模式 */
const confirmOperation = ref<'restart' | 'recreate'>('restart')

function askRestart(row: RuntimeInfo): void {
  batchMode.value = false
  confirmOperation.value = 'restart'
  confirmTarget.value = row
  confirmVisible.value = true
}

/** BUG-R4-004：重建入口——后端 operation_service 支持 recreate（IMAGE_OPERATIONS），
 * Node _recreate 保留数据卷、失败回滚；风险确认复用重启模式（高风险说明+必填原因+审计）。 */
function askRecreate(row: RuntimeInfo): void {
  batchMode.value = false
  confirmOperation.value = 'recreate'
  confirmTarget.value = row
  confirmVisible.value = true
}

function askBatchRestart(): void {
  if (selection.value.length === 0) return
  batchMode.value = true
  confirmOperation.value = 'restart'
  confirmTarget.value = selection.value[0]
  confirmVisible.value = true
}

async function onConfirm(payload: { reason: string; grace_period_seconds: number }): Promise<void> {
  const targets = batchMode.value ? selection.value : confirmTarget.value ? [confirmTarget.value] : []
  const opType = confirmOperation.value
  const params = { ...payload, require_healthy_after: true }
  try {
    let firstJobId = ''
    for (const rt of targets) {
      // OperationCreate{operation_type, params}（B-04）+ Idempotency-Key（B-10）
      // SEC-007：recreate 需二次确认凭据（intent={params}，与规范化后参数同形）；
      // restart/start/stop 不受闸门影响，保持原路径。幂等键一次生成，重放复用。
      const idempotencyKey = newIdempotencyKey()
      const op =
        opType === 'recreate'
          ? await hr.run(
              {
                action: 'runtime.recreate', targetType: 'runtime',
                targetId: rt.id, targetName: rt.name,
                intent: { params },
              },
              (cred) =>
                operationsApi.createForRuntime(
                  rt.id,
                  { operation_type: opType, params },
                  { idempotencyKey, confirmation: cred },
                ),
            )
          : await operationsApi.createForRuntime(
              rt.id,
              { operation_type: opType, params },
              { idempotencyKey },
            )
      if (!firstJobId) firstJobId = op.id
    }
    confirmVisible.value = false
    const label = opType === 'recreate' ? '重建' : '重启'
    ElMessage.success(`已创建 ${targets.length} 个${label} Job，跳转跟踪`)
    void router.push(`/operations?job=${firstJobId}`)
  } catch (e) {
    opDialogRef.value?.finish()
    if (!isConfirmationCancelled(e)) ElMessage.error(errorMessage(e))
  }
}

/** D1（v1.1.1，人类方向修正）：删除入口统一走 DELETE 软注销（status→revoked + 撤销凭证/
 *  未消费注册令牌），成功后即时刷新列表——revoked 行由后端 GET /runtimes 默认排除
 *  （FIX-BE-D1b）+ filteredItems 前端兜底过滤，该行随即从默认列表消失。
 *  P2-1（t_9307e9af）：注销不是终点——确认文案如实告知默认列表不再展示，并引导经
 *  状态筛选「已注销」进入详情执行清理容器（:deprovision）/物理删除（:purge），
 *  形成「注销 → 清理 → 删除」可达闭环（设计 01_node_provisioning.md:288）。
 *  物理删除端点 :purge 非主删除入口（列表「删除」仍为软注销）。
 *  修复前：DELETE 实为软注销但确认文案声称「删除后不可恢复」，revoked 行永远滞留列表
 *  显示「已注销」且无后续动作——人类看到的「无法删除、恒显示已注销」。 */
async function removeRuntime(row: RuntimeInfo): Promise<void> {
  try {
    await ElMessageBox.confirm(
      `确认删除 Runtime「${row.name}」？删除后该 Runtime 将被注销（凭证与未消费的注册令牌同时作废），默认列表不再展示；可通过状态筛选「已注销」查看，并进入详情执行清理容器 / 物理删除。`,
      '删除 Runtime',
      { type: 'warning', confirmButtonText: '删除', confirmButtonClass: 'el-button--danger' },
    )
  } catch {
    return
  }
  try {
    await runtimesApi.remove(row.id)
    ElMessage.success('已删除（已注销）')
    await list.reload()
  } catch (e) {
    ElMessage.error(errorMessage(e))
  }
}
</script>

<template>
  <div class="fa-page">
    <div class="fa-page-header">
      <div>
        <h2 class="fa-page-title">Runtime 列表</h2>
        <p class="fa-page-desc">共 {{ list.data.value?.total ?? 0 }} 个 Runtime · 关键字/状态/分组筛选与排序作用于当前页（「已注销」为服务端过滤）；标签筛选为服务端交集（CM-006）</p>
      </div>
      <div class="rt-actions">
        <el-button
          v-if="auth.hasPermission('runtimes:operate')"
          :disabled="selection.length === 0"
          @click="askBatchRestart"
        >
          批量重启（{{ selection.length }}）
        </el-button>
        <el-button
          v-if="auth.hasPermission('runtimes:write')"
          type="primary"
          :icon="'Plus'"
          @click="router.push('/runtimes/register')"
        >
          注册 Runtime
        </el-button>
      </div>
    </div>

    <el-card shadow="never">
      <div class="rt-filters">
        <el-input
          v-model="filters.keyword"
          placeholder="搜索名称 / ID…"
          clearable
          style="width: 220px"
          @keyup.enter="search"
          @clear="search"
        />
        <el-select v-model="filters.status" placeholder="状态" clearable style="width: 130px">
          <el-option v-for="(d, s) in statusFilterOptions" :key="s" :label="d.label" :value="s" />
        </el-select>
        <el-select v-model="filters.group_id" placeholder="资源组" clearable style="width: 170px">
          <el-option v-for="g in groups" :key="g.id" :label="g.name" :value="g.id" />
        </el-select>
        <el-button type="primary" plain @click="search">查询</el-button>
        <!-- CM-006：激活的标签筛选芯片（服务端 AND；× 移除） -->
        <el-tag
          v-for="t in routeTags"
          :key="t"
          closable
          type="primary"
          class="rt-tag"
          :data-test="`filter-tag-${t}`"
          @close="clearTagFilter(t)"
        >
          标签：{{ t }}
        </el-tag>
      </div>

      <PageState
        :loading="list.loading.value"
        :error="list.error.value"
        :empty="list.isEmpty.value"
        :empty-text="filters.status === 'revoked' ? '暂无已注销的 Runtime' : '暂无 Runtime，点击右上角注册'"
        @retry="list.reload()"
      >
        <el-table
          :data="filteredItems"
          border
          size="default"
          @sort-change="onSort"
          @selection-change="(rows: RuntimeInfo[]) => (selection = rows)"
        >
          <el-table-column type="selection" width="42" />
          <el-table-column prop="name" label="名称" min-width="160" sortable="custom">
            <template #default="{ row }">
              <el-button link type="primary" @click="router.push(`/runtimes/${row.id}`)">{{ row.name }}</el-button>
              <div class="rt-id">{{ row.id }}</div>
            </template>
          </el-table-column>
          <el-table-column prop="status" label="状态" width="95" sortable="custom">
            <template #default="{ row }">
              <StatusTag :display="deviceStatusDisplay(row.status)" />
            </template>
          </el-table-column>
          <el-table-column label="分组" min-width="130">
            <template #default="{ row }">
              <el-tag v-for="g in row.group_ids ?? []" :key="g" size="small" type="info" class="rt-tag">{{ g }}</el-tag>
              <span v-if="(row.group_ids ?? []).length === 0" class="rt-muted">—</span>
            </template>
          </el-table-column>
          <!-- CM-006 / R6-P3-1：标签列（点击追加服务端 AND 筛选） -->
          <el-table-column label="标签" min-width="140">
            <template #default="{ row }">
              <el-tag
                v-for="t in row.tags ?? []"
                :key="t"
                size="small"
                disable-transitions
                role="button"
                tabindex="0"
                class="rt-tag rt-tag-click"
                :data-test="`row-tag-${t}`"
                :aria-label="`按标签 ${t} 追加筛选`"
                @click="addTagFilter(t)"
                @keydown.enter="addTagFilter(t)"
                @keydown.space.prevent="addTagFilter(t)"
              >
                {{ t }}
              </el-tag>
              <span v-if="(row.tags ?? []).length === 0" class="rt-muted">—</span>
            </template>
          </el-table-column>
          <el-table-column label="Node" min-width="110">
            <template #default="{ row }"><span class="fa-mono">{{ row.node_id ?? '—' }}</span></template>
          </el-table-column>
          <el-table-column label="期望 / 实际" width="150">
            <template #default="{ row }">
              <span :class="{ 'rt-drift': row.desired_version_id !== row.applied_version_id }">
                {{ row.desired_version_id ? shortSha(row.desired_version_id) : '—' }} /
                {{ row.applied_version_id ? shortSha(row.applied_version_id) : '—' }}
              </span>
            </template>
          </el-table-column>
          <el-table-column prop="last_seen_at" label="Last Seen" width="150" sortable="custom">
            <template #default="{ row }">
              <span :title="formatDateTime(row.last_seen_at)">{{ relativeTime(row.last_seen_at) }}</span>
            </template>
          </el-table-column>
          <el-table-column prop="created_at" label="创建时间" width="160" sortable="custom">
            <template #default="{ row }">{{ formatDateTime(row.created_at) }}</template>
          </el-table-column>
          <el-table-column label="操作" width="280" fixed="right">
            <template #default="{ row }">
              <el-button link type="primary" size="small" @click="router.push(`/runtimes/${row.id}`)">详情</el-button>
              <el-button
                v-if="auth.hasPermission('runtimes:write') && (row.status === 'pending' || row.status === 'offline')"
                link
                type="primary"
                size="small"
                @click="issueToken((row as RuntimeInfo))"
              >
                注册凭证
              </el-button>
              <!-- v1.2 F1（D5）：pending 行 → provisioning 向导（容量/能力提示 + 阶段时间线） -->
              <el-button
                v-if="auth.hasPermission('runtimes:write') && row.status === 'pending'"
                link
                type="success"
                size="small"
                data-test="list-provision-btn"
                @click="router.push(`/runtimes/${row.id}/provision`)"
              >
                供给
              </el-button>
              <el-button
                v-if="auth.hasPermission('runtimes:operate') && row.status !== 'revoked'"
                link
                type="warning"
                size="small"
                @click="askRestart((row as RuntimeInfo))"
              >
                重启
              </el-button>
              <!-- BUG-R4-004：重建入口（recreate），与重启同权限/同高风险确认模式 -->
              <el-button
                v-if="auth.hasPermission('runtimes:operate') && row.status !== 'revoked'"
                link
                type="warning"
                size="small"
                @click="askRecreate((row as RuntimeInfo))"
              >
                重建
              </el-button>
              <!-- P2-1（t_9307e9af）：revoked 行清理入口 → 详情页执行 :deprovision / :purge
                   （详情页已有完整确认/幂等/人工出口机制；权限闸门与详情页同口径：
                   清理容器=runtimes:write，物理删除=write+system_admin）。
                   P1-1 修复后 revoked 为终态（不被心跳写回 online），行可稳定展示。 -->
              <el-button
                v-if="auth.hasPermission('runtimes:write') && row.status === 'revoked'"
                link
                type="warning"
                size="small"
                data-test="runtime-deprovision-entry"
                @click="router.push(`/runtimes/${row.id}`)"
              >
                清理容器
              </el-button>
              <el-button
                v-if="auth.hasPermission('runtimes:write') && auth.hasRole('system_admin') && row.status === 'revoked'"
                link
                type="danger"
                size="small"
                data-test="runtime-purge-entry"
                @click="router.push(`/runtimes/${row.id}`)"
              >
                物理删除
              </el-button>
              <!-- D1（v1.1.1）：删除 = DELETE 软注销；成功后行即时移出默认列表
                   （后端 GET /runtimes 默认排除 revoked + 前端兜底过滤）。
                   P2-1：revoked 行不再显示软注销入口（已是终态），改走上方清理入口。 -->
              <el-button
                v-if="auth.hasPermission('runtimes:write') && row.status !== 'revoked'"
                link
                type="danger"
                size="small"
                data-test="runtime-remove"
                @click="removeRuntime((row as RuntimeInfo))"
              >
                删除
              </el-button>
            </template>
          </el-table-column>
        </el-table>
        <el-pagination
          v-model:current-page="page"
          v-model:page-size="pageSize"
          :total="list.data.value?.total ?? 0"
          :page-sizes="[10, 20, 50]"
          layout="total, sizes, prev, pager, next"
          class="rt-pagination"
          @current-change="list.reload()"
          @size-change="search"
        />
      </PageState>
    </el-card>

    <OperationConfirmDialog
      ref="opDialogRef"
      v-model="confirmVisible"
      :operation-type="confirmOperation"
      :runtime="confirmTarget"
      :node="null"
      @confirm="onConfirm"
    />

    <!-- SEC-007 高风险操作统一二次确认（容器重建） -->
    <HighRiskConfirmDialog
      v-bind="hr.dialogProps.value"
      @confirm="hr.confirmAndExecute"
      @cancel="hr.cancel"
    />
    <TokenOnceDialog v-model="tokenVisible" :enrollment="enrollment" />
  </div>
</template>

<style scoped lang="scss">
.rt-actions {
  display: flex;
  gap: 8px;
}
.rt-filters {
  display: flex;
  gap: 10px;
  margin-bottom: 12px;
  flex-wrap: wrap;
}
.rt-id {
  font-size: 11px;
  color: var(--fa-text-secondary);
}
.rt-tag {
  margin-right: 4px;
}
.rt-tag-click {
  cursor: pointer;
}
.rt-muted {
  color: var(--fa-text-secondary);
}
.rt-drift {
  color: var(--fa-warning);
  font-weight: 600;
}
.rt-pagination {
  margin-top: 12px;
  justify-content: flex-end;
}
</style>