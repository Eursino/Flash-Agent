<script setup lang="ts">
/** t_8f643fc8（v1.3.5 LOCAL-EXEC-TOGGLE-FE）：tools.local_exec 免审批显性开关编辑器。
 *
 * 契约源 = backend c69d126（shared/protocols/config_schema.py::_LOCAL_EXEC_SCHEMA /
 * resolve_local_exec_settings）+ 人类裁决 UX：
 * - 读取归一走 resolveLocalExecSettings（与后端同一 fail-closed 口径）：缺键/旧 boolean/
 *   新对象三形态统一；旧 local_exec:true/false 显示为 {enabled, auto_approve:false}；
 * - 显性「免审批（自动执行）」el-switch 绑定 tools.local_exec.auto_approve：
 *   开=免审批自动执行（审计仍落盘 auto_approved=true）；关=每次审批（默认）；
 * - 开启态风险警示 / 关闭态「每次调用需人工审批」；
 * - enabled=false 时免审批不生效（runtime 按 enabled ∧ auto_approve 判定），开关禁用；
 * - 编辑一律回写对象格式 {enabled, auto_approve}；关 enabled 不静默丢 raw auto_approve；
 * - tools 段其余键 allowed/denied/max_tools_per_request/http_request 原样保留（合并非替换）；
 * - props 入 / emit 出，不直接改 props；发布期 schema 校验由 ConfigBodyEditor 的
 *   validateConfigBody 兜底（本组件不重复造校验）。
 */
import { computed } from 'vue'
import { resolveLocalExecSettings } from '@/utils/configSchema'

const props = defineProps<{ body: Record<string, unknown> | null }>()
const emit = defineEmits<{ (e: 'patch', section: Record<string, unknown>): void }>()

const AUTO_APPROVE_RISK_TEXT =
  '免审批后 runtime 可在容器内自主执行系统命令/安装应用，请确保容器隔离与审计；仅建议受控环境开启'
const APPROVAL_HINT = '每次调用需人工审批'

function toolsSection(body: Record<string, unknown> | null): Record<string, unknown> {
  const tools = body?.tools
  return typeof tools === 'object' && tools !== null && !Array.isArray(tools)
    ? (tools as Record<string, unknown>)
    : {}
}

/** 归一设置（镜像后端 resolve_local_exec_settings）：enabled + 生效态 auto_approve */
const settings = computed(() => resolveLocalExecSettings(props.body))

/** raw auto_approve（严格布尔 true 才算）：回写时保留用户原配置，关 enabled 不静默丢弃 */
const rawAutoApprove = computed(() => {
  const value = toolsSection(props.body).local_exec
  return typeof value === 'object' && value !== null && !Array.isArray(value)
    && (value as Record<string, unknown>).auto_approve === true
})

/** 回写对象格式（兼容升级）：tools 段合并，local_exec 整段替换为 {enabled, auto_approve} */
function writeLocalExec(enabled: boolean, autoApprove: boolean): void {
  emit('patch', {
    tools: { ...toolsSection(props.body), local_exec: { enabled, auto_approve: autoApprove } },
  })
}

function onEnabledChange(value: boolean | string | number): void {
  writeLocalExec(value === true, rawAutoApprove.value)
}

function onAutoApproveChange(value: boolean | string | number): void {
  writeLocalExec(settings.value.enabled, value === true)
}
</script>

<template>
  <div class="local-exec-editor">
    <el-divider content-position="left">本地执行工具（tools.local_exec，v1.3.5 免审批开关）</el-divider>
    <el-alert
      v-if="!body"
      type="info"
      :closable="false"
      title="当前 JSON 无法解析，local_exec 表单暂不可用；请先修正 JSON。"
    />
    <template v-else>
      <el-form label-width="170px" class="local-exec-form">
        <el-form-item label="启用本地执行工具">
          <el-switch
            :model-value="settings.enabled"
            data-test="local-exec-enabled"
            @change="onEnabledChange"
          />
          <span class="fa-muted local-exec-hint">
            {{ settings.enabled
              ? '已启用：local_exec 进入工具目录（risk_level=privileged）'
              : '已禁用：不下发 local_exec（旧写法 false 同义）' }}
          </span>
        </el-form-item>
        <el-form-item label="免审批（自动执行）">
          <el-switch
            :model-value="settings.auto_approve"
            :disabled="!settings.enabled"
            data-test="local-exec-auto-approve"
            @change="onAutoApproveChange"
          />
          <span class="fa-muted local-exec-hint">
            {{ !settings.enabled
              ? '工具已禁用，免审批不生效（runtime 按 enabled ∧ auto_approve 判定）'
              : settings.auto_approve
                ? '已开启：跳过审批挂起直接执行（审计仍落盘 auto_approved=true）'
                : '默认关闭：每次调用需人工审批' }}
          </span>
        </el-form-item>
      </el-form>
      <el-alert
        v-if="settings.auto_approve"
        type="warning"
        :closable="false"
        show-icon
        data-test="local-exec-auto-approve-risk"
        :title="AUTO_APPROVE_RISK_TEXT"
      />
      <p v-else class="fa-muted local-exec-approval-hint">{{ APPROVAL_HINT }}</p>
    </template>
  </div>
</template>

<style scoped lang="scss">
.local-exec-editor {
  margin-top: 8px;
}
.local-exec-form {
  margin-bottom: 4px;
}
.local-exec-hint {
  margin-left: 8px;
  font-size: 12px;
}
.local-exec-approval-hint {
  margin: 4px 0 0;
  font-size: 12px;
}
</style>
