<script setup lang="ts">
/**
 * UI-17 用户与角色：用户列表、创建（扁平全局角色码）、启用/停用；最后一个系统管理员保护（服务端 LAST_ADMIN）。
 * 契约对齐（B-07）：
 *  - UserCreate.roles 为 string[]（角色码）；scope_type/scope_id 为 @default 必填字段
 *    （codegen 约定），创建时显式传 scope_type='global' / scope_id=''（全局角色）；
 *  - UserPatch 仅 {display_name, password, status}（无 roles）；口令 minLength=12；
 *  - UserOut 不返回 roles/grants → 列表不展示角色列（后端未上报，不伪造）；
 *  - 作用域角色绑定管理（/users/{id}/grants）后端未实现 → 显式降级提示。
 * keyword/status 过滤为当前页本地过滤（GET /users 仅 page/page_size，M-04）。
 */
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { usersApi } from '@/api/modules/users'
import { useAsyncData, errorMessage } from '@/composables/useAsyncData'
import { useAuthStore } from '@/stores/auth'
import { ROLE_LABELS } from '@/utils/permissions'
import { formatDateTime } from '@/utils/format'
import PageState from '@/components/PageState.vue'
import type { Page, RoleCode, User, UserStatus } from '@/api/types'

const auth = useAuthStore()
const canManage = auth.hasPermission('users:read')
const ROLE_CODES = Object.keys(ROLE_LABELS) as RoleCode[]

const statusFilter = ref<UserStatus | ''>('')
const keyword = ref('')
const page = ref(1)
const pageSize = ref(20)

const list = useAsyncData<Page<User>>(
  () => usersApi.list({ page: page.value, page_size: pageSize.value }),
  (p) => p.items.length === 0,
)

/** GET /users 仅分页：keyword/status 为当前页本地过滤（M-04，页面明示口径） */
const filteredItems = computed(() => {
  let items = list.data.value?.items ?? []
  if (statusFilter.value) items = items.filter((u) => u.status === statusFilter.value)
  const kw = keyword.value.trim().toLowerCase()
  if (kw) {
    items = items.filter(
      (u) => u.username.toLowerCase().includes(kw) || u.display_name.toLowerCase().includes(kw),
    )
  }
  return items
})

watch(statusFilter, () => { page.value = 1; void list.reload() })

function search(): void {
  page.value = 1
  void list.reload()
}

onMounted(async () => {
  await list.reload()
})

// --- 创建用户（UserCreate：roles 为扁平全局角色码 string[]，B-07） ---------------
const createVisible = ref(false)
const creating = ref(false)
const createForm = reactive({
  username: '', display_name: '', password: '',
  roles: ['viewer'] as string[],
})

async function submitCreate(): Promise<void> {
  if (createForm.username.trim().length < 3) { ElMessage.warning('用户名至少 3 个字符'); return }
  if (createForm.password.length < 12) { ElMessage.warning('初始口令至少 12 个字符（后端 minLength=12）'); return }
  if (createForm.roles.length === 0) { ElMessage.warning('至少选择一个角色'); return }
  creating.value = true
  try {
    await usersApi.create({
      username: createForm.username.trim(),
      display_name: createForm.display_name.trim(),
      password: createForm.password,
      roles: createForm.roles,
      // @default 字段在 codegen 中为必填：显式传全局作用域（B-07）
      scope_type: 'global',
      scope_id: '',
    })
    ElMessage.success('用户已创建')
    createVisible.value = false
    createForm.username = ''
    createForm.display_name = ''
    createForm.password = ''
    createForm.roles = ['viewer']
    await list.reload()
  } catch (e) {
    ElMessage.error(errorMessage(e))
  } finally {
    creating.value = false
  }
}

// --- 编辑（UserPatch：display_name / password / status；无 roles，B-07） ----------
const editVisible = ref(false)
const editing = ref(false)
const editUser = ref<User | null>(null)
const editDisplayName = ref('')
const editPassword = ref('')

function openEdit(u: User): void {
  editUser.value = u
  editDisplayName.value = u.display_name
  editPassword.value = ''
  editVisible.value = true
}

async function submitEdit(): Promise<void> {
  if (!editUser.value) return
  if (editPassword.value && editPassword.value.length < 12) {
    ElMessage.warning('重置口令至少 12 个字符（后端 minLength=12）')
    return
  }
  editing.value = true
  try {
    await usersApi.update(editUser.value.id, {
      display_name: editDisplayName.value,
      // 留空则不改口令（UserPatch.password 可选）
      password: editPassword.value || undefined,
    })
    ElMessage.success(editPassword.value ? '用户信息与口令已更新' : '用户信息已更新')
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
        <p class="fa-page-desc">
          创建时指定全局角色（RBAC 六角色）；前端仅展示层控制，服务端是权限权威（UI-17）。
          作用域角色绑定管理：后端能力未就绪（无 /users/&#123;id&#125;/grants 端点）。
        </p>
      </div>
      <el-button v-if="canManage" type="primary" @click="createVisible = true">新建用户</el-button>
    </div>

    <el-alert
      type="info"
      :closable="false"
      title="用户列表不返回角色绑定（UserOut 无 roles/grants 字段）；当前页本地过滤用户名/状态。角色绑定仅本人 /auth/me 可见。"
      style="margin-bottom: 12px"
    />

    <div class="fa-toolbar">
      <el-input v-model="keyword" placeholder="用户名 / 姓名（当前页过滤）" style="width: 240px" clearable @keyup.enter="search" />
      <el-select v-model="statusFilter" clearable placeholder="状态" style="width: 120px">
        <el-option label="启用" value="active" />
        <el-option label="停用" value="disabled" />
        <el-option label="锁定" value="locked" />
      </el-select>
      <el-button @click="search">搜索</el-button>
    </div>

    <PageState :loading="list.loading.value" :error="list.error.value" :empty="list.isEmpty.value" empty-text="暂无用户" @retry="list.reload()">
      <el-table :data="filteredItems" border stripe>
        <el-table-column prop="username" label="用户名" width="160" />
        <el-table-column prop="display_name" label="姓名" width="150" />
        <el-table-column label="状态" width="90">
          <template #default="{ row }">
            <el-tag :type="row.status === 'active' ? 'success' : row.status === 'locked' ? 'warning' : 'info'" size="small">
              {{ row.status === 'active' ? '启用' : row.status === 'locked' ? '锁定' : '停用' }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="最近登录" width="170">
          <template #default="{ row }">{{ formatDateTime(row.last_login_at) }}</template>
        </el-table-column>
        <el-table-column label="创建时间" width="170">
          <template #default="{ row }">{{ formatDateTime(row.created_at) }}</template>
        </el-table-column>
        <el-table-column v-if="canManage" label="操作" width="190" fixed="right">
          <template #default="{ row }">
            <el-button link type="primary" @click="openEdit((row as User))">编辑 / 重置口令</el-button>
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
    <el-dialog v-model="createVisible" title="新建用户" width="560px" destroy-on-close>
      <el-form label-width="100px">
        <el-form-item label="用户名" required>
          <el-input v-model="createForm.username" placeholder="至少 3 个字符" maxlength="64" />
        </el-form-item>
        <el-form-item label="初始口令" required>
          <el-input v-model="createForm.password" type="password" show-password autocomplete="new-password" placeholder="至少 12 个字符" maxlength="256" />
        </el-form-item>
        <el-form-item label="姓名">
          <el-input v-model="createForm.display_name" maxlength="100" />
        </el-form-item>
        <el-form-item label="全局角色" required>
          <!-- UserCreate.roles 为扁平角色码（B-07）；作用域绑定后端未实现 -->
          <el-select v-model="createForm.roles" multiple style="width: 100%" placeholder="选择一个或多个角色">
            <el-option v-for="r in ROLE_CODES" :key="r" :label="ROLE_LABELS[r]" :value="r" />
          </el-select>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="createVisible = false">取消</el-button>
        <el-button type="primary" :loading="creating" @click="submitCreate">创建</el-button>
      </template>
    </el-dialog>

    <!-- 编辑 / 重置口令 -->
    <el-dialog v-model="editVisible" :title="`编辑用户：${editUser?.username ?? ''}`" width="520px" destroy-on-close>
      <el-alert
        type="warning"
        :closable="false"
        title="角色绑定编辑：后端能力未就绪（UserPatch 无 roles 字段，无 grants 管理端点）。如需调整角色，请联系后端对齐后操作。"
        style="margin-bottom: 12px"
      />
      <el-form label-width="100px">
        <el-form-item label="姓名">
          <el-input v-model="editDisplayName" maxlength="100" />
        </el-form-item>
        <el-form-item label="重置口令">
          <el-input v-model="editPassword" type="password" show-password autocomplete="new-password" placeholder="留空则不修改；至少 12 个字符" maxlength="256" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="editVisible = false">取消</el-button>
        <el-button type="primary" :loading="editing" @click="submitEdit">保存</el-button>
      </template>
    </el-dialog>
  </div>
</template>