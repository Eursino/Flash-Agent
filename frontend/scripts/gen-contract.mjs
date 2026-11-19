/**
 * 契约漂移护栏生成器（M-03）：
 * 从 docs/contracts/openapi.json 提取全部 path+method，生成
 * src/api/generated/contract-routes.ts（as const 路由表）。
 *
 * 用法：node scripts/gen-contract.mjs（或 npm run generate:contract）
 * contract.ts 在编译期断言该表与 openapi.d.ts 的 keyof paths 完全一致，
 * 运行期（dev/test）对每个 API 请求做 path/method 校验，漂移即报错。
 */
import { readFileSync, writeFileSync } from 'node:fs'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

const here = dirname(fileURLToPath(import.meta.url))
const root = resolve(here, '..')
const spec = JSON.parse(readFileSync(resolve(root, '../../docs/contracts/openapi.json'), 'utf8'))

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