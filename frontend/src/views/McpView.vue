<script setup lang="ts">
/** UI-09 MCP 管理：服务器 CRUD / 工具发现 / 风险分级 / 白名单（CFG-005，§6.4）
 * 契约对齐（B-05/M-04）：
 * - V1 不交付 stdio（后端 field_validator 拒绝）：表单仅 http/sse；存量 stdio 编辑时强制迁移。
 * - McpServerCreate 无 allowed_tools；白名单存于 settings.allowed_tools（后端 validate_mcp_settings），
 *   经 PATCH {clear_tool_cache:false, settings:{allowed_tools}} 保存，输出 allowed_tools 由后端派生。
 * - McpServerOut 无 etag/connection_status：更新不带 If-Match；鉴权态由 secret_configured 推导。
 * - tools 可选（tool_cache 派生）：一律 ?? [] 防护。
 * - 单工具测试端点未实现（M-05）：按钮禁用 + 「后端能力未就绪」提示，禁止 mock 假装。
 */
import { onMounted, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { mcpApi } from '@/api/modules/mcp'
import { secretsApi } from '@/api/modules/secrets'
import { useAsyncData, errorMessage } from '@/composables/useAsyncData'
import { useHighRiskConfirmation } from '@/composables/useHighRiskConfirmation'
import { useAuthStore } from '@/stores/auth'
import { formatDateTime } from '@/utils/format'
import { isConfirmationCancelled, mcpEffectiveRisk } from '@/utils/confirmation'
import { validateAllowedTools, validateMcpForm } from '@/utils/validation'
import PageState from '@/components/PageState.vue'
import HighRiskConfirmDialog from '@/components/HighRiskConfirmDialog.vue'
import type { McpServer, McpServerInput, McpServerPatch, McpSettings, McpTool, Page, RiskLevel, SecretMeta } from '@/api/types'

const auth = useAuthStore()
const canEdit = auth.hasPermission('configs:write')
/** SEC-007：privileged 有效风险级的 create/patch/delete 走统一二次确认（执行者优先，
 *  后端闸门 403 CONFIRMATION_REQUIRED 触发；read_only/business_write 不受影响） */
const hr = useHighRiskConfirmation()

const RISK_LABEL: Record<RiskLevel, string> = {
  read_only: '只读',
  business_write: '业务写入',
  privileged: '特权',
}
const RISK_TAG: Record<RiskLevel, 'success' | 'warning' | 'danger'> = {
  read_only: 'success',
  business_write: 'warning',
  privileged: 'danger',
}
const TRANSPORT_LABEL: Record<string, string> = {
  stdio: 'stdio（V1 不交付）',
  http: 'Streamable HTTP',
  sse: 'SSE（已废弃）',
}
/** 后端 risk_level 为自由 string：窄化到展示映射，未知值兜底只读样式 */
function riskLabel(r: string | undefined): string {
  return RISK_LABEL[(r ?? 'read_only') as RiskLevel] ?? r ?? '未知'
}
function riskTag(r: string | undefined): 'success' | 'warning' | 'danger' | 'info' {
  return RISK_TAG[(r ?? 'read_only') as RiskLevel] ?? 'info'
}

const list = useAsyncData<Page<McpServer>>(
  () => mcpApi.list({ page: page.value, page_size: pageSize.value }),
  (p) => p.items.length === 0,
)
const page = ref(1)
const pageSize = ref(20)
const secrets = ref<SecretMeta[]>([])

onMounted(async () => {
  await list.reload()
  try {
    secrets.value = await secretsApi.listAll()
  } catch {
    secrets.value = []
  }
})

// --- 表单 -------------------------------------------------------------------
const dialogVisible = ref(false)
const editing = ref<McpServer | null>(null)
const saving = ref(false)
const formErrors = ref<Record<string, string>>({})
interface McpFormState {
  name: string
  transport: McpServerInput['transport']
  endpoint: string
  connect_timeout_ms: number
  call_timeout_ms: number
  risk_level: RiskLevel
  secret_ref_id: string
}
const form = reactive<McpFormState>({
  name: '',
  transport: 'http',
  endpoint: '',
  connect_timeout_ms: 5000,
  call_timeout_ms: 30000,
  risk_level: 'read_only',
  secret_ref_id: '',
})
/** 存量 stdio 服务器编辑时需迁移传输（V1 不交付 stdio） */
const stdioMigration = ref(false)
/** URL 含 `//`：vue-tsc 3.3.14 模板静态属性 codegen 缺陷（vuejs/language-tools#6322），
 *  移入 script 常量经 :placeholder 绑定规避，禁止降级 vue-tsc（M-01）。 */
const MCP_ENDPOINT_PLACEHOLDER = 'http://127.0.0.1:9100/mcp（开发期 Mock）'

function openCreate(): void {
  editing.value = null
  stdioMigration.value = false
  Object.assign(form, {
    name: '', transport: 'http', endpoint: '',
    connect_timeout_ms: 5000, call_timeout_ms: 30000, risk_level: 'read_only', secret_ref_id: '',
  })
  formErrors.value = {}
  dialogVisible.value = true
}

function openEdit(row: McpServer): void {
  editing.value = row
  stdioMigration.value = row.transport === 'stdio'
  Object.assign(form, {
    name: row.name,
    transport: row.transport === 'stdio' ? 'http' : row.transport,
    endpoint: row.endpoint ?? '',
    connect_timeout_ms: Number(row.settings.connect_timeout_ms ?? 5000),
    call_timeout_ms: Number(row.settings.call_timeout_ms ?? 30000),
    risk_level: (row.risk_level as RiskLevel) ?? 'read_only',
    secret_ref_id: row.secret_ref_id ?? '',
  })
  formErrors.value = {}
  dialogVisible.value = true
}

async function save(): Promise<void> {
  // settings 为整体替换语义（后端 update_mcp_server）：编辑时保留既有键（含 allowed_tools/write_approval）
  const settings: McpSettings = {
    ...(editing.value?.settings ?? {}),
    connect_timeout_ms: form.connect_timeout_ms,
    call_timeout_ms: form.call_timeout_ms,
  }
  const input: McpServerInput = {
    name: form.name.trim(),
    transport: form.transport,
    endpoint: form.endpoint.trim(),
    settings,
    risk_level: form.risk_level,
    secret_ref_id: form.secret_ref_id || null,
  }
  const errors = validateMcpForm(input)
  formErrors.value = errors
  if (Object.keys(errors).length > 0) return
  saving.value = true
  try {
    if (editing.value) {
      // McpServerPatch：无 etag（If-Match 不适用）；clear_tool_cache=false 保留工具发现缓存
      const patch: McpServerPatch = { ...input, clear_tool_cache: false }
      const target = editing.value
      // SEC-007：intent={server_id, changes}，与 PATCH 请求体同形；非 privileged 直接成功无弹窗
      await hr.run(
        {
          action: 'mcp.server.update', targetType: 'mcp_server',
          targetId: target.id, targetName: target.name,
          intent: { server_id: target.id, changes: patch },
        },
        (cred) => mcpApi.update(target.id, patch, undefined, cred),
      )
      ElMessage.success('MCP 服务器已更新')
    } else {
      // SEC-007：intent=创建请求体（只含显式提交字段），target_id=name
      await hr.run(
        {
          action: 'mcp.server.create', targetType: 'mcp_server',
          targetId: input.name, targetName: input.name,
          intent: input,
        },
        (cred) => mcpApi.create(input, cred),
      )
      ElMessage.success('MCP 服务器已创建')
    }
    dialogVisible.value = false
    await list.reload()
  } catch (e) {
    if (!isConfirmationCancelled(e)) ElMessage.error(errorMessage(e))
  } finally {
    saving.value = false
  }
}

async function remove(row: McpServer): Promise<void> {
  // SEC-007：privileged 删除由统一确认弹窗承载（原因必填+凭据）；
  // read_only/business_write 保持原轻量确认（后端不设闸，不加额外弹窗）
  if (mcpEffectiveRisk(row) !== 'privileged') {
    try {
      await ElMessageBox.confirm(`确认删除 MCP 服务器「${row.name}」？`, '删除 MCP 服务器', {
        type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消',
      })
    } catch {
      return
    }
  }
  try {
    await hr.run(
      { action: 'mcp.server.delete', targetType: 'mcp_server', targetId: row.id, targetName: row.name, intent: {} },
      (cred) => mcpApi.remove(row.id, cred),
    )
    ElMessage.success('已删除')
    await list.reload()
  } catch (e) {
    if (!isConfirmationCancelled(e)) ElMessage.error(errorMessage(e))
  }
}

// --- 工具抽屉：发现 / 白名单 ----------------------------------------------------
const drawerVisible = ref(false)
const drawerServer = ref<McpServer | null>(null)
const discovering = ref(false)
const discoverError = ref<string | null>(null)
const tools = ref<McpTool[]>([])
const allowedDraft = ref<string[]>([])
const allowedError = ref<string | null>(null)
const savingAllowed = ref(false)

async function openTools(row: McpServer): Promise<void> {
  drawerServer.value = row
  tools.value = row.tools ?? []
  allowedDraft.value = [...row.allowed_tools]
  allowedError.value = null
  discoverError.value = null
  drawerVisible.value = true
}

async function discover(): Promise<void> {
  if (!drawerServer.value) return
  discovering.value = true
  discoverError.value = null
  try {
    const res = await mcpApi.discoverTools(drawerServer.value.id)
    tools.value = res.tools ?? []
    drawerServer.value = res
    ElMessage.success(`发现 ${tools.value.length} 个工具`)
    await list.reload()
  } catch (e) {
    discoverError.value = errorMessage(e)
  } finally {
    discovering.value = false
  }
}

async function saveAllowed(): Promise<void> {
  if (!drawerServer.value) return
  const err = validateAllowedTools(allowedDraft.value, tools.value.map((t) => t.name))
  allowedError.value = err
  if (err) return
  savingAllowed.value = true
  try {
    // 白名单经 settings.allowed_tools 保存（后端契约）；clear_tool_cache=false 保留发现缓存
    const patch: McpServerPatch = {
      clear_tool_cache: false,
      settings: { ...drawerServer.value.settings, allowed_tools: allowedDraft.value },
    }
    const target = drawerServer.value
    // SEC-007：privileged 服务器的白名单变更同样过闸（intent={server_id, changes}）
    const updated = await hr.run(
      {
        action: 'mcp.server.update', targetType: 'mcp_server',
        targetId: target.id, targetName: target.name,
        intent: { server_id: target.id, changes: patch },
      },
      (cred) => mcpApi.update(target.id, patch, undefined, cred),
    )
    drawerServer.value = updated
    ElMessage.success('工具白名单已保存（空白名单 = 不暴露任何工具）')
    await list.reload()
  } catch (e) {
    if (!isConfirmationCancelled(e)) ElMessage.error(errorMessage(e))
  } finally {
    savingAllowed.value = false
  }
}
</script>

<template>
  <div class="fa-page">
    <div class="fa-page-header">
      <div>
        <h2 class="fa-page-title">MCP 管理</h2>
        <p class="fa-page-desc">MCP 服务器、工具发现与风险分级白名单；白名单外的工具不会暴露给 Runner（MCP-006 / SEC-004）</p>
      </div>
      <el-button v-if="canEdit" type="primary" @click="openCreate">新建 MCP 服务器</el-button>
    </div>

    <PageState
      :loading="list.loading.value"
      :error="list.error.value"
      :error-code="list.errorCode.value"
      :empty="list.isEmpty.value"
      empty-text="暂无 MCP 服务器"
      @retry="list.reload"
    >
      <el-table :data="list.data.value?.items ?? []" stripe>
        <el-table-column prop="name" label="名称" min-width="140" />
        <el-table-column label="传输" width="170">
          <template #default="{ row }">
            {{ TRANSPORT_LABEL[(row as McpServer).transport] }}
            <el-tooltip v-if="(row as McpServer).transport === 'sse'" content="SSE 传输已废弃，建议迁移到 Streamable HTTP" placement="top">
              <el-tag type="warning" size="small" style="margin-left: 4px">deprecated</el-tag>
            </el-tooltip>
            <el-tag v-if="(row as McpServer).transport === 'stdio'" type="danger" size="small" style="margin-left: 4px">V1 不交付</el-tag>
          </template>
        </el-table-column>
        <el-table-column label="端点" min-width="220">
          <template #default="{ row }">
            <span class="fa-mono">{{ (row as McpServer).endpoint ?? '—' }}</span>
          </template>
        </el-table-column>
        <el-table-column label="风险级别" width="110">
          <template #default="{ row }">
            <el-tag :type="riskTag((row as McpServer).risk_level)" size="small">{{ riskLabel((row as McpServer).risk_level) }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column label="工具" width="140">
          <template #default="{ row }">
            {{ ((row as McpServer).tools ?? []).length }} 个 / 白名单 {{ (row as McpServer).allowed_tools.length }}
          </template>
        </el-table-column>
        <el-table-column label="鉴权 / 缓存" width="150">
          <template #default="{ row }">
            <el-tag :type="(row as McpServer).secret_configured ? 'success' : 'info'" size="small">
              {{ (row as McpServer).secret_configured ? 'Secret 已配置' : '无鉴权' }}
            </el-tag>
            <div class="fa-muted">工具缓存 v{{ (row as McpServer).tool_cache_version }}</div>
          </template>
        </el-table-column>
        <el-table-column label="更新时间" width="170">
          <template #default="{ row }">{{ formatDateTime((row as McpServer).updated_at) }}</template>
        </el-table-column>
        <el-table-column label="操作" width="180" fixed="right">
          <template #default="{ row }">
            <el-button link type="primary" @click="openTools((row as McpServer))">工具</el-button>
            <el-button v-if="canEdit" link type="primary" @click="openEdit((row as McpServer))">编辑</el-button>
            <el-button v-if="canEdit" link type="danger" @click="remove((row as McpServer))">删除</el-button>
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
    <el-dialog v-model="dialogVisible" :title="editing ? '编辑 MCP 服务器' : '新建 MCP 服务器'" width="620px" destroy-on-close>
      <el-alert
        v-if="stdioMigration"
        type="warning"
        :closable="false"
        title="该服务器为 stdio 传输：V1 不交付 stdio，保存时将迁移为所选 HTTP/SSE 传输"
        style="margin-bottom: 12px"
      />
      <el-form label-width="130px">
        <el-form-item label="名称" required :error="formErrors.name">
          <el-input v-model="form.name" maxlength="100" />
        </el-form-item>
        <el-form-item label="传输方式">
          <el-radio-group v-model="form.transport">
            <el-radio value="http">Streamable HTTP</el-radio>
            <el-radio value="sse">SSE（废弃）</el-radio>
          </el-radio-group>
          <div v-if="form.transport === 'sse'" class="fa-muted">SSE 已废弃：仅兼容旧服务，新接入请用 Streamable HTTP</div>
        </el-form-item>
        <el-form-item label="端点 URL" required :error="formErrors.endpoint">
          <el-input v-model="form.endpoint" :placeholder="MCP_ENDPOINT_PLACEHOLDER" class="fa-mono" />
        </el-form-item>
        <el-form-item label="连接超时" :error="formErrors.connect_timeout_ms">
          <el-input-number v-model="form.connect_timeout_ms" :min="100" :max="120000" :step="100" />
          <span class="fa-muted" style="margin-left: 8px">毫秒（100 ~ 120,000）</span>
        </el-form-item>
        <el-form-item label="调用超时" :error="formErrors.call_timeout_ms">
          <el-input-number v-model="form.call_timeout_ms" :min="100" :max="300000" :step="1000" />
          <span class="fa-muted" style="margin-left: 8px">毫秒（100 ~ 300,000）</span>
        </el-form-item>
        <el-form-item label="服务器风险级别">
          <el-select v-model="form.risk_level" style="width: 200px">
            <el-option label="只读" value="read_only" />
            <el-option label="业务写入" value="business_write" />
            <el-option label="特权" value="privileged" />
          </el-select>
        </el-form-item>
        <el-form-item label="鉴权 Secret">
          <el-select v-model="form.secret_ref_id" clearable placeholder="可选" style="width: 100%">
            <el-option v-for="s in secrets" :key="s.id" :label="s.name" :value="s.id" />
          </el-select>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="dialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="saving" @click="save">保存</el-button>
      </template>
    </el-dialog>

    <!-- 工具抽屉 -->
    <el-drawer v-model="drawerVisible" :title="`工具管理：${drawerServer?.name ?? ''}`" size="640px">
      <div class="fa-toolbar">
        <el-button type="primary" :loading="discovering" @click="discover">重新发现工具</el-button>
        <span class="fa-muted">风险分级：只读 / 业务写入 / 特权；白名单外的工具不会暴露给 Runner</span>
      </div>
      <el-alert v-if="discoverError" type="error" :title="discoverError" :closable="false" style="margin-bottom: 12px" />
      <el-table :data="tools" stripe max-height="380">
        <el-table-column width="50">
          <template #default="{ row }">
            <el-checkbox
              :model-value="allowedDraft.includes((row as McpTool).name)"
              :disabled="!canEdit"
              @change="(v: string | number | boolean) => { if (v === true) allowedDraft.push((row as McpTool).name); else allowedDraft = allowedDraft.filter((n) => n !== (row as McpTool).name) }"
            />
          </template>
        </el-table-column>
        <el-table-column prop="name" label="工具" min-width="160">
          <template #default="{ row }"><span class="fa-mono">{{ (row as McpTool).name }}</span></template>
        </el-table-column>
        <el-table-column label="风险" width="100">
          <template #default="{ row }">
            <el-tag :type="riskTag((row as McpTool).risk_level)" size="small">{{ riskLabel((row as McpTool).risk_level) }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="description" label="描述" min-width="180" show-overflow-tooltip />
        <el-table-column label="操作" width="80">
          <template #default>
            <el-tooltip content="后端能力未就绪：工具级测试端点未实现（M-05），暂不可用" placement="top">
              <span><el-button link type="primary" disabled>测试</el-button></span>
            </el-tooltip>
          </template>
        </el-table-column>
      </el-table>
      <div style="margin-top: 12px">
        <el-alert v-if="allowedError" type="error" :title="allowedError" :closable="false" style="margin-bottom: 8px" />
        <el-button v-if="canEdit" type="primary" :loading="savingAllowed" @click="saveAllowed">
          保存白名单（{{ allowedDraft.length }} / {{ tools.length }}）
        </el-button>
      </div>
    </el-drawer>

    <!-- SEC-007 高风险操作统一二次确认（privileged MCP 变更） -->
    <HighRiskConfirmDialog
      v-bind="hr.dialogProps.value"
      @confirm="hr.confirmAndExecute"
      @cancel="hr.cancel"
    />
  </div>
</template>
