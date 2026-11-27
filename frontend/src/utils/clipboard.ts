/**
 * [v1.1.1][FIX-FE2] D6 统一复制工具。
 *
 * 根因：`navigator.clipboard.writeText` 仅在安全上下文（HTTPS / localhost）暴露；
 * HTTP IP 部署（如 http://192.168.112.55）下 `navigator.clipboard === undefined`，
 * 各调用点 catch 后只能提示「浏览器不允许自动复制」。
 *
 * 策略：clipboard 可用则优先（现代路径）；不可用或 writeText 被拒（权限/焦点等）
 * 时回退 `document.execCommand('copy')`（临时只读 textarea + select）。
 * 返回是否成功；不抛异常、不 console/日志记录内容（一次性令牌纪律，与后端审计口径一致）。
 */

/** 非安全上下文兜底：临时 textarea + execCommand('copy')。 */
function execCommandCopy(text: string): boolean {
  if (typeof document === 'undefined') return false
  const ta = document.createElement('textarea')
  ta.value = text
  ta.setAttribute('readonly', '')
  // 离屏但保持可选中（display:none 会导致 select 失效）
  ta.style.position = 'fixed'
  ta.style.left = '-9999px'
  ta.style.top = '0'
  ta.style.opacity = '0'
  document.body.appendChild(ta)
  ta.focus()
  ta.select()
  ta.setSelectionRange(0, text.length)
  let ok = false
  try {
    ok = document.execCommand('copy')
  } catch {
    ok = false
  }
  document.body.removeChild(ta)
  return ok
}

/**
 * 复制文本到剪贴板。成功返回 true；两条路径均失败返回 false（调用方给手动复制兜底提示）。
 */
export async function copyText(text: string): Promise<boolean> {
  const clip = typeof navigator !== 'undefined' ? navigator.clipboard : undefined
  if (clip && typeof clip.writeText === 'function') {
    try {
      await clip.writeText(text)
      return true
    } catch {
      // 权限拒绝 / 文档失焦等 → 走 execCommand 兜底
    }
  }
  return execCommandCopy(text)
}