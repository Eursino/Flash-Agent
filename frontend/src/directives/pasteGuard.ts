import type { Directive, DirectiveBinding } from 'vue'
import { ElMessage } from 'element-plus'

/**
 * [v1.1.1][FIX-FE2-FOLLOWUP] MINOR-1：超限粘贴显式「已截断」提示。
 *
 * 原生 maxlength 在粘贴超限时直接丢弃尾部：即使有 show-word-limit 计数器，
 * 用户也只看到计数到顶、不知道内容被丢弃（FIX-FE2 复审实测：paste 3000 字
 * → 值变 2000、计数器 2000/2000、无任何提示）。本指令在 paste 事件里比对
 * clipboardData 文本长度与上限，命中即 ElMessage.warning 显式告知。
 *
 * 用法（与 :maxlength 同值，限额常量逐字镜像后端，见 utils/skillDisplay.ts）：
 *   <el-input v-paste-guard="SKILL_MAX_CHANGELOG_CHARS" :maxlength="SKILL_MAX_CHANGELOG_CHARS" … />
 *
 * 只提示、不改变原生截断行为（上限已与后端一致，不产生夹缝文本）。
 * 指令挂在 el-input 组件上时由 Vue 落到其根节点（div.el-input / div.el-textarea），
 * paste 自内层原生 input/textarea 冒泡，根节点捕获阶段监听即可稳定接收。
 */

interface GuardState {
  handler: (e: ClipboardEvent) => void
}

const states = new WeakMap<HTMLElement, GuardState>()

function attach(el: HTMLElement, binding: DirectiveBinding<number>): void {
  const limit = Number(binding.value)
  if (!Number.isFinite(limit) || limit <= 0) return
  const handler = (e: ClipboardEvent): void => {
    const text = e.clipboardData?.getData('text') ?? ''
    if (text.length > limit) {
      ElMessage.warning(`内容超出 ${limit} 字上限，已截断至 ${limit} 字，请确认尾部内容`)
    }
  }
  el.addEventListener('paste', handler, true)
  states.set(el, { handler })
}

function detach(el: HTMLElement): void {
  const st = states.get(el)
  if (st) {
    el.removeEventListener('paste', st.handler, true)
    states.delete(el)
  }
}

export const pasteGuard: Directive<HTMLElement, number> = {
  mounted(el, binding) {
    attach(el, binding)
  },
  updated(el, binding) {
    if (binding.value !== binding.oldValue) {
      detach(el)
      attach(el, binding)
    }
  },
  unmounted(el) {
    detach(el)
  },
}
