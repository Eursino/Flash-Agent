<script setup lang="ts">
/**
 * UI-12 Runner 策略：全局默认 + Runtime 覆盖（三级继承，CFG-004）。
 * 显式降级（M-09）：/runner-policy/* 全族后端未实现（API 层抛 CapabilityUnavailableError）。
 * 本页保留 §6.4 字段表单作为只读预览（内置默认值），所有读写操作禁用并明示“后端能力未就绪”；
 * 禁止用 mock 假装有该能力。Runtime 选择器仍走真实 GET /runtimes。
 */
import { onMounted, ref } from 'vue'
import { runtimesApi } from '@/api/modules/runtimes'
import { useAuthStore } from '@/stores/auth'
import { deviceStatusDisplay } from '@/utils/stateMachine'
import PageState from '@/components/PageState.vue'
import type { RunnerMode, RuntimeInfo } from '@/api/types'

const auth = useAuthStore()
const canEdit = auth.hasPermission('configs:write')

const MODE_LABELS: Record<RunnerMode, string> = {
  direct: 'Direct（单轮直答，无工具）',
  fast_tool: 'Fast Tool（快速工具模式）',
  complex: 'Complex（复杂多轮模式）',
}

/** §6.4 字段预览模型（FE 本地，非后端契约；后端 /runner-policy 未实现） */
interface PolicyPreview {
  mode: RunnerMode
  max_model_calls: number
  max_tool_rounds: number
  max_recovery_calls: number
  max_visible_tools: number
  enable_thinking: boolean
  reasoning_effort: string
  timeout_seconds: number
  max_output_tokens: number
  temperature: number
}

const DEFAULT_POLICY: PolicyPreview = {
  mode: 'fast_tool',
  max_model_calls: 6,
  max_tool_rounds: 3,
  max_recovery_calls: 1,
  max_visible_tools: 20,
  enable_thinking: false,
  reasoning_effort: 'none',
  timeout_seconds: 120,
  max_output_tokens: 4096,
  temperature: 0.7,
}

const globalPolicy = ref<PolicyPreview>({ ...DEFAULT_POLICY })
const overridePolicy = ref<PolicyPreview>({ ...DEFAULT_POLICY })

// --- Runtime 选择（真实端点） ---------------------------------------------------
const runtimes = ref<RuntimeInfo[]>([])
const runtimesLoading = ref(false)
const runtimesError = ref<string | null>(null)
const selectedRuntimeId = ref<string | null>(null)

async function loadRuntimes(): Promise<void> {
  runtimesLoading.value = true
  runtimesError.value = null
  try {
    runtimes.value = (await runtimesApi.list({ page_size: 200 })).items
  } catch (e) {
    runtimesError.value = e instanceof Error ? e.message : 'Runtime 列表加载失败'
  } finally {
    runtimesLoading.value = false
  }
}

onMounted(() => void loadRuntimes())
</script>

