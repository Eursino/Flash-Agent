<script setup lang="ts">
/** Markdown 安全渲染：marked 解析 + DOMPurify 清理危险标签（需求 §6.5 / SEC） */
import { computed } from 'vue'
import { renderMarkdown } from '@/utils/sanitize'

const props = defineProps<{ source: string }>()
const html = computed(() => renderMarkdown(props.source))
</script>

<template>
  <!-- eslint-disable-next-line vue/no-v-html -->
  <div class="markdown-view" v-html="html" />
</template>

<style scoped lang="scss">
.markdown-view {
  line-height: 1.7;
  word-break: break-word;

  :deep(h1),
  :deep(h2),
  :deep(h3) {
    margin: 12px 0 8px;
  }
  :deep(pre) {
    background: #f8fafc;
    border: 1px solid var(--fa-border);
    border-radius: 6px;
    padding: 10px;
    overflow: auto;
  }
  :deep(code) {
    background: #f1f5f9;
    border-radius: 4px;
    padding: 1px 4px;
  }
  :deep(table) {
    border-collapse: collapse;
    th,
    td {
      border: 1px solid var(--fa-border);
      padding: 4px 8px;
    }
  }
  :deep(blockquote) {
    border-left: 3px solid var(--fa-primary);
    margin: 8px 0;
    padding: 4px 12px;
    color: var(--fa-text-secondary);
    background: #f8fafc;
  }
}
</style>