/**
 * 契约漂移护栏（M-03）。
 *
 * 1. 编译期：CONTRACT_ROUTES（由 scripts/gen-contract.mjs 从 openapi.json 生成）
 *    必须与 openapi.d.ts 的 keyof paths 完全一致 —— 任何一侧漂移都会导致
 *    CONTRACT_SYNCED 赋值类型错误，vue-tsc 门禁直接失败。
 * 2. 运行期（仅 dev/test）：assertContract 校验每个 API 请求的 method+path
 *    是否存在于契约；不存在即抛错，防止前端调用臆造端点。
 *
 * openapi.d.ts 由此被 API 层实际引用（类型约束 + 护栏），不再是死文件。
 */
import type { paths } from './generated/openapi'
import { CONTRACT_ROUTES, type ContractPath } from './generated/contract-routes'

// --- 编译期同步断言 ---------------------------------------------------------
type GeneratedPaths = keyof paths & string
type MissingFromTable = Exclude<GeneratedPaths, ContractPath>
type ExtraInTable = Exclude<ContractPath, GeneratedPaths>

/** 两侧路径集合必须完全一致；漂移时该常量的类型变为 never，赋值 true 报错 */
export type ContractSyncCheck = [MissingFromTable] extends [never]
  ? [ExtraInTable] extends [never]
    ? true
    : never
  : never
export const CONTRACT_SYNCED: ContractSyncCheck = true

// --- 运行期校验 -------------------------------------------------------------
interface Template {
  method: string
  segments: string[]
  literals: number
}

const TEMPLATES: Template[] = CONTRACT_ROUTES.map((r) => {
  const segments = r.path.split('/').filter(Boolean)
  return {
    method: r.method,
    segments,
    literals: segments.filter((s) => !s.startsWith('{')).length,
  }
})

/** 把具体 URL 归一化为契约模板路径；找不到返回 null */
export function matchContractPath(method: string, url: string): string | null {
  const clean = url.split('?')[0].split('#')[0]
  const withPrefix = clean.startsWith('/api/v1') ? clean : `/api/v1${clean.startsWith('/') ? '' : '/'}${clean}`
  const segs = withPrefix.split('/').filter(Boolean)
  const m = method.toLowerCase()
  let best: { template: Template; literals: number } | null = null
  for (const t of TEMPLATES) {
    if (t.method !== m || t.segments.length !== segs.length) continue
    let ok = true
    let literals = 0
    for (let i = 0; i < segs.length; i++) {
      const ts = t.segments[i]
      if (ts.startsWith('{')) {
        if (!segs[i]) { ok = false; break }
        continue
      }
      if (ts !== segs[i]) { ok = false; break }
      literals++
    }
    // 字面量匹配最多者优先（/config-versions/diff 胜过 /config-versions/{id}）
    if (ok && (!best || literals > best.literals)) best = { template: t, literals }
  }
  return best ? `/${best.template.segments.join('/')}` : null
}

/** dev/test 下校验请求是否命中契约；生产构建不执行（零开销） */
export function assertContract(method: string, url: string): void {
  if (matchContractPath(method, url) === null) {
    throw new Error(`[contract-drift] ${method.toUpperCase()} ${url} 不在 docs/contracts/openapi.json 中`)
  }
}

/** 是否启用运行期护栏：dev 与 test 环境启用，生产禁用 */
export function contractGuardEnabled(): boolean {
  return import.meta.env.DEV || import.meta.env.MODE === 'test'
}