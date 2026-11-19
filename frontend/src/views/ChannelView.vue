<script setup lang="ts">
/**
 * UI-10 企微 Channel：机器人身份 / 凭证引用 / 消息策略 / 连接状态（WC-001~006，§6.4）。
 * Channel 定义在此维护；与 Runtime 的绑定通过配置版本 channels[].ref 完成（CFG-002）。
 * Bot Secret 只写不读回（SEC-004）。
 * 契约对齐（B-09）：ChannelOut lean —— settings 为自由 dict（str/strArr/num 安全取值）、
 * 无 etag（PATCH 不带 If-Match）、无 connection_status/secret_name：
 * 连接态由 secret_configured 推导（configured/unconfigured），Secret 列展示引用 ID。
 */
import { onMounted, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { channelsApi } from '@/api/modules/channels'
import { secretsApi } from '@/api/modules/secrets'
import { ApiError } from '@/api/client'
import { useAsyncData, errorMessage } from '@/composables/useAsyncData'
import { useAuthStore } from '@/stores/auth'
import { formatDateTime } from '@/utils/format'
import { num, str, strArr, validateChannelForm } from '@/utils/validation'
import PageState from '@/components/PageState.vue'
import type {
  Channel,
  ChannelConnectionStatus,
  ChannelInput,
  ChannelSettings,
  ChannelType,
  Page,
  SecretMeta,
} from '@/api/types'

const auth = useAuthStore()
const canEdit = auth.hasPermission('configs:write')

/** B-09：后端无 connection_status，由 secret_configured 推导 */
const CONNECTION_DISPLAY: Record<ChannelConnectionStatus, { label: string; tag: 'success' | 'danger' | 'primary' | 'info' }> = {
  configured: { label: '凭证已配置', tag: 'success' },
  unconfigured: { label: '未配置凭证', tag: 'danger' },
}

const CHANNEL_TYPE_LABELS: Record<ChannelType, string> = {
  wecom: '企业微信',
  web: 'Web',
  cli: 'CLI',
  other: '其他',
}
/** channel_type 为自由 string：安全查表，未知值原样展示 */
function channelTypeLabel(t: string): string {
  return CHANNEL_TYPE_LABELS[t as ChannelType] ?? t
}
function connectionOf(row: Channel): ChannelConnectionStatus {
  return row.secret_configured ? 'configured' : 'unconfigured'
}

const list = useAsyncData<Page<Channel>>(
  () => channelsApi.list({ page: page.value, page_size: pageSize.value }),
  (p) => p.items.length === 0,
)
const page = ref(1)
const pageSize = ref(20)
const secrets = ref<SecretMeta[]>([])

onMounted(async () => {
  await list.reload()
  try {
    secrets.value = (await secretsApi.list({ page_size: 200 })).items
  } catch {
    /* 下拉数据失败不阻塞列表 */
  }
})

// --- 表单 -------------------------------------------------------------------
const dialogVisible = ref(false)
const editing = ref<Channel | null>(null)
const saving = ref(false)
const formErrors = ref<Record<string, string>>({})

function emptySettings(): ChannelSettings {
  return {
    bot_id: '',
    corp_id: '',
    allow_from: [],
    mention_required: true,
    ack_message: '收到，正在处理…',
    session_isolation: 'per_user',
    max_message_length: 4096,
    retry_max: 3,
  }
}

const form = reactive({
  name: '',
  channel_type: 'wecom' as ChannelType,
  secret_ref_id: '',
  allowFromText: '',
  settings: emptySettings(),
})

function buildSettings(): ChannelSettings {
  return {
    ...form.settings,
    allow_from: form.allowFromText.split('\n').map((s) => s.trim()).filter(Boolean),
  }
}

function openCreate(): void {
  editing.value = null
  Object.assign(form, {
    name: '',
    channel_type: 'wecom',
    secret_ref_id: '',
    allowFromText: '',
    settings: emptySettings(),
  })
  formErrors.value = {}
  dialogVisible.value = true
}

function openEdit(row: Channel): void {
  editing.value = row
  // settings 为自由 dict：按 §6.4 约定键安全取值回填（非法值回落默认）
  const s = row.settings
  Object.assign(form, {
    name: row.name,
    channel_type: (row.channel_type as ChannelType) || 'wecom',
    secret_ref_id: row.secret_ref_id ?? '',
    allowFromText: strArr(s.allow_from).join('\n'),
    settings: {
      ...emptySettings(),
      bot_id: str(s.bot_id),
      corp_id: str(s.corp_id),
      allow_from: strArr(s.allow_from),
      mention_required: s.mention_required !== false,
      ack_message: str(s.ack_message) || '收到，正在处理…',
      session_isolation: s.session_isolation === 'per_conversation' ? 'per_conversation' : 'per_user',
      max_message_length: Number.isFinite(num(s.max_message_length)) ? num(s.max_message_length) : 4096,
      retry_max: Number.isFinite(num(s.retry_max)) ? num(s.retry_max) : 3,
    } as ChannelSettings,
  })
  formErrors.value = {}
  dialogVisible.value = true
}

/** 仅校验不保存（UI-10「验证」交互） */
function validateOnly(): void {
  formErrors.value = validateChannelForm(form.name, buildSettings())
  if (Object.keys(formErrors.value).length === 0) {
    ElMessage.success('校验通过：白名单 fail-closed、字段范围均符合 §6.4')
  }
}

async function save(): Promise<void> {
  const settings = buildSettings()
  const errors = validateChannelForm(form.name, settings)
  formErrors.value = errors
  if (Object.keys(errors).length > 0) return
  const input: ChannelInput = {
    name: form.name.trim(),
    channel_type: form.channel_type,
    settings,
    secret_ref_id: form.secret_ref_id || null,
  }
  saving.value = true
  try {
    if (editing.value) {
      // ChannelOut 无 etag：PATCH 不带 If-Match（B-09）
      await channelsApi.update(editing.value.id, input)
      ElMessage.success('Channel 已更新（绑定 Runtime 需经配置版本发布生效）')
    } else {
      await channelsApi.create(input)
      ElMessage.success('Channel 已创建')
    }
    dialogVisible.value = false
    await list.reload()
  } catch (e) {
    ElMessage.error(errorMessage(e))
  } finally {
    saving.value = false
  }
}

async function remove(row: Channel): Promise<void> {
  try {
    await ElMessageBox.confirm(
      `确认删除 Channel「${row.name}」？被配置版本引用时将拒绝删除。`,
      '删除 Channel',
      { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  try {
    await channelsApi.remove(row.id)
    ElMessage.success('已删除')
    await list.reload()
  } catch (e) {
    if (e instanceof ApiError && e.code === 'IN_USE') {
      ElMessage.error('该 Channel 仍被配置版本引用，请先解除绑定')
    } else {
      ElMessage.error(errorMessage(e))
    }
  }
}
</script>

<template>
  <div class="fa-page">
    <div class="fa-page-header">
      <div>
        <h2 class="fa-page-title">企微 Channel</h2>
        <p class="fa-page-desc">
          企业微信智能机器人接入：身份白名单（fail-closed）、@ 触发策略、ACK 文案、Session 隔离；
          Bot Secret 只写不读回（WC / SEC-004）。Channel 经配置版本绑定到 Runtime。
        </p>
      </div>
      <el-button v-if="canEdit" type="primary" @click="openCreate">新建 Channel</el-button>
    </div>

    <PageState
      :loading="list.loading.value"
      :error="list.error.value"
      :empty="list.isEmpty.value"
      empty-text="暂无 Channel"
      @retry="list.reload"
    >
      <el-table :data="list.data.value?.items ?? []" stripe>
        <el-table-column prop="name" label="名称" min-width="150" />
        <el-table-column label="类型" width="100">
          <template #default="{ row }">{{ channelTypeLabel((row as Channel).channel_type) }}</template>
        </el-table-column>
        <el-table-column label="Bot / Corp ID" min-width="170">
          <template #default="{ row }">
            <div class="fa-mono">{{ str((row as Channel).settings.bot_id) || '—' }}</div>
            <div class="fa-muted fa-mono">{{ str((row as Channel).settings.corp_id) || '—' }}</div>
          </template>
        </el-table-column>
        <el-table-column label="白名单" width="100">
          <template #default="{ row }">
            <el-tooltip :content="strArr((row as Channel).settings.allow_from).join(', ') || '空（拒绝所有）'" placement="top">
              <span>{{ strArr((row as Channel).settings.allow_from).length }} 个身份</span>
            </el-tooltip>
          </template>
        </el-table-column>
        <el-table-column label="消息策略" min-width="150">
          <template #default="{ row }">
            <div>{{ (row as Channel).settings.mention_required === false ? '群聊全部消息' : '群聊需 @ 触发' }}</div>
            <div class="fa-muted">
              隔离：{{ (row as Channel).settings.session_isolation === 'per_conversation' ? '按会话' : '按用户' }}
            </div>
          </template>
        </el-table-column>
        <el-table-column label="Secret" width="170">
          <template #default="{ row }">
            <span v-if="(row as Channel).secret_configured" class="fa-mono">
              已配置{{ (row as Channel).secret_ref_id ? `（${(row as Channel).secret_ref_id}）` : '' }}
            </span>
            <span v-else class="fa-muted">未配置</span>
          </template>
        </el-table-column>
        <el-table-column label="凭证状态" width="120">
          <template #default="{ row }">
            <el-tag :type="CONNECTION_DISPLAY[connectionOf(row as Channel)].tag" size="small">
              {{ CONNECTION_DISPLAY[connectionOf(row as Channel)].label }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="更新时间" width="170">
          <template #default="{ row }">{{ formatDateTime((row as Channel).updated_at) }}</template>
        </el-table-column>
        <el-table-column label="操作" width="130" fixed="right">
          <template #default="{ row }">
            <el-button v-if="canEdit" link type="primary" @click="openEdit(row as Channel)">编辑</el-button>
            <el-button v-if="canEdit" link type="danger" @click="remove(row as Channel)">删除</el-button>
          </template>
        </el-table-column>
      </el-table>
      <el-pagination
        v-model:current-page="page"
        v-model:page-size="pageSize"
        :total="list.data.value?.total ?? 0"
        layout="total, prev, pager, next"
        style="margin-top: 12px; justify-content: flex-end"
        @current-change="list.reload"
      />
    </PageState>

    <!-- 新建 / 编辑 -->
    <el-dialog v-model="dialogVisible" :title="editing ? '编辑 Channel' : '新建 Channel'" width="680px" destroy-on-close>
      <el-alert
        type="info"
        :closable="false"
        title="保存仅更新 Channel 定义；对 Runtime 生效需在配置版本中绑定并发布（草稿不影响线上）"
        style="margin-bottom: 12px"
      />
      <el-form label-width="140px">
        <el-form-item label="名称" required :error="formErrors.name">
          <el-input v-model="form.name" maxlength="100" />
        </el-form-item>
        <el-form-item label="渠道类型">
          <el-select v-model="form.channel_type" style="width: 100%">
            <el-option label="企业微信" value="wecom" />
            <el-option label="Web" value="web" />
            <el-option label="CLI" value="cli" />
            <el-option label="其他" value="other" />
          </el-select>
        </el-form-item>
        <el-form-item label="Bot ID" required :error="formErrors.bot_id">
          <el-input v-model="form.settings.bot_id" placeholder="企微智能机器人 ID" class="fa-mono" />
        </el-form-item>
        <el-form-item label="Corp ID">
          <el-input v-model="form.settings.corp_id" placeholder="企业 ID" class="fa-mono" />
        </el-form-item>
        <el-form-item label="Bot Secret">
          <el-select v-model="form.secret_ref_id" clearable placeholder="选择 Secret 引用（只写不读回）" style="width: 100%">
            <el-option v-for="s in secrets" :key="s.id" :label="s.name" :value="s.id" />
          </el-select>
        </el-form-item>
        <el-form-item label="身份白名单" required :error="formErrors.allow_from">
          <el-input
            v-model="form.allowFromText"
            type="textarea"
            :rows="3"
            placeholder="每行一个 userid / 群 ID；为空时拒绝所有消息（fail-closed，禁止通配符 *）"
            class="fa-mono"
          />
        </el-form-item>
        <el-form-item label="群聊 @ 触发">
          <el-switch v-model="form.settings.mention_required" />
          <span class="fa-muted" style="margin-left: 8px">开启后群聊仅响应 @ 机器人的消息（WC-003）</span>
        </el-form-item>
        <el-form-item label="ACK 文案" :error="formErrors.ack_message">
          <el-input v-model="form.settings.ack_message" maxlength="200" show-word-limit />
          <div class="fa-muted">即时确认不代表任务执行成功（WC-004）</div>
        </el-form-item>
        <el-form-item label="Session 隔离">
          <el-radio-group v-model="form.settings.session_isolation">
            <el-radio value="per_user">按用户</el-radio>
            <el-radio value="per_conversation">按会话（群）</el-radio>
          </el-radio-group>
        </el-form-item>
        <el-form-item label="最大消息长度" :error="formErrors.max_message_length">
          <el-input-number v-model="form.settings.max_message_length" :min="1" :max="20000" :step="256" />
          <span class="fa-muted" style="margin-left: 8px">超长消息按企微协议限制分段（WC-005）</span>
        </el-form-item>
        <el-form-item label="发送失败重试" :error="formErrors.retry_max">
          <el-input-number v-model="form.settings.retry_max" :min="0" :max="10" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="dialogVisible = false">取消</el-button>
        <el-button @click="validateOnly">仅校验</el-button>
        <el-button type="primary" :loading="saving" @click="save">保存</el-button>
      </template>
    </el-dialog>
  </div>
</template>