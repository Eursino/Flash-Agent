<script setup lang="ts">
/**
 * 企微 Channel 管理（§6.4、UI-10；DEF-009 契约对齐 + MAJOR-02/03 归属/上限）。
 * settings 逐键对齐后端权威契约（src/utils/channelContract.ts ≡ OpenAPI
 * x-channel-settings-contract）：wecom 长连接身份 bot_id + secret_env +
 * allowed_users/allowed_groups 白名单 + require_mention/max_segment_chars 等。
 * 旧键 allow_from/mention_required/session_isolation/max_message_length/
 * retry_max/corp_id 后端不认（400 INVALID_CHANNEL_SETTING），已全部移除。
 * 白名单语义以后端契约为准（v1.1.1 D9 人类裁决 2026-11-27，覆盖 AUD-004/§6.4）：
 * allowed_users 留空=允许所有人；添加用户=仅白名单内用户可访问；
 * allowed_groups 空 = 不限制群（M-1）。
 * 创建表单消费 creation_defaults 创建期默认层（B-1）：企微长连接地址预填官方网关
 * wss://openws.work.weixin.qq.com（可编辑）；运行期默认层 channelDefaults 仅用于编辑回填。
 * 连接状态由 secret_configured 推导（B-09：后端无 connection_status 字段）。
 * 列表查询仅 page/page_size（后端 GET /channels 无 keyword 参数，勿私加）。
 *
 * MAJOR-02：创建/编辑需选择归属 Runtime（runtime_id nullable ≤64）——
 * 0 个 Runtime 留空合法；恰好 1 个可自动归属；多个必须显式选择（后端 400
 * CHANNEL_RUNTIME_REQUIRED）。MAJOR-03：通道总数上限 16，达到上限前端提示
 * 并禁用新建；服务端 400 CHANNEL_LIMIT_EXCEEDED / 409 CHANNEL_BOT_CONFLICT
 * 等错误码在保存失败时明示（降级处理，不静默）。
 */
import { computed, onMounted, reactive, ref } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import { channelsApi } from '@/api/modules/channels'
import { secretsApi } from '@/api/modules/secrets'
import { runtimesApi } from '@/api/modules/runtimes'
import { ApiError } from '@/api/client'
import type { Channel, ChannelInput, ChannelSettings, RuntimeInfo, SecretMeta, WecomConnectionState } from '@/api/types'
import { num, str, strArr, validateChannelForm } from '@/utils/validation'
import {
  WECOM_OFFLINE_DETAIL,
  cardAttentionInfo,
  connectionStatusLabel,
} from '@/utils/wecomConnection'
import {
  CHANNEL_SETTINGS_CONTRACT,
  CHANNEL_TYPES,
  channelCreationDefaults,
  channelDefaults,
  MAX_CHANNELS,
  type ChannelType,
} from '@/utils/channelContract'
import {
  TEXT_ONLY_IMAGE_NOTE,
  TEXT_ONLY_IMAGE_WARNING,
  visionModeLabel,
  visionRouteFromBody,
  visionRouteSummary,
  type VisionRoute,
} from '@/utils/visionContract'

const loading = ref(false)
const rows = ref<Channel[]>([])
const total = ref(0)
const query = reactive({ page: 1, page_size: 20 })
const secrets = ref<SecretMeta[]>([])
/** R1 MINOR-1：密钥库是否加载成功 —— 仅加载成功才做提交前存在性校验（失败不阻塞保存，写入侧兜底） */
const secretsLoaded = ref(false)
const runtimes = ref<RuntimeInfo[]>([])

/** MAJOR-03：总数达到上限 → 提示 + 禁用新建（服务端仍会 400 兜底） */
const limitReached = computed(() => total.value >= MAX_CHANNELS)

const dialogVisible = ref(false)
const editingId = ref<string | null>(null)
const submitting = ref(false)
const formErrors = ref<Record<string, string>>({})
const form = reactive({
  name: '',
  channel_type: 'wecom' as ChannelType,
  secret_ref_id: '',
  /** 归属 Runtime（'' = 省略 runtime_id，走后端自动归属规则） */
  runtime_id: '',
})
/** 编辑态原归属：PATCH 仅在归属变化时提交 runtime_id（未变化不触发后端重解析） */
const originalRuntimeId = ref<string | null>(null)
// settings 独立 ref（含索引签名的契约 dict）：模板 v-model 直接 settings.<key>
const settings = ref<ChannelSettings>(channelCreationDefaults('wecom') as ChannelSettings)
// 白名单文本域独立 ref（vue-tsc 3.3.14：reactive 属性 + textarea + v-if 组合会误报 .value）
const allowedUsersText = ref('')
const allowedGroupsText = ref('')

