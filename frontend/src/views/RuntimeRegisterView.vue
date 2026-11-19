<script setup lang="ts">
/**
 * UI-05 Runtime 注册向导：Node/名称/分组 → 一次性 Token（仅显示一次）→ 检测上线。
 */
import { computed, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import { runtimesApi } from '@/api/modules/runtimes'
import { nodesApi } from '@/api/modules/nodes'
import { validateRuntimeName } from '@/utils/validation'
import { DEVICE_STATUS_DISPLAY } from '@/utils/stateMachine'
import { errorMessage } from '@/composables/useAsyncData'
import StatusTag from '@/components/StatusTag.vue'
import TokenOnceDialog from '@/components/TokenOnceDialog.vue'
import type { DeviceStatus, EnrollmentCreated, NodeInfo, RuntimeGroup, RuntimeInfo } from '@/api/types'

const router = useRouter()
const step = ref(0)
const nodes = ref<NodeInfo[]>([])
const groups = ref<RuntimeGroup[]>([])
const existingNames = ref<string[]>([])

const form = reactive({
  node_id: '',
  name: '',
  group_ids: [] as string[],
  tags: [] as string[],
})
const tagInput = ref('')
const creating = ref(false)
const nameError = ref('')

const created = ref<RuntimeInfo | null>(null)
const enrollment = ref<EnrollmentCreated | null>(null)
const tokenVisible = ref(false)

// 上线检测（有界轮询：3s × 40 次 = 2 分钟）
const detectStatus = ref<DeviceStatus | null>(null)
const detecting = ref(false)
const detectPolls = ref(0)
let detectTimer: ReturnType<typeof setTimeout> | null = null

onMounted(async () => {
  try {
    const [nodePage, groupPage, rtPage] = await Promise.all([
      nodesApi.list({ page_size: 100 }),
      runtimesApi.groups.list(),
      runtimesApi.list({ page_size: 200 }),
    ])
    nodes.value = nodePage.items
    groups.value = groupPage.items
    existingNames.value = rtPage.items.map((r) => r.name)
  } catch (e) {
    ElMessage.error(errorMessage(e))
  }
})

onBeforeUnmount(() => {
  if (detectTimer) clearTimeout(detectTimer)
})

const onlineNodes = computed(() => nodes.value.filter((n) => n.status === 'online' || n.status === 'degraded'))

function validate(): boolean {
  nameError.value = validateRuntimeName(form.name, existingNames.value) ?? ''
  if (nameError.value) return false
  if (!form.node_id) {
    ElMessage.warning('请选择目标 Node')
    return false
  }
  return true
}

async function createRuntime(): Promise<void> {
  if (!validate()) return
  creating.value = true
  try {
    created.value = await runtimesApi.create({
      name: form.name.trim(),
      node_id: form.node_id,
      group_ids: form.group_ids,
      tags: form.tags,
    })
    existingNames.value.push(created.value.name)
    enrollment.value = await runtimesApi.createEnrollment(created.value.id)
    step.value = 1
    tokenVisible.value = true
  } catch (e) {
    ElMessage.error(errorMessage(e))
  } finally {
    creating.value = false
  }
}

function addTag(): void {
  const t = tagInput.value.trim()
  if (t && !form.tags.includes(t)) form.tags.push(t)
  tagInput.value = ''
}

function onTokenSaved(): void {
  step.value = 2
  void detectOnce()
}

async function detectOnce(): Promise<void> {
  if (!created.value) return
  detecting.value = true
  try {
    const fresh = await runtimesApi.get(created.value.id)
    detectStatus.value = fresh.status
    created.value = fresh
    if (fresh.status === 'online' || fresh.status === 'degraded') {
      detecting.value = false
      ElMessage.success('Runtime 已上线')
      return
    }
  } catch (e) {
    ElMessage.error(errorMessage(e))
  }
  detectPolls.value += 1
  if (detectPolls.value < 40) {
    detectTimer = setTimeout(() => void detectOnce(), 3000)
  } else {
    detecting.value = false
    ElMessage.warning('2 分钟内未检测到上线，可稍后在列表页查看状态')
  }
}

function finish(): void {
  if (created.value) void router.push(`/runtimes/${created.value.id}`)
  else void router.push('/runtimes')
}
</script>

<template>
  <div class="fa-page">
    <div class="fa-page-header">
      <div>
        <h2 class="fa-page-title">Runtime 注册向导</h2>
        <p class="fa-page-desc">创建 Runtime → 获取一次性注册凭证 → 在目标 Node 部署并检测上线</p>
      </div>
    </div>

    <el-card shadow="never">
      <el-steps :active="step" finish-status="success" class="reg-steps">
        <el-step title="基本信息" description="Node / 名称 / 分组" />
        <el-step title="注册凭证" description="Token 仅显示一次" />
        <el-step title="检测上线" description="部署后自动检测" />
      </el-steps>

      <div v-if="step === 0" class="reg-form">
        <el-form label-width="110px" style="max-width: 640px">
          <el-form-item label="目标 Node" required>
            <el-select v-model="form.node_id" placeholder="选择在线 Node" style="width: 100%">
              <el-option
                v-for="n in onlineNodes"
                :key="n.id"
                :label="`${n.name}（${n.host_label}）`"
                :value="n.id"
              />
            </el-select>
            <div v-if="onlineNodes.length === 0" class="reg-hint">
              暂无在线 Node，请先在 Node 管理页登记并上线节点。
            </div>
          </el-form-item>
          <el-form-item label="Runtime 名称" required :error="nameError || undefined">
            <el-input v-model="form.name" maxlength="100" show-word-limit placeholder="1～100 字，组内不重复" />
          </el-form-item>
          <el-form-item label="资源组">
            <el-select v-model="form.group_ids" multiple placeholder="可多选" style="width: 100%">
              <el-option v-for="g in groups" :key="g.id" :label="g.name" :value="g.id" />
            </el-select>
          </el-form-item>
          <el-form-item label="标签">
            <el-tag
              v-for="t in form.tags"
              :key="t"
              closable
              class="reg-tag"
              @close="form.tags = form.tags.filter((x) => x !== t)"
            >
              {{ t }}
            </el-tag>
            <el-input
              v-model="tagInput"
              size="small"
              style="width: 160px"
              placeholder="输入后回车"
              @keyup.enter="addTag"
            />
          </el-form-item>
          <el-form-item>
            <el-button type="primary" :loading="creating" @click="createRuntime">创建并生成凭证</el-button>
            <el-button @click="router.push('/runtimes')">取消</el-button>
          </el-form-item>
        </el-form>
      </div>

      <div v-else-if="step === 1" class="reg-token-step">
        <el-alert type="warning" :closable="false" show-icon>
          凭证对话框已弹出。Token 仅显示一次，关闭后无法再次查看；请复制后在目标 Node 执行部署命令。
        </el-alert>
        <el-button type="primary" class="reg-next" @click="tokenVisible = true">重新打开凭证窗口</el-button>
        <p class="reg-hint">若已关闭且未保存，请回到列表为该 Runtime 重新生成凭证（旧凭证立即失效）。</p>
      </div>

      <div v-else class="reg-detect">
        <el-descriptions :column="1" border style="max-width: 560px">
          <el-descriptions-item label="Runtime">{{ created?.name }}（{{ created?.id }}）</el-descriptions-item>
          <el-descriptions-item label="当前状态">
            <StatusTag :display="detectStatus ? DEVICE_STATUS_DISPLAY[detectStatus] : null" />
            <span v-if="detecting" class="reg-detecting">检测中…（{{ detectPolls }}/40）</span>
          </el-descriptions-item>
        </el-descriptions>
        <div class="reg-detect-actions">
          <el-button :loading="detecting" @click="detectOnce">立即检测</el-button>
          <el-button type="primary" @click="finish">完成，查看详情</el-button>
        </div>
      </div>
    </el-card>

    <TokenOnceDialog v-model="tokenVisible" :enrollment="enrollment" @saved="onTokenSaved" />
  </div>
</template>

<style scoped lang="scss">
.reg-steps {
  margin-bottom: 24px;
}
.reg-form {
  padding-top: 8px;
}
.reg-hint {
  font-size: 12px;
  color: var(--fa-text-secondary);
  margin-top: 4px;
}
.reg-tag {
  margin-right: 6px;
}
.reg-token-step {
  max-width: 640px;
}
.reg-next {
  margin-top: 14px;
}
.reg-detecting {
  margin-left: 10px;
  color: var(--fa-text-secondary);
  font-size: 12px;
}
.reg-detect-actions {
  margin-top: 16px;
  display: flex;
  gap: 8px;
}
</style>