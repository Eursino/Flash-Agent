<script setup lang="ts">
/** Runtime 分组管理（§6.1）：列表 / 创建 / 删除 */
import { onMounted, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { runtimesApi } from '@/api/modules/runtimes'
import { useAsyncData, errorMessage } from '@/composables/useAsyncData'
import { useAuthStore } from '@/stores/auth'
import { formatDateTime } from '@/utils/format'
import PageState from '@/components/PageState.vue'
import type { Page, RuntimeGroup, RuntimeInfo } from '@/api/types'

const auth = useAuthStore()
const list = useAsyncData<Page<RuntimeGroup>>(
  () => runtimesApi.groups.list(),
  (p) => p.items.length === 0,
)
const runtimes = ref<RuntimeInfo[]>([])

onMounted(async () => {
  await list.reload()
  try {
    runtimes.value = (await runtimesApi.list({ page_size: 200 })).items
  } catch {
    runtimes.value = []
  }
})

const createVisible = ref(false)
const form = reactive({ name: '', description: '', member_ids: [] as string[] })
const saving = ref(false)

async function create(): Promise<void> {
  if (!form.name.trim()) {
    ElMessage.warning('请输入分组名称')
    return
  }
  saving.value = true
  try {
    // RuntimeGroupCreate 仅 {name,description}（无 member_ids）；成员经 /members 端点添加
    const created = await runtimesApi.groups.create({
      name: form.name.trim(),
      description: form.description,
    })
    if (form.member_ids.length > 0) {
      await runtimesApi.groups.addMembers(created.id, form.member_ids)
    }
    ElMessage.success('分组已创建')
    createVisible.value = false
    form.name = ''
    form.description = ''
    form.member_ids = []
    await list.reload()
  } catch (e) {
    ElMessage.error(errorMessage(e))
  } finally {
    saving.value = false
  }
}

async function remove(row: RuntimeGroup): Promise<void> {
  try {
    await ElMessageBox.confirm(`确认删除分组「${row.name}」？组内 Runtime 不会被删除。`, '删除分组', {
      type: 'warning',
    })
  } catch {
    return
  }
  try {
    await runtimesApi.groups.remove(row.id)
    ElMessage.success('已删除')
    await list.reload()
  } catch (e) {
    ElMessage.error(errorMessage(e))
  }
}
</script>

<template>
  <div class="fa-page">
    <div class="fa-page-header">
      <div>
        <h2 class="fa-page-title">Runtime 分组</h2>
        <p class="fa-page-desc">资源组用于配置模板继承与角色授权范围</p>
      </div>
      <el-button
        v-if="auth.hasPermission('runtimes:write')"
        type="primary"
        :icon="'Plus'"
        @click="createVisible = true"
      >
        新建分组
      </el-button>
    </div>

    <el-card shadow="never">
      <PageState
        :loading="list.loading.value"
        :error="list.error.value"
        :empty="list.isEmpty.value"
        empty-text="暂无分组"
        @retry="list.reload()"
      >
        <el-table :data="list.data.value?.items ?? []" border>
          <el-table-column prop="name" label="名称" min-width="160" />
          <el-table-column prop="description" label="描述" min-width="220" />
          <el-table-column prop="member_count" label="成员数" width="90" />
          <el-table-column label="创建时间" width="170">
            <template #default="{ row }">{{ formatDateTime(row.created_at) }}</template>
          </el-table-column>
          <el-table-column v-if="auth.hasPermission('runtimes:write')" label="操作" width="90">
            <template #default="{ row }">
              <el-button link type="danger" size="small" @click="remove((row as RuntimeGroup))">删除</el-button>
            </template>
          </el-table-column>
        </el-table>
      </PageState>
    </el-card>

    <el-dialog v-model="createVisible" title="新建分组" width="520px" destroy-on-close>
      <el-form label-width="90px">
        <el-form-item label="名称" required>
          <el-input v-model="form.name" maxlength="100" placeholder="如：客服一组" />
        </el-form-item>
        <el-form-item label="描述">
          <el-input v-model="form.description" type="textarea" :rows="2" />
        </el-form-item>
        <el-form-item label="成员">
          <el-select v-model="form.member_ids" multiple filterable placeholder="选择 Runtime" style="width: 100%">
            <el-option v-for="r in runtimes" :key="r.id" :label="r.name" :value="r.id" />
          </el-select>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="createVisible = false">取消</el-button>
        <el-button type="primary" :loading="saving" @click="create">创建</el-button>
      </template>
    </el-dialog>
  </div>
</template>