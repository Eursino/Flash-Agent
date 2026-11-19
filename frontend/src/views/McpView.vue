<script setup lang="ts">
/** UI-09 MCP 管理：服务器 CRUD / 工具发现 / 风险分级 / 白名单 / 只读测试（CFG-005，§6.4） */
import { onMounted, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { mcpApi } from '@/api/modules/mcp'
import { secretsApi } from '@/api/modules/secrets'
import { ApiError } from '@/api/client'
import { useAsyncData, errorMessage } from '@/composables/useAsyncData'
import { useAuthStore } from '@/stores/auth'
import { formatDateTime, formatDurationMs } from '@/utils/format'
import { validateAllowedTools, validateMcpForm } from '@/utils/validation'
import PageState from '@/components/PageState.vue'
import type { McpServer, McpServerInput, McpTool, McpToolTestResult, Page, RiskLevel, SecretMeta } from '@/api/types'

const auth = useAuthStore()
const canEdit = auth.hasPermission('config:edit')
const canTest = auth.hasPermission('provider:test')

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
  stdio: 'stdio（本地进程）',
  http: 'Streamable HTTP',
  sse: 'SSE（已废弃）',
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
    secrets.value = (await secretsApi.list({ page_size: 200 })).items
  } catch {
    secrets.value = []
  }
})

// --- 表单 -------------------------------------------------------------------
const dialogVisible = ref(false)
const editing = ref<McpServer | null>(null)
const saving = ref(false)
const formErrors = ref<Record<string, string>>({})
const form = reactive({
  name: '',
  transport: 'stdio' as McpServerInput['transport'],
  endpoint: '',
  command: '',
  argsText: '',
  connect_timeout_ms: 5000,
  call_timeout_ms: 30000,
  risk_level: 'read_only' as RiskLevel,
  secret_ref_id: '',
})

function openCreate(): void {
  editing.value = null
  Object.assign(form, {
    name: '', transport: 'stdio', endpoint: '', command: '', argsText: '',
    connect_timeout_ms: 5000, call_timeout_ms: 30000, risk_level: 'read_only', secret_ref_id: '',
  })
  formErrors.value = {}
  dialogVisible.value = true
}

function openEdit(row: McpServer): void {
  editing.value = row
  Object.assign(form, {
    name: row.name,
    transport: row.transport,
    endpoint: row.endpoint ?? '',
    command: row.settings.command ?? '',
    argsText: (row.settings.args ?? []).join(' '),
    connect_timeout_ms: row.settings.connect_timeout_ms,
    call_timeout_ms: row.settings.call_timeout_ms,
    risk_level: row.risk_level,
    secret_ref_id: row.secret_ref_id ?? '',
  })
  formErrors.value = {}
  dialogVisible.value = true
}

async function save(): Promise<void> {
  const input: McpServerInput = {
    name: form.name.trim(),
    transport: form.transport,
    endpoint: form.transport === 'stdio' ? null : form.endpoint.trim(),
    settings: {
      connect_timeout_ms: form.connect_timeout_ms,
      call_timeout_ms: form.call_timeout_ms,
      ...(form.transport === 'stdio'
        ? { command: form.command.trim(), args: form.argsText.trim() ? form.argsText.trim().split(/\s+/) : [] }
        : {}),
    },
    risk_level: form.risk_level,
    secret_ref_id: form.secret_ref_id || null,
    allowed_tools: editing.value?.allowed_tools ?? [],
  }
  const errors = validateMcpForm(input)
  formErrors.value = errors
  if (Object.keys(errors).length > 0) return
  saving.value = true
  try {
    if (editing.value) {
      await mcpApi.update(editing.value.id, input, { ifMatch: editing.value.etag })
      ElMessage.success('MCP 服务器已更新')
    } else {
      await mcpApi.create(input)
      ElMessage.success('MCP 服务器已创建')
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

async function toggleEnabled(row: McpServer): Promise<void> {
  try {
    await mcpApi.update(row.id, { enabled: !row.enabled }, { ifMatch: row.etag })
    ElMessage.success(row.enabled ? '已停用' : '已启用')
    await list.reload()
  } catch (e) {
    ElMessage.error(errorMessage(e))
  }
}

async function remove(row: McpServer): Promise<void> {
  try {
    await ElMessageBox.confirm(`确认删除 MCP 服务器「${row.name}」？`, '删除 MCP 服务器', {
      type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消',
    })
  } catch {
    return
  }
  try {
    await mcpApi.remove(row.id)
    ElMessage.success('已删除')
    await list.reload()
  } catch (e) {
    ElMessage.error(errorMessage(e))
  }
}

// --- 工具抽屉：发现 / 白名单 / 测试 ---------------------------------------------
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
  tools.value = row.tools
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
    tools.value = res.tools
    ElMessage.success(`发现 ${res.tools.length} 个工具`)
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
    const updated = await mcpApi.update(
      drawerServer.value.id,
      { allowed_tools: allowedDraft.value },
      { ifMatch: drawerServer.value.etag },
    )
    drawerServer.value = updated
    ElMessage.success('工具白名单已保存（空白名单 = 不暴露任何工具）')
    await list.reload()
  } catch (e) {
    if (e instanceof ApiError && e.code === 'ETAG_MISMATCH') {
      ElMessage.error('数据已被他人修改，请重新打开工具面板')
      drawerVisible.value = false
      await list.reload()
    } else {
      ElMessage.error(errorMessage(e))
    }
  } finally {
    savingAllowed.value = false
  }
}

// 单工具测试（默认只读；写工具必须显式选择并二次确认，MCP-006）
const testVisible = ref(false)
const testTool = ref<McpTool | null>(null)
const testArgs = ref('{}')
const testRunning = ref(false)
const testResult = ref<McpToolTestResult | null>(null)
const testError = ref<string | null>(null)

function openTest(tool: McpTool): void {
  testTool.value = tool
  testArgs.value = '{}'
  testResult.value = null
  testError.value = null
  testVisible.value = true
}

async function runToolTest(): Promise<void> {
  if (!drawerServer.value || !testTool.value) return
  let args: Record<string, unknown>
  try {
    const parsed: unknown = JSON.parse(testArgs.value)
    if (typeof parsed !== 'object' || parsed === null || Array.isArray(parsed)) throw new Error()
    args = parsed as Record<string, unknown>
  } catch {
    testError.value = '参数必须是 JSON 对象'
    return
  }
  if (testTool.value.risk_level !== 'read_only') {
    try {
      await ElMessageBox.confirm(
        `工具「${testTool.value.name}」为${RISK_LABEL[testTool.value.risk_level]}级别，测试将真实执行（Mock 环境）。确认继续？`,
        '写工具测试确认',
        { type: 'warning', confirmButtonText: '执行', cancelButtonText: '取消' },
      )
    } catch {
      return
    }
  }
  testRunning.value = true
  testError.value = null
  try {
    testResult.value = await mcpApi.testTool(drawerServer.value.id, testTool.value.name, args)
  } catch (e) {
    testError.value = errorMessage(e)
  } finally {
    testRunning.value = false
  }
}
</script>

<template>
  <div class="fa-page">
    <div class="fa-page-header">
      <div>
        <h2 class="fa-page-title">MCP 管理</h2>
        <p class="fa-page-desc">MCP 服务器、工具发现与风险分级白名单；写工具默认不进入测试（MCP-006 / SEC-004）</p>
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
        <el-table-column label="传输" width="150">
          <template #default="{ row }">
            {{ TRANSPORT_LABEL[row.transport] }}
            <el-tooltip v-if="row.transport === 'sse'" content="SSE 传输已废弃，建议迁移到 Streamable HTTP" placement="top">
              <el-tag type="warning" size="small" style="margin-left: 4px">deprecated</el-tag>
            </el-tooltip>
          </template>
        </el-table-column>
        <el-table-column label="端点 / 命令" min-width="220">
          <template #default="{ row }">
            <span class="fa-mono">{{ row.transport === 'stdio' ? row.settings.command : row.endpoint }}</span>
          </template>
        </el-table-column>
        <el-table-column label="风险级别" width="110">
          <template #default="{ row }">
            <el-tag :type="RISK_TAG[(row.risk_level as RiskLevel)]" size="small">{{ RISK_LABEL[(row.risk_level as RiskLevel)] }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column label="工具" width="130">
          <template #default="{ row }">
            {{ row.tools.length }} 个 / 白名单 {{ row.allowed_tools.length }}
          </template>
        </el-table-column>
        <el-table-column label="状态" width="90">
          <template #default="{ row }">
            <el-tag :type="row.enabled ? 'success' : 'info'" size="small">{{ row.enabled ? '启用' : '停用' }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column label="最近发现" width="170">
          <template #default="{ row }">{{ formatDateTime(row.last_discovery_at) }}</template>
        </el-table-column>
        <el-table-column label="操作" width="230" fixed="right">
          <template #default="{ row }">
            <el-button link type="primary" @click="openTools((row as McpServer))">工具</el-button>
            <el-button v-if="canEdit" link type="primary" @click="openEdit((row as McpServer))">编辑</el-button>
            <el-button v-if="canEdit" link :type="row.enabled ? 'warning' : 'success'" @click="toggleEnabled((row as McpServer))">
              {{ row.enabled ? '停用' : '启用' }}
            </el-button>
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
      <el-form label-width="130px">
        <el-form-item label="名称" required :error="formErrors.name">
          <el-input v-model="form.name" maxlength="100" />
        </el-form-item>
        <el-form-item label="传输方式">
          <el-radio-group v-model="form.transport">
            <el-radio value="stdio">stdio</el-radio>
            <el-radio value="http">Streamable HTTP</el-radio>
            <el-radio value="sse">SSE（废弃）</el-radio>
          </el-radio-group>
          <div v-if="form.transport === 'sse'" class="fa-muted">SSE 已废弃：仅兼容旧服务，新接入请用 Streamable HTTP</div>
        </el-form-item>
        <template v-if="form.transport === 'stdio'">
          <el-form-item label="启动命令" required :error="formErrors['settings.command']">
            <el-input v-model="form.command" placeholder="例如 npx" class="fa-mono" />
          </el-form-item>
          <el-form-item label="参数（空格分隔）">
            <el-input v-model="form.argsText" placeholder="-y @mock/mcp-server" class="fa-mono" />
          </el-form-item>
        </template>
        <el-form-item v-else label="端点 URL" required :error="formErrors.endpoint">
          <el-input v-model="form.endpoint" placeholder="http://127.0.0.1:9100/mcp（开发期 Mock）" class="fa-mono" />
        </el-form-item>
        <el-form-item label="连接超时" :error="formErrors['settings.connect_timeout_ms']">
          <el-input-number v-model="form.connect_timeout_ms" :min="100" :max="60000" :step="100" />
          <span class="fa-muted" style="margin-left: 8px">毫秒（100 ~ 60,000）</span>
        </el-form-item>
        <el-form-item label="调用超时" :error="formErrors['settings.call_timeout_ms']">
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
              :model-value="allowedDraft.includes(row.name)"
              :disabled="!canEdit"
              @change="(v: boolean) => { if (v) allowedDraft.push(row.name); else allowedDraft = allowedDraft.filter((n) => n !== row.name) }"
            />
          </template>
        </el-table-column>
        <el-table-column prop="name" label="工具" min-width="160">
          <template #default="{ row }"><span class="fa-mono">{{ row.name }}</span></template>
        </el-table-column>
        <el-table-column label="风险" width="100">
          <template #default="{ row }">
            <el-tag :type="RISK_TAG[row.risk_level]" size="small">{{ RISK_LABEL[row.risk_level] }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="description" label="描述" min-width="180" show-overflow-tooltip />
        <el-table-column label="操作" width="80">
          <template #default="{ row }">
            <el-button v-if="canTest" link type="primary" @click="openTest((row as McpTool))">测试</el-button>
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

    <!-- 工具测试 -->
    <el-dialog v-model="testVisible" :title="`测试工具：${testTool?.name ?? ''}`" width="560px" append-to-body>
      <el-alert
        v-if="testTool && testTool.risk_level !== 'read_only'"
        type="warning"
        :closable="false"
        :title="`该工具为${RISK_LABEL[testTool.risk_level]}级别，执行前需二次确认`"
        style="margin-bottom: 12px"
      />
      <el-input v-model="testArgs" type="textarea" :rows="4" class="fa-mono" placeholder="JSON 参数" />
      <div v-if="testRunning" v-loading="true" style="min-height: 80px; margin-top: 12px" />
      <template v-else>
        <el-alert v-if="testError" type="error" :title="testError" :closable="false" style="margin-top: 12px" />
        <template v-if="testResult">
          <el-alert
            :type="testResult.ok ? 'success' : 'error'"
            :title="testResult.ok ? '调用成功' : '调用失败'"
            :closable="false"
            style="margin-top: 12px"
          />
          <el-descriptions :column="2" border style="margin-top: 12px">
            <el-descriptions-item label="耗时">{{ formatDurationMs(testResult.latency_ms) }}</el-descriptions-item>
            <el-descriptions-item label="结果字节">{{ testResult.result_bytes }}</el-descriptions-item>
            <el-descriptions-item label="截断">{{ testResult.truncated ? '是' : '否' }}</el-descriptions-item>
            <el-descriptions-item label="错误码">{{ testResult.error_code ?? '—' }}</el-descriptions-item>
            <el-descriptions-item label="结果预览" :span="2">
              <pre class="fa-mono" style="white-space: pre-wrap; margin: 0">{{ testResult.result_preview }}</pre>
            </el-descriptions-item>
          </el-descriptions>
        </template>
      </template>
      <template #footer>
        <el-button @click="testVisible = false">关闭</el-button>
        <el-button type="primary" :loading="testRunning" @click="runToolTest">执行测试</el-button>
      </template>
    </el-dialog>
  </div>
</template>