/** 当前通道类型是否含某设置键（模板按契约渲染字段） */
function hasKey(key: string): boolean {
  return key in CHANNEL_SETTINGS_CONTRACT[form.channel_type]
}

/** 归属展示：id → Runtime 名称；null → 未归属（历史形态） */
function runtimeLabel(id: string | null | undefined): string {
  if (!id) return '未归属'
  return runtimes.value.find((r) => r.id === id)?.name ?? id
}

/** 自动归属选项文案（随后端 0/1/多 Runtime 规则变化） */
const autoRuntimeLabel = computed(() => {
  if (runtimes.value.length === 0) return '自动（当前无 Runtime，归属留空）'
  if (runtimes.value.length === 1) return `自动（归属 ${runtimes.value[0].name}）`
  return '自动（多 Runtime 时不可用，须显式选择）'
})

/** 归属提示文案（镜像后端 _resolve_channel_runtime_scope 语义） */
const runtimeHint = computed(() => {
  if (runtimes.value.length === 0) {
    return '当前没有已注册 Runtime：归属留空合法（历史形态），登记 Runtime 后可再指定。'
  }
  if (runtimes.value.length === 1) {
    return `恰好 1 个 Runtime：留空将自动归属到「${runtimes.value[0].name}」。`
  }
  return '存在多个 Runtime：必须显式选择归属（同一 bot_id 只允许一个 Runtime 建连，后端 400 CHANNEL_RUNTIME_REQUIRED）。'
})

async function load(): Promise<void> {
  loading.value = true
  try {
    const page = await channelsApi.list({ page: query.page, page_size: query.page_size })
    rows.value = page.items
    total.value = page.total
    void loadConnections()
  } catch (e) {
    ElMessage.error(e instanceof ApiError ? `[${e.code}] ${e.message}` : 'Channel 列表加载失败')
  } finally {
    loading.value = false
  }
}

/**
 * v1.3.1 F3 P1（t_25c04358）：企微长连接运行态（GET /channels/{id}/status）。
 * B-09 更新：ChannelOut 仍无 connection_status，但 v1.3.1 起 wecom 通道可经
 * /status 端点取 manager._describe 快照（connected/card_attention…）；
 * 非 wecom 通道无此端点语义，保持 secret_configured 推导。
 * 端点失败（503 Runtime 离线等）→ 该通道状态「未知」，不臆造在线/离线。
 */
const connectionStates = ref<Record<string, WecomConnectionState | null>>({})
const connectionErrors = ref<Record<string, string>>({})
const connectionsLoading = ref(false)
async function loadConnections(): Promise<void> {
  const wecomRows = rows.value.filter((r) => r.channel_type === 'wecom')
  if (!wecomRows.length) {
    connectionStates.value = {}
    connectionErrors.value = {}
    return
  }
  connectionsLoading.value = true
  const states: Record<string, WecomConnectionState | null> = {}
  const errors: Record<string, string> = {}
  await Promise.all(wecomRows.map(async (r) => {
    try {
      const res = await channelsApi.status(r.id)
      states[r.id] = (res.channel ?? null) as WecomConnectionState | null
    } catch (e) {
      states[r.id] = null
      errors[r.id] = e instanceof ApiError ? `[${e.code}] ${e.message}` : '通道运行态加载失败'
    }
  }))
  connectionStates.value = states
  connectionErrors.value = errors
  connectionsLoading.value = false
}
/** 离线/被踢的企微通道（取证约束4：卡片点击不补投，页面级醒目标识） */
const offlineWecomChannels = computed(() =>
  rows.value.filter((r) =>
    r.channel_type === 'wecom' && cardAttentionInfo(connectionStates.value[r.id] ?? null)?.alert))
function connTagType(id: string): 'success' | 'danger' | 'warning' | 'info' {
  const s = connectionStates.value[id]
  if (!s) return 'info'
  const att = cardAttentionInfo(s)
  if (att?.alert) return 'danger'
  if (s.connected) return 'success'
  return 'warning'
}

