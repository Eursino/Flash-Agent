<script setup lang="ts">
/**
 * UI-06 Node 列表/详情：Supervisor 心跳、Docker 版本、容器概览、容量。
 * 节点断开（offline/revoked）时禁止操作，避免误操作。
 */
import { computed, onMounted, reactive, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { nodesApi } from '@/api/modules/nodes'
import { operationsApi } from '@/api/modules/operations'
import { useAsyncData, errorMessage } from '@/composables/useAsyncData'
import { useAuthStore } from '@/stores/auth'
import { DEVICE_STATUS_DISPLAY } from '@/utils/stateMachine'
import { formatDateTime, newIdempotencyKey, relativeTime } from '@/utils/format'
import { useRouter } from 'vue-router'
import PageState from '@/components/PageState.vue'
import StatusTag from '@/components/StatusTag.vue'
import TokenOnceDialog from '@/components/TokenOnceDialog.vue'
import OperationConfirmDialog from '@/components/OperationConfirmDialog.vue'
import type { DeviceStatus, EnrollmentCreated, NodeInfo, Page } from '@/api/types'

const router = useRouter()
const auth = useAuthStore()

const query = reactive({ page: 1, page_size: 20, keyword: '', status: undefined as string | undefined })
const list = useAsyncData<Page<NodeInfo>>(
  () => nodesApi.list({ ...query }),
  (p) => p.items.length === 0,
)
onMounted(() => list.reload())

function search(): void {
  query.page = 1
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

// --- 节点操作（离线禁止） ---
const confirmVisible = ref(false)
const opTarget = ref<NodeInfo | null>(null)
const canOperate = computed(() => auth.hasPermission('runtime:operate'))
function operable(n: NodeInfo): boolean {
  return n.status === 'online' || n.status === 'degraded'
}
function askRestart(n: NodeInfo): void {
  opTarget.value = n
  confirmVisible.value = true
}
async function onConfirm(payload: { reason: string }): Promise<void> {
  if (!opTarget.value) return
  try {
    const op = await operationsApi.createForNode(
      opTarget.value.id,
      { type: 'restart', reason: payload.reason },
      { idempotencyKey: newIdempotencyKey() },
    )
    confirmVisible.value = false
    ElMessage.success('Node 操作 Job 已创建')
    void router.push(`/operations?job=${op.id}`)
  } catch (e) {
    ElMessage.error(errorMessage(e))
  }
}
</script>

<template>
  <div class="fa-page">
    <div class="fa-page-header">
      <div>
        <h2 class="fa-page-title">Node / Supervisor</h2>
        <p class="fa-page-desc">节点登记、心跳与容量概览；离线节点禁止操作</p>
      </div>
      <el-button v-if="auth.hasPermission('node:register')" type="primary" :icon="'Plus'" @click="createVisible = true">
        登记节点
      </el-button>
    </div>

    <el-card shadow="never">
      <div class="node-filters">
        <el-input v-model="query.keyword" placeholder="搜索名称 / 主机…" clearable style="width: 220px" @keyup.enter="search" @clear="search" />
        <el-select v-model="query.status" placeholder="状态" clearable style="width: 130px" @change="search">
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
        <el-table :data="list.data.value?.items ?? []" border>
          <el-table-column prop="name" label="名称" min-width="140">
            <template #default="{ row }">
              <el-button link type="primary" @click="openDetail((row as NodeInfo))">{{ row.name }}</el-button>
            </template>
          </el-table-column>
          <el-table-column prop="host_label" label="主机" min-width="140" />
          <el-table-column label="状态" width="95">
            <template #default="{ row }">
              <StatusTag :display="DEVICE_STATUS_DISPLAY[row.status as DeviceStatus]" />
            </template>
          </el-table-column>
          <el-table-column prop="version" label="Supervisor 版本" width="130" />
          <el-table-column prop="docker_version" label="Docker" width="110" />
          <el-table-column label="容器（运行/总）" width="130">
            <template #default="{ row }">{{ row.containers.running }} / {{ row.containers.total }}</template>
          </el-table-column>
          <el-table-column label="Runtime 槽位" width="110">
            <template #default="{ row }">{{ row.capacity.runtime_used }} / {{ row.capacity.runtime_slots }}</template>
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
                v-if="auth.hasPermission('node:register')"
                link
                type="primary"
                size="small"
                @click="issueToken((row as NodeInfo))"
              >
                注册凭证
              </el-button>
              <el-tooltip v-if="canOperate" :disabled="operable((row as NodeInfo))" content="节点离线或已注销，禁止操作" placement="top">
                <span>
                  <el-button link type="warning" size="small" :disabled="!operable((row as NodeInfo))" @click="askRestart((row as NodeInfo))">
                    重启
                  </el-button>
                </span>
              </el-tooltip>
            </template>
          </el-table-column>
        </el-table>
        <el-pagination
          v-model:current-page="query.page"
          v-model:page-size="query.page_size"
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
            <StatusTag :display="DEVICE_STATUS_DISPLAY[detail.status]" />
          </el-descriptions-item>
          <el-descriptions-item label="主机">{{ detail.host_label }}</el-descriptions-item>
          <el-descriptions-item label="Supervisor 版本">{{ detail.version }}</el-descriptions-item>
          <el-descriptions-item label="协议版本">{{ detail.protocol_version }}</el-descriptions-item>
          <el-descriptions-item label="Docker 版本">{{ detail.docker_version }}</el-descriptions-item>
          <el-descriptions-item label="能力">
            <el-tag v-for="c in detail.capabilities" :key="c" size="small" class="node-cap">{{ c }}</el-tag>
          </el-descriptions-item>
          <el-descriptions-item label="Last Seen">{{ formatDateTime(detail.last_seen_at) }}</el-descriptions-item>
          <el-descriptions-item label="登记时间">{{ formatDateTime(detail.created_at) }}</el-descriptions-item>
        </el-descriptions>
        <h4 class="node-subtitle">容器概览</h4>
        <el-descriptions :column="2" border size="small">
          <el-descriptions-item label="总数">{{ detail.containers.total }}</el-descriptions-item>
          <el-descriptions-item label="运行中">{{ detail.containers.running }}</el-descriptions-item>
          <el-descriptions-item label="FlashAgent">{{ detail.containers.flashagent }}</el-descriptions-item>
        </el-descriptions>
        <h4 class="node-subtitle">容量</h4>
        <el-descriptions :column="2" border size="small">
          <el-descriptions-item label="CPU 核数">{{ detail.capacity.cpu_cores }}</el-descriptions-item>
          <el-descriptions-item label="内存 (MB)">{{ detail.capacity.memory_mb }}</el-descriptions-item>
          <el-descriptions-item label="磁盘空闲 (GB)">{{ detail.capacity.disk_free_gb }}</el-descriptions-item>
          <el-descriptions-item label="Runtime 槽位">{{ detail.capacity.runtime_used }} / {{ detail.capacity.runtime_slots }}</el-descriptions-item>
        </el-descriptions>
      </template>
    </el-drawer>

    <TokenOnceDialog v-model="tokenVisible" :enrollment="enrollment" />
    <OperationConfirmDialog
      v-model="confirmVisible"
      operation-type="restart"
      :runtime="null"
      :node="opTarget"
      @confirm="onConfirm"
    />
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