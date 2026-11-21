/* global process */
/**
 * MINOR-01 清账复核：URL 策略差分矩阵 —— 前端侧 + 合并比对。
 * esbuild 打包真实 src/utils/urlPolicy.ts（与复审同法），Node 执行；
 * 调用参数逐字镜像两个调用方：validation.ts validateBaseUrl（provider，
 * schemeLabel='http(s)'）与 channelContract.ts coerceEndpoint（channel）。
 *
 * 用法（cwd = frontend 仓库根）：
 *   node docs/evidence/cleanup_frontend_20261121/probe_url_parity_frontend.mjs <backend_results.json> <out.json>
 */
import { readFileSync, writeFileSync } from 'node:fs'
import { dirname, resolve } from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'
import { build } from 'esbuild'

const here = dirname(fileURLToPath(import.meta.url))
const root = resolve(here, '../../..')
const matrixPath = resolve(here, '../review_frontend_20261121_r1/url_policy_parity.json')
const before = JSON.parse(readFileSync(matrixPath, 'utf8'))
const backendRows = JSON.parse(readFileSync(resolve(process.argv[2]), 'utf8'))

const outfile = resolve(process.env.SCRATCH_DIR ?? '/tmp', 'urlPolicy.bundle.mjs')
await build({
  entryPoints: [resolve(root, 'src/utils/urlPolicy.ts')],
  bundle: true,
  format: 'esm',
  platform: 'node',
  outfile,
})
const { validateUrlPolicy } = await import(pathToFileURL(outfile).href)

const OPTS = {
  provider: { schemes: ['http', 'https'], allowQuery: false, fieldLabel: 'base_url', schemeLabel: 'http(s)' },
  channel: { schemes: ['ws', 'wss'], allowQuery: true, fieldLabel: 'long_connection_url', userinfoHint: 'secret_env' },
}

const cases = []
let backendMismatch = 0
for (let i = 0; i < before.cases.length; i++) {
  const { mode, value } = before.cases[i]
  const frontend_error = validateUrlPolicy(value, OPTS[mode])
  const backend_error = backendRows[i].backend_error
  //  sanity：本次后端重算必须与复审归档一致（否则说明矩阵口径不同）
  if (backend_error !== before.cases[i].backend_error) backendMismatch++
  cases.push({
    mode,
    value,
    frontend_error,
    backend_error,
    same_decision: (frontend_error === null) === (backend_error === null),
    same_message: frontend_error === backend_error,
    before_same_message: before.cases[i].same_message,
  })
}
const decisionParity = cases.filter((c) => c.same_decision).length
const identicalMessage = cases.filter((c) => c.same_message).length
const out = {
  probe: 'MINOR-01 清账复核（修复后）',
  total: cases.length,
  decision_parity: decisionParity,
  identical_message: identicalMessage,
  backend_recompute_mismatch: backendMismatch,
  before: { decision_parity: before.decision_parity, identical_message: before.identical_message },
  cases,
}
writeFileSync(resolve(process.argv[3]), JSON.stringify(out, null, 2))
console.log(`total=${cases.length} decision_parity=${decisionParity}/${cases.length} identical_message=${identicalMessage}/${cases.length} backend_recompute_mismatch=${backendMismatch}`)
console.log(`before: decision_parity=${before.decision_parity} identical_message=${before.identical_message}`)
for (const c of cases) {
  if (!c.same_decision || !c.same_message) {
    console.log(`DIFF [${c.mode}] ${JSON.stringify(c.value)} fe=${JSON.stringify(c.frontend_error)} be=${JSON.stringify(c.backend_error)} decision=${c.same_decision} message=${c.same_message}`)
  }
}
