/**
 * Diff 与配置变更分类单测（§6.3：Markdown 文本对比 + JSON 字段对比；
 * §5.2 CFG-006：hot_reload < component_restart < container_recreate）。
 */
import { describe, expect, it } from 'vitest'
import type { ConfigBody } from '@/api/types'
import {
  CHANGE_TYPE_LABELS,
  classifyConfigChange,
  classifyPath,
} from '@/utils/configChange'
import { changedOnly, diffJson, diffLines, diffStats, formatDiffValue } from '@/utils/diff'

describe('diffLines（Markdown/文本行级 LCS）', () => {
  it('完全相同 → 全部 same', () => {
    const lines = diffLines('a\nb\nc', 'a\nb\nc')
    expect(lines.every((l) => l.type === 'same')).toBe(true)
    expect(diffStats(lines)).toEqual({ added: 0, removed: 0, same: 3 })
  })
  it('中间行修改 → removed + added，前后缀保持 same', () => {
    const lines = diffLines('a\nb\nc', 'a\nB\nc')
    expect(lines.map((l) => l.type)).toEqual(['same', 'removed', 'added', 'same'])
    expect(lines[1]).toMatchObject({ oldNo: 2, newNo: null, text: 'b' })
    expect(lines[2]).toMatchObject({ oldNo: null, newNo: 2, text: 'B' })
  })
  it('纯新增行', () => {
    const lines = diffLines('a', 'a\nb')
    expect(diffStats(lines)).toEqual({ added: 1, removed: 0, same: 1 })
    expect(lines[1]).toMatchObject({ type: 'added', oldNo: null, newNo: 2 })
  })
  it('纯删除行', () => {
    const lines = diffLines('a\nb', 'a')
    expect(diffStats(lines)).toEqual({ added: 0, removed: 1, same: 1 })
  })
  it('空文本 → 有内容', () => {
    const lines = diffLines('', '# 标题')
    expect(diffStats(lines).added).toBe(1)
  })
  it('多行乱序修改保持行号对应', () => {
    const lines = diffLines('l1\nl2\nl3\nl4', 'l1\nx\nl3\ny')
    const removed = lines.filter((l) => l.type === 'removed')
    const added = lines.filter((l) => l.type === 'added')
    expect(removed.map((l) => l.text)).toEqual(['l2', 'l4'])
    expect(added.map((l) => l.text)).toEqual(['x', 'y'])
    expect(removed.map((l) => l.oldNo)).toEqual([2, 4])
    expect(added.map((l) => l.newNo)).toEqual([2, 4])
  })
})

describe('diffJson（结构化字段对比）', () => {
  it('嵌套对象：changed/added/removed/unchanged 全分类', () => {
    const entries = diffJson(
      { runner: { max_model_calls: 5, temperature: 0.7 }, old_key: 1 },
      { runner: { max_model_calls: 8, temperature: 0.7 }, new_key: 2 },
    )
    const byPath = Object.fromEntries(entries.map((e) => [e.path, e]))
    expect(byPath['runner.max_model_calls']).toMatchObject({ type: 'changed', oldValue: 5, newValue: 8 })
    expect(byPath['runner.temperature'].type).toBe('unchanged')
    expect(byPath['old_key'].type).toBe('removed')
    expect(byPath['new_key'].type).toBe('added')
  })
  it('数组按下标比较', () => {
    const entries = diffJson({ tools: ['a', 'b'] }, { tools: ['a', 'c', 'd'] })
    const byPath = Object.fromEntries(entries.map((e) => [e.path, e]))
    expect(byPath['tools.0'].type).toBe('unchanged')
    expect(byPath['tools.1']).toMatchObject({ type: 'changed', oldValue: 'b', newValue: 'c' })
    expect(byPath['tools.2'].type).toBe('added')
  })
  it('changedOnly 过滤未变更条目', () => {
    const entries = diffJson({ a: 1, b: 2 }, { a: 1, b: 3 })
    expect(changedOnly(entries).map((e) => e.path)).toEqual(['b'])
  })
  it('相同对象 → 无差异', () => {
    expect(changedOnly(diffJson({ x: { y: [1, 2] } }, { x: { y: [1, 2] } }))).toEqual([])
  })
  it('formatDiffValue 单元格格式化', () => {
    expect(formatDiffValue(undefined)).toBe('—')
    expect(formatDiffValue(null)).toBe('null')
    expect(formatDiffValue(3)).toBe('3')
    expect(formatDiffValue({ a: 1 })).toBe('{"a":1}')
  })
})

// --- 配置变更分类 ---------------------------------------------------------------

function configBody(extra: Record<string, unknown> = {}): ConfigBody {
  return {
    schema_version: '1.0',
    runner: {
      mode: 'complex',
      max_model_calls: 8,
      max_tool_rounds: 4,
      max_recovery_calls: 2,
      max_visible_tools: 20,
      enable_thinking: false,
      reasoning_effort: 'none',
      timeout_seconds: 120,
      max_output_tokens: 4096,
      temperature: 0.7,
    },
    provider: { preset_ref: 'preset-1' },
    profile_ref: 'profile-1',
    mcp: { servers: [] },
    channels: [],
    session: { history_max_turns: 40 },
    memory: {},
    context_budget: {},
    logging: {},
    container: { image: 'flash-agent:1.0.0' },
    ...extra,
  } as unknown as ConfigBody
}

describe('classifyPath（变更路径 → 变更类型）', () => {
  it('container.* → 容器重建', () => {
    expect(classifyPath('container.image')).toBe('container_recreate')
    expect(classifyPath('container.resources.memory')).toBe('container_recreate')
  })
  it('provider/mcp/channels/profile_ref → 组件重启', () => {
    expect(classifyPath('provider.preset_ref')).toBe('component_restart')
    expect(classifyPath('mcp.servers.0.endpoint')).toBe('component_restart')
    expect(classifyPath('channels.0.settings')).toBe('component_restart')
    expect(classifyPath('profile_ref')).toBe('component_restart')
  })
  it('runner/session/memory 等参数 → 热加载', () => {
    expect(classifyPath('runner.max_model_calls')).toBe('hot_reload')
    expect(classifyPath('session.history_max_turns')).toBe('hot_reload')
    expect(classifyPath('memory.enabled')).toBe('hot_reload')
  })
})

describe('classifyConfigChange（发布前差异+变更类型，§6.3）', () => {
  it('无变更 → hot_reload 且路径为空', () => {
    const summary = classifyConfigChange(configBody(), configBody())
    expect(summary.change_type).toBe('hot_reload')
    expect(summary.changed_paths).toEqual([])
  })
  it('仅 Runner 参数变更 → 热加载', () => {
    const before = configBody()
    const after = configBody({ runner: { ...(before.runner as object), max_model_calls: 12 } })
    const summary = classifyConfigChange(before, after)
    expect(summary.change_type).toBe('hot_reload')
    expect(summary.changed_paths).toContain('runner.max_model_calls')
  })
  it('Provider 引用变更 → 组件重启', () => {
    const summary = classifyConfigChange(
      configBody(),
      configBody({ provider: { preset_ref: 'preset-2' } }),
    )
    expect(summary.change_type).toBe('component_restart')
    expect(summary.changed_paths).toContain('provider.preset_ref')
  })
  it('镜像变更 → 容器重建', () => {
    const summary = classifyConfigChange(
      configBody(),
      configBody({ container: { image: 'flash-agent:1.1.0' } }),
    )
    expect(summary.change_type).toBe('container_recreate')
  })
  it('混合变更取最高级别（热加载+组件重启+容器重建 → 容器重建）', () => {
    const before = configBody()
    const after = configBody({
      runner: { ...(before.runner as object), max_model_calls: 12 },
      provider: { preset_ref: 'preset-2' },
      container: { image: 'flash-agent:1.1.0' },
    })
    const summary = classifyConfigChange(before, after)
    expect(summary.change_type).toBe('container_recreate')
    expect(summary.changed_paths.length).toBe(3)
  })
  it('三种变更类型均有中文标签（发布确认对话框展示）', () => {
    expect(CHANGE_TYPE_LABELS.hot_reload).toBe('热加载')
    expect(CHANGE_TYPE_LABELS.component_restart).toBe('组件重启')
    expect(CHANGE_TYPE_LABELS.container_recreate).toBe('容器重建')
  })
})