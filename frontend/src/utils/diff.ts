/**
 * Diff 纯逻辑：Markdown/文本行级 LCS diff + JSON 结构化 diff。
 * 供 UI-08（版本 Compare）与 UI-04/UI-13（desired/applied 差异）复用。
 */

export interface DiffLine {
  type: 'same' | 'added' | 'removed'
  oldNo: number | null
  newNo: number | null
  text: string
}

/**
 * 行级 diff（LCS）。先裁剪公共前后缀降低 DP 规模；
 * 超大文本（>1500 行变更区）退化为整块替换，避免 O(n²) 卡死。
 */
export function diffLines(oldText: string, newText: string): DiffLine[] {
  const a = oldText.split('\n')
  const b = newText.split('\n')

  let start = 0
  while (start < a.length && start < b.length && a[start] === b[start]) start++
  let endA = a.length
  let endB = b.length
  while (endA > start && endB > start && a[endA - 1] === b[endB - 1]) {
    endA--
    endB--
  }

  const result: DiffLine[] = []
  for (let i = 0; i < start; i++)
    result.push({ type: 'same', oldNo: i + 1, newNo: i + 1, text: a[i] })

  const midA = a.slice(start, endA)
  const midB = b.slice(start, endB)

  if (midA.length === 0 && midB.length === 0) {
    // no change
  } else if (midA.length * midB.length > 2_250_000) {
    for (let i = 0; i < midA.length; i++)
      result.push({ type: 'removed', oldNo: start + i + 1, newNo: null, text: midA[i] })
    for (let j = 0; j < midB.length; j++)
      result.push({ type: 'added', oldNo: null, newNo: start + j + 1, text: midB[j] })
  } else {
    const n = midA.length
    const m = midB.length
    // dp[i][j] = LCS length of midA[i:], midB[j:]
    const dp: Uint32Array[] = Array.from({ length: n + 1 }, () => new Uint32Array(m + 1))
    for (let i = n - 1; i >= 0; i--) {
      for (let j = m - 1; j >= 0; j--) {
        dp[i][j] =
          midA[i] === midB[j] ? dp[i + 1][j + 1] + 1 : Math.max(dp[i + 1][j], dp[i][j + 1])
      }
    }
    let i = 0
    let j = 0
    while (i < n && j < m) {
      if (midA[i] === midB[j]) {
        result.push({ type: 'same', oldNo: start + i + 1, newNo: start + j + 1, text: midA[i] })
        i++
        j++
      } else if (dp[i + 1][j] >= dp[i][j + 1]) {
        result.push({ type: 'removed', oldNo: start + i + 1, newNo: null, text: midA[i] })
        i++
      } else {
        result.push({ type: 'added', oldNo: null, newNo: start + j + 1, text: midB[j] })
        j++
      }
    }
    while (i < n) {
      result.push({ type: 'removed', oldNo: start + i + 1, newNo: null, text: midA[i] })
      i++
    }
    while (j < m) {
      result.push({ type: 'added', oldNo: null, newNo: start + j + 1, text: midB[j] })
      j++
    }
  }

  for (let k = 0; k < a.length - endA; k++)
    result.push({ type: 'same', oldNo: endA + k + 1, newNo: endB + k + 1, text: a[endA + k] })
  return result
}

export function diffStats(lines: readonly DiffLine[]): { added: number; removed: number; same: number } {
  let added = 0
  let removed = 0
  let same = 0
  for (const l of lines) {
    if (l.type === 'added') added++
    else if (l.type === 'removed') removed++
    else same++
  }
  return { added, removed, same }
}

// --- JSON 结构化 diff -----------------------------------------------------------

export interface JsonDiffEntry {
  path: string
  type: 'added' | 'removed' | 'changed' | 'unchanged'
  oldValue: unknown
  newValue: unknown
}

function isPlainObject(v: unknown): v is Record<string, unknown> {
  return typeof v === 'object' && v !== null && !Array.isArray(v)
}

function joinPath(base: string, key: string): string {
  return base ? `${base}.${key}` : key
}

/** 递归比较两个 JSON 值，输出扁平 path 列表（数组按下标比较） */
export function diffJson(oldVal: unknown, newVal: unknown, basePath = ''): JsonDiffEntry[] {
  const out: JsonDiffEntry[] = []
  walk(oldVal, newVal, basePath, out)
  return out
}

function walk(oldVal: unknown, newVal: unknown, path: string, out: JsonDiffEntry[]): void {
  if (isPlainObject(oldVal) && isPlainObject(newVal)) {
    const keys = new Set([...Object.keys(oldVal), ...Object.keys(newVal)])
    for (const key of [...keys].sort()) {
      const p = joinPath(path, key)
      if (!(key in oldVal)) out.push({ path: p, type: 'added', oldValue: undefined, newValue: newVal[key] })
      else if (!(key in newVal)) out.push({ path: p, type: 'removed', oldValue: oldVal[key], newValue: undefined })
      else walk(oldVal[key], newVal[key], p, out)
    }
    return
  }
  if (Array.isArray(oldVal) && Array.isArray(newVal)) {
    const len = Math.max(oldVal.length, newVal.length)
    for (let i = 0; i < len; i++) {
      const p = joinPath(path, String(i))
      if (i >= oldVal.length) out.push({ path: p, type: 'added', oldValue: undefined, newValue: newVal[i] })
      else if (i >= newVal.length) out.push({ path: p, type: 'removed', oldValue: oldVal[i], newValue: undefined })
      else walk(oldVal[i], newVal[i], p, out)
    }
    return
  }
  if (JSON.stringify(oldVal) === JSON.stringify(newVal)) {
    out.push({ path, type: 'unchanged', oldValue: oldVal, newValue: newVal })
  } else {
    out.push({ path, type: 'changed', oldValue: oldVal, newValue: newVal })
  }
}

/** 仅保留有差异的条目（Compare 视图默认隐藏未变更） */
export function changedOnly(entries: readonly JsonDiffEntry[]): JsonDiffEntry[] {
  return entries.filter((e) => e.type !== 'unchanged')
}

/** 将 JSON 值格式化为单元格文本 */
export function formatDiffValue(v: unknown): string {
  if (v === undefined) return '—'
  if (v === null) return 'null'
  if (typeof v === 'object') return JSON.stringify(v)
  return String(v)
}