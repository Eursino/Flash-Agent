/**
 * 安全渲染（SEC-006 / §6.3）：
 * - Markdown → HTML 必须经过 DOMPurify 清理（script/iframe/on* 等一律剥离）
 * - 日志与不可信文本只允许转义后按纯文本渲染
 */
import DOMPurify from 'dompurify'
import { marked } from 'marked'

marked.setOptions({ gfm: true, breaks: true })

const FORBID_TAGS = ['script', 'iframe', 'object', 'embed', 'form', 'style', 'link', 'meta', 'base']
const FORBID_ATTR = ['onerror', 'onclick', 'onload', 'onmouseover', 'formaction', 'srcdoc']

/** 渲染 Markdown 为安全 HTML（可 v-html，但必须先经本函数） */
export function renderMarkdown(source: string): string {
  const raw = marked.parse(source ?? '', { async: false }) as string
  return DOMPurify.sanitize(raw, {
    FORBID_TAGS: [...FORBID_TAGS],
    FORBID_ATTR: [...FORBID_ATTR],
    ADD_ATTR: ['target'],
  })
}

/** 纯文本转义（日志、错误消息等不可信内容） */
export function escapeHtml(text: string): string {
  return (text ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;')
}

/** 判断字符串是否含潜在危险 HTML（用于测试与告警展示） */
export function containsUnsafeHtml(html: string): boolean {
  return /<\s*(script|iframe|object|embed|form)\b/i.test(html) || /\bon\w+\s*=/i.test(html)
}