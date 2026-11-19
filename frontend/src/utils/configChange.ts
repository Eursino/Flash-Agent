/**
 * 配置变更分类（CFG-006 / §5.2）：
 * hot_reload < component_restart < container_recreate，取变更路径中的最高级别。
 * 发布前必须向用户展示该分类与影响范围。
 */
import type { ChangeType, ConfigBody } from '@/api/types'
import { changedOnly, diffJson } from '@/utils/diff'

const SEVERITY: Record<ChangeType, number> = {
  hot_reload: 0,
  component_restart: 1,
  container_recreate: 2,
}

export const CHANGE_TYPE_LABELS: Record<ChangeType, string> = {
  hot_reload: '热加载',
  component_restart: '组件重启',
  container_recreate: '容器重建',
}

export const CHANGE_TYPE_DESCRIPTIONS: Record<ChangeType, string> = {
  hot_reload: 'Runner 策略 / Session / Memory 等参数变更，进程内热加载，不中断会话',
  component_restart: 'Provider / MCP / Channel 绑定变更，需要重启对应组件，短暂中断',
  container_recreate: '镜像或容器资源变更，需要重建容器，在途任务将被排空',
}

/** 单个变更路径 → 变更类型 */
export function classifyPath(path: string): ChangeType {
  if (path.startsWith('container')) return 'container_recreate'
  if (
    path.startsWith('provider') ||
    path.startsWith('mcp') ||
    path.startsWith('channels') ||
    path.startsWith('profile_ref')
  )
    return 'component_restart'
  return 'hot_reload'
}

export interface ConfigChangeSummary {
  change_type: ChangeType
  changed_paths: string[]
}

/** 比较两个配置快照，输出变更分类与路径 */
export function classifyConfigChange(before: ConfigBody, after: ConfigBody): ConfigChangeSummary {
  const entries = changedOnly(diffJson(before, after))
  const paths = entries.map((e) => e.path)
  let worst: ChangeType = 'hot_reload'
  for (const p of paths) {
    const c = classifyPath(p)
    if (SEVERITY[c] > SEVERITY[worst]) worst = c
  }
  return { change_type: worst, changed_paths: paths }
}