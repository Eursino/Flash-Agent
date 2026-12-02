// @vitest-environment jsdom
/**
 * t_8f643fc8（v1.3.5 LOCAL-EXEC-TOGGLE-FE）：tools.local_exec 免审批开关 —— 契约镜像证伪/守卫。
 *
 * 后端真源 = backend c69d126（shared/protocols/config_schema.py::_LOCAL_EXEC_SCHEMA +
 * resolve_local_exec_settings；v1.3.5 人类裁决：local_exec 从 boolean 升级 anyOf
 * boolean|object{enabled,auto_approve}，auto_approve 默认 false=每次人工审批）。
 * golden 数据 = 真实后端探针实测（PYTHONPATH=. venv，docs/evidence/v135-local-exec-toggle-fe/
 * be_probe.json），错误文案逐字镜像 Draft202012Validator anyOf 口径：
 *   `<pyRepr(value)> is not valid under any of the given schemas`（单条，路径 tools/local_exec）。
 *
 * 证伪点（未修基线 aa5727b 必须红）：
 *  F1. 对象形态 {enabled,auto_approve} 被旧 boolean schema 拒绝（'... is not of type boolean'）；
 *  F2. resolveLocalExecSettings 镜像缺失（后端 resolve_local_exec_settings 归一口径无 FE 对应）；
 *  F3. MSW 建版→validate 对象形态被拒（旧 boolean schema '... is not of type boolean'）。
 * 守卫点（修后必须绿）：golden 矩阵逐字对拍 + resolve 边缘例；旧 boolean/历史脏字符串
 * 读取归一不回归；快照 _LOCAL_EXEC_SCHEMA 标记存在（防手抄漂移）。
 */
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { setActivePinia, createPinia } from 'pinia'
import { afterAll, beforeAll, describe, expect, it, vi } from 'vitest'
import { setupServer } from 'msw/node'
import * as configSchema from '@/utils/configSchema'
import { RUNTIME_CONFIG_SCHEMA, validateConfigBody } from '@/utils/configSchema'
import { apiPost } from '@/api/client'
import { authHandlers } from '@/mocks/handlers/auth'
import { configHandlers } from '@/mocks/handlers/config'
import { resourceHandlers } from '@/mocks/handlers/resources'
import { DEMO_PASSWORD, initDb } from '@/mocks/db'

vi.mock('@/views/LoginView.vue', () => ({ default: { render: () => null } }))

const SNAPSHOT = readFileSync(resolve(__dirname, 'contract-snapshot/config_schema.py'), 'utf8')

interface LocalExecSettings { enabled: boolean; auto_approve: boolean }
interface GoldenCase { value: unknown; partial_errors: string[]; resolved: LocalExecSettings }

