<script setup lang="ts">
/** UI-17 用户与角色：用户列表、创建、角色绑定编辑（global / runtime_group / runtime 作用域）、
 *  启用/停用；最后一个系统管理员保护（服务端 LAST_ADMIN）。 */
import { onMounted, reactive, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { usersApi } from '@/api/modules/users'
import { runtimesApi } from '@/api/modules/runtimes'
import { useAsyncData, errorMessage } from '@/composables/useAsyncData'
import { useAuthStore } from '@/stores/auth'
import { ROLE_LABELS } from '@/utils/permissions'
import { formatDateTime } from '@/utils/format'
import PageState from '@/components/PageState.vue'
import type {
  Page, RoleCode, RuntimeGroup, RuntimeInfo, User, UserRoleBinding, UserStatus,
} from '@/api/types'

const auth = useAuthStore()
const canManage = auth.hasPermission('user:manage')
const ROLE_CODES = Object.keys(ROLE_LABELS) as RoleCode[]
const SCOPE_LABELS: Record<string, string> = {
  global: '全局', runtime_group: 'Runtime 组', runtime: '单个 Runtime',
}

const statusFilter = ref<UserStatus | ''>('')
const keyword = ref('')
const page = ref(1)
const pageSize = ref(20)

const list = useAsyncData<Page<User>>(
  () => usersApi.list({
    page: page.value, page_size: pageSize.value,
    status: statusFilter.value || undefined,
    keyword: keyword.value || undefined,
  }),
  (p) => p.items.length === 0,
)
watch(statusFilter, () => { page.value = 1; void list.reload() })

function search(): void {
  page.value = 1
  void list.reload()
}

// --- 作用域选项 ---------------------------------------------------------------
const runtimes = ref<RuntimeInfo[]>([])
const groups = ref<RuntimeGroup[]>([])
onMounted(async () => {
  await list.reload()
  if (canManage) {
    try { runtimes.value = (await runtimesApi.list({ page_size: 200 })).items } catch { /* 忽略 */ }
    try { groups.value = (await runtimesApi.groups.list()).items } catch { /* 忽略 */ }
  }
})

// --- 创建用户 ----------------------------------------------------------------
const createVisible = ref(false)
const creating = ref(false)
const createForm = reactive({
  username: '', display_name: '', password: '',
  roles: [{ role: 'viewer' as RoleCode, scope_type: 'global' as const, scope_id: '' }] as UserRoleBinding[],
})

function addCreateRole(): void {
  createForm.roles.push({ role: 'viewer', scope_type: 'global', scope_id: '' })
}

async function submitCreate(): Promise<void> {
  if (createForm.username.trim().length < 3) { ElMessage.warning('用户名至少 3 个字符'); return }
  if (createForm.password.length < 8) { ElMessage.warning('初始口令至少 8 个字符'); return }
  creating.value = true
  try {
    await usersApi.create({
      username: createForm.username.trim(),
      display_name: createForm.display_name.trim(),
      password: createForm.password,
      roles: createForm.roles,
    })
    ElMessage.success('用户已创建')
    createVisible.value = false
    createForm.username = ''
    createForm.display_name = ''
    createForm.password = ''
    createForm.roles = [{ role: 'viewer', scope_type: 'global', scope_id: '' }]
    await list.reload()
  } catch (e) {
    ElMessage.error(errorMessage(e))
  } finally {
    creating.value = false
  }
}

// --- 编辑角色 ----------------------------------------------------------------
const editVisible = ref(false)
const editing = ref(false)
const editUser = ref<User | null>(null)
const editRoles = ref<UserRoleBinding[]>([])
const editDisplayName = ref('')

function openEdit(u: User): void {
  editUser.value = u
  editRoles.value = u.roles.map((b) => ({ ...b }))
  editDisplayName.value = u.display_name
  editVisible.value = true
}

function scopeOptions(scopeType: string): Array<{ id: string; name: string }> {
  if (scopeType === 'runtime') return runtimes.value.map((r) => ({ id: r.id, name: r.name }))
  if (scopeType === 'runtime_group') return groups.value.map((g) => ({ id: g.id, name: g.name }))
  return []
}

async function submitEdit(): Promise<void> {
  if (!editUser.value) return
  editing.value = true
  try {
    await usersApi.update(editUser.value.id, {
      display_name: editDisplayName.value,
      roles: editRoles.value,
    })
    ElMessage.success('角色绑定已更新')
    editVisible.value = false
    await list.reload()
  } catch (e) {
    ElMessage.error(errorMessage(e))
  } finally {
    editing.value = false
  }
}

async function toggleStatus(u: User): Promise<void> {
  const next: UserStatus = u.status === 'active' ? 'disabled' : 'active'
  try {
    await ElMessageBox.confirm(
      next === 'disabled'
        ? `确认停用用户「${u.username}」？停用后其会话立即失效。`
        : `确认重新启用用户「${u.username}」？`,
      '用户状态变更',
      { type: 'warning', confirmButtonText: '确认', cancelButtonText: '取消' },
    )
  } catch { return }
  try {
    await usersApi.update(u.id, { status: next })
    ElMessage.success(next === 'disabled' ? '已停用' : '已启用')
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
        <h2 class="fa-page-title">用户与角色</h2>
        <p class="fa-page-desc">RBAC 六角色绑定（全局 / Runtime 组 / 单 Runtime 作用域）；前端仅展示层控制，服务端是权限权威（UI-17）</p>
      </div>
      <el-button v-if="canManage" type="primary" @click="createVisible = true">新建用户</el-button>
    </div>

    <div class="fa-toolbar">
      <el-input v-model="keyword" placeholder="用户名 / 姓名" style="width: 220px" clearable @keyup.enter="search" />
      <el-select v-model="statusFilter" clearable placeholder="状态" style="width: 120px">
        <el-option label="启用" value="active" />
        <el-option label="停用" value="disabled" />
      </el-select>
      <el-button @click="search">搜索</el-button>
    </div>

    <PageState :loading="list.loading.value" :error="list.error.value" :empty="list.isEmpty.value" empty-text="暂无用户" @retry="list.reload()">
      <el-table :data="list.data.value?.items ?? []" border stripe>
        <el-table-column prop="username" label="用户名" width="140" />
        <el-table-column prop="display_name" label="姓名" width="130" />
        <el-table-column label="状态" width="90">
          <template #default="{ row }">
            <el-tag :type="row.status === 'active' ? 'success' : 'info'" size="small">
              {{ row.status === 'active' ? '启用' : '停用' }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="角色绑定" min-width="280">
          <template #default="{ row }">
            <el-tag
              v-for="(b, i) in row.roles"
              :key="i"
              size="small"
              style="margin: 2px"
              :type="b.role === 'system_admin' ? 'danger' : 'primary'"
            >
              {{ ROLE_LABELS[b.role as RoleCode] ?? b.role }}
              <template v-if="b.scope_type !== 'global'">（{{ SCOPE_LABELS[b.scope_type] }}）</template>
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="最近登录" width="170">
          <template #default="{ row }">{{ formatDateTime(row.last_login_at) }}</template>
        </el-table-column>
        <el-table-column v-if="canManage" label="操作" width="170" fixed="right">
          <template #default="{ row }">
            <el-button link type="primary" @click="openEdit((row as User))">编辑角色</el-button>
            <el-button link :type="row.status === 'active' ? 'danger' : 'success'" @click="toggleStatus((row as User))">
              {{ row.status === 'active' ? '停用' : '启用' }}
            </el-button>
          </template>
        </el-table-column>
      </el-table>
      <el-pagination
        v-model:current-page="page"
        v-model:page-size="pageSize"
        :total="list.data.value?.total ?? 0"
        layout="total, sizes, prev, pager, next"
        style="margin-top: 12px; justify-content: flex-end"
        @current-change="list.reload()"
        @size-change="page = 1; list.reload()"
      />
    </PageState>

    <!-- 新建用户 -->
    <el-dialog v-model="createVisible" title="新建用户" width="640px" destroy-on-close>
      <el-form label-width="100px">
        <el-form-item label="用户名" required>
          <el-input v-model="createForm.username" placeholder="至少 3 个字符" maxlength="64" />
        </el-form-item>
        <el-form-item label="初始口令" required>
          <el-input v-model="createForm.password" type="password" show-password autocomplete="new-password" placeholder="至少 8 个字符" maxlength="128" />
        </el-form-item>
        <el-form-item label="姓名">
          <el-input v-model="createForm.display_name" maxlength="100" />
        </el-form-item>
        <el-form-item label="角色绑定">
          <div v-for="(b, i) in createForm.roles" :key="i" style="display: flex; gap: 8px; margin-bottom: 8px; width: 100%">
            <el-select v-model="b.role" style="width: 160px">
              <el-option v-for="r in ROLE_CODES" :key="r" :label="ROLE_LABELS[r]" :value="r" />
            </el-select>
            <el-select v-model="b.scope_type" style="width: 140px" @change="b.scope_id = ''">
              <el-option label="全局" value="global" />
              <el-option label="Runtime 组" value="runtime_group" />
              <el-option label="单 Runtime" value="runtime" />
            </el-select>
            <el-select v-if="b.scope_type !== 'global'" v-model="b.scope_id" filterable placeholder="选择作用域" style="flex: 1">
              <el-option v-for="o in scopeOptions(b.scope_type)" :key="o.id" :label="o.name" :value="o.id" />
            </el-select>
            <el-button :disabled="createForm.roles.length <= 1" @click="createForm.roles.splice(i, 1)">移除</el-button>
          </div>
          <el-button size="small" @click="addCreateRole">添加角色</el-button>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="createVisible = false">取消</el-button>
        <el-button type="primary" :loading="creating" @click="submitCreate">创建</el-button>
      </template>
    </el-dialog>

    <!-- 编辑角色 -->
    <el-dialog v-model="editVisible" :title="`编辑角色：${editUser?.username ?? ''}`" width="640px" destroy-on-close>
      <el-form label-width="100px">
        <el-form-item label="姓名">
          <el-input v-model="editDisplayName" maxlength="100" />
        </el-form-item>
        <el-form-item label="角色绑定">
          <div v-for="(b, i) in editRoles" :key="i" style="display: flex; gap: 8px; margin-bottom: 8px; width: 100%">
            <el-select v-model="b.role" style="width: 160px">
              <el-option v-for="r in ROLE_CODES" :key="r" :label="ROLE_LABELS[r]" :value="r" />
            </el-select>
            <el-select v-model="b.scope_type" style="width: 140px" @change="b.scope_id = ''">
              <el-option label="全局" value="global" />
              <el-option label="Runtime 组" value="runtime_group" />
              <el-option label="单 Runtime" value="runtime" />
            </el-select>
            <el-select v-if="b.scope_type !== 'global'" v-model="b.scope_id" filterable placeholder="选择作用域" style="flex: 1">
              <el-option v-for="o in scopeOptions(b.scope_type)" :key="o.id" :label="o.name" :value="o.id" />
            </el-select>
            <el-button :disabled="editRoles.length <= 1" @click="editRoles.splice(i, 1)">移除</el-button>
          </div>
          <el-button size="small" @click="editRoles.push({ role: 'viewer', scope_type: 'global', scope_id: '' })">添加角色</el-button>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="editVisible = false">取消</el-button>
        <el-button type="primary" :loading="editing" @click="submitEdit">保存</el-button>
      </template>
    </el-dialog>
  </div>
</template>