/**
 * O-3 构建版本戳：build 时生成 dist/build-meta.json（commit hash + 构建时间），
 * 部署后可从产物反查构建来源（R3 观察项：frontend-dist 无版本戳，无法反查 commit）。
 *
 * 方案从简：仅用 node 内置模块（child_process/fs/path），由 vite.config.ts 的
 * build-meta-stamp 插件在 closeBundle 阶段调用；不引入任何新依赖。
 * git 不可用/非仓库目录时降级为 'unknown'（不阻断构建），dirty 标记工作区是否有未提交改动。
 */
import { execFileSync } from 'node:child_process'
import { mkdirSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'

export interface BuildMeta {
  /** 完整 commit hash；git 不可用时 'unknown' */
  commit: string
  /** 短 hash（前 12 位，与部署镜像 tag 口径一致）；未知时 'unknown' */
  commit_short: string
  /** 构建时所在分支；detached HEAD 为 'HEAD'，git 不可用为 'unknown' */
  branch: string
  /** 工作区是否有未提交改动（含未跟踪文件）；git 不可用时 false */
  dirty: boolean
  /** 构建时间（ISO 8601 UTC） */
  built_at: string
}

/** 在 repoDir 执行 git 并返回 trim 后的 stdout；任何失败（非仓库/无 git）返回 null */
function git(repoDir: string, args: string[]): string | null {
  try {
    return execFileSync('git', args, {
      cwd: repoDir,
      encoding: 'utf8',
      stdio: ['ignore', 'pipe', 'ignore'],
    }).trim()
  } catch {
    return null
  }
}

/** 采集构建元信息。now 可注入以便测试断言确定性时间。 */
export function collectBuildMeta(repoDir: string, now: Date = new Date()): BuildMeta {
  const commit = git(repoDir, ['rev-parse', 'HEAD']) ?? 'unknown'
  const branch = git(repoDir, ['rev-parse', '--abbrev-ref', 'HEAD']) ?? 'unknown'
  const status = git(repoDir, ['status', '--porcelain'])
  return {
    commit,
    commit_short: commit === 'unknown' ? 'unknown' : commit.slice(0, 12),
    branch,
    dirty: status !== null && status.length > 0,
    built_at: now.toISOString(),
  }
}

/** 将元信息写入 <distDir>/build-meta.json（目录不存在则创建），返回写入路径。 */
export function writeBuildMeta(distDir: string, meta: BuildMeta): string {
  mkdirSync(distDir, { recursive: true })
  const file = join(distDir, 'build-meta.json')
  writeFileSync(file, JSON.stringify(meta, null, 2) + '\n', 'utf8')
  return file
}