/** 后端 c69d126 探针实测矩阵（value → partial 校验错误 + resolve 归一），逐字嵌入 */
const GOLDEN: GoldenCase[] = [
  { value: true, partial_errors: [], resolved: { enabled: true, auto_approve: false } },
  { value: false, partial_errors: [], resolved: { enabled: false, auto_approve: false } },
  { value: "true", partial_errors: ["tools/local_exec: 'true' is not valid under any of the given schemas"], resolved: { enabled: true, auto_approve: false } },
  { value: "false", partial_errors: ["tools/local_exec: 'false' is not valid under any of the given schemas"], resolved: { enabled: false, auto_approve: false } },
  { value: "0", partial_errors: ["tools/local_exec: '0' is not valid under any of the given schemas"], resolved: { enabled: false, auto_approve: false } },
  { value: "no", partial_errors: ["tools/local_exec: 'no' is not valid under any of the given schemas"], resolved: { enabled: false, auto_approve: false } },
  { value: "off", partial_errors: ["tools/local_exec: 'off' is not valid under any of the given schemas"], resolved: { enabled: false, auto_approve: false } },
  { value: "TRUE", partial_errors: ["tools/local_exec: 'TRUE' is not valid under any of the given schemas"], resolved: { enabled: true, auto_approve: false } },
  { value: " yes ", partial_errors: ["tools/local_exec: ' yes ' is not valid under any of the given schemas"], resolved: { enabled: true, auto_approve: false } },
  { value: "1", partial_errors: ["tools/local_exec: '1' is not valid under any of the given schemas"], resolved: { enabled: true, auto_approve: false } },
  { value: 1, partial_errors: ["tools/local_exec: 1 is not valid under any of the given schemas"], resolved: { enabled: true, auto_approve: false } },
  { value: 0, partial_errors: ["tools/local_exec: 0 is not valid under any of the given schemas"], resolved: { enabled: true, auto_approve: false } },
  { value: null, partial_errors: ["tools/local_exec: None is not valid under any of the given schemas"], resolved: { enabled: true, auto_approve: false } },
  { value: [], partial_errors: ["tools/local_exec: [] is not valid under any of the given schemas"], resolved: { enabled: true, auto_approve: false } },
  { value: [true], partial_errors: ["tools/local_exec: [True] is not valid under any of the given schemas"], resolved: { enabled: true, auto_approve: false } },
  { value: {  }, partial_errors: [], resolved: { enabled: true, auto_approve: false } },
  { value: { "enabled": true }, partial_errors: [], resolved: { enabled: true, auto_approve: false } },
  { value: { "enabled": false }, partial_errors: [], resolved: { enabled: false, auto_approve: false } },
  { value: { "enabled": true, "auto_approve": true }, partial_errors: [], resolved: { enabled: true, auto_approve: true } },
  { value: { "enabled": true, "auto_approve": false }, partial_errors: [], resolved: { enabled: true, auto_approve: false } },
  { value: { "enabled": false, "auto_approve": true }, partial_errors: [], resolved: { enabled: false, auto_approve: false } },
  { value: { "auto_approve": true }, partial_errors: [], resolved: { enabled: true, auto_approve: true } },
  { value: { "auto_approve": false }, partial_errors: [], resolved: { enabled: true, auto_approve: false } },
  { value: { "auto_approve": "true" }, partial_errors: ["tools/local_exec: {'auto_approve': 'true'} is not valid under any of the given schemas"], resolved: { enabled: true, auto_approve: false } },
  { value: { "auto_approve": 1 }, partial_errors: ["tools/local_exec: {'auto_approve': 1} is not valid under any of the given schemas"], resolved: { enabled: true, auto_approve: false } },
  { value: { "enabled": "true", "auto_approve": true }, partial_errors: ["tools/local_exec: {'enabled': 'true', 'auto_approve': True} is not valid under any of the given schemas"], resolved: { enabled: true, auto_approve: false } },
  { value: { "enabled": null, "auto_approve": true }, partial_errors: ["tools/local_exec: {'enabled': None, 'auto_approve': True} is not valid under any of the given schemas"], resolved: { enabled: true, auto_approve: false } },
  { value: { "enabled": true, "auto_approve": true, "bogus": 1 }, partial_errors: ["tools/local_exec: {'enabled': True, 'auto_approve': True, 'bogus': 1} is not valid under any of the given schemas"], resolved: { enabled: true, auto_approve: true } },
  { value: { "enabled": 1 }, partial_errors: ["tools/local_exec: {'enabled': 1} is not valid under any of the given schemas"], resolved: { enabled: true, auto_approve: false } },
]

/** resolve 边缘：缺键 / tools 非对象 / config 非 Mapping（后端 LocalExecSettings() 默认） */
const RESOLVE_EDGE: Array<{ name: string; config: unknown; resolved: LocalExecSettings }> = [
  { name: "missing_key", config: { "tools": {  } }, resolved: { enabled: true, auto_approve: false } },
  { name: "tools_not_object", config: { "tools": "x" }, resolved: { enabled: true, auto_approve: false } },
  { name: "config_none", config: null, resolved: { enabled: true, auto_approve: false } },
  { name: "config_not_mapping", config: [1], resolved: { enabled: true, auto_approve: false } },
  { name: "no_tools_key", config: {  }, resolved: { enabled: true, auto_approve: false } },
]

/** 后端 _LOCAL_EXEC_SCHEMA 节点本体（探针导出，FE 逐键镜像对拍） */
const BE_LOCAL_EXEC_NODE = { "anyOf": [{ "type": "boolean" }, { "type": "object", "additionalProperties": false, "properties": { "enabled": { "type": "boolean" }, "auto_approve": { "type": "boolean", "default": false } } }] }

/** 命名空间取镜像函数：基线缺导出时给行为红（而非整文件 import 失败），证伪口径更清晰 */
const resolveLocalExecSettings = (configSchema as unknown as Record<string, unknown>)
  .resolveLocalExecSettings as ((config: unknown) => LocalExecSettings) | undefined

function feLocalExecNode(): unknown {
  const tools = (RUNTIME_CONFIG_SCHEMA.properties as Record<string, { properties?: Record<string, unknown> }>).tools
  return (tools.properties ?? {}).local_exec
}

