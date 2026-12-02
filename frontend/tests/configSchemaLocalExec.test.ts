// @vitest-environment jsdom
/**
 * R6-P2-1 证伪回归：RUNTIME_CONFIG_SCHEMA.tools.local_exec（t_a7e0a397）。
 *
 * 缺陷复现（docs/test_report_r6_final.md §5.2，基线 77230ed）：
 *   validateConfigBody({tools:{...,local_exec:true}}) →
 *   ["tools: Additional properties are not allowed ('local_exec' was unexpected)"]
 * 修复（07a5803，已在 main@9fa5613）：tools.properties 增 local_exec:boolean，
 * 与后端 shared/protocols/config_schema.py 对齐（additionalProperties:false 不放宽）。
 * v1.3.5（t_8f643fc8，后端 c69d126）：local_exec 升级 anyOf boolean|object{enabled,auto_approve}，
 * 本文件类型护栏/快照标记/引导断言同步新契约；对象形态 golden 对拍见 localExecAutoApprove.test.ts。
 *
 * 本文件三层证伪：
 *  1. schema 单元：含 local_exec accept（修前 reject）；非法类型仍 reject；
 *     未知键仍 reject（防「放宽 additionalProperties」式假修复）；
 *  2. 契约镜像：tests/contract-snapshot/config_schema.py 与前端 schema 的
 *     tools 键集逐字一致（三副本同步护栏）；
 *  3. MSW 全链路：POST /config-versions（body 含 local_exec）→ /validate → valid:true。
 */
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { setActivePinia, createPinia } from 'pinia'
import { afterAll, beforeAll, describe, expect, it, vi } from 'vitest'
import { setupServer } from 'msw/node'
import {
  CONFIG_BODY_GUIDE,
  RUNTIME_CONFIG_SCHEMA,
  canonicalJsonString,
  defaultRuntimeConfig,
  validateConfigBody,
} from '@/utils/configSchema'
import { apiPost } from '@/api/client'
import { authHandlers } from '@/mocks/handlers/auth'
import { configHandlers } from '@/mocks/handlers/config'
import { resourceHandlers } from '@/mocks/handlers/resources'
import { DEMO_PASSWORD, initDb } from '@/mocks/db'

vi.mock('@/views/LoginView.vue', () => ({ default: { render: () => null } }))

const server = setupServer(...authHandlers, ...configHandlers, ...resourceHandlers)

beforeAll(async () => {
  await initDb()
  server.listen({ onUnhandledRequest: 'error' })
  setActivePinia(createPinia())
  await apiPost('/auth/login', { username: 'admin', password: DEMO_PASSWORD })
})
afterAll(() => server.close())

/** R6 报告 F1 的原始 body（去掉 local_exec 即 F2 通过用例） */
const TOOLS_WITH_LOCAL_EXEC = {
  allowed: ['query_ticket'],
  denied: [],
  max_tools_per_request: 16,
  local_exec: true,
}