<template>
  <div class="fa-page">
    <div class="fa-page-header">
      <div>
        <h2 class="fa-page-title">Runner 策略</h2>
        <p class="fa-page-desc">
          三级继承：内置默认 → 全局默认 → Runtime 覆盖（CFG-002/004）。
          direct 模式 max_tool_rounds 必须为 0；max_model_calls 范围 1~20。
        </p>
      </div>
    </div>

    <el-alert
      type="warning"
      :closable="false"
      title="后端能力未就绪：/runner-policy 系列端点尚未实现（M-09）。以下表单为需求 §6.4 字段的只读预览（内置默认值），保存/覆盖操作已禁用，待后端对齐后启用。"
      style="margin-bottom: 16px"
    />

    <el-row :gutter="16">
      <el-col :span="12">
        <el-card class="fa-card">
          <template #header>
            <div style="display: flex; justify-content: space-between; align-items: center">
              <span>全局默认策略（预览）</span>
              <el-tag type="info" size="small">来源：builtin_default（预览）</el-tag>
            </div>
          </template>
          <el-form label-width="150px" disabled>
            <el-form-item label="运行模式">
              <el-select v-model="globalPolicy.mode" style="width: 100%">
                <el-option v-for="(label, m) in MODE_LABELS" :key="m" :label="label" :value="m" />
              </el-select>
            </el-form-item>
            <el-form-item label="最大模型调用数">
              <el-input-number v-model="globalPolicy.max_model_calls" :min="1" :max="20" />
              <span class="fa-muted" style="margin-left: 8px">1 ~ 20（组织上限）</span>
            </el-form-item>
            <el-form-item label="最大工具轮数">
              <el-input-number v-model="globalPolicy.max_tool_rounds" :min="0" :max="10" />
            </el-form-item>
            <el-form-item label="最大恢复调用数">
              <el-input-number v-model="globalPolicy.max_recovery_calls" :min="0" :max="5" />
            </el-form-item>
            <el-form-item label="最大可见工具数">
              <el-input-number v-model="globalPolicy.max_visible_tools" :min="0" :max="50" />
            </el-form-item>
            <el-form-item label="超时（秒）">
              <el-input-number v-model="globalPolicy.timeout_seconds" :min="1" :max="3600" />
            </el-form-item>
            <el-form-item v-if="canEdit">
              <el-button type="primary" disabled>保存全局默认（后端能力未就绪）</el-button>
            </el-form-item>
          </el-form>
        </el-card>
      </el-col>

      <el-col :span="12">
        <el-card class="fa-card">
          <template #header>
            <div style="display: flex; justify-content: space-between; align-items: center">
              <span>Runtime 覆盖（预览）</span>
              <el-tag type="info" size="small">来源：global_default（继承预览）</el-tag>
            </div>
          </template>
          <PageState :loading="runtimesLoading" :error="runtimesError" @retry="loadRuntimes">
            <el-select
              v-model="selectedRuntimeId"
              placeholder="选择 Runtime（真实列表）"
              filterable
              clearable
              style="width: 100%; margin-bottom: 12px"
            >
              <el-option
                v-for="r in runtimes"
                :key="r.id"
                :label="`${r.name}（${deviceStatusDisplay(r.status).label}）`"
                :value="r.id"
              />
            </el-select>
          </PageState>
          <el-empty v-if="!selectedRuntimeId" description="选择 Runtime 后预览其继承策略（覆盖读写未就绪）" :image-size="60" />
          <template v-else>
            <el-alert
              type="info"
              :closable="false"
              title="覆盖策略读取/保存端点未实现：当前展示继承自内置默认的预览值。"
              style="margin-bottom: 12px"
            />
            <el-form label-width="150px" disabled>
              <el-form-item label="运行模式">
                <el-select v-model="overridePolicy.mode" style="width: 100%">
                  <el-option v-for="(label, m) in MODE_LABELS" :key="m" :label="label" :value="m" />
                </el-select>
              </el-form-item>
              <el-form-item label="最大模型调用数">
                <el-input-number v-model="overridePolicy.max_model_calls" :min="1" :max="20" />
              </el-form-item>
              <el-form-item label="最大工具轮数">
                <el-input-number v-model="overridePolicy.max_tool_rounds" :min="0" :max="10" />
              </el-form-item>
              <el-form-item label="最大恢复调用数">
                <el-input-number v-model="overridePolicy.max_recovery_calls" :min="0" :max="5" />
              </el-form-item>
              <el-form-item label="最大可见工具数">
                <el-input-number v-model="overridePolicy.max_visible_tools" :min="0" :max="50" />
              </el-form-item>
              <el-form-item v-if="canEdit">
                <el-button type="primary" disabled>保存覆盖（后端能力未就绪）</el-button>
                <el-button disabled>恢复全局默认（后端能力未就绪）</el-button>
              </el-form-item>
            </el-form>
          </template>
        </el-card>
      </el-col>
    </el-row>
  </div>
</template>