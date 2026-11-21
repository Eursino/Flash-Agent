<script setup lang="ts">
/**
 * 企微 Channel 管理（§6.4、UI-10；DEF-009 契约对齐）。
 * settings 逐键对齐后端权威契约（src/utils/channelContract.ts ≡ OpenAPI
 * x-channel-settings-contract）：wecom 长连接身份 bot_id + secret_env +
 * allowed_users/allowed_groups 白名单 + require_mention/max_segment_chars 等。
 * 旧键 allow_from/mention_required/session_isolation/max_message_length/
 * retry_max/corp_id 后端不认（400 INVALID_CHANNEL_SETTING），已全部移除。
 * 白名单语义以后端为准：空 = 不限制（非 fail-closed）。
 * 连接状态由 secret_configured 推导（B-09：后端无 connection_status 字段）。
 */
import { onMounted, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { channelsApi } from '@/api/modules/channels'
import { secretsApi } from '@/api/modules/secrets'
import type { Channel, ChannelSettings, SecretMeta } from '@/api/types'
import { num, str, strArr, validateChannelForm } from '@/utils/validation'
import {
  CHANNEL_SETTINGS_CONTRACT,
  CHANNEL_TYPES,
  channelDefaults,
  type ChannelType,
} from '@/utils/channelContract'

const loading = ref(false)
const rows = ref<Channel[]>([])
const total = ref(0)
const query = reactive({ page: 1, page_size: 20, keyword: '' })
const secrets = ref<SecretMeta[]>([])

const dialogVisible = ref(false)
const editingId = ref<string | null>(null)
const submitting = ref(false)
const formErrors = ref<Record<string, string>>({})
const form = reactive({
  name: '',
  channel_type: 'wecom' as ChannelType,
  secret_ref_id: '',
  settings: channelDefaults('wecom') as ChannelSettings,
  allowedUsersText: '',
  allowedGroupsText: '',
})

/** 当前通道类型是否含某设置键（模板按契约渲染字段） */
function hasKey(key: string): boolean {
  return key in CHANNEL_SETTINGS_CONTRACT[form.channel_type]
}

async function load(): Promise<void> {
  loading.value = true
  try {
    const page = await channelsApi.list({
      page: query.page,
      page_size: query.page_size,
      keyword: query.keyword || undefined,
    })
    rows.value = page.items
    total.value = page.total
  } catch {
    /* 拦截器已提示 */
  } finally {
    loading.value = false
  }
}

async function loadSecrets(): Promise<void> {
  try {
    secrets.value = await secretsApi.listAll()
  } catch {
    /* 拦截器已提示 */
  }
}

onMounted(() => {
  void load()
  void loadSecrets()
})

function parseList(text: string): string[] {
  return text.split('\n').map((s) => s.trim()).filter(Boolean)
}

/** 仅提交当前类型的合法键（后端只存显式值），白名单从文本域解析；deprecated 键不再采集 */
function buildSettings(): ChannelSettings {
  const specs = CHANNEL_SETTINGS_CONTRACT[form.channel_type]
  const out: ChannelSettings = {}
  for (const [key, spec] of Object.entries(specs)) {
    if (spec.deprecated) continue
    if (key === 'allowed_users') out[key] = parseList(form.allowedUsersText)
    else if (key === 'allowed_groups') out[key] = parseList(form.allowedGroupsText)
    else out[key] = form.settings[key]
  }
  return out
}

/** 切换类型：重建为该类型契约默认值，保留共有键的已填值 */
function onTypeChange(t: ChannelType): void {
  const prev = form.settings
  const next = channelDefaults(t)
  for (const k of ['allowed_users', 'require_mention', 'ack_message', 'max_segment_chars']) {
    if (k in next && prev[k] !== undefined) next[k] = prev[k]
  }
  form.settings = next as ChannelSettings
  form.allowedUsersText = strArr(next.allowed_users).join('\n')
  form.allowedGroupsText = strArr(next.allowed_groups).join('\n')
  formErrors.value = {}
}

function openCreate(): void {
  editingId.value = null
  form.name = ''
  form.channel_type = 'wecom'
  form.secret_ref_id = ''
  form.settings = channelDefaults('wecom') as ChannelSettings
  form.allowedUsersText = ''
  form.allowedGroupsText = ''
  formErrors.value = {}
  dialogVisible.value = true
}

function openEdit(row: Channel): void {
  editingId.value = row.id
  form.name = row.name
  const t: ChannelType = CHANNEL_TYPES.includes(row.channel_type as ChannelType)
    ? (row.channel_type as ChannelType)
    : 'other'
  form.channel_type = t
  form.secret_ref_id = row.secret_ref_id ?? ''
  // 契约键回填（默认值兜底）；历史遗留未知键剔除，避免编辑提交触发 400
  const specs = CHANNEL_SETTINGS_CONTRACT[t]
  const merged = { ...channelDefaults(t), ...row.settings }
  form.settings = Object.fromEntries(
    Object.entries(merged).filter(([k]) => k in specs),
  ) as ChannelSettings
  form.allowedUsersText = strArr(form.settings.allowed_users).join('\n')
  form.allowedGroupsText = strArr(form.settings.allowed_groups).join('\n')
  formErrors.value = {}
  dialogVisible.value = true
}

async function submit(): Promise<void> {
  const settings = buildSettings()
  formErrors.value = validateChannelForm(form.name, settings, form.channel_type)
  if (Object.keys(formErrors.value).length > 0) return
  submitting.value = true
  try {
    const payload = {
      name: form.name.trim(),
      channel_type: form.channel_type,
      settings,
      secret_ref_id: form.secret_ref_id || null,
    }
    if (editingId.value) {
      await channelsApi.update(editingId.value, payload)
      ElMessage.success('Channel 已更新')
    } else {
      await channelsApi.create(payload)
      ElMessage.success('Channel 已创建')
    }
    dialogVisible.value = false
    await load()
  } catch {
    /* 拦截器已提示 */
  } finally {
    submitting.value = false
  }
}

async function remove(row: Channel): Promise<void> {
  try {
    await ElMessageBox.confirm(
      `确认删除 Channel「${row.name}」？删除后该通道停止收发，历史会话不受影响。`,
      '删除 Channel',
      { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  try {
    await channelsApi.remove(row.id)
    ElMessage.success('已删除')
    await load()
  } catch {
    /* 拦截器已提示 */
  }
}

function channelTypeTag(t: string): 'primary' | 'success' | 'warning' | 'info' {
  if (t === 'wecom') return 'primary'
  if (t === 'web') return 'success'
  if (t === 'cli') return 'warning'
  return 'info'
}

/** 白名单展示（用户 + 群；空 = 不限制，后端契约语义） */
function whitelistOf(row: Channel): { users: string[]; groups: string[] } {
  return {
    users: strArr(row.settings.allowed_users),
    groups: strArr(row.settings.allowed_groups),
  }
}

function formatTime(iso: string): string {
  const d = new Date(iso)
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleString('zh-CN', { hour12: false })
}
</script>

<template>
  <div>
    <div class="fa-page-head">
      <div>
        <div class="fa-page-title">企微 Channel</div>
        <div class="fa-page-desc">
          长连接身份（Bot ID + SecretRef）+ 用户/群白名单 + 消息策略；设置键与后端
          settings-schema 契约逐键对齐（DEF-009）。白名单留空 = 不限制（后端语义）。
        </div>
      </div>
      <el-button type="primary" @click="openCreate">
        <el-icon style="margin-right: 4px"><Plus /></el-icon>新建 Channel
      </el-button>
    </div>

    <div class="fa-card">
      <div class="fa-toolbar">
        <el-input
          v-model="query.keyword"
          placeholder="按名称搜索"
          clearable
          style="width: 240px"
          @keyup.enter="query.page = 1; void load()"
          @clear="query.page = 1; void load()"
        />
        <el-button @click="query.page = 1; void load()">查询</el-button>
      </div>

      <el-table v-loading="loading" :data="rows" stripe>
        <el-table-column prop="name" label="名称" min-width="140" show-overflow-tooltip />
        <el-table-column label="类型" width="90">
          <template #default="{ row }">
            <el-tag size="small" :type="channelTypeTag((row as Channel).channel_type)">
              {{ (row as Channel).channel_type }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="Bot ID" min-width="150" show-overflow-tooltip>
          <template #default="{ row }">
            <span class="fa-mono">{{ str((row as Channel).settings.bot_id) || '—' }}</span>
          </template>
        </el-table-column>
        <el-table-column label="白名单" width="120">
          <template #default="{ row }">
            <el-tooltip
              :content="`用户：${whitelistOf(row as Channel).users.join(', ') || '不限制'}；群：${whitelistOf(row as Channel).groups.join(', ') || '不限制'}`"
              placement="top"
            >
              <span>
                {{ whitelistOf(row as Channel).users.length + whitelistOf(row as Channel).groups.length }} 个身份
              </span>
            </el-tooltip>
          </template>
        </el-table-column>
        <el-table-column label="消息策略" min-width="160">
          <template #default="{ row }">
            <template v-if="'require_mention' in (row as Channel).settings">
              <div>{{ (row as Channel).settings.require_mention === false ? '群聊全部消息' : '群聊需 @ 触发' }}</div>
            </template>
            <div v-if="(row as Channel).channel_type === 'wecom'" class="fa-muted">
              {{ (row as Channel).settings.write_approval_required === false ? '写操作免审批' : '写操作需审批' }}
            </div>
            <div v-if="(row as Channel).channel_type === 'cli'" class="fa-muted">
              分段 ≤ {{ num((row as Channel).settings.max_segment_chars) || 1200 }} 字
            </div>
          </template>
        </el-table-column>
        <el-table-column label="连接状态" width="110">
          <template #default="{ row }">
            <!-- B-09：契约无 connection_status，由 secret_configured 推导 -->
            <el-tag size="small" :type="(row as Channel).secret_configured ? 'success' : 'info'" effect="plain">
              {{ (row as Channel).secret_configured ? '已配置密钥' : '未配置密钥' }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="更新时间" width="160">
          <template #default="{ row }">{{ formatTime((row as Channel).updated_at) }}</template>
        </el-table-column>
        <el-table-column label="操作" width="130" fixed="right">
          <template #default="{ row }">
            <el-button link type="primary" @click="openEdit(row as Channel)">编辑</el-button>
            <el-button link type="danger" @click="remove(row as Channel)">删除</el-button>
          </template>
        </el-table-column>
        <template #empty>
          <el-empty description="暂无 Channel，点击右上角新建" :image-size="80" />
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

    <el-dialog
      v-model="dialogVisible"
      :title="editingId ? '编辑 Channel' : '新建 Channel'"
      width="680px"
      destroy-on-close
    >
      <el-form label-width="130px">
        <el-form-item label="名称" required :error="formErrors.name">
          <el-input v-model="form.name" placeholder="如 wecom-finance" maxlength="128" />
        </el-form-item>
        <el-form-item label="类型" required>
          <el-select v-model="form.channel_type" style="width: 200px" @change="onTypeChange">
            <el-option label="企业微信（wecom）" value="wecom" />
            <el-option label="Web（web）" value="web" />
            <el-option label="CLI（cli）" value="cli" />
            <el-option label="其他（other）" value="other" />
          </el-select>
        </el-form-item>
        <el-form-item label="Bot Secret 引用" :error="formErrors.secret_ref_id">
          <el-select v-model="form.secret_ref_id" clearable placeholder="选择密钥（可留空）" style="width: 100%">
            <el-option v-for="s in secrets" :key="s.id" :label="s.name" :value="s.id" />
          </el-select>
          <div class="fa-muted">密钥只经 SecretRef 引用，页面不接触明文（SEC-004）。</div>
        </el-form-item>

        <!-- wecom：长连接身份与端点（契约键 bot_id/secret_env/long_connection_url/outbound_url） -->
        <template v-if="form.channel_type === 'wecom'">
          <el-form-item label="Bot ID" required :error="formErrors.bot_id">
            <el-input v-model="form.settings.bot_id" placeholder="企微智能机器人 Bot ID" maxlength="128" class="fa-mono" />
          </el-form-item>
          <el-form-item label="密钥环境变量" :error="formErrors.secret_env">
            <el-input v-model="form.settings.secret_env" placeholder="FA_WECOM_BOT_SECRET" maxlength="64" class="fa-mono" />
            <div class="fa-muted">Runtime 侧读取 Bot Secret 的环境变量名（仅引用，不存明文）。</div>
          </el-form-item>
          <el-form-item label="长连接地址" :error="formErrors.long_connection_url">
            <el-input v-model="form.settings.long_connection_url" placeholder="ws://mock-wecom:8091/ws（留空=不做长连接，仅出站）" maxlength="500" class="fa-mono" />
          </el-form-item>
          <el-form-item label="出站地址" :error="formErrors.outbound_url">
            <el-input v-model="form.settings.outbound_url" placeholder="http(s)://…（留空走长连接内出站）" maxlength="500" class="fa-mono" />
          </el-form-item>
        </template>

        <!-- 白名单（wecom/web/other；cli 无此键） -->
        <template v-if="hasKey('allowed_users')">
          <el-form-item label="用户白名单" :error="formErrors.allowed_users">
            <el-input
              v-model="form.allowedUsersText"
              type="textarea"
              :rows="3"
              placeholder="每行一个用户 ID，如 zhang.san"
            />
            <div class="fa-muted">
              每行一个 ID（≤128 字符，最多 500 项）；留空 = 不限制用户（后端契约语义），生产建议显式配置。
            </div>
          </el-form-item>
          <el-form-item v-if="hasKey('allowed_groups')" label="群白名单" :error="formErrors.allowed_groups">
            <el-input
              v-model="form.allowedGroupsText"
              type="textarea"
              :rows="3"
              placeholder="每行一个群 ID，如 finance-group-01"
            />
            <div class="fa-muted">留空 = 不限制群（后端契约语义）。</div>
          </el-form-item>
        </template>

        <!-- 消息策略 -->
        <el-form-item v-if="hasKey('require_mention')" label="群聊 @ 要求">
          <el-switch v-model="form.settings.require_mention" />
          <span class="fa-muted" style="margin-left: 10px">
            {{ form.settings.require_mention ? '群聊必须 @机器人 才响应' : '群聊全部消息均响应' }}
          </span>
        </el-form-item>
        <el-form-item v-if="hasKey('write_approval_required')" label="写操作审批">
          <el-switch v-model="form.settings.write_approval_required" />
          <span class="fa-muted" style="margin-left: 10px">
            {{ form.settings.write_approval_required ? '写操作必须人工审批' : '写操作免审批（谨慎）' }}
          </span>
        </el-form-item>
        <el-form-item label="确认消息" :error="formErrors.ack_message">
          <el-input v-model="form.settings.ack_message" placeholder="收到，正在处理…（留空不回复确认）" maxlength="200" show-word-limit />
        </el-form-item>
        <el-form-item label="单段最大字符" :error="formErrors.max_segment_chars">
          <el-input-number v-model="form.settings.max_segment_chars" :min="100" :max="4096" :step="100" />
          <span class="fa-muted" style="margin-left: 10px">出站消息分段上限（100~4096）</span>
        </el-form-item>

        <!-- wecom：长连接运行参数 -->
        <template v-if="form.channel_type === 'wecom'">
          <el-form-item label="心跳间隔（秒）" :error="formErrors.heartbeat_seconds">
            <el-input-number v-model="form.settings.heartbeat_seconds" :min="5" :max="120" :step="1" />
          </el-form-item>
          <el-form-item label="重连退避上限（秒）" :error="formErrors.reconnect_max_seconds">
            <el-input-number v-model="form.settings.reconnect_max_seconds" :min="1" :max="30" :step="1" />
            <span class="fa-muted" style="margin-left: 10px">硬上限 30（DEF-008 契约定稿）</span>
          </el-form-item>
          <el-form-item label="去重窗口（秒）" :error="formErrors.dedupe_ttl_seconds">
            <el-input-number v-model="form.settings.dedupe_ttl_seconds" :min="30" :max="86400" :step="30" />
          </el-form-item>
        </template>

        <el-form-item v-if="formErrors.settings" label="设置">
          <el-alert type="error" :closable="false" :title="formErrors.settings" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="dialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="submitting" @click="submit">保存</el-button>
      </template>
    </el-dialog>
  </div>
</template>