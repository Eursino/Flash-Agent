/**
 * [v1.1.1][FIX-FE2] D5-1：限额常量与 UTF-8 字节口径逐字对齐后端。
 * 基线 25b96e8 无这些导出（本文件在基线不可运行 = 修复新增能力的直接证据）。
 */
import { describe, expect, it } from 'vitest'
import {
  SKILL_MAX_CHANGELOG_CHARS,
  SKILL_MAX_DESCRIPTION_CHARS,
  SKILL_MAX_DISPLAY_NAME_CHARS,
  SKILL_MAX_FILE_BYTES,
  SKILL_MAX_VERSION_BYTES,
  utf8ByteLength,
} from '@/utils/skillDisplay'

describe('D5-1 限额常量逐字对齐后端（schemas.py / skill_artifacts.py）', () => {
  it('changelog=2000 / description=1000 / display_name=128 / 单文件=262144B / 版本=2097152B', () => {
    expect(SKILL_MAX_CHANGELOG_CHARS).toBe(2000)
    expect(SKILL_MAX_DESCRIPTION_CHARS).toBe(1000)
    expect(SKILL_MAX_DISPLAY_NAME_CHARS).toBe(128)
    expect(SKILL_MAX_FILE_BYTES).toBe(262144)
    expect(SKILL_MAX_VERSION_BYTES).toBe(2097152)
  })
  it('utf8ByteLength 与后端 len(body.encode("utf-8")) 同口径（中文 3 字节）', () => {
    expect(utf8ByteLength('abc')).toBe(3)
    expect(utf8ByteLength('技能')).toBe(6)
    expect(utf8ByteLength('a技')).toBe(4)
    expect(utf8ByteLength('')).toBe(0)
  })
})
