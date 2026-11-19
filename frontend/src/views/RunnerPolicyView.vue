<script setup lang="ts">
/** UI-12 Runner 策略：全局默认 + Runtime 覆盖（三级继承来源展示，CFG-004） */
import { onMounted, reactive, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { configApi } from '@/api/modules/config'
import { runtimesApi } from '@/api/modules/runtimes'
import { errorMessage } from '@/composables/useAsyncData'
import { useAuthStore } from '@/stores/auth'
import { validateRunnerPolicy } from '@/utils/validation'
import PageState from '@/components/PageState.vue'
import type { RunnerMode, RunnerPolicy, RuntimeInfo } from '@/api/types'

const auth = useAuthStore()
const canEdit = auth.hasPermission('config:edit')

const MODE_LABELS: Record<RunnerMode, string> = {
  direct: 'Direct（单轮直答，无工具）',
  fast_tool: 'Fast Tool（快速工具模式）',
  complex: 'Complex（复杂多轮模式）',
}

// --- 全局默认策略 -------------------------------------------------------------
const globalLoading = ref(false)
const globalError = ref<string | null>(null)
const globalSaving = ref(false)
const globalErrors = ref<Record<string, string>>({})
const globalPolicy = reactive<RunnerPolicy>({
  mode: 'fast_tool',
  max_model_calls: 6,
  max_tool_rounds: 3,
  max_recovery_calls: 1,
  max_visible_tools: 20,
  max_tool_result_bytes: 65536,
})
const orgLimit = ref(20)

async function loadGlobal(): Promise<void> {
  globalLoading.value = true
  globalError.value = null
  try {
    const p = await configApi.runner.getGlobal()
    Object.assign(globalPolicy, p)
  } catch (e) {
    globalError.value = errorMessage(e)
  } finally {
    globalLoading.value = false
  }
}

async function saveGlobal(): Promise<void> {
  const errors = validateRunnerPolicy(globalPolicy, orgLimit.value)
  globalErrors.value = errors
  if (Object.keys(errors).length > 0) return
  globalSaving.value = true
  try {
    const saved = await configApi.runner.saveGlobal({ ...globalPolicy })
    Object.assign(globalPolicy, saved)
    ElMessage.success('全局默认策略已保存（仅影响未设置覆盖的 Runtime）')
  } catch (e) {
    ElMessage.error(errorMessage(e))
  } finally {
    globalSaving.value = false
  }
}

// --- Runtime 覆盖 -------------------------------------------------------------
const runtimes = ref<RuntimeInfo[]>([])
const selectedRuntimeId = ref<string | null>(null)
const overrideLoading = ref(false)
const overrideError = ref<string | null>(null)
const overrideSaving = ref(false)
const overrideErrors = ref<Record<string, string>>({})
const hasOverride = ref(false)
const overridePolicy = reactive<RunnerPolicy>({ ...globalPolicy })

const selectedRuntime = () => runtimes.value.find((r) => r.id === selectedRuntimeId.value) ?? null

async function loadOverride(): Promise<void> {
  if (!selectedRuntimeId.value) return
  overrideLoading.value = true
  overrideError.value = null
  try {
    const p = await configApi.runner.getOverride(selectedRuntimeId.value)
    if (p) {
      hasOverride.value = true
      Object.assign(overridePolicy, p)
    } else {
      hasOverride.value = false
      Object.assign(overridePolicy, globalPolicy)
    }
  } catch (e) {
    overrideError.value = errorMessage(e)
  } finally {
    overrideLoading.value = false
  }
}

watch(selectedRuntimeId, () => void loadOverride())

/** direct 模式联动：max_tool_rounds 必须为 0（§6.4） */
function onModeChange(policy: RunnerPolicy): void {
  if (policy.mode === 'direct') policy.max_tool_rounds = 0
}

async function saveOverride(): Promise<void> {
  if (!selectedRuntimeId.value) return
  const errors = validateRunnerPolicy(overridePolicy, orgLimit.value)
  overrideErrors.value = errors
  if (Object.keys(errors).length > 0) return
  overrideSaving.value = true
  try {
    const saved = await configApi.runner.saveOverride(selectedRuntimeId.value, { ...overridePolicy })
    Object.assign(overridePolicy, saved)
    hasOverride.value = true
    ElMessage.success('Runtime 覆盖策略已保存')
  } catch (e) {
    ElMessage.error(errorMessage(e))
  } finally {
    overrideSaving.value = false
  }
}

async function resetOverride(): Promise<void> {
  if (!selectedRuntimeId.value) return
  overrideSaving.value = true
  try {
    await configApi.runner.resetOverride(selectedRuntimeId.value)
    hasOverride.value = false
    Object.assign(overridePolicy, globalPolicy)
    ElMessage.success('已恢复为全局默认策略')
  } catch (e) {
    ElMessage.error(errorMessage(e))
  } finally {
    overrideSaving.value = false
  }
}

onMounted(async () => {
  await loadGlobal()
  try {
    runtimes.value = (await runtimesApi.list({ page_size: 200 })).items
  } catch {
    runtimes.value = []
  }
})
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

    <el-row :gutter="16">
      <el-col :span="12">
        <el-card class="fa-card">
          <template #header>
            <div style="display: flex; justify-content: space-between; align-items: center">
              <span>全局默认策略</span>
              <el-tag type="info" size="small">来源：global_default</el-tag>
            </div>
          </template>
          <PageState :loading="globalLoading" :error="globalError" @retry="loadGlobal">
            <el-form label-width="150px" :disabled="!canEdit">
              <el-form-item label="运行模式" :error="globalErrors.mode">
                <el-select v-model="globalPolicy.mode" style="width: 100%" @change="onModeChange(globalPolicy)">
                  <el-option v-for="(label, m) in MODE_LABELS" :key="m" :label="label" :value="m" />
                </el-select>
              </el-form-item>
              <el-form-item label="最大模型调用数" :error="globalErrors.max_model_calls">
                <el-input-number v-model="globalPolicy.max_model_calls" :min="1" :max="orgLimit" />
                <span class="fa-muted" style="margin-left: 8px">1 ~ {{ orgLimit }}（组织上限）</span>
              </el-form-item>
              <el-form-item label="最大工具轮数" :error="globalErrors.max_tool_rounds">
                <el-input-number v-model="globalPolicy.max_tool_rounds" :min="0" :max="10" :disabled="globalPolicy.mode === 'direct'" />
              </el-form-item>
              <el-form-item label="最大恢复调用数" :error="globalErrors.max_recovery_calls">
                <el-input-number v-model="globalPolicy.max_recovery_calls" :min="0" :max="5" />
              </el-form-item>
              <el-form-item label="最大可见工具数" :error="globalErrors.max_visible_tools">
                <el-input-number v-model="globalPolicy.max_visible_tools" :min="0" :max="50" />
              </el-form-item>
              <el-form-item label="工具结果上限" :error="globalErrors.max_tool_result_bytes">
                <el-input-number v-model="globalPolicy.max_tool_result_bytes" :min="1024" :max="1048576" :step="1024" />
                <span class="fa-muted" style="margin-left: 8px">字节</span>
              </el-form-item>
              <el-form-item label="组织调用上限">
                <el-input-number v-model="orgLimit" :min="1" :max="20" />
              </el-form-item>
              <el-form-item v-if="canEdit">
                <el-button type="primary" :loading="globalSaving" @click="saveGlobal">保存全局默认</el-button>
              </el-form-item>
            </el-form>
          </PageState>
        </el-card>
      </el-col>

      <el-col :span="12">
        <el-card class="fa-card">
          <template #header>
            <div style="display: flex; justify-content: space-between; align-items: center">
              <span>Runtime 覆盖</span>
              <el-tag :type="hasOverride ? 'warning' : 'info'" size="small">
                来源：{{ hasOverride ? 'runtime_override' : 'global_default（继承）' }}
              </el-tag>
            </div>
          </template>
          <el-select
            v-model="selectedRuntimeId"
            placeholder="选择 Runtime"
            filterable
            style="width: 100%; margin-bottom: 12px"
          >
            <el-option v-for="r in runtimes" :key="r.id" :label="`${r.name}（${r.status}）`" :value="r.id" />
          </el-select>
          <el-empty v-if="!selectedRuntimeId" description="选择 Runtime 后查看 / 编辑其覆盖策略" :image-size="60" />
          <PageState v-else :loading="overrideLoading" :error="overrideError" @retry="loadOverride">
            <el-alert
              v-if="!hasOverride"
              type="info"
              :closable="false"
              title="该 Runtime 未设置覆盖，当前展示继承自全局默认的值；保存后将创建覆盖。"
              style="margin-bottom: 12px"
            />
            <el-form label-width="150px" :disabled="!canEdit">
              <el-form-item label="运行模式" :error="overrideErrors.mode">
                <el-select v-model="overridePolicy.mode" style="width: 100%" @change="onModeChange(overridePolicy)">
                  <el-option v-for="(label, m) in MODE_LABELS" :key="m" :label="label" :value="m" />
                </el-select>
              </el-form-item>
              <el-form-item label="最大模型调用数" :error="overrideErrors.max_model_calls">
                <el-input-number v-model="overridePolicy.max_model_calls" :min="1" :max="orgLimit" />
              </el-form-item>
              <el-form-item label="最大工具轮数" :error="overrideErrors.max_tool_rounds">
                <el-input-number v-model="overridePolicy.max_tool_rounds" :min="0" :max="10" :disabled="overridePolicy.mode === 'direct'" />
              </el-form-item>
              <el-form-item label="最大恢复调用数" :error="overrideErrors.max_recovery_calls">
                <el-input-number v-model="overridePolicy.max_recovery_calls" :min="0" :max="5" />
              </el-form-item>
              <el-form-item label="最大可见工具数" :error="overrideErrors.max_visible_tools">
                <el-input-number v-model="overridePolicy.max_visible_tools" :min="0" :max="50" />
              </el-form-item>
              <el-form-item label="工具结果上限" :error="overrideErrors.max_tool_result_bytes">
                <el-input-number v-model="overridePolicy.max_tool_result_bytes" :min="1024" :max="1048576" :step="1024" />
              </el-form-item>
              <el-form-item v-if="canEdit">
                <el-button type="primary" :loading="overrideSaving" @click="saveOverride">保存覆盖</el-button>
                <el-button v-if="hasOverride" :loading="overrideSaving" @click="resetOverride">恢复全局默认</el-button>
              </el-form-item>
            </el-form>
            <p v-if="selectedRuntime()" class="fa-muted">
              目标：{{ selectedRuntime()?.name }}（{{ selectedRuntime()?.node_name }} / {{ selectedRuntime()?.profile_name }}）
            </p>
          </PageState>
        </el-card>
      </el-col>
    </el-row>
  </div>
</template>