async function loadSecrets(): Promise<void> {
  try {
    secrets.value = await secretsApi.listAll()
    secretsLoaded.value = true
  } catch {
    /* 密钥列表失败不阻塞通道管理；表单内下拉为空仍可不绑定 */
  }
}

async function loadRuntimes(): Promise<void> {
  try {
    runtimes.value = await runtimesApi.listAll()
  } catch {
    /* Runtime 列表失败不阻塞；归属校验由后端兜底（400/404 明示） */
    return
  }
  // t_70312917：逐 Runtime 取生效配置推导视觉路由（与运行期 resolve_vision_route 同源）。
  // 获取失败如实标「未知」（fail-closed，不假装支持图片）。
  const entries = await Promise.all(
    runtimes.value.map(async (r) => {
      try {
        const eff = await runtimesApi.effectiveConfig(r.id)
        return [r.id, { route: visionRouteFromBody(eff.body), error: '' }] as const
      } catch (e) {
        const msg = e instanceof ApiError ? `[${e.code}] ${e.message}` : '生效配置获取失败'
        return [r.id, { route: null, error: msg }] as const
      }
    }),
  )
  visionByRuntime.value = Object.fromEntries(entries)
}

// --- t_70312917：通道侧视觉能力如实展示 -------------------------------------
/** runtime_id → 生效配置视觉路由（null route + error = 获取失败，如实「未知」） */
const visionByRuntime = ref<Record<string, { route: VisionRoute | null; error: string }>>({})

interface VisionDisplay {
  state: 'no-runtime' | 'unknown' | 'error' | 'disabled' | 'enabled'
  route: VisionRoute | null
  error: string
  runtimeName: string
}

/** 显式归属优先；留空时镜像后端自动归属规则（恰好 1 个 Runtime → 自动归属它） */
function effectiveRuntimeId(explicit: string | null | undefined): string | null {
  if (explicit) return explicit
  if (runtimes.value.length === 1) return runtimes.value[0].id
  return null
}

function visionDisplay(explicit: string | null | undefined): VisionDisplay {
  const rid = effectiveRuntimeId(explicit)
  if (!rid) {
    return {
      state: runtimes.value.length === 0 ? 'no-runtime' : 'unknown',
      route: null, error: '', runtimeName: '',
    }
  }
  const runtimeName = runtimes.value.find((r) => r.id === rid)?.name ?? rid
  const entry = visionByRuntime.value[rid]
  if (!entry) return { state: 'unknown', route: null, error: '', runtimeName }
  if (entry.error || !entry.route) return { state: 'unknown', route: null, error: entry.error, runtimeName }
  if (entry.route.error) return { state: 'error', route: entry.route, error: entry.route.error, runtimeName }
  return { state: entry.route.enabled ? 'enabled' : 'disabled', route: entry.route, error: '', runtimeName }
}

/** 对话框内当前归属（含自动规则）的视觉能力提示 */
const formVision = computed(() => visionDisplay(form.runtime_id || null))

onMounted(() => {
  void load()
  void loadSecrets()
  void loadRuntimes()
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
    if (key === 'allowed_users') out[key] = parseList(allowedUsersText.value)
    else if (key === 'allowed_groups') out[key] = parseList(allowedGroupsText.value)
    else out[key] = settings.value[key]
  }
  return out
}

/** 切换类型：重建为该类型创建期默认值（creation_defaults，B-1），保留共有键的已填值 */
function onTypeChange(t: ChannelType): void {
  const prev = settings.value
  const next = channelCreationDefaults(t)
  for (const k of ['allowed_users', 'require_mention', 'ack_message', 'max_segment_chars']) {
    if (k in next && prev[k] !== undefined) next[k] = prev[k]
  }
  settings.value = next as ChannelSettings
  allowedUsersText.value = strArr(next.allowed_users).join('\n')
  allowedGroupsText.value = strArr(next.allowed_groups).join('\n')
  formErrors.value = {}
}

