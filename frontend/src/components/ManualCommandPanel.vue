<script setup lang="ts">
/**
 * v1.2 F1（R1 MAJOR-1/MAJOR-3/MAJOR-4）：人工出口命令面板——一处实现，多处使用
 * （RuntimeProvisionView 人工部署/失败回退、RuntimeDetailView deprovision 人工清理）。
 *
 * 口径（镜像 backend shared/protocols/provisioning.py manual_fallback）：
 *  - command 非空 → 渲染只读命令框 + 复制按钮（复制前 trim 守卫，绝不复制空串）；
 *  - command 为空（backend provision 失败刻意 command=""）→ 只渲染 message 引导
 *    （指向注册令牌端点取 docker run 命令），不渲染命令框/复制按钮。
 */
import { ElMessage } from 'element-plus'
import { copyText } from '@/utils/clipboard'

const props = withDefaults(
  defineProps<{
    /** 人工命令；空串/空白 → 走 message 引导分支（不渲染复制按钮） */
    command?: string
    /** 引导文案（command 为空时展示，须含人工出口说明） */
    message?: string
    /** 取命令的后端端点（引导用，如 POST /api/v1/runtimes/{id}/enrollment） */
    endpoint?: string
    /** data-test 前缀：生成 `${testId}-command` / `${testId}-copy` / `${testId}-guidance` */
    testId?: string
  }>(),
  { command: '', message: '', endpoint: '', testId: 'manual' },
)

/** 命令是否可执行/可复制（trim 非空才算有命令，杜绝复制空串） */
function hasCommand(): boolean {
  return props.command.trim().length > 0
}

async function copy(): Promise<void> {
  const text = props.command.trim()
  if (!text) {
    // 守卫：空命令不复制（MAJOR-3：command="" 时本就不渲染按钮，此处双保险）
    ElMessage.warning('没有可复制的命令：请按引导获取人工命令')
    return
  }
  const ok = await copyText(text)
  if (ok) ElMessage.success('命令已复制')
  else ElMessage.error('复制失败，请手动选择命令文本复制')
}
</script>

<template>
  <div class="manual-cmd-panel">
    <template v-if="hasCommand()">
      <pre class="prov-cmd fa-mono" :data-test="`${testId}-command`">{{ command }}</pre>
      <el-button size="small" :data-test="`${testId}-copy`" @click="copy">复制命令</el-button>
    </template>
    <el-alert
      v-else
      type="warning"
      :closable="false"
      show-icon
      :data-test="`${testId}-guidance`"
      title="无可直接执行的人工命令"
      :description="message || '请按引导获取人工命令后再执行。'"
    >
      <template v-if="endpoint" #default>
        <p class="manual-cmd-msg">{{ message || '请按引导获取人工命令后再执行。' }}</p>
        <code class="fa-mono manual-cmd-endpoint">{{ endpoint }}</code>
      </template>
    </el-alert>
  </div>
</template>

<style scoped lang="scss">
.manual-cmd-panel {
  margin: 8px 0;
}
.prov-cmd {
  padding: 12px;
  margin: 8px 0;
  overflow-x: auto;
  font-size: 12px;
  line-height: 1.6;
  white-space: pre-wrap;
  word-break: break-all;
  background: var(--el-fill-color-light);
  border-radius: 6px;
}
.manual-cmd-msg {
  margin: 0 0 6px;
}
.manual-cmd-endpoint {
  font-size: 12px;
  word-break: break-all;
}
</style>
