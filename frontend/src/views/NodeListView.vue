<script setup lang="ts">
/**
 * UI-06 Node 列表/详情：Supervisor 心跳、协议版本、Runtime 数。
 * 契约对齐（M-04）：NodeOut lean —— 无 docker_version/containers/capacity，
 * 相应列/区块移除或明示「未上报」；GET /nodes 仅分页，keyword/status 当前页本地过滤。
 * 节点断开（offline/revoked）时禁止操作，避免误操作。
 * 后端缺口（M-09）：POST /nodes/{id}/operations 未实现 → 节点级重启显式降级禁用。
 */
import { computed, onMounted, reactive, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { nodesApi } from '@/api/modules/nodes'
import { useAsyncData, errorMessage } from '@/composables/useAsyncData'
import { useAuthStore } from '@/stores/auth'
import { DEVICE_STATUS_DISPLAY, deviceStatusDisplay } from '@/utils/stateMachine'
import { formatDateTime, relativeTime } from '@/utils/format'
import PageState from '@/components/PageState.vue'
import StatusTag from '@/components/StatusTag.vue'
import TokenOnceDialog from '@/components/TokenOnceDialog.vue'
import type { EnrollmentCreated, NodeInfo, Page } from '@/api/types'

const auth = useAuthStore()

const page = ref(1)
const pageSize = ref(20)
const filters = reactive({ keyword: '', status: undefined as string | undefined })
const list = useAsyncData<Page<NodeInfo>>(
  () => nodesApi.list({ page: page.value, page_size: pageSize.value }),
  (p) => p.items.length === 0,
)
onMounted(() => list.reload())

/** 当前页本地过滤（后端 GET /nodes 仅分页，M-04） */
const filteredItems = computed(() => {
  let items = list.data.value?.items ?? []
  const kw = filters.keyword.trim().toLowerCase()
  if (kw) items = items.filter((n) => n.name.toLowerCase().includes(kw) || n.host_label.toLowerCase().includes(kw))
  if (filters.status) items = items.filter((n) => n.status === filters.status)
  return items
})

function search(): void {
  page.value = 1
  void list.reload()
}

// --- 登记 ---
const createVisible = ref(false)
const form = reactive({ name: '', host_label: '' })
const saving = ref(false)
async function create(): Promise<void> {
  if (!form.name.trim() || !form.host_label.trim()) {
    ElMessage.warning('请填写节点名称与主机标识')
    return
  }
  saving.value = true
  try {
    await nodesApi.create({ name: form.name.trim(), host_label: form.host_label.trim() })
    ElMessage.success('节点已登记，请生成注册凭证并在主机部署 Supervisor')
    createVisible.value = false
    form.name = ''
    form.host_label = ''
    await list.reload()
  } catch (e) {
    ElMessage.error(errorMessage(e))
  } finally {
    saving.value = false
  }
}

// --- 一次性凭证 ---
const tokenVisible = ref(false)
const enrollment = ref<EnrollmentCreated | null>(null)
async function issueToken(row: NodeInfo): Promise<void> {
  try {
    enrollment.value = await nodesApi.createEnrollment(row.id)
    tokenVisible.value = true
  } catch (e) {
    ElMessage.error(errorMessage(e))
  }
}

// --- 详情抽屉 ---
const detailVisible = ref(false)
const detail = ref<NodeInfo | null>(null)
function openDetail(row: NodeInfo): void {
  detail.value = row
  detailVisible.value = true
}
</script>

<template>
  <div class="fa-page">
    <div class="fa-page-header">
      <div>
        <h2 class="fa-page-title">Node / Supervisor</h2>
        <p class="fa-page-desc">节点登记与心跳概览；筛选作用于当前页（后端仅支持分页）；离线节点禁止操作</p>
      </div>
      <el-button v-if="auth.hasPermission('nodes:write')" type="primary" :icon="'Plus'" @click="createVisible = true">
        登记节点
      </el-button>
    </div>

    <el-card shadow="never">
      <div class="node-filters">
        <el-input v-model="filters.keyword" placeholder="搜索名称 / 主机…" clearable style="width: 220px" @keyup.enter="search" @clear="search" />
        <el-select v-model="filters.status" placeholder="状态" clearable style="width: 130px">
          <el-option v-for="(d, s) in DEVICE_STATUS_DISPLAY" :key="s" :label="d.label" :value="s" />
        </el-select>
        <el-button type="primary" plain @click="search">查询</el-button>
      </div>
      <PageState
        :loading="list.loading.value"
        :error="list.error.value"
        :empty="list.isEmpty.value"
        empty-text="暂无节点"
        @retry="list.reload()"
      >
        <el-table :data="filteredItems" border>
          <el-table-column prop="name" label="名称" min-width="140">
            <template #default="{ row }">
              <el-button link type="primary" @click="openDetail((row as NodeInfo))">{{ row.name }}</el-button>
            </template>
          </el-table-column>
          <el-table-column prop="host_label" label="主机" min-width="140" />
          <el-table-column label="状态" width="95">
            <template #default="{ row }">
              <StatusTag :display="deviceStatusDisplay(row.status)" />
            </template>
          </el-table-column>
          <el-table-column prop="version" label="Supervisor 版本" width="130">
            <template #default="{ row }">{{ row.version ?? '—' }}</template>
          </el-table-column>
          <el-table-column label="协议版本" width="100">
            <template #default="{ row }">{{ row.protocol_version ?? '—' }}</template>
          </el-table-column>
          <el-table-column label="Runtime 数" width="100">
            <template #default="{ row }">{{ row.runtime_count ?? 0 }}</template>
          </el-table-column>
          <el-table-column label="心跳（Last Seen）" width="150">
            <template #default="{ row }">
              <span :title="formatDateTime(row.last_seen_at)">{{ relativeTime(row.last_seen_at) }}</span>
            </template>
          </el-table-column>
          <el-table-column label="操作" width="200" fixed="right">
            <template #default="{ row }">
              <el-button link type="primary" size="small" @click="openDetail((row as NodeInfo))">详情</el-button>
              <el-button
                v-if="auth.hasPermission('nodes:write')"
                link
                type="primary"
                size="small"
                @click="issueToken((row as NodeInfo))"
              >
                注册凭证
              </el-button>
              <!-- M-09 后端缺口：/nodes/{id}/operations 未实现，显式降级禁用 -->
              <el-tooltip content="后端能力未就绪：Node 级操作端点未实现，暂不可用" placement="top">
                <span>
                  <el-button link type="warning" size="small" disabled>重启</el-button>
                </span>
              </el-tooltip>
            </template>
          </el-table-column>
        </el-table>
        <el-pagination
          v-model:current-page="page"
          v-model:page-size="pageSize"
          :total="list.data.value?.total ?? 0"
          :page-sizes="[10, 20, 50]"
          layout="total, sizes, prev, pager, next"
          class="node-pagination"
          @current-change="list.reload()"
          @size-change="search"
        />
      </PageState>
    </el-card>

    <!-- 登记 -->
    <el-dialog v-model="createVisible" title="登记节点" width="480px" destroy-on-close>
      <el-form label-width="90px">
        <el-form-item label="名称" required>
          <el-input v-model="form.name" maxlength="100" placeholder="如：prod-node-03" />
        </el-form-item>
        <el-form-item label="主机标识" required>
          <el-input v-model="form.host_label" placeholder="如：10.0.3.11 / prod-node-03" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="createVisible = false">取消</el-button>
        <el-button type="primary" :loading="saving" @click="create">登记</el-button>
      </template>
    </el-dialog>

    <!-- 详情 -->
    <el-drawer v-model="detailVisible" :title="`Node 详情：${detail?.name ?? ''}`" size="480px">
      <template v-if="detail">
        <el-descriptions :column="1" border size="small">
          <el-descriptions-item label="ID">{{ detail.id }}</el-descriptions-item>
          <el-descriptions-item label="状态">
            <StatusTag :display="deviceStatusDisplay(detail.status)" />
          </el-descriptions-item>
          <el-descriptions-item label="主机">{{ detail.host_label }}</el-descriptions-item>
          <el-descriptions-item label="Supervisor 版本">{{ detail.version ?? '—' }}</el-descriptions-item>
          <el-descriptions-item label="协议版本">{{ detail.protocol_version ?? '—' }}</el-descriptions-item>
          <el-descriptions-item label="能力">
            <el-tag v-for="c in detail.capabilities ?? []" :key="c" size="small" class="node-cap">{{ c }}</el-tag>
            <span v-if="(detail.capabilities ?? []).length === 0" class="fa-muted">—</span>
          </el-descriptions-item>
          <el-descriptions-item label="Runtime 数">{{ detail.runtime_count ?? 0 }}</el-descriptions-item>
          <el-descriptions-item label="Last Seen">{{ formatDateTime(detail.last_seen_at) }}</el-descriptions-item>
          <el-descriptions-item label="登记时间">{{ formatDateTime(detail.created_at) }}</el-descriptions-item>
        </el-descriptions>
        <h4 class="node-subtitle">关联 Runtime</h4>
        <el-tag v-for="rid in detail.runtime_ids ?? []" :key="rid" size="small" class="node-cap">{{ rid }}</el-tag>
        <p v-if="(detail.runtime_ids ?? []).length === 0" class="fa-muted">无</p>
        <!-- M-04：NodeOut lean 无容器/容量明细，明示未上报而非伪造 -->
        <el-alert
          type="info"
          :closable="false"
          show-icon
          title="Docker 版本 / 容器概览 / 容量明细：后端 NodeOut 未上报，待后端补齐后展示"
          style="margin-top: 12px"
        />
      </template>
    </el-drawer>

    <TokenOnceDialog v-model="tokenVisible" :enrollment="enrollment" />
  </div>
</template>

<style scoped lang="scss">
.node-filters {
  display: flex;
  gap: 10px;
  margin-bottom: 12px;
}
.node-pagination {
  margin-top: 12px;
  justify-content: flex-end;
}
.node-cap {
  margin-right: 4px;
}
.node-subtitle {
  margin: 16px 0 8px;
}
</style>