function openCreate(): void {
  editingId.value = null
  form.name = ''
  form.channel_type = 'wecom'
  form.secret_ref_id = ''
  form.runtime_id = ''
  originalRuntimeId.value = null
  // B-1：新建消费创建期默认层（creation_defaults）——企微长连接地址预填官方网关，可编辑
  settings.value = channelCreationDefaults('wecom') as ChannelSettings
  allowedUsersText.value = ''
  allowedGroupsText.value = ''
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
  form.runtime_id = row.runtime_id ?? ''
  originalRuntimeId.value = row.runtime_id ?? null
  // 契约键回填（默认值兜底）；历史遗留未知键剔除，避免编辑提交触发 400
  const specs = CHANNEL_SETTINGS_CONTRACT[t]
  const merged = { ...channelDefaults(t), ...row.settings }
  settings.value = Object.fromEntries(
    Object.entries(merged).filter(([k]) => k in specs),
  ) as ChannelSettings
  allowedUsersText.value = strArr(settings.value.allowed_users).join('\n')
  allowedGroupsText.value = strArr(settings.value.allowed_groups).join('\n')
  formErrors.value = {}
  dialogVisible.value = true
}

async function submit(): Promise<void> {
  const payloadSettings = buildSettings()
  // MAJOR-02：归属仅在创建或归属变化时校验/提交——编辑未触碰归属时省略
  // runtime_id，后端保持原值（显式 null 会重新触发自动归属解析，多 Runtime 下 400）
  const selectedRuntime = form.runtime_id || null
  const runtimeChanged = !editingId.value || selectedRuntime !== originalRuntimeId.value
  formErrors.value = validateChannelForm(
    form.name,
    payloadSettings,
    form.channel_type,
    runtimeChanged ? { runtimeId: selectedRuntime, runtimes: runtimes.value } : undefined,
    // R1 MINOR-1：密钥库加载成功时做 bot_secret_ref 提交前存在性校验（名称或 id）
    secretsLoaded.value ? secrets.value : undefined,
  )
  if (Object.keys(formErrors.value).length > 0) return
  submitting.value = true
  try {
    if (editingId.value) {
      const payload: Partial<ChannelInput> = {
        name: form.name.trim(),
        channel_type: form.channel_type,
        settings: payloadSettings,
        secret_ref_id: form.secret_ref_id || null,
      }
      if (runtimeChanged) payload.runtime_id = selectedRuntime
      await channelsApi.update(editingId.value, payload)
      ElMessage.success('Channel 已更新')
    } else {
      await channelsApi.create({
        name: form.name.trim(),
        channel_type: form.channel_type,
        settings: payloadSettings,
        secret_ref_id: form.secret_ref_id || null,
        runtime_id: selectedRuntime,
      })
      ElMessage.success('Channel 已创建')
    }
    dialogVisible.value = false
    await load()
  } catch (e) {
    // 降级处理：后端 400/404/409（CHANNEL_LIMIT_EXCEEDED / CHANNEL_RUNTIME_REQUIRED /
    // RUNTIME_NOT_FOUND / CHANNEL_BOT_CONFLICT / INVALID_CHANNEL_SETTING 等）明示错误码与文案
    if (e instanceof ApiError) {
      ElMessage.error(`[${e.code}] ${e.message}`)
      if (e.code === 'CHANNEL_RUNTIME_REQUIRED' || e.code === 'RUNTIME_NOT_FOUND') {
        formErrors.value = { ...formErrors.value, runtime_id: e.message }
      }
    } else {
      ElMessage.error('保存失败，请重试')
    }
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
  } catch (e) {
    ElMessage.error(e instanceof ApiError ? `[${e.code}] ${e.message}` : '删除失败，请重试')
  }
}

function channelTypeTag(t: string): 'primary' | 'success' | 'warning' | 'info' {
  if (t === 'wecom') return 'primary'
  if (t === 'web') return 'success'
  if (t === 'cli') return 'warning'
  return 'info'
}

/** 白名单展示（用户 + 群）：allowed_users 留空=允许所有人（D9 人类裁决，覆盖原 fail-closed）；
 * allowed_groups 空 = 不限制群（后端契约语义，M-1）。 */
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

const router = useRouter()
/** DEF-015：跳转通道写审批页（pending 列表 + 批准/拒绝 + 状态刷新） */
function openApprovals(row: Channel): void {
  void router.push({ name: 'channel-approvals', params: { id: row.id } })
}
</script>

