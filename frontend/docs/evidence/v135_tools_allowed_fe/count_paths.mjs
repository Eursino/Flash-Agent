// t_59ee0cf4 契约对账：paths 计数（md5 见 07_contract_md5.txt）
import { readFileSync } from 'node:fs'
const s = JSON.parse(readFileSync(new URL('../../../tests/contract-snapshot/openapi.json', import.meta.url), 'utf8'))
console.log('paths=' + Object.keys(s.paths).length)
