/**
 * O-3 构建版本戳（scripts/build-meta.ts）：
 *  - collectBuildMeta：真实仓库 commit 与 git rev-parse HEAD 逐字一致、短 hash 前 12 位、
 *    分支/dirty 如实、built_at 为注入时间的 ISO（确定性）；
 *  - 非仓库目录降级 'unknown'（不阻断构建）；
 *  - writeBuildMeta：dist/build-meta.json 落盘可回读（部署后反查版本的产物形态）。
 */
import { execFileSync } from 'node:child_process'
import { mkdtempSync, readFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { afterAll, describe, expect, it } from 'vitest'
import { collectBuildMeta, writeBuildMeta, type BuildMeta } from '../scripts/build-meta'

const REPO_ROOT = fileURLToPath(new URL('..', import.meta.url))
const tmpDirs: string[] = []
function makeTmpDir(): string {
  const d = mkdtempSync(join(tmpdir(), 'fa-build-meta-'))
  tmpDirs.push(d)
  return d
}
afterAll(() => {
  for (const d of tmpDirs) rmSync(d, { recursive: true, force: true })
})

describe('collectBuildMeta（真实仓库）', () => {
  it('commit 与 git rev-parse HEAD 逐字一致；短 hash 前 12 位；built_at 为注入时间 ISO', () => {
    const head = execFileSync('git', ['rev-parse', 'HEAD'], { cwd: REPO_ROOT, encoding: 'utf8' }).trim()
    const branch = execFileSync('git', ['rev-parse', '--abbrev-ref', 'HEAD'], { cwd: REPO_ROOT, encoding: 'utf8' }).trim()
    const now = new Date('2026-11-22T04:30:00.000Z')
    const meta = collectBuildMeta(REPO_ROOT, now)
    expect(meta.commit).toBe(head)
    expect(meta.commit).toMatch(/^[0-9a-f]{40}$/)
    expect(meta.commit_short).toBe(head.slice(0, 12))
    expect(meta.branch).toBe(branch)
    expect(typeof meta.dirty).toBe('boolean')
    expect(meta.built_at).toBe('2026-11-22T04:30:00.000Z')
  })

  it('dirty 如实反映工作区状态（与 git status --porcelain 同口径）', () => {
    const porcelain = execFileSync('git', ['status', '--porcelain'], { cwd: REPO_ROOT, encoding: 'utf8' }).trim()
    const meta = collectBuildMeta(REPO_ROOT)
    expect(meta.dirty).toBe(porcelain.length > 0)
  })
})

describe('collectBuildMeta（git 不可用降级）', () => {
  it('非仓库目录 → commit/branch unknown、dirty false，不抛错', () => {
    const meta = collectBuildMeta(makeTmpDir())
    expect(meta.commit).toBe('unknown')
    expect(meta.commit_short).toBe('unknown')
    expect(meta.branch).toBe('unknown')
    expect(meta.dirty).toBe(false)
    expect(Number.isNaN(Date.parse(meta.built_at))).toBe(false)
  })
})

describe('writeBuildMeta（产物落盘）', () => {
  it('dist/build-meta.json 写入并可回读，JSON 往返逐字一致', () => {
    const dist = join(makeTmpDir(), 'dist')
    const meta: BuildMeta = {
      commit: 'a'.repeat(40),
      commit_short: 'a'.repeat(12),
      branch: 'main',
      dirty: false,
      built_at: '2026-11-22T04:30:00.000Z',
    }
    const file = writeBuildMeta(dist, meta)
    expect(file).toBe(join(dist, 'build-meta.json'))
    expect(JSON.parse(readFileSync(file, 'utf8'))).toEqual(meta)
  })

  it('真实采集 → 落盘 → 回读：commit 可反查（O-3 验收形态）', () => {
    const dist = join(makeTmpDir(), 'dist')
    const meta = collectBuildMeta(REPO_ROOT)
    const back = JSON.parse(readFileSync(writeBuildMeta(dist, meta), 'utf8')) as BuildMeta
    expect(back.commit).toBe(meta.commit)
    expect(back.built_at).toBe(meta.built_at)
  })
})