describe('F1/G1 schema 镜像：local_exec anyOf boolean|object{enabled,auto_approve}', () => {
  it('快照含 _LOCAL_EXEC_SCHEMA 定义与引用（v1.3.5 对象形态契约标记）', () => {
    expect(SNAPSHOT).toContain('_LOCAL_EXEC_SCHEMA')
    expect(SNAPSHOT).toContain('"local_exec": _LOCAL_EXEC_SCHEMA')
    expect(SNAPSHOT).toContain('"auto_approve": {"type": "boolean", "default": False}')
  })

  it('FE local_exec 节点逐键等于后端 _LOCAL_EXEC_SCHEMA（anyOf 双分支 + default 注解）', () => {
    expect(feLocalExecNode()).toEqual(BE_LOCAL_EXEC_NODE)
  })

  it.each(GOLDEN.map((c, i) => [i, c] as const))(
    'golden#%i 校验错误逐字镜像后端（partial）', (_i, c) => {
      const out = validateConfigBody({ tools: { local_exec: c.value } }, true)
      expect(out.errors).toEqual(c.partial_errors)
      expect(out.valid).toBe(c.partial_errors.length === 0)
    },
  )

  it('对象形态 {enabled:true,auto_approve:true} 合法（证伪核心：基线 boolean schema 拒绝）', () => {
    const out = validateConfigBody({ tools: { local_exec: { enabled: true, auto_approve: true } } }, true)
    expect(out.errors).toEqual([])
    expect(out.valid).toBe(true)
  })

  it('旧 boolean true/false 仍合法（兼容不回归）', () => {
    for (const v of [true, false]) {
      const out = validateConfigBody({ tools: { local_exec: v } }, true)
      expect(out.errors).toEqual([])
      expect(out.valid).toBe(true)
    }
  })
})

describe('F2/G2 resolveLocalExecSettings 镜像 resolve_local_exec_settings（归一读取）', () => {
  it('镜像导出存在（基线缺导出 → 红）', () => {
    expect(typeof resolveLocalExecSettings, 'resolveLocalExecSettings 导出缺失（后端 resolve 镜像）').toBe('function')
  })

  it.each(GOLDEN.map((c, i) => [i, c] as const))(
    'golden#%i resolve 归一逐字对拍', (_i, c) => {
      expect(resolveLocalExecSettings).toBeTypeOf('function')
      expect(resolveLocalExecSettings!({ tools: { local_exec: c.value } })).toEqual(c.resolved)
    },
  )

  it.each(RESOLVE_EDGE.map((e) => [e.name, e] as const))(
    '边缘 %s：缺键/非对象回落默认 {enabled:true,auto_approve:false}', (_n, e) => {
      expect(resolveLocalExecSettings).toBeTypeOf('function')
      expect(resolveLocalExecSettings!(e.config)).toEqual(e.resolved)
    },
  )

  it('auto_approve 仅 enabled=true 时生效（enabled:false ∧ auto_approve:true → 归一 false）', () => {
    expect(resolveLocalExecSettings).toBeTypeOf('function')
    expect(resolveLocalExecSettings!({ tools: { local_exec: { enabled: false, auto_approve: true } } }))
      .toEqual({ enabled: false, auto_approve: false })
  })
})

describe('F3/G3 MSW 全链路：对象形态建版 → validate（与后端 validate 同源）', () => {
  const server = setupServer(...authHandlers, ...configHandlers, ...resourceHandlers)

  beforeAll(async () => {
    await initDb()
    server.listen({ onUnhandledRequest: 'error' })
    setActivePinia(createPinia())
    await apiPost('/auth/login', { username: 'admin', password: DEMO_PASSWORD })
  })
  afterAll(() => server.close())

  async function createAndValidate(localExec: unknown): Promise<{ valid: boolean; errors: string[] }> {
    const version = await apiPost<{ id: string }>('/config-versions', {
      template_id: 'tpl-global',
      body: { tools: { local_exec: localExec } },
      change_summary: 't_8f643fc8 local_exec 免审批开关证伪',
    })
    return apiPost<{ valid: boolean; errors: string[] }>(`/config-versions/${version.id}/validate`, {})
  }

  it('对象形态 {enabled:true,auto_approve:true} validate 通过（证伪核心：基线被拒）', async () => {
    const result = await createAndValidate({ enabled: true, auto_approve: true })
    expect(result.errors).toEqual([])
    expect(result.valid).toBe(true)
  })

  it('旧 boolean true validate 仍通过（兼容不回归）', async () => {
    const result = await createAndValidate(true)
    expect(result.errors).toEqual([])
    expect(result.valid).toBe(true)
  })

  it('auto_approve 非 boolean → validate 拒绝 + anyOf 文案逐字', async () => {
    const result = await createAndValidate({ auto_approve: 'true' })
    expect(result.valid).toBe(false)
    expect(result.errors).toContain(
      "tools/local_exec: {'auto_approve': 'true'} is not valid under any of the given schemas",
    )
  })
})