<template>
  <div>
    <div class="fa-page-head">
      <div>
        <div class="fa-page-title">企微 Channel</div>
        <div class="fa-page-desc">
          长连接身份（Bot ID + SecretRef）+ 归属 Runtime + 用户/群白名单 + 消息策略；设置键与后端
          settings-schema 契约逐键对齐（DEF-009）。用户白名单留空=允许所有人；添加用户=仅白名单内用户可访问（D9）；群白名单留空 = 不限制群。
          通道总数上限 {{ MAX_CHANNELS }}（MAJOR-03，与生效配置 channels.maxItems 同源）。
        </div>
      </div>
      <el-tooltip
        :disabled="!limitReached"
        :content="`通道数量已达上限 ${MAX_CHANNELS}，请先删除不再使用的通道`"
        placement="top"
      >
        <!-- 达上限禁用新建：外层 span 保证 disabled 按钮仍可触发 tooltip -->
        <span>
          <el-button type="primary" data-test="channel-create-btn" :disabled="limitReached" @click="openCreate">
            <el-icon style="margin-right: 4px"><Plus /></el-icon>新建 Channel
          </el-button>
        </span>
      </el-tooltip>
    </div>

    <el-alert
      v-if="limitReached"
      type="warning"
      :closable="false"
      show-icon
      style="margin-bottom: 12px"
      :title="`通道数量已达上限 ${MAX_CHANNELS}（与生效配置 channels.maxItems 同源）`"
      description="后端对超限创建返回 400 CHANNEL_LIMIT_EXCEEDED；如需新增，请先删除不再使用的通道。"
    />

    <!-- v1.3.1 F3 P1：企微长连接断开醒目标识（取证约束4），重连后刷新即恢复 -->
    <el-alert
      v-if="offlineWecomChannels.length"
      data-test="channels-offline-banner"
      type="error"
      :closable="false"
      show-icon
      style="margin-bottom: 12px"
      :title="`企微离线，卡片点击可能丢失（${offlineWecomChannels.map((c) => c.name).join('、')}）`"
    >
      <p style="margin: 0">{{ WECOM_OFFLINE_DETAIL }}</p>
      <el-button
        size="small"
        style="margin-top: 8px"
        :loading="connectionsLoading"
        data-test="channels-connection-refresh"
        @click="void loadConnections()"
      >
        刷新连接状态
      </el-button>
    </el-alert>

    <div class="fa-card">
      <el-table v-loading="loading" :data="rows" stripe>
        <el-table-column prop="name" label="名称" min-width="140" show-overflow-tooltip />
        <el-table-column label="类型" width="90">
          <template #default="{ row }">
            <el-tag size="small" :type="channelTypeTag((row as Channel).channel_type)">
              {{ (row as Channel).channel_type }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="归属 Runtime" min-width="150" show-overflow-tooltip>
          <template #default="{ row }">
            <!-- MAJOR-02：runtime_id 归属；null = 未归属（历史形态，兜底承接者接收） -->
            <el-tag v-if="!(row as Channel).runtime_id" size="small" type="info" effect="plain">未归属</el-tag>
            <span v-else>{{ runtimeLabel((row as Channel).runtime_id) }}</span>
          </template>
        </el-table-column>
        <el-table-column label="图片输入" width="170">
          <template #default="{ row }">
            <!-- t_70312917：归属 Runtime 生效配置的视觉能力如实展示（resolve_vision_route 同源） -->
            <el-tag
              v-if="visionDisplay((row as Channel).runtime_id).state === 'no-runtime'"
              size="small" type="info" effect="plain"
            >
无 Runtime
</el-tag>
            <el-tooltip
              v-else-if="visionDisplay((row as Channel).runtime_id).state === 'unknown'"
              :content="visionDisplay((row as Channel).runtime_id).error || '生效配置未就绪，视觉能力未知'"
              placement="top"
            >
              <el-tag size="small" type="info" effect="plain">未知</el-tag>
            </el-tooltip>
            <el-tooltip
              v-else-if="visionDisplay((row as Channel).runtime_id).state === 'error'"
              :content="visionDisplay((row as Channel).runtime_id).error"
              placement="top"
            >
              <el-tag size="small" type="danger" data-test="channel-vision-error">视觉配置无效</el-tag>
            </el-tooltip>
            <el-tooltip
              v-else-if="visionDisplay((row as Channel).runtime_id).state === 'disabled'"
              :content="TEXT_ONLY_IMAGE_NOTE"
              placement="top"
            >
              <el-tag size="small" type="warning" data-test="channel-vision-disabled">不支持图片输入</el-tag>
            </el-tooltip>
            <el-tooltip
              v-else
              :content="visionRouteSummary(visionDisplay((row as Channel).runtime_id).route!)"
              placement="top"
            >
              <el-tag size="small" type="success" data-test="channel-vision-enabled">
                支持图片 · {{ visionModeLabel(visionDisplay((row as Channel).runtime_id).route!.mode) }}
              </el-tag>
            </el-tooltip>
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
              :content="`用户：${whitelistOf(row as Channel).users.join(', ') || '允许所有人'}；群：${whitelistOf(row as Channel).groups.join(', ') || '不限制'}`"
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
        <el-table-column label="连接状态" width="150">
          <template #default="{ row }">
            <!-- B-09：ChannelOut 无 connection_status，密钥配置态由 secret_configured 推导 -->
            <el-tag size="small" :type="(row as Channel).secret_configured ? 'success' : 'info'" effect="plain">
              {{ (row as Channel).secret_configured ? '已配置密钥' : '未配置密钥' }}
            </el-tag>
            <!-- v1.3.1 F3 P1：wecom 长连接运行态（/status 端点；离线/被踢 danger 醒目） -->
            <template v-if="(row as Channel).channel_type === 'wecom'">
              <el-tooltip
                v-if="connectionStates[(row as Channel).id]"
                :content="cardAttentionInfo(connectionStates[(row as Channel).id])?.detail ?? ''"
                placement="top"
              >
                <el-tag
                  size="small"
                  style="margin-top: 4px"
                  :type="connTagType((row as Channel).id)"
                  :data-test="`conn-${(row as Channel).id}`"
                >
                  {{ connectionStatusLabel(connectionStates[(row as Channel).id]?.status) }}
                </el-tag>
              </el-tooltip>
              <el-tooltip
                v-else
                :content="connectionErrors[(row as Channel).id] || '通道运行态加载中'"
                placement="top"
              >
                <el-tag size="small" style="margin-top: 4px" type="info" effect="plain" :data-test="`conn-${(row as Channel).id}`">
                  长连接未知
                </el-tag>
              </el-tooltip>
            </template>
          </template>
        </el-table-column>
        <el-table-column label="更新时间" width="160">
          <template #default="{ row }">{{ formatTime((row as Channel).updated_at) }}</template>
        </el-table-column>
        <el-table-column label="操作" width="180" fixed="right">
          <template #default="{ row }">
            <el-button link type="primary" :data-test="`edit-btn-${(row as Channel).id}`" @click="openEdit(row as Channel)">编辑</el-button>
            <!-- DEF-015：写审批入口（pending 列表 + 批准/拒绝） -->
            <el-button link type="warning" data-test="approvals-btn" @click="openApprovals(row as Channel)">审批</el-button>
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
          <el-input v-model="form.name" data-test="channel-name-input" placeholder="如 wecom-finance" maxlength="128" />
        </el-form-item>
        <el-form-item label="类型" required>
          <el-select v-model="form.channel_type" data-test="channel-type-select" style="width: 200px" @change="onTypeChange">
            <el-option label="企业微信（wecom）" value="wecom" />
            <el-option label="Web（web）" value="web" />
            <el-option label="CLI（cli）" value="cli" />
            <el-option label="其他（other）" value="other" />
          </el-select>
        </el-form-item>
        <el-form-item label="归属 Runtime" :error="formErrors.runtime_id">
          <!-- MAJOR-02：'' = 省略 runtime_id（后端自动归属：0 个留空 / 1 个自动 / 多个 400） -->
          <el-select v-model="form.runtime_id" style="width: 100%" data-test="runtime-select">
            <el-option :label="autoRuntimeLabel" value="" />
            <el-option v-for="r in runtimes" :key="r.id" :label="`${r.name}（${r.id}）`" :value="r.id" />
          </el-select>
          <div class="fa-muted">{{ runtimeHint }}</div>
          <!-- t_70312917：归属 Runtime 的视觉能力如实提示（纯文本模型明示不支持图片输入） -->
          <el-alert
            v-if="formVision.state === 'disabled'"
            type="warning"
            :closable="false"
            style="margin-top: 6px"
            data-test="channel-form-vision-disabled"
            :title="`${TEXT_ONLY_IMAGE_WARNING}（${formVision.runtimeName}）`"
            :description="TEXT_ONLY_IMAGE_NOTE"
          />
          <el-alert
            v-else-if="formVision.state === 'error'"
            type="error"
            :closable="false"
            style="margin-top: 6px"
            data-test="channel-form-vision-error"
            title="视觉配置无效（运行期按不支持图片输入处理）"
            :description="formVision.error"
          />
          <el-alert
            v-else-if="formVision.state === 'enabled' && formVision.route"
            type="success"
            :closable="false"
            style="margin-top: 6px"
            data-test="channel-form-vision-enabled"
            :title="visionRouteSummary(formVision.route)"
            :description="`上限：${formVision.route.max_images} 张 / 单张 ${(formVision.route.max_bytes / 1048576).toFixed(1)} MiB（${formVision.runtimeName} 生效配置）`"
          />
          <div v-else-if="formVision.state === 'unknown'" class="fa-muted" style="margin-top: 6px">
            视觉能力未知（生效配置未就绪{{ formVision.error ? `：${formVision.error}` : '' }}）；未声明 vision 的模型按不支持图片输入处理。
          </div>
        </el-form-item>
        <el-form-item label="Bot Secret 引用" :error="formErrors.secret_ref_id">
          <el-select v-model="form.secret_ref_id" clearable placeholder="选择密钥（可留空）" style="width: 100%">
            <el-option v-for="s in secrets" :key="s.id" :label="s.name" :value="s.id" />
          </el-select>
          <div class="fa-muted">密钥只经 SecretRef 引用，页面不接触明文（SEC-004）。</div>
        </el-form-item>

        <!-- wecom：长连接身份与端点（契约键 bot_id/secret_env/long_connection_url/outbound_url） -->
        <el-form-item v-if="hasKey('bot_id')" label="Bot ID" required :error="formErrors.bot_id">
          <el-input v-model="settings.bot_id" data-test="channel-bot-id-input" placeholder="企微智能机器人 Bot ID" maxlength="128" class="fa-mono" />
        </el-form-item>
        <el-form-item v-if="hasKey('secret_env')" label="密钥环境变量" :error="formErrors.secret_env">
          <el-input v-model="settings.secret_env" placeholder="FA_WECOM_BOT_SECRET" maxlength="64" class="fa-mono" />
          <div class="fa-muted">Runtime 侧读取 Bot Secret 的环境变量名（仅引用，不存明文）。</div>
        </el-form-item>
        <!-- v1.3.1 fe-align（t_02cb8669，方案乙配套，契约 394b7223… +bot_secret_ref）：
             BotSecret SecretRef 引用名 —— 密钥本体存 Console 密钥库，注册/轮换零容器操作；
             留空回落 secret_env（兼容旧配置）。只存引用名，页面不接触明文（SEC-004）。
             选项来自密钥库（allow-create 仅便于粘贴名称/id）；R1 MINOR-1（t_84b0d9fa）：
             引用必须已存在于密钥库（名称或 id），提交前存在性校验 + 写入侧 400 兜底。
             R1 MINOR-3：字段错误仅经 el-form-item :error 渲染一次（移除重复自定义 div）。 -->
        <el-form-item
          v-if="hasKey('bot_secret_ref')"
          label="机器人密钥引用（SecretRef）"
          :error="formErrors.bot_secret_ref"
        >
          <el-select
            v-model="settings.bot_secret_ref"
            data-test="bot-secret-ref-select"
            filterable
            allow-create
            default-first-option
            clearable
            placeholder="选择已有密钥引用（名称或 ID，须已存在于密钥库）"
            style="width: 100%"
          >
            <el-option v-for="s in secrets" :key="s.id" :label="s.name" :value="s.name" />
          </el-select>
          <div class="fa-muted" data-test="bot-secret-ref-hint">
            密钥存密钥库：引用必须已在 Console → 密钥管理中存在（可填密钥名称或 ID），新引用名需先在密钥库创建；Runtime 注册/轮换时由 Console 动态注入，零容器操作；留空则回落 secret_env 环境变量（兼容旧配置）。
          </div>
        </el-form-item>
        <el-form-item v-if="hasKey('long_connection_url')" label="长连接地址" :error="formErrors.long_connection_url">
          <el-input v-model="settings.long_connection_url" placeholder="wss://openws.work.weixin.qq.com（默认官方网关）" maxlength="500" class="fa-mono" />
          <div class="fa-muted">默认预填企业微信官方网关（可编辑）；清空 = 不走长连接（仅出站）。</div>
        </el-form-item>
        <el-form-item v-if="hasKey('outbound_url')" label="出站地址" :error="formErrors.outbound_url">
          <el-input v-model="settings.outbound_url" placeholder="http/https://host/path（留空走长连接内出站）" maxlength="500" class="fa-mono" />
        </el-form-item>

        <!-- 白名单（wecom/web/other；cli 无此键） -->
        <el-form-item v-if="hasKey('allowed_users')" label="用户白名单" :error="formErrors.allowed_users">
          <el-input
            v-model="allowedUsersText"
            type="textarea"
            :rows="3"
            placeholder="每行一个用户 ID，如 zhang.san"
          />
          <div class="fa-muted" data-test="allowed-users-hint">
            每行一个 ID（≤128 字符，最多 500 项）；留空=允许所有人；添加用户=仅白名单内用户可访问。
          </div>
        </el-form-item>
        <el-form-item v-if="hasKey('allowed_groups')" label="群白名单" :error="formErrors.allowed_groups">
          <el-input
            v-model="allowedGroupsText"
            type="textarea"
            :rows="3"
            placeholder="每行一个群 ID，如 finance-group-01"
          />
          <div class="fa-muted">留空 = 不限制群（后端契约语义）。</div>
        </el-form-item>

        <!-- 消息策略 -->
        <el-form-item v-if="hasKey('require_mention')" label="群聊 @ 要求">
          <el-switch v-model="settings.require_mention" />
          <span class="fa-muted" style="margin-left: 10px">
            {{ settings.require_mention ? '群聊必须 @机器人 才响应' : '群聊全部消息均响应' }}
          </span>
        </el-form-item>
        <el-form-item v-if="hasKey('write_approval_required')" label="写操作审批">
          <el-switch v-model="settings.write_approval_required" />
          <span class="fa-muted" style="margin-left: 10px">
            {{ settings.write_approval_required ? '写操作必须人工审批' : '写操作免审批（谨慎）' }}
          </span>
        </el-form-item>
        <el-form-item label="确认消息" :error="formErrors.ack_message">
          <el-input v-model="settings.ack_message" placeholder="收到，正在处理…（留空不回复确认）" maxlength="200" show-word-limit />
        </el-form-item>
        <el-form-item label="单段最大字符" :error="formErrors.max_segment_chars">
          <el-input-number v-model="settings.max_segment_chars" :min="100" :max="4096" :step="100" />
          <span class="fa-muted" style="margin-left: 10px">出站消息分段上限（100~4096）</span>
        </el-form-item>

        <!-- wecom：长连接运行参数 -->
        <el-form-item v-if="hasKey('heartbeat_seconds')" label="心跳间隔（秒）" :error="formErrors.heartbeat_seconds">
          <el-input-number v-model="settings.heartbeat_seconds" :min="5" :max="120" :step="1" />
        </el-form-item>
        <el-form-item v-if="hasKey('reconnect_max_seconds')" label="重连退避上限（秒）" :error="formErrors.reconnect_max_seconds">
          <el-input-number v-model="settings.reconnect_max_seconds" :min="1" :max="30" :step="1" />
          <span class="fa-muted" style="margin-left: 10px">硬上限 30（DEF-008 契约定稿）</span>
        </el-form-item>
        <el-form-item v-if="hasKey('dedupe_ttl_seconds')" label="去重窗口（秒）" :error="formErrors.dedupe_ttl_seconds">
          <el-input-number v-model="settings.dedupe_ttl_seconds" :min="30" :max="86400" :step="30" />
        </el-form-item>

        <el-form-item v-if="formErrors.settings" label="设置">
          <el-alert type="error" :closable="false" :title="formErrors.settings" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="dialogVisible = false">取消</el-button>
        <el-button type="primary" data-test="channel-submit-btn" :loading="submitting" @click="submit">保存</el-button>
      </template>
    </el-dialog>
  </div>
</template>