describe('R6-P2-1 证伪：tools.local_exec schema 对齐', () => {
  it('修后 accept：tools 含 local_exec:true 通过校验（修前 reject，错误文本见 R6 §5.2）', () => {
    const outcome = validateConfigBody({ tools: TOOLS_WITH_LOCAL_EXEC })
    expect(outcome.errors).not.toContain(
      "tools: Additional properties are not allowed ('local_exec' was unexpected)",
    )
    expect(outcome).toEqual({ valid: true, errors: [] })
  })

  it('local_exec:false 同样 accept（布尔开关两态）', () => {
    expect(validateConfigBody({ tools: { ...TOOLS_WITH_LOCAL_EXEC, local_exec: false } })).toEqual({
      valid: true,
      errors: [],
    })
  })

  it('F2 回归：不含 local_exec 的旧 body 仍 accept（默认启用语义在后端）', () => {
    const { local_exec: _omit, ...without } = TOOLS_WITH_LOCAL_EXEC
    expect(validateConfigBody({ tools: without })).toEqual({ valid: true, errors: [] })
  })

  it('类型护栏：local_exec 非布尔/对象（anyOf）仍 reject（与后端 jsonschema 同口径）', () => {
    // v1.3.5（t_8f643fc8）：local_exec 升级 anyOf boolean|object{enabled,auto_approve}，
    // 错误文案镜像 jsonschema anyOf 口径（单条，路径 tools/local_exec）
    expect(validateConfigBody({ tools: { local_exec: 'true' } }).errors).toEqual([
      "tools/local_exec: 'true' is not valid under any of the given schemas",
    ])
    expect(validateConfigBody({ tools: { local_exec: 1 } }).errors).toEqual([
      'tools/local_exec: 1 is not valid under any of the given schemas',
    ])
  })

  it('additionalProperties:false 未放宽：tools 未知键仍 reject（防假修复）', () => {
    expect(validateConfigBody({ tools: { bogus_tool: true } }).errors).toEqual([
      "tools: Additional properties are not allowed ('bogus_tool' was unexpected)",
    ])
  })

  it('完整 body（partial=false）含 local_exec 亦 accept', () => {
    const body = defaultRuntimeConfig()
    ;(body.tools as Record<string, unknown>).local_exec = true
    expect(validateConfigBody(body, false)).toEqual({ valid: true, errors: [] })
  })

  it('UI 引导同步：CONFIG_BODY_GUIDE.tools 文案与示例含 local_exec（v1.3.5 对象形态）', () => {
    const help = CONFIG_BODY_GUIDE.find((h) => h.key === 'tools')
    expect(help).toBeDefined()
    expect(help!.desc).toContain('local_exec')
    expect(help!.desc).toContain('auto_approve')
    expect(help!.example).toContain('"local_exec": { "enabled": true, "auto_approve": false }')
  })
})

describe('R6-P2-1 契约镜像：前端 schema × 后端 config_schema.py 快照', () => {
  it('tools 属性键集逐字一致（allowed/denied/max_tools_per_request/local_exec/http_request）', () => {
    const py = readFileSync(resolve(__dirname, 'contract-snapshot/config_schema.py'), 'utf-8')
    // 后端 tools 块（至 channels 块为止）内 16 空格缩进的属性声明
    // （http_request 为 _HTTP_REQUEST_SCHEMA 引用、local_exec 为 _LOCAL_EXEC_SCHEMA
    //  引用（v1.3.5 t_8f643fc8 anyOf 升级），非内联 {，一并计入）
    const toolsBlock = py.slice(py.indexOf('"tools": {'), py.indexOf('"channels": {'))
    const backendKeys = [...toolsBlock.matchAll(/^ {16}"(\w+)": (?:\{|_HTTP_REQUEST_SCHEMA|_LOCAL_EXEC_SCHEMA)/gm)].map((m) => m[1]).sort()
    const feKeys = Object.keys(
      (RUNTIME_CONFIG_SCHEMA.properties!.tools as { properties: Record<string, unknown> }).properties,
    ).sort()
    // t_59fa6533（v1.2 F2）：新增 http_request（backend main d13db76）
    expect(feKeys).toEqual(['allowed', 'denied', 'http_request', 'local_exec', 'max_tools_per_request'])
    expect(feKeys).toEqual(backendKeys)
    expect(py).toContain('"local_exec": _LOCAL_EXEC_SCHEMA')
  })

  it('canonical JSON 含 local_exec 的 body 可稳定序列化（发布 sha 链路）', () => {
    const s = canonicalJsonString({ tools: TOOLS_WITH_LOCAL_EXEC })
    expect(s).toContain('"local_exec":true')
  })
})

describe('R6-P2-1 MSW 全链路：创建含 local_exec 的版本 → validate 通过', () => {
  it('POST /config-versions + /validate：valid:true（修前此处 reject）', async () => {
    const version = await apiPost<{ id: string }>('/config-versions', {
      template_id: 'tpl-global',
      body: { tools: TOOLS_WITH_LOCAL_EXEC },
      change_summary: 'R6-P2-1 证伪：local_exec 开关',
    })
    expect(version.id).toBeTruthy()
    const result = await apiPost<{ valid: boolean; errors: string[] }>(
      `/config-versions/${version.id}/validate`,
      {},
    )
    expect(result.errors).toEqual([])
    expect(result.valid).toBe(true)
  })
})