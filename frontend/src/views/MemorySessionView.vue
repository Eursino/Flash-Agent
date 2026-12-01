<script setup lang="ts">
/** UI-11 Memory / Session 配置：历史上限、压缩策略、共享记忆；16K/32K 预算提示（CFG-006）
 *  编辑对象是配置版本的 session/memory 段：草稿保存不影响线上，发布走统一发布流程。 */
import { computed, onMounted, reactive, ref } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import { configApi } from '@/api/modules/config'
import { providersApi } from '@/api/modules/providers'
import { ApiError } from '@/api/client'
import { errorMessage } from '@/composables/useAsyncData'
import { useAuthStore } from '@/stores/auth'
import { configVersionDisplay } from '@/utils/stateMachine'
import { shortSha } from '@/utils/format'
import { num, str } from '@/utils/validation'
import PageState from '@/components/PageState.vue'
import StatusTag from '@/components/StatusTag.vue'
import type { ConfigBody, ConfigVersion, ProviderPreset, ValidateResult } from '@/api/types'

/** 自由 dict 安全取值：非法/缺失回退默认值（0 为合法数值，不能用 || 兜底） */
function optNum(v: unknown, d: number): number {
  const n = num(v)
  return Number.isNaN(n) ? d : n
}

const auth = useAuthStore()
const router = useRouter()
const canEdit = auth.hasPermission('configs:write')
const canValidate = auth.hasPermission('configs:write')
const canPublish = auth.hasPermission('configs:publish')

// --- 版本选择 ----------------------------------------------------------------
const versionsLoading = ref(false)
const versionsError = ref<string | null>(null)
const versions = ref<ConfigVersion[]>([])
const selectedId = ref<string | null>(null)
const version = ref<ConfigVersion | null>(null)
const providerPreset = ref<ProviderPreset | null>(null)
const bodyLoading = ref(false)
const bodyError = ref<string | null>(null)

async function loadVersions(): Promise<void> {
  versionsLoading.value = true
  versionsError.value = null
  try {
    versions.value = (await configApi.versions.list({ page_size: 100 })).items
    if (!selectedId.value && versions.value.length > 0) {
      selectedId.value = versions.value[0].id
      await loadBody()
    }
  } catch (e) {
    versionsError.value = errorMessage(e)
  } finally {
    versionsLoading.value = false
  }
}

async function loadBody(): Promise<void> {
  if (!selectedId.value) return
  bodyLoading.value = true
  bodyError.value = null
  try {
    // 后端无 GET /config-versions/{id}（显式降级）：列表 ConfigVersionOut 已含 body，直接取列表项
    const found = versions.value.find((v) => v.id === selectedId.value) ?? null
    version.value = found
    if (found?.body) {
      const b = found.body
      Object.assign(sessionForm, b.session ?? {})
      Object.assign(memoryForm, b.memory ?? {})
      // 上下文窗口属于 Provider 预设（ConfigBody.provider 仅保存 preset_ref）
      const presetRef = b.provider?.preset_ref
      if (typeof presetRef === 'string' && presetRef) {
        try {
          providerPreset.value = await providersApi.get(presetRef)
          // options 为自由 dict：num 安全取值，非法/缺失回落 32K
          const cw = num(providerPreset.value.options.context_window_tokens)
          contextWindow.value = Number.isFinite(cw) && cw > 0 ? cw : 32768
        } catch {
          providerPreset.value = null
        }
      } else {
        providerPreset.value = null
      }
    }
  } catch (e) {
    bodyError.value = errorMessage(e)
  } finally {
    bodyLoading.value = false
  }
}

// --- 表单 -------------------------------------------------------------------
const sessionForm = reactive({
  history_max_turns: 20,
  compression_threshold_tokens: 8192,
  isolation: 'per_user_conversation' as 'per_user_conversation' | 'per_conversation' | 'per_user',
  new_command_enabled: true,
})
const memoryForm = reactive({
  workspace_enabled: true,
  shared_enabled: false,
  shared_top_k: 5,
  shared_ttl_days: 30,
})
const contextWindow = ref(32768)

/** 16K / 32K 预算提示（UI-11 验收要点） */
const budgetHint = computed(() => {
  const cw = contextWindow.value
  const history = sessionForm.history_max_turns
  const threshold = sessionForm.compression_threshold_tokens
  const lines: string[] = []
  if (cw <= 16384) {
    lines.push('当前上下文窗口 ≤ 16K：建议 history_max_turns ≤ 10，压缩阈值 ≤ 4096，为系统提示词与工具结果预留空间。')
  } else if (cw <= 32768) {
    lines.push('当前上下文窗口 ≤ 32K：建议 history_max_turns ≤ 20，压缩阈值 ≤ 8192。')
  } else {
    lines.push('大上下文窗口：仍建议开启压缩，避免长会话成本失控。')
  }
  if (threshold >= cw * 0.5) {
    lines.push(`⚠ 压缩阈值（${threshold}）已占上下文窗口（${cw}）的 50% 以上，历史可能挤占输出预算。`)
  }
  if (history > 40) {
    lines.push(`⚠ 历史上限 ${history} 轮偏高，注意 TTFT 与 token 成本。`)
  }
  return lines
})

function applyBudgetPreset(tokens: number): void {
  contextWindow.value = tokens
  if (tokens === 16384) {
    sessionForm.history_max_turns = Math.min(sessionForm.history_max_turns, 10)
    sessionForm.compression_threshold_tokens = Math.min(sessionForm.compression_threshold_tokens, 4096)
  } else if (tokens === 32768) {
    sessionForm.history_max_turns = Math.min(sessionForm.history_max_turns, 20)
    sessionForm.compression_threshold_tokens = Math.min(sessionForm.compression_threshold_tokens, 8192)
  }
}

// --- 保存 / 校验 / 发布 --------------------------------------------------------
const saving = ref(false)
const validating = ref(false)
const validateResult = ref<ValidateResult | null>(null)

function buildBody(): ConfigBody | null {
  if (!version.value?.body) return null
  const body = JSON.parse(JSON.stringify(version.value.body)) as ConfigBody
  body.session = { ...sessionForm }
  body.memory = { ...memoryForm }
  return body
}

async function save(): Promise<void> {
  const body = buildBody()
  if (!body || !version.value) return
  saving.value = true
  try {
    if (version.value.status === 'draft') {
      // ConfigVersionPatch 乐观并发：If-Match = body_sha256 派生 etag（428/409）
      const updated = await configApi.versions.update(version.value.id, { body }, version.value.etag)
      version.value = updated
      ElMessage.success('草稿已保存（不影响线上）')
    } else {
      // ConfigVersionCreate 无 base_version_id：body 全量携带即“基于当前版本另存”
      const created = await configApi.versions.create({
        template_id: version.value.template_id,
        change_summary: 'Memory/Session 调整（控制台）',
        body,
      })
      ElMessage.success(`已基于当前版本创建草稿 v${created.version_no}（不影响线上）`)
      selectedId.value = created.id
      await loadVersions()
      await loadBody()
    }
    // 上下文窗口变更同步回 Provider 预设（ProviderPresetOut 无 etag：PATCH 不带 If-Match）
    if (
      providerPreset.value &&
      contextWindow.value !== num(providerPreset.value.options.context_window_tokens)
    ) {
      try {
        const o = providerPreset.value.options
        const effort = str(o.reasoning_effort)
        const vendor = str(o.vendor)
        providerPreset.value = await providersApi.update(providerPreset.value.id, {
          // BUG-001 契约对齐：options 一等字段且后端 PATCH 整体替换（不合并），
          // 必须携带完整规范 options（现值 + 默认兜底）；openapi-typescript 将带默认值
          // 字段生成为必填，仅展开自由 dict 无法通过类型检查。
          options: {
            context_window_tokens: contextWindow.value,
            timeout_ms: optNum(o.timeout_ms, 120000),
            max_tokens: optNum(o.max_tokens, 4096),
            temperature: optNum(o.temperature, 0.2),
            stream: typeof o.stream === 'boolean' ? o.stream : true,
            enable_thinking: typeof o.enable_thinking === 'boolean' ? o.enable_thinking : false,
            reasoning_effort: effort === 'low' || effort === 'medium' || effort === 'high' ? effort : 'none',
            // 契约裸 object 生成 Record<string, never> 过严：断言回实际值域（同 ProviderView）
            extra_params: (o.extra_params ?? {}) as Record<string, never>,
            ...(vendor === 'llama_cpp' || vendor === 'vllm' || vendor === 'strata' ||
            vendor === 'deepseek' || vendor === 'openai_compatible' || vendor === 'generic'
              ? { vendor }
              : {}),
          },
        })
      } catch (pe) {
        ElMessage.warning(`配置已保存，但 Provider 上下文窗口同步失败：${errorMessage(pe)}`)
      }
    }
    validateResult.value = null
  } catch (e) {
    if (e instanceof ApiError && e.code === 'ETAG_MISMATCH') {
      ElMessage.error('版本已被他人修改，请重新选择')
      await loadVersions()
    } else {
      ElMessage.error(errorMessage(e))
    }
  } finally {
    saving.value = false
  }
}

async function validate(): Promise<void> {
  if (!version.value) return
  validating.value = true
  try {
    validateResult.value = await configApi.versions.validate(version.value.id)
    if (validateResult.value.valid) ElMessage.success('校验通过')
  } catch (e) {
    ElMessage.error(errorMessage(e))
  } finally {
    validating.value = false
  }
}

function goPublish(): void {
  if (!version.value) return
  void router.push({ path: '/config-publish', query: { version: version.value.id } })
}

onMounted(loadVersions)
</script>

<template>
  <div class="fa-page">
    <div class="fa-page-header">
      <div>
        <h2 class="fa-page-title">Memory / Session 配置</h2>
        <p class="fa-page-desc">历史上限、压缩策略、会话隔离与共享记忆；保存为草稿不影响线上，发布走统一流程（CFG-006）</p>
      </div>
    </div>

    <div class="fa-toolbar">
      <span>配置版本：</span>
      <el-select v-model="selectedId" filterable style="width: 380px" :loading="versionsLoading" @change="loadBody">
        <el-option
          v-for="v in versions"
          :key="v.id"
          :label="`v${v.version_no} ${v.change_summary || shortSha(v.body_sha256)}（${configVersionDisplay(v.status).label}）`"
          :value="v.id"
        />
      </el-select>
      <StatusTag v-if="version" :display="configVersionDisplay(version.status)" />
      <el-button @click="loadVersions">刷新列表</el-button>
    </div>

    <PageState :loading="versionsLoading || bodyLoading" :error="versionsError ?? bodyError" @retry="loadVersions">
      <el-empty v-if="!version" description="暂无配置版本，请先在「配置发布」页创建" />
      <el-row v-else :gutter="16">
        <el-col :span="12">
          <el-card class="fa-card">
            <template #header>会话策略（session）</template>
            <el-form label-width="150px" :disabled="!canEdit">
              <el-form-item label="历史轮数上限">
                <el-input-number v-model="sessionForm.history_max_turns" :min="1" :max="200" />
              </el-form-item>
              <el-form-item label="压缩阈值 tokens">
                <el-input-number v-model="sessionForm.compression_threshold_tokens" :min="1024" :max="131072" :step="1024" />
              </el-form-item>
              <el-form-item label="会话隔离">
                <el-select v-model="sessionForm.isolation" style="width: 100%">
                  <el-option label="按用户 + 会话" value="per_user_conversation" />
                  <el-option label="按会话" value="per_conversation" />
                  <el-option label="按用户" value="per_user" />
                </el-select>
              </el-form-item>
              <el-form-item label="/new 命令">
                <el-switch v-model="sessionForm.new_command_enabled" />
                <span class="fa-muted" style="margin-left: 8px">允许用户开启新会话</span>
              </el-form-item>
            </el-form>
          </el-card>
          <el-card class="fa-card" style="margin-top: 16px">
            <template #header>记忆策略（memory）</template>
            <el-form label-width="150px" :disabled="!canEdit">
              <el-form-item label="工作区记忆">
                <el-switch v-model="memoryForm.workspace_enabled" />
              </el-form-item>
              <el-form-item label="共享记忆">
                <el-switch v-model="memoryForm.shared_enabled" />
              </el-form-item>
              <el-form-item label="共享 Top-K">
                <el-input-number v-model="memoryForm.shared_top_k" :min="1" :max="20" :disabled="!memoryForm.shared_enabled" />
              </el-form-item>
              <el-form-item label="共享 TTL（天）">
                <el-input-number v-model="memoryForm.shared_ttl_days" :min="1" :max="365" :disabled="!memoryForm.shared_enabled" />
              </el-form-item>
            </el-form>
          </el-card>
        </el-col>
        <el-col :span="12">
          <el-card class="fa-card">
            <template #header>上下文预算（16K / 32K 提示）</template>
            <el-form label-width="150px" :disabled="!canEdit">
              <el-form-item label="上下文窗口">
                <el-input-number v-model="contextWindow" :min="2048" :max="1048576" :step="1024" />
              </el-form-item>
              <el-form-item label="快捷预算">
                <el-button :type="contextWindow === 16384 ? 'primary' : 'default'" @click="applyBudgetPreset(16384)">16K 预算</el-button>
                <el-button :type="contextWindow === 32768 ? 'primary' : 'default'" @click="applyBudgetPreset(32768)">32K 预算</el-button>
              </el-form-item>
            </el-form>
            <el-alert
              v-for="(line, i) in budgetHint"
              :key="i"
              :type="line.startsWith('⚠') ? 'warning' : 'info'"
              :title="line"
              :closable="false"
              style="margin-bottom: 8px"
            />
          </el-card>
          <el-card class="fa-card" style="margin-top: 16px">
            <template #header>保存 / 校验 / 发布</template>
            <el-space wrap>
              <el-button v-if="canEdit" type="primary" :loading="saving" @click="save">
                {{ version.status === 'draft' ? '保存草稿' : '另存为新草稿' }}
              </el-button>
              <el-button v-if="canValidate" :loading="validating" @click="validate">校验</el-button>
              <el-button v-if="canPublish" type="success" @click="goPublish">去发布</el-button>
            </el-space>
            <template v-if="validateResult">
              <el-alert
                :type="validateResult.valid ? 'success' : 'error'"
                :title="validateResult.valid ? '校验通过' : `校验发现 ${validateResult.errors.length} 个问题`"
                :closable="false"
                style="margin-top: 12px"
              />
              <!-- ValidationOut.errors 为 string[]（M-06）：逐条展示 -->
              <el-table
                v-if="validateResult.errors.length"
                :data="validateResult.errors.map((m: string) => ({ message: m }))"
                size="small"
                style="margin-top: 8px"
              >
                <el-table-column prop="message" label="校验问题" />
              </el-table>
            </template>
          </el-card>
        </el-col>
      </el-row>
    </PageState>
  </div>
</template>