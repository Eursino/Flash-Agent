<script setup lang="ts">
/** UI-10 企微 Channel：绑定 Runtime / 白名单 / ACK / 测试消息（GW-001~007，§6.4） */
import { onMounted, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { channelsApi } from '@/api/modules/channels'
import { runtimesApi } from '@/api/modules/runtimes'
import { secretsApi } from '@/api/modules/secrets'
import { ApiError } from '@/api/client'
import { useAsyncData, errorMessage } from '@/composables/useAsyncData'
import { useAuthStore } from '@/stores/auth'
import { formatDateTime, formatDurationMs } from '@/utils/format'
import { validateChannelForm } from '@/utils/validation'
import PageState from '@/components/PageState.vue'
import type { Channel, ChannelInput, Page, RuntimeInfo, SecretMeta, TestMessageResult } from '@/api/types'

const auth = useAuthStore()
const canEdit = auth.hasPermission('config:edit')
const canTest = auth.hasPermission('provider:test')

const list = useAsyncData<Page<Channel>>(
  () => channelsApi.list({ page: page.value, page_size: pageSize.value }),
  (p) => p.items.length === 0,
)
const page = ref(1)
const pageSize = ref(20)
const runtimes = ref<RuntimeInfo[]>([])
const secrets = ref<SecretMeta[]>([])

onMounted(async () => {
  await list.reload()
  try {
    runtimes.value = (await runtimesApi.list({ page_size: 200 })).items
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
const form = reactive({
  runtime_id: '',
  name: '',
  bot_id: '',
  secret_ref_id: '',
  allowFromText: '',
  ack_message: '收到，正在处理…',
  allow_empty_mention: false,
  group_policy: 'mention' as ChannelInput['settings']['group_policy'],
})

function openCreate(): void {
  editing.value = null
  Object.assign(form, {
    runtime_id: '', name: '', bot_id: '', secret_ref_id: '', allowFromText: '',
    ack_message: '收到，正在处理…', allow_empty_mention: false, group_policy: 'mention',
  })
  formErrors.value = {}
  dialogVisible.value = true
}

function openEdit(row: Channel): void {
  editing.value = row
  Object.assign(form, {
    runtime_id: row.runtime_id,
    name: row.name,
    bot_id: row.bot_id,
    secret_ref_id: row.settings.secret_ref_id ?? '',
    allowFromText: row.settings.allow_from.join('\n'),
    ack_message: row.settings.ack_message,
    allow_empty_mention: row.settings.allow_empty_mention,
    group_policy: row.settings.group_policy,
  })
  formErrors.value = {}
  dialogVisible.value = true
}

async function save(): Promise<void> {
  const input: ChannelInput = {
    runtime_id: form.runtime_id,
    name: form.name.trim(),
    bot_id: form.bot_id.trim(),
    enabled: editing.value?.enabled ?? true,
    settings: {
      secret_ref_id: form.secret_ref_id || null,
      allow_from: form.allowFromText.split('\n').map((s) => s.trim()).filter(Boolean),
      ack_message: form.ack_message,
      allow_empty_mention: form.allow_empty_mention,
      group_policy: form.group_policy,
    },
  }
  const errors = validateChannelForm(input)
  formErrors.value = errors
  if (Object.keys(errors).length > 0) return
  saving.value = true
  try {
    if (editing.value) {
      await channelsApi.update(editing.value.id, input, { ifMatch: editing.value.etag })
      ElMessage.success('Channel 已更新')
    } else {
      await channelsApi.create(input)
      ElMessage.success('Channel 已创建（开发期为 Mock 企微网关）')
    }
    dialogVisible.value = false
    await list.reload()
  } catch (e) {
    if (e instanceof ApiError && e.code === 'ETAG_MISMATCH') {
      ElMessage.error('数据已被他人修改，请刷新后重试')
      dialogVisible.value = false
      await list.reload()
    } else {
      ElMessage.error(errorMessage(e))
    }
  } finally {
    saving.value = false
  }
}

async function toggleEnabled(row: Channel): Promise<void> {
  try {
    await channelsApi.update(row.id, { enabled: !row.enabled }, { ifMatch: row.etag })
    ElMessage.success(row.enabled ? '已停用' : '已启用')
    await list.reload()
  } catch (e) {
    ElMessage.error(errorMessage(e))
  }
}

async function remove(row: Channel): Promise<void> {
  try {
    await ElMessageBox.confirm(`确认删除 Channel「${row.name}」？`, '删除 Channel', {
      type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消',
    })
  } catch {
    return
  }
  try {
    await channelsApi.remove(row.id)
    ElMessage.success('已删除')
    await list.reload()
  } catch (e) {
    ElMessage.error(errorMessage(e))
  }
}

// --- 测试消息 ----------------------------------------------------------------
const testVisible = ref(false)
const testTarget = ref<Channel | null>(null)
const testText = ref('你好，这是一条控制台测试消息')
const testSending = ref(false)
const testResult = ref<TestMessageResult | null>(null)
const testError = ref<string | null>(null)

function openTest(row: Channel): void {
  testTarget.value = row
  testResult.value = null
  testError.value = null
  testVisible.value = true
}

async function sendTest(): Promise<void> {
  if (!testTarget.value) return
  if (!testText.value.trim()) {
    testError.value = '请输入测试消息内容'
    return
  }
  testSending.value = true
  testError.value = null
  try {
    testResult.value = await channelsApi.sendTestMessage(testTarget.value.id, { text: testText.value.trim() })
  } catch (e) {
    testError.value = errorMessage(e)
  } finally {
    testSending.value = false
  }
}
</script>

<template>
  <div class="fa-page">
    <div class="fa-page-header">
      <div>
        <h2 class="fa-page-title">企微 Channel</h2>
        <p class="fa-page-desc">
          企业微信智能机器人接入：身份白名单（fail-closed）、群策略、ACK 文案；Bot Secret 只写不读回（GW / SEC-004）
        </p>
      </div>
      <el-button v-if="canEdit" type="primary" @click="openCreate">新建 Channel</el-button>
    </div>

    <PageState
      :loading="list.loading.value"
      :error="list.error.value"
      :error-code="list.errorCode.value"
      :empty="list.isEmpty.value"
      empty-text="暂无 Channel"
      @retry="list.reload"
    >
      <el-table :data="list.data.value?.items ?? []" stripe>
        <el-table-column prop="name" label="名称" min-width="130" />
        <el-table-column prop="runtime_name" label="Runtime" min-width="140" />
        <el-table-column prop="bot_id" label="Bot ID" min-width="140">
          <template #default="{ row }"><span class="fa-mono">{{ row.bot_id }}</span></template>
        </el-table-column>
        <el-table-column label="白名单" width="100">
          <template #default="{ row }">
            <el-tooltip :content="row.settings.allow_from.join(', ') || '空（拒绝所有）'" placement="top">
              <span>{{ row.settings.allow_from.length }} 个身份</span>
            </el-tooltip>
          </template>
        </el-table-column>
        <el-table-column label="群策略" width="110">
          <template #default="{ row }">
            {{ row.settings.group_policy === 'mention' ? '仅 @ 触发' : row.settings.group_policy === 'all' ? '全部消息' : '禁用群聊' }}
          </template>
        </el-table-column>
        <el-table-column label="Secret" width="120">
          <template #default="{ row }">
            <span class="fa-muted">{{ row.settings.secret_ref_id ? '已配置（掩码）' : '未配置' }}</span>
          </template>
        </el-table-column>
        <el-table-column label="状态" width="90">
          <template #default="{ row }">
            <el-tag :type="row.enabled ? 'success' : 'info'" size="small">{{ row.enabled ? '启用' : '停用' }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column label="更新时间" width="170">
          <template #default="{ row }">{{ formatDateTime(row.updated_at) }}</template>
        </el-table-column>
        <el-table-column label="操作" width="240" fixed="right">
          <template #default="{ row }">
            <el-button v-if="canTest" link type="primary" @click="openTest((row as Channel))">测试消息</el-button>
            <el-button v-if="canEdit" link type="primary" @click="openEdit((row as Channel))">编辑</el-button>
            <el-button v-if="canEdit" link :type="row.enabled ? 'warning' : 'success'" @click="toggleEnabled((row as Channel))">
              {{ row.enabled ? '停用' : '启用' }}
            </el-button>
            <el-button v-if="canEdit" link type="danger" @click="remove((row as Channel))">删除</el-button>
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
    <el-dialog v-model="dialogVisible" :title="editing ? '编辑 Channel' : '新建 Channel'" width="640px" destroy-on-close>
      <el-form label-width="140px">
        <el-form-item label="绑定 Runtime" required :error="formErrors.runtime_id">
          <el-select v-model="form.runtime_id" filterable style="width: 100%" :disabled="!!editing">
            <el-option v-for="r in runtimes" :key="r.id" :label="r.name" :value="r.id" />
          </el-select>
        </el-form-item>
        <el-form-item label="名称" required :error="formErrors.name">
          <el-input v-model="form.name" maxlength="100" />
        </el-form-item>
        <el-form-item label="Bot ID" required :error="formErrors.bot_id">
          <el-input v-model="form.bot_id" placeholder="企微智能机器人 ID" class="fa-mono" />
        </el-form-item>
        <el-form-item label="Bot Secret">
          <el-select v-model="form.secret_ref_id" clearable placeholder="选择 Secret 引用（只写不读回）" style="width: 100%">
            <el-option v-for="s in secrets" :key="s.id" :label="s.name" :value="s.id" />
          </el-select>
        </el-form-item>
        <el-form-item label="身份白名单" :error="formErrors['settings.allow_from']">
          <el-input
            v-model="form.allowFromText"
            type="textarea"
            :rows="3"
            placeholder="每行一个 userid / 邮箱；为空时拒绝所有消息（fail-closed）"
            class="fa-mono"
          />
        </el-form-item>
        <el-form-item label="ACK 文案" :error="formErrors['settings.ack_message']">
          <el-input v-model="form.ack_message" maxlength="200" show-word-limit />
        </el-form-item>
        <el-form-item label="群聊策略">
          <el-radio-group v-model="form.group_policy">
            <el-radio value="mention">仅 @ 触发</el-radio>
            <el-radio value="all">全部消息</el-radio>
            <el-radio value="disabled">禁用群聊</el-radio>
          </el-radio-group>
        </el-form-item>
        <el-form-item label="允许空 @">
          <el-switch v-model="form.allow_empty_mention" />
          <span class="fa-muted" style="margin-left: 8px">允许仅 @ 机器人不带文本的消息</span>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="dialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="saving" @click="save">保存</el-button>
      </template>
    </el-dialog>

    <!-- 测试消息 -->
    <el-dialog v-model="testVisible" :title="`测试消息：${testTarget?.name ?? ''}`" width="520px">
      <el-alert type="info" :closable="false" title="开发期通过 Mock 企微网关发送，不会触达真实企业微信" style="margin-bottom: 12px" />
      <el-input v-model="testText" type="textarea" :rows="3" placeholder="测试消息内容" />
      <div v-if="testSending" v-loading="true" style="min-height: 60px; margin-top: 12px" />
      <template v-else>
        <el-alert v-if="testError" type="error" :title="testError" :closable="false" style="margin-top: 12px" />
        <el-alert
          v-if="testResult"
          :type="testResult.accepted ? 'success' : 'error'"
          :title="testResult.accepted ? '网关已接受' : '网关拒绝'"
          :description="`${testResult.message}（延迟 ${formatDurationMs(testResult.latency_ms)}）`"
          :closable="false"
          style="margin-top: 12px"
        />
      </template>
      <template #footer>
        <el-button @click="testVisible = false">关闭</el-button>
        <el-button type="primary" :loading="testSending" @click="sendTest">发送</el-button>
      </template>
    </el-dialog>
  </div>
</template>