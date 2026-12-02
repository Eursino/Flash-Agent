<script setup lang="ts">
/** t_59fa6533（v1.2 F2 W1-6）：tools.http_request Agent HTTP 工具结构化编辑器。
 *
 * 契约源 = backend main d13db76（shared/protocols/config_schema.py::_HTTP_REQUEST_SCHEMA /
 * http_request_config_errors + runtime/http_policy.py 硬上限与默认值）。
 * - 表单写入 body.tools.http_request（props 入 / emit 出，不直接改 props；tools 段其余
 *   键 allowed/denied/max_tools_per_request/local_exec 原样保留，不 reintroduce allowed:[]，
 *   t_59ee0cf4：默认 body 已省略 allowed 键=不限制，启用即可用）；
 * - 默认关：enabled/allow_write 默认 false，缺键=关闭（旧配置兼容）；
 * - 写工具三重闸门：allow_write 严格 true + 环境 FA_ALLOW_WRITE_TOOLS=true + 每次调用
 *   人工审批（privileged）——开启 allow_write 需显式风险确认；
 * - denied_hosts 永远优先于 allowed_hosts；allowed_hosts 留空=公网任意（仍强制 SSRF 检查）；
 * - 主机名语义实时预检与后端 http_request_config_errors 同源（错误文本逐字一致），
 *   发布期 schema 校验由 ConfigBodyEditor 的 validateConfigBody 兜底（本组件不重复造校验）。
 */
import { computed, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import {
  HTTP_REQUEST_HOSTS_MAX_ITEMS,
  HTTP_REQUEST_PER_RUN_MAX,
  HTTP_REQUEST_PER_RUN_MIN,
  HTTP_REQUEST_PORTS_DEFAULT,
  HTTP_REQUEST_PORTS_MAX_ITEMS,
  HTTP_REQUEST_REDIRECTS_MAX,
  HTTP_REQUEST_REDIRECTS_MIN,
  HTTP_REQUEST_RESPONSE_BYTES_MAX,
  HTTP_REQUEST_RESPONSE_BYTES_MIN,
  HTTP_REQUEST_TIMEOUT_MAX,
  HTTP_REQUEST_TIMEOUT_MIN,
  canonicalJsonString,
  httpRequestConfigErrors,
} from '@/utils/configSchema'

const props = defineProps<{ body: Record<string, unknown> | null }>()
const emit = defineEmits<{ (e: 'patch', section: Record<string, unknown>): void }>()

/** 运行期默认值（镜像 runtime/http_policy.py HttpPolicyConfig 字段默认） */
const DEFAULT_TIMEOUT_SECONDS = 10
const DEFAULT_MAX_RESPONSE_BYTES = HTTP_REQUEST_RESPONSE_BYTES_MAX
const DEFAULT_MAX_REDIRECTS = HTTP_REQUEST_REDIRECTS_MAX
const DEFAULT_MAX_REQUESTS_PER_RUN = 8

const WRITE_TOOL_RISK_TITLE = '开启写工具（高风险操作）'
const WRITE_TOOL_RISK_TEXT =
  '写工具 http_request_write（POST/PUT/PATCH/DELETE/OPTIONS）风险级别为 privileged：' +
  '每次调用都必须人工审批，且仅在服务端环境 FA_ALLOW_WRITE_TOOLS=true 时才会下发。' +
  '写操作可能修改外部系统数据（下单/改配置/删除资源），请确认目标主机可信、白名单已收紧后再开启。'

const enabled = ref(false)
const allowWrite = ref(false)
const allowedHosts = ref<string[]>([])
const deniedHosts = ref<string[]>([])
const allowedPorts = ref<number[]>([...HTTP_REQUEST_PORTS_DEFAULT])
const timeoutSeconds = ref(DEFAULT_TIMEOUT_SECONDS)
const maxResponseBytes = ref(DEFAULT_MAX_RESPONSE_BYTES)
const maxRedirects = ref(DEFAULT_MAX_REDIRECTS)
const maxRequestsPerRun = ref(DEFAULT_MAX_REQUESTS_PER_RUN)

function toolsSection(body: Record<string, unknown> | null): Record<string, unknown> {
  const tools = body?.tools
  return typeof tools === 'object' && tools !== null && !Array.isArray(tools)
    ? (tools as Record<string, unknown>)
    : {}
}

/** 从 body 初始化表单（外部 JSON 变化时重载；见 watch）。缺键/缺字段一律回落运行期默认。 */
function initFromBody(body: Record<string, unknown> | null): void {
  const section = toolsSection(body).http_request
  const o = typeof section === 'object' && section !== null && !Array.isArray(section)
    ? (section as Record<string, unknown>)
    : {}
  enabled.value = o.enabled === true
  allowWrite.value = o.allow_write === true
  allowedHosts.value = Array.isArray(o.allowed_hosts) ? o.allowed_hosts.map((h) => String(h)) : []
  deniedHosts.value = Array.isArray(o.denied_hosts) ? o.denied_hosts.map((h) => String(h)) : []
  allowedPorts.value = Array.isArray(o.allowed_ports)
    ? o.allowed_ports.map((p) => Number(p))
    : [...HTTP_REQUEST_PORTS_DEFAULT]
  timeoutSeconds.value = typeof o.timeout_seconds === 'number' ? o.timeout_seconds : DEFAULT_TIMEOUT_SECONDS
  maxResponseBytes.value = typeof o.max_response_bytes === 'number' ? o.max_response_bytes : DEFAULT_MAX_RESPONSE_BYTES
  maxRedirects.value = typeof o.max_redirects === 'number' ? o.max_redirects : DEFAULT_MAX_REDIRECTS
  maxRequestsPerRun.value = typeof o.max_requests_per_run === 'number' ? o.max_requests_per_run : DEFAULT_MAX_REQUESTS_PER_RUN
}

/** 表单当前状态对应的 http_request 段（显式写入全部字段；enabled=false 即关闭） */
function buildHttpRequest(): Record<string, unknown> {
  return {
    enabled: enabled.value,
    allow_write: allowWrite.value,
    allowed_hosts: [...allowedHosts.value],
    denied_hosts: [...deniedHosts.value],
    allowed_ports: [...allowedPorts.value],
    timeout_seconds: timeoutSeconds.value ?? DEFAULT_TIMEOUT_SECONDS,
    max_response_bytes: maxResponseBytes.value ?? DEFAULT_MAX_RESPONSE_BYTES,
    max_redirects: maxRedirects.value ?? DEFAULT_MAX_REDIRECTS,
    max_requests_per_run: maxRequestsPerRun.value ?? DEFAULT_MAX_REQUESTS_PER_RUN,
  }
}

/** body 中本组件负责的段（tools.http_request）规范化快照 */
function segmentOf(body: Record<string, unknown> | null): string {
  return canonicalJsonString(toolsSection(body).http_request ?? null)
}

let lastWritten = ''
watch(() => props.body, (b) => {
  const seg = segmentOf(b)
  // 外部 JSON 变化（示例插入/手改）且不是本组件刚写入的 → 重载表单；表单编辑中不打扰
  if (seg !== lastWritten) initFromBody(b)
}, { immediate: true })

/** 主机名语义实时预检（与后端 http_request_config_errors 同源；发布前拦截） */
const semanticErrors = computed<string[]>(() =>
  httpRequestConfigErrors({ tools: { http_request: buildHttpRequest() } }),
)

/** t_59ee0cf4（v1.3.5 FIX-TOOLS-ALLOWED-FE）：tools.allowed 白名单三态警示（M-02 镜像后端）。
 * 缺键/null = 不限制（无警示）；[] = 白名单空集 = 全部禁止（启用也不下发）；
 * [names] 不含本工具 = 白名单外不下发。仅启用态提示，不改 body——存量显式配置原样保留，
 * 由用户自行决定删键（不限制）或补白名单，组件不静默迁移语义。 */
const allowedRaw = computed<unknown>(() => toolsSection(props.body).allowed)
const allowedIsArray = computed(() => Array.isArray(allowedRaw.value))
const allowedNames = computed<string[]>(() =>
  allowedIsArray.value ? (allowedRaw.value as unknown[]).map((n) => String(n)) : [],
)
const denyAllWarning = computed(() => enabled.value && allowedIsArray.value && allowedNames.value.length === 0)
const missingTools = computed<string[]>(() => {
  if (!enabled.value || !allowedIsArray.value || allowedNames.value.length === 0) return []
  const needed = allowWrite.value ? ['http_request', 'http_request_write'] : ['http_request']
  return needed.filter((n) => !allowedNames.value.includes(n))
})
const unrestricted = computed(() => enabled.value && !allowedIsArray.value)

/** 写工具开关：开启需显式风险确认（取消则回弹） */
function onAllowWriteChange(val: string | number | boolean): void {
  if (val !== true) {
    allowWrite.value = false
    return
  }
  ElMessageBox.confirm(WRITE_TOOL_RISK_TEXT, WRITE_TOOL_RISK_TITLE, {
    confirmButtonText: '确认开启',
    cancelButtonText: '取消',
    type: 'warning',
  })
    .then(() => { allowWrite.value = true })
    .catch(() => { allowWrite.value = false })
}

function addHost(list: 'allowed' | 'denied'): void {
  const rows = list === 'allowed' ? allowedHosts : deniedHosts
  if (rows.value.length >= HTTP_REQUEST_HOSTS_MAX_ITEMS) {
    ElMessage.warning(`主机列表最多 ${HTTP_REQUEST_HOSTS_MAX_ITEMS} 项（后端 schema maxItems 同源）`)
    return
  }
  rows.value.push('')
}

function removeHost(list: 'allowed' | 'denied', i: number): void {
  const rows = list === 'allowed' ? allowedHosts : deniedHosts
  rows.value.splice(i, 1)
}

function addPort(): void {
  if (allowedPorts.value.length >= HTTP_REQUEST_PORTS_MAX_ITEMS) {
    ElMessage.warning(`端口列表最多 ${HTTP_REQUEST_PORTS_MAX_ITEMS} 项（后端 schema maxItems 同源）`)
    return
  }
  allowedPorts.value.push(443)
}

function removePort(i: number): void {
  allowedPorts.value.splice(i, 1)
}

/** 写入配置 body：tools 段合并 http_request（保留 allowed/denied/local_exec 等其余键）。
 * t_59ee0cf4：spread 只保留既有键——默认 body 无 allowed 键时 patch 也不写 allowed:[]，
 * 用户未显式设白名单则保持缺键（=不限制），启用即可用。 */
function apply(): void {
  if (!props.body) {
    ElMessage.warning('当前 JSON 无法解析，请先修正后再写入')
    return
  }
  const httpRequest = buildHttpRequest()
  lastWritten = canonicalJsonString(httpRequest)
  emit('patch', { tools: { ...toolsSection(props.body), http_request: httpRequest } })
  ElMessage.success('tools.http_request 已写入配置 body（发布前请通过下方 schema 校验）')
}
</script>

<template>
  <div class="http-tool-editor">
    <el-divider content-position="left">Agent HTTP 工具（tools.http_request，v1.2 F2）</el-divider>
    <el-alert
      v-if="!body"
      type="info"
      :closable="false"
      title="当前 JSON 无法解析，HTTP 工具表单暂不可用；请先修正 JSON。"
    />
    <template v-else>
      <el-form label-width="170px" class="http-form">
        <el-form-item label="启用 HTTP 工具">
          <el-switch v-model="enabled" data-test="http-enabled" />
          <span class="fa-muted http-hint">
            {{ enabled
              ? '已启用：下发只读工具 http_request（GET/HEAD，read_only）'
              : '默认关闭（enabled=false）：不下发任何 HTTP 工具；旧配置不带 tools.http_request 键同样视为关闭' }}
          </span>
        </el-form-item>
        <template v-if="enabled">
          <el-alert
            v-if="denyAllWarning"
            type="error"
            :closable="false"
            style="margin-bottom: 8px"
            data-test="http-allowed-deny-all"
          >
            <template #title>白名单全部禁止警示：tools.allowed=[]</template>
            <div>
              当前配置 tools.allowed=[]（空白名单 = 全部禁止）：即使已启用 http_request，工具也<b>不会下发、不会执行</b>。
              要「启用即可用」，请删除 allowed 键（= 不限制，允许所有已启用工具），或把 http_request 加入白名单；
              只有明确要「全部禁止」时才保留 []。
            </div>
          </el-alert>
          <el-alert
            v-else-if="missingTools.length"
            type="warning"
            :closable="false"
            style="margin-bottom: 8px"
            data-test="http-allowed-missing"
          >
            <template #title>白名单未包含 {{ missingTools.join(' / ') }}</template>
            <div>
              当前 tools.allowed 白名单 [{{ allowedNames.join(', ') }}] 不含 {{ missingTools.join(' / ') }}：
              白名单外的已启用工具不会下发。请把工具名加入 allowed，或删除 allowed 键（= 不限制）。
            </div>
          </el-alert>
          <el-alert
            v-else-if="unrestricted"
            type="info"
            :closable="false"
            style="margin-bottom: 8px"
            data-test="http-allowed-unrestricted"
          >
            <template #title>tools.allowed 未设置 = 不限制</template>
            <div>
              省略 allowed 键 = 允许所有已启用工具（启用即可用）；显式填工具名 = 白名单；
              只有明确要「全部禁止」才写 []（勿误填）。
            </div>
          </el-alert>
          <el-form-item label="允许写工具">
            <el-switch
              :model-value="allowWrite"
              data-test="http-allow-write"
              @change="onAllowWriteChange"
            />
            <span class="fa-muted http-hint">
              默认关闭（allow_write=false）。开启需风险确认：写工具为 privileged，每次调用必须人工审批。
            </span>
          </el-form-item>
          <el-alert
            v-if="allowWrite"
            type="error"
            :closable="false"
            style="margin-bottom: 8px"
            data-test="http-write-risk"
          >
            <template #title>写工具三重闸门（缺一不可）</template>
            <div>
              ① allow_write=true（本开关）；② 服务端环境 FA_ALLOW_WRITE_TOOLS=true（否则写工具不下发）；
              ③ 每次调用人工审批（risk_level=privileged）。写工具 http_request_write 支持
              POST/PUT/PATCH/DELETE/OPTIONS，可能修改外部系统数据，请收紧 allowed_hosts 后再使用。
            </div>
          </el-alert>

          <el-form-item label="主机白名单 allowed_hosts">
            <div class="host-list">
              <div v-for="(_h, i) in allowedHosts" :key="i" class="host-row" data-test="http-allowed-host-row">
                <el-input v-model="allowedHosts[i]" placeholder="如 api.example.com 或 *.example.com" style="width: 320px" data-test="http-allowed-host-input" />
                <el-button size="small" type="danger" plain data-test="http-allowed-host-remove" @click="removeHost('allowed', i)">删除</el-button>
              </div>
              <el-button size="small" :disabled="allowedHosts.length >= HTTP_REQUEST_HOSTS_MAX_ITEMS" data-test="http-allowed-host-add" @click="addHost('allowed')">新增主机</el-button>
              <p class="fa-muted http-hint-block">
                留空 = 公网任意主机（仍强制 SSRF 网段检查：私网/环回/链路本地/云元数据地址一律拒绝）；
                非空 = 白名单模式，仅允许列表内主机。最多 {{ HTTP_REQUEST_HOSTS_MAX_ITEMS }} 项、单项 ≤253 字符、归一后不得重复。
              </p>
            </div>
          </el-form-item>
          <el-form-item label="主机黑名单 denied_hosts">
            <div class="host-list">
              <div v-for="(_h, i) in deniedHosts" :key="i" class="host-row" data-test="http-denied-host-row">
                <el-input v-model="deniedHosts[i]" placeholder="如 internal.example.com" style="width: 320px" data-test="http-denied-host-input" />
                <el-button size="small" type="danger" plain data-test="http-denied-host-remove" @click="removeHost('denied', i)">删除</el-button>
              </div>
              <el-button size="small" :disabled="deniedHosts.length >= HTTP_REQUEST_HOSTS_MAX_ITEMS" data-test="http-denied-host-add" @click="addHost('denied')">新增主机</el-button>
              <p class="fa-muted http-hint-block">
                <strong>denied_hosts 永远优先于 allowed_hosts</strong>：同时命中白/黑名单的主机一律拒绝。约束同白名单。
              </p>
            </div>
          </el-form-item>
          <el-form-item label="端口白名单 allowed_ports">
            <div class="host-list">
              <div v-for="(_p, i) in allowedPorts" :key="i" class="host-row" data-test="http-port-row">
                <el-input-number v-model="allowedPorts[i]" :min="1" :max="65535" data-test="http-port-input" />
                <el-button size="small" type="danger" plain data-test="http-port-remove" @click="removePort(i)">删除</el-button>
              </div>
              <el-button size="small" :disabled="allowedPorts.length >= HTTP_REQUEST_PORTS_MAX_ITEMS" data-test="http-port-add" @click="addPort">新增端口</el-button>
              <p class="fa-muted http-hint-block">
                默认 [80, 443]；其他端口必须显式配置。1~{{ HTTP_REQUEST_PORTS_MAX_ITEMS }} 项、1~65535、不得重复、不得为空。
              </p>
            </div>
          </el-form-item>
          <el-form-item label="超时（秒）">
            <el-input-number v-model="timeoutSeconds" :min="HTTP_REQUEST_TIMEOUT_MIN" :max="HTTP_REQUEST_TIMEOUT_MAX" :value-on-clear="DEFAULT_TIMEOUT_SECONDS" data-test="http-timeout" />
            <span class="fa-muted http-hint">范围 {{ HTTP_REQUEST_TIMEOUT_MIN }}~{{ HTTP_REQUEST_TIMEOUT_MAX }}，默认 {{ DEFAULT_TIMEOUT_SECONDS }}；只能收紧不能放宽</span>
          </el-form-item>
          <el-form-item label="响应体上限（字节）">
            <el-input-number v-model="maxResponseBytes" :min="HTTP_REQUEST_RESPONSE_BYTES_MIN" :max="HTTP_REQUEST_RESPONSE_BYTES_MAX" :step="1024" :value-on-clear="DEFAULT_MAX_RESPONSE_BYTES" data-test="http-max-bytes" />
            <span class="fa-muted http-hint">范围 {{ HTTP_REQUEST_RESPONSE_BYTES_MIN }}~{{ HTTP_REQUEST_RESPONSE_BYTES_MAX }}（256 KiB），默认 {{ DEFAULT_MAX_RESPONSE_BYTES }}；超出截断并标 truncated</span>
          </el-form-item>
          <el-form-item label="最大重定向跳数">
            <el-input-number v-model="maxRedirects" :min="HTTP_REQUEST_REDIRECTS_MIN" :max="HTTP_REQUEST_REDIRECTS_MAX" :value-on-clear="DEFAULT_MAX_REDIRECTS" data-test="http-max-redirects" />
            <span class="fa-muted http-hint">范围 {{ HTTP_REQUEST_REDIRECTS_MIN }}~{{ HTTP_REQUEST_REDIRECTS_MAX }}，默认 {{ DEFAULT_MAX_REDIRECTS }}；每跳重过 SSRF 检查</span>
          </el-form-item>
          <el-form-item label="单 run 出网预算（次）">
            <el-input-number v-model="maxRequestsPerRun" :min="HTTP_REQUEST_PER_RUN_MIN" :max="HTTP_REQUEST_PER_RUN_MAX" :value-on-clear="DEFAULT_MAX_REQUESTS_PER_RUN" data-test="http-per-run" />
            <span class="fa-muted http-hint">范围 {{ HTTP_REQUEST_PER_RUN_MIN }}~{{ HTTP_REQUEST_PER_RUN_MAX }}，默认 {{ DEFAULT_MAX_REQUESTS_PER_RUN }}；读/写工具共享预算</span>
          </el-form-item>
        </template>
      </el-form>

      <el-alert type="info" :closable="false" style="margin-top: 8px" data-test="http-host-semantics">
        <template #title>主机名书写规则（与后端发布前校验同源）</template>
        <div>
          只写主机名，不带 scheme/路径/端口/方括号；只允许精确主机或 <code>*.example.com</code> 前缀通配
          （裸 <code>*</code>、<code>a*b</code>、<code>example.*</code> 一律拒绝）；标签不得以 - 开头/结尾；
          中文等 IDN 主机必须能转 punycode；同一列表内大小写/末尾点归一后重复会被拒绝。
        </div>
      </el-alert>
      <el-alert
        v-if="semanticErrors.length"
        type="error"
        :closable="false"
        style="margin-top: 8px"
        data-test="http-semantic-errors"
      >
        <template #title>主机名语义预检：{{ semanticErrors.length }} 个错误（与后端 http_request_config_errors 同源，发布前必须修正）</template>
        <ul class="http-error-list">
          <li v-for="(e, i) in semanticErrors" :key="i" class="fa-mono">{{ e }}</li>
        </ul>
      </el-alert>

      <el-button type="primary" style="margin-top: 8px" data-test="http-apply" @click="apply">写入配置 body</el-button>
    </template>
  </div>
</template>

<style scoped lang="scss">
.http-tool-editor {
  margin-top: 12px;
  padding: 8px 12px 12px;
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 6px;
}
.http-form { margin-top: 8px; }
.http-hint { margin-left: 8px; font-size: 12px; }
.http-hint-block { margin: 6px 0 0; font-size: 12px; line-height: 1.6; }
.host-list { width: 100%; }
.host-row {
  display: flex;
  gap: 6px;
  align-items: center;
  padding: 4px 0;
}
.http-error-list {
  margin: 6px 0 0;
  padding-left: 20px;
  font-size: 12px;
  line-height: 1.8;
}
</style>