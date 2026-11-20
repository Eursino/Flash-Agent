<script setup lang="ts">
/**
 * 版本 Diff 视图（§6.3）：Markdown 文本对比 + 结构化 JSON 字段对比；
 * 支持搜索过滤与分页。
 */
import { computed, ref, watch } from 'vue'
import { diffLines, diffStats, diffJson, changedOnly, formatDiffValue } from '@/utils/diff'

const props = withDefaults(
  defineProps<{
    mode: 'text' | 'json'
    oldText?: string
    newText?: string
    oldJson?: unknown
    newJson?: unknown
    /** JSON 模式默认只显示变更项 */
    changesOnly?: boolean
    pageSize?: number
  }>(),
  { oldText: '', newText: '', changesOnly: true, pageSize: 50 },
)

const keyword = ref('')
const page = ref(1)
const showAllJson = ref(!props.changesOnly)

watch(
  () => [props.oldText, props.newText, props.oldJson, props.newJson, props.mode],
  () => {
    page.value = 1
  },
)

const textLines = computed(() =>
  props.mode === 'text' ? diffLines(props.oldText, props.newText) : [],
)
const stats = computed(() => diffStats(textLines.value))

const jsonEntries = computed(() => {
  if (props.mode !== 'json') return []
  const all = diffJson(props.oldJson ?? null, props.newJson ?? null)
  return showAllJson.value ? all : changedOnly(all)
})

const filteredText = computed(() => {
  const kw = keyword.value.trim().toLowerCase()
  if (!kw) return textLines.value
  return textLines.value.filter((l) => l.text.toLowerCase().includes(kw))
})
const filteredJson = computed(() => {
  const kw = keyword.value.trim().toLowerCase()
  if (!kw) return jsonEntries.value
  return jsonEntries.value.filter(
    (e) =>
      e.path.toLowerCase().includes(kw) ||
      formatDiffValue(e.oldValue).toLowerCase().includes(kw) ||
      formatDiffValue(e.newValue).toLowerCase().includes(kw),
  )
})

const total = computed(() =>
  props.mode === 'text' ? filteredText.value.length : filteredJson.value.length,
)
const pagedText = computed(() =>
  filteredText.value.slice((page.value - 1) * props.pageSize, page.value * props.pageSize),
)
const pagedJson = computed(() =>
  filteredJson.value.slice((page.value - 1) * props.pageSize, page.value * props.pageSize),
)

const JSON_TYPE_LABEL: Record<string, string> = {
  added: '新增',
  removed: '删除',
  changed: '变更',
  unchanged: '未变',
}
const JSON_TYPE_TAG: Record<string, 'success' | 'danger' | 'warning' | 'info'> = {
  added: 'success',
  removed: 'danger',
  changed: 'warning',
  unchanged: 'info',
}
</script>

<template>
  <div class="diff-viewer">
    <div class="diff-toolbar">
      <el-input
        v-model="keyword"
        placeholder="搜索路径或内容…"
        clearable
        style="width: 260px"
        :prefix-icon="'Search'"
      />
      <template v-if="mode === 'text'">
        <el-tag type="success" size="small">+{{ stats.added }}</el-tag>
        <el-tag type="danger" size="small">-{{ stats.removed }}</el-tag>
        <el-tag type="info" size="small">未变 {{ stats.same }}</el-tag>
      </template>
      <el-checkbox v-if="mode === 'json'" v-model="showAllJson">显示未变更字段</el-checkbox>
      <span class="diff-count">共 {{ total }} 条</span>
    </div>

    <template v-if="mode === 'text'">
      <div v-if="pagedText.length === 0" class="diff-empty">无匹配内容</div>
      <table v-else class="diff-table">
        <tbody>
          <tr v-for="(line, i) in pagedText" :key="i" :class="`diff-${line.type}`">
            <td class="diff-lineno">{{ line.oldNo ?? '' }}</td>
            <td class="diff-lineno">{{ line.newNo ?? '' }}</td>
            <td class="diff-sign">{{ line.type === 'added' ? '+' : line.type === 'removed' ? '-' : '' }}</td>
            <td class="diff-text">{{ line.text }}</td>
          </tr>
        </tbody>
      </table>
    </template>

    <template v-else>
      <el-table :data="pagedJson" size="small" border empty-text="无差异字段">
        <el-table-column prop="path" label="字段路径" min-width="220" show-overflow-tooltip />
        <el-table-column label="类型" width="80">
          <template #default="{ row }">
            <el-tag :type="JSON_TYPE_TAG[row.type]" size="small">{{ JSON_TYPE_LABEL[row.type] }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column label="旧值" min-width="180">
          <template #default="{ row }">
            <code class="diff-val diff-old">{{ formatDiffValue(row.oldValue) }}</code>
          </template>
        </el-table-column>
        <el-table-column label="新值" min-width="180">
          <template #default="{ row }">
            <code class="diff-val diff-new">{{ formatDiffValue(row.newValue) }}</code>
          </template>
        </el-table-column>
      </el-table>
    </template>

    <el-pagination
      v-if="total > pageSize"
      v-model:current-page="page"
      :page-size="pageSize"
      :total="total"
      layout="prev, pager, next, total"
      class="diff-pagination"
    />
  </div>
</template>

<style scoped lang="scss">
.diff-toolbar {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-bottom: 10px;
}
.diff-count {
  margin-left: auto;
  color: var(--fa-text-secondary);
  font-size: 12px;
}
.diff-table {
  width: 100%;
  border-collapse: collapse;
  font-family: 'SFMono-Regular', Consolas, monospace;
  font-size: 12px;
  border: 1px solid var(--fa-border);

  td {
    padding: 2px 8px;
    border-bottom: 1px solid #f1f5f9;
    vertical-align: top;
  }
}
.diff-lineno {
  width: 44px;
  // BUG-002 同类修复：#94a3b8 白底仅 2.6:1，改用次要文字令牌（7.6:1）
  color: var(--fa-text-secondary);
  text-align: right;
  user-select: none;
}
.diff-sign {
  width: 18px;
  text-align: center;
}
.diff-text {
  white-space: pre-wrap;
  word-break: break-all;
}
.diff-added {
  background: #f0fdf4;
  .diff-sign,
  .diff-text {
    color: #15803d;
  }
}
.diff-removed {
  background: #fef2f2;
  .diff-sign,
  .diff-text {
    color: #b91c1c;
  }
}
.diff-empty {
  color: var(--fa-text-secondary);
  padding: 16px;
  text-align: center;
}
.diff-val {
  font-size: 12px;
  word-break: break-all;
}
.diff-old {
  color: #b91c1c;
}
.diff-new {
  color: #15803d;
}
.diff-pagination {
  margin-top: 10px;
  justify-content: flex-end;
}
</style>