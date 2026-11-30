/**
 * 契约漂移护栏生成器（M-03）：
 * 从 docs/contracts/openapi.json 提取全部 path+method，生成
 * src/api/generated/contract-routes.ts（as const 路由表）。
 *
 * 用法：node scripts/gen-contract.mjs（或 npm run generate:contract）
 * contract.ts 在编译期断言该表与 openapi.d.ts 的 keyof paths 完全一致，
 * 运行期（dev/test）对每个 API 请求做 path/method 校验，漂移即报错。
 */
import { existsSync, readFileSync, writeFileSync } from 'node:fs'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

const here = dirname(fileURLToPath(import.meta.url))
const root = resolve(here, '..')
// 契约真源候选（t_02cb8669 worktree 支持）：
//  1) 仓内副本 docs/contracts/openapi.json（独立 worktree / 单仓 checkout）
//  2) monorepo 根 ../../docs/contracts/openapi.json（主仓布局）
// 两份副本必须与后端真源 md5 一致（tests/feAlignContract.test.ts 三方对账）。
const candidates = [
  resolve(root, 'docs/contracts/openapi.json'),
  resolve(root, '../../docs/contracts/openapi.json'),
]
const source = candidates.find((p) => existsSync(p))
if (!source) {
  console.error(`contract source not found; tried:\n  ${candidates.join('\n  ')}`)
  process.exit(1)
}
const spec = JSON.parse(readFileSync(source, 'utf8'))

const METHODS = ['get', 'post', 'put', 'patch', 'delete', 'head', 'options']
const routes = []
for (const [path, item] of Object.entries(spec.paths ?? {})) {
  for (const method of METHODS) {
    if (item && typeof item === 'object' && method in item) {
      routes.push({ method, path })
    }
  }
}
routes.sort((a, b) => (a.path + a.method).localeCompare(b.path + b.method))

const body = routes.map((r) => `  { method: '${r.method}', path: '${r.path}' },`).join('\n')
const out = `/**
 * 自动生成（scripts/gen-contract.mjs）—— 请勿手改。
 * 来源：docs/contracts/openapi.json（${routes.length} 条 path+method）。
 */
export const CONTRACT_ROUTES = [
${body}
] as const

export type ContractRoute = (typeof CONTRACT_ROUTES)[number]
export type ContractPath = ContractRoute['path']
export type ContractMethod = ContractRoute['method']
`
const target = resolve(root, 'src/api/generated/contract-routes.ts')
writeFileSync(target, out, 'utf8')
console.log(`contract-routes.ts written: ${routes.length} routes -> ${target}`)