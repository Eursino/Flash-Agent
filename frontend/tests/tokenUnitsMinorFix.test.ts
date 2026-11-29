// @vitest-environment jsdom
/**
 * v1.2.1 TOKEN-UNITS-FE-FIX（t_0d08403f）MINOR-3 / MINOR-4 回归承重。
 *
 * MINOR-3：pyRepr 镜像 Python str.isprintable() 否集——非可打印 Unicode（U+3000/U+00A0/
 *   U+200B/U+2028/U+E0001 等）在错误文案中转义为 \uNNNN/\UNNNNNNNN，与后端 repr 逐字一致。
 * MINOR-4：空值/纯空白即时提示「…不能为空」，不再回退「'' 不是合法的 token 数」。
 */
import { describe, expect, it } from 'vitest'
import { tokenValueErrorMessage } from '@/utils/configSchema'
import { validateContextWindow, validateMaxTokens } from '@/utils/validation'

function errMsg(v: unknown): string {
  return tokenValueErrorMessage(v)
}

describe('MINOR-3：pyRepr 非可打印 Unicode 转义 ≡ Python repr', () => {
  // [输入, 期望转义片段]（后端 repr 探针 probe_minor3_be.py 实证）
  const cases: Array<[string, string]> = [
    ['\u3000', '\\u3000'], // 表意空格
    ['\u00a0', '\\xa0'], // NBSP
    ['\u200b', '\\u200b'], // 零宽空格
    ['\u2028', '\\u2028'], // 行分隔符
    ['\u2029', '\\u2029'], // 段分隔符
    ['\u00ad', '\\xad'], // 软连字符
    ['\u{E0001}', '\\U000e0001'], // 非 BMP 语言标签
    ['1\u3000k', '\\u3000'], // 数字串内嵌非可打印
  ]
  for (const [input, escaped] of cases) {
    it(`错误文案含转义 ${escaped}（非裸字符）`, () => {
      const msg = errMsg(input)
      expect(msg).toContain(escaped)
      expect(msg).not.toContain(input) // 裸非可打印字符不得出现在文案
      expect(msg).toContain('不是合法的 token 数')
    })
  }
  it('可打印字符（ASCII 空格/汉字/emoji）仍原样保留，不误转义', () => {
    expect(errMsg('  ')).toContain("'  '") // 双 ASCII 空格可打印
    expect(errMsg('中文')).toContain('中文')
    expect(errMsg('😀')).toContain('😀')
  })
})

describe('MINOR-4：空值/纯空白即时提示「不能为空」', () => {
  it('validateContextWindow 空串/纯空白 → 「Context Window 不能为空」', () => {
    expect(validateContextWindow('')).toBe('Context Window 不能为空')
    expect(validateContextWindow('   ')).toBe('Context Window 不能为空')
    expect(validateContextWindow('')).not.toContain('不是合法的 token 数')
  })
  it('validateMaxTokens 空串/纯空白 → 「最大输出 Token 不能为空」', () => {
    expect(validateMaxTokens('')).toBe('最大输出 Token 不能为空')
    expect(validateMaxTokens('  ')).toBe('最大输出 Token 不能为空')
    expect(validateMaxTokens('')).not.toContain('不是合法的 token 数')
  })
  it('合法值仍 null（不误伤）', () => {
    expect(validateContextWindow('262144')).toBeNull()
    expect(validateContextWindow('1M')).toBeNull()
    expect(validateMaxTokens('4096')).toBeNull()
    expect(validateMaxTokens('384K')).toBeNull()
  })
})