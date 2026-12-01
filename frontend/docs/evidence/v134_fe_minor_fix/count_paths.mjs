/* global process */
import { readFileSync } from 'node:fs'
const p = process.argv[2]
const spec = JSON.parse(readFileSync(p, 'utf8'))
console.log('paths:', Object.keys(spec.paths).length)
