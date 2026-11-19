// @vitest-environment jsdom
/**
 * 安全渲染单测（SEC-006 / §6.3 / §6.5）：
 * - Markdown 渲染必须清理 script/iframe/on* 等危险内容
 * - 日志等不可信文本只能转义后按纯文本渲染
 */
import { describe, expect, it } from 'vitest'
import { containsUnsafeHtml, escapeHtml, renderMarkdown } from '@/utils/sanitize'

describe('renderMarkdown（DOMPurify 清理）', () => {
  it('正常 Markdown 渲染保留结构', () => {
    const html = renderMarkdown('# 标题\n\n正文 **加粗**')
    expect(html).toContain('<h1>')
    expect(html).toContain('<strong>加粗</strong>')
  })
  it('剥离 <script> 标签', () => {
    const html = renderMarkdown('hello\n\n<script>alert(1)</script>')
    expect(html.toLowerCase()).not.toContain('<script')
    expect(html).not.toContain('alert(1)')
    expect(containsUnsafeHtml(html)).toBe(false)
  })
  it('剥离 <iframe>/<object>/<embed>/<form>', () => {
    const html = renderMarkdown(
      '<iframe src="https://evil.example"></iframe><object data="x"></object><embed src="x"><form action="/steal"></form>',
    )
    expect(html.toLowerCase()).not.toContain('<iframe')
    expect(html.toLowerCase()).not.toContain('<object')
    expect(html.toLowerCase()).not.toContain('<embed')
    expect(html.toLowerCase()).not.toContain('<form')
  })
  it('剥离事件处理器属性（onerror/onclick/onload）', () => {
    const html = renderMarkdown('<img src="x" onerror="alert(1)">')
    expect(html.toLowerCase()).not.toContain('onerror')
    const html2 = renderMarkdown('<div onclick="alert(2)">点我</div>')
    expect(html2.toLowerCase()).not.toContain('onclick')
  })
  it('剥离 javascript: 协议链接', () => {
    const html = renderMarkdown('[点我](javascript:alert(1))')
    expect(html.toLowerCase()).not.toContain('javascript:')
  })
  it('空输入安全返回', () => {
    expect(renderMarkdown('')).toBe('')
  })
  it('代码块中的 HTML 以转义文本呈现而非执行', () => {
    const html = renderMarkdown('```\n<script>alert(1)</script>\n```')
    expect(html.toLowerCase()).not.toContain('<script>alert')
  })
})

describe('escapeHtml（日志纯文本转义）', () => {
  it('转义全部危险字符', () => {
    expect(escapeHtml('<script>"a"&\'b\'</script>')).toBe(
      '&lt;script&gt;&quot;a&quot;&amp;&#39;b&#39;&lt;/script&gt;',
    )
  })
  it('普通文本不变', () => {
    expect(escapeHtml('runtime online')).toBe('runtime online')
  })
  it('空值安全', () => {
    expect(escapeHtml('')).toBe('')
  })
})

describe('containsUnsafeHtml（告警检测）', () => {
  it('识别危险标签与事件属性', () => {
    expect(containsUnsafeHtml('<script>x</script>')).toBe(true)
    expect(containsUnsafeHtml('<iframe src=x>')).toBe(true)
    expect(containsUnsafeHtml('<img onerror=alert(1)>')).toBe(true)
  })
  it('安全内容返回 false', () => {
    expect(containsUnsafeHtml('<p>hello</p>')).toBe(false)
    expect(containsUnsafeHtml('plain text')).toBe(false)
  })
})