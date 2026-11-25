// @vitest-environment jsdom
/**
 * W2-5 wire 级契约回归：真实 src/mocks/handlers/skills × 真实 api client。
 *
 * 卡面要求：MSW mock 镜像真实后端校验与错误码，禁止放宽约束。
 * 本文件逐条断言（对照 backend console/services/skill_service.py 与 openapi.json@247b6eff）：
 *  1. 列表平铺信封 {items,total,page,page_size,request_id} + 计算字段
 *     latest_version / latest_published_version / binding_count；
 *  2. 搜索/状态/风险筛选；分页越界 400 VALIDATION_ERROR（page≥1、page_size≤100）；
 *  3. 创建 201 + slug 校验 SKILL_NAME_INVALID / 重名 SKILL_NAME_TAKEN；
 *  4. 删除守卫：SKILL_IN_USE（references+dependencies 与后端同构）、
 *     SKILL_PUBLISHED_IMMUTABLE（published_versions/config_versions/replacement）、
 *     无引用无发布无快照 → 可删；
 *  5. 版本：desc 排序、include_body 条件字段 body（默认无 body 键）、
 *     创建守卫（白名单/保留路径/穿越/入口/归档）、发布 11 类 409 抽查；
 *  6. 依赖：草稿可改/已发布不可变、自依赖/成环/约束/不可满足；
 *  7. usage 引用面形状；挂载数据层 SKILL_DUPLICATE_MOUNT / SKILL_NO_PUBLISHED_VERSION；
 *  8. 权限：viewer 读可写拒（403 FORBIDDEN 逐字文案）。
 * 视图级展示判定由 skillsView.test.ts / skillDetailView.test.ts 覆盖，两层互补。
 */
import { setActivePinia, createPinia } from 'pinia'
import { afterAll, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'
import { setupServer } from 'msw/node'
import { apiDelete, apiGet, apiList, apiPatch, apiPost, apiPut, http, ApiError } from '@/api/client'
import { authHandlers } from '@/mocks/handlers/auth'
import { skillHandlers } from '@/mocks/handlers/skills'
import { DEMO_PASSWORD, initDb } from '@/mocks/db'
import {
  configSkillSnapshots, initSkillDb, resetSkillDb, skillVersions, skills,
} from '@/mocks/skillDb'
import type { Skill, SkillUsage, SkillVersionWithBody } from '@/api/types'

vi.mock('@/views/LoginView.vue', () => ({ default: { render: () => null } }))

const server = setupServer(...authHandlers, ...skillHandlers)

beforeAll(async () => {
  await initDb()
  server.listen({ onUnhandledRequest: 'error' })
  setActivePinia(createPinia())
  await apiPost('/auth/login', { username: 'admin', password: DEMO_PASSWORD })
})
afterAll(() => server.close())

beforeEach(async () => {
  resetSkillDb()
  await initSkillDb()
})

/** 原始 wire 响应（未经 client 解包），用于信封/键形断言 */
async function rawJson(path: string): Promise<{ status: number; body: Record<string, unknown> }> {
  const res = await http.get(path, { validateStatus: () => true })
  return { status: res.status, body: res.data as Record<string, unknown> }
}

async function expectApiError(p: Promise<unknown>, status: number, code: string): Promise<ApiError> {
  try {
    await p
  } catch (e) {
    expect(e).toBeInstanceOf(ApiError)
    const err = e as ApiError
    expect(err.status).toBe(status)
    expect(err.code).toBe(code)
    return err
  }
  throw new Error(`期望 ${status} ${code}，但请求成功了`)
}

describe('GET /skills —— 列表信封与计算字段', () => {
  it('平铺信封键形与契约一致；latest/latest_published/binding_count 如实计算', async () => {
    const { status, body } = await rawJson('/skills')
    expect(status).toBe(200)
    expect(Object.keys(body).sort()).toEqual(['items', 'page', 'page_size', 'request_id', 'total'])
    const page = await apiList<Skill>('/skills')
    expect(page.total).toBe(4)
    // 契约键形：latest_version / latest_published_version 是版本号 number|null（SkillOut）
    // 种子事实：invoice v1 已发布 + v2 草稿 → 最新 2 / 最新已发布 1
    const invoice = page.items.find((s) => s.id === 'skill-invoice')!
    expect(invoice.latest_version).toBe(2)
    expect(invoice.latest_published_version).toBe(1)
    expect(invoice.binding_count).toBe(1)
    const report = page.items.find((s) => s.id === 'skill-report')!
    expect(report.latest_version).toBe(1)
    expect(report.latest_published_version).toBeNull()
    expect(report.binding_count).toBe(0)
    const legacy = page.items.find((s) => s.id === 'skill-legacy')!
    expect(legacy.status).toBe('archived')
    expect(legacy.latest_published_version).toBe(1)
  })

  it('q / status / risk_level 筛选镜像后端', async () => {
    expect((await apiList<Skill>('/skills', { q: 'invoice' })).items.map((s) => s.id)).toEqual(['skill-invoice'])
    expect((await apiList<Skill>('/skills', { status: 'archived' })).items.map((s) => s.id)).toEqual(['skill-legacy'])
    expect((await apiList<Skill>('/skills', { risk_level: 'privileged' })).items.map((s) => s.id)).toEqual(['skill-triage'])
    expect((await apiList<Skill>('/skills', { q: '不存在' })).total).toBe(0)
  })

  it('分页越界 400 VALIDATION_ERROR（page≥1 / page_size 1..100，与契约一致不放宽）', async () => {
    await expectApiError(apiList('/skills', { page: 0 }), 400, 'VALIDATION_ERROR')
    // apiList 客户端把 >100 截断到 100（B-12）；绕过 apiList 直发时拦截器同形 400 拒收，
    // 证明链路任何一层都不放宽 page_size 上限
    await expectApiError(
      http.get('/skills', { params: { page_size: 101 }, validateStatus: () => true }),
      400, 'VALIDATION_ERROR',
    )
    await expectApiError(apiList('/skills', { page_size: 0 }), 400, 'VALIDATION_ERROR')
    const p2 = await apiList<Skill>('/skills', { page: 2, page_size: 2 })
    expect(p2.items).toHaveLength(2)
    expect(p2.page).toBe(2)
  })
})

describe('POST /skills —— 创建与 slug 校验', () => {
  it('合法创建 201，name 即 slug，owner 为当前用户', async () => {
    const created = await apiPost<Skill>('/skills', {
      name: 'demo-skill', display_name: '演示技能', description: '测试', risk_level: 'read_only', labels: ['demo'],
    })
    expect(created.name).toBe('demo-skill')
    expect(created.status).toBe('active')
    expect(created.owner_id).toBe('usr-admin')
    expect(created.latest_version).toBeNull()
    expect(created.binding_count).toBe(0)
  })

  it('非法 slug 400 SKILL_NAME_INVALID；重名 409 SKILL_NAME_TAKEN', async () => {
    await expectApiError(apiPost('/skills', { name: 'Bad_Slug!' }), 400, 'SKILL_NAME_INVALID')
    await expectApiError(apiPost('/skills', { name: 'a' }), 400, 'SKILL_NAME_INVALID')
    const err = await expectApiError(apiPost('/skills', { name: 'invoice-lookup' }), 409, 'SKILL_NAME_TAKEN')
    expect(err.message).toBe('技能名称已存在（全局唯一）')
  })
})

describe('GET/PATCH /skills/{id} —— 详情与元数据编辑', () => {
  it('详情 DataEnvelope 且 references 随详情返回；404 SKILL_NOT_FOUND', async () => {
    const { status, body } = await rawJson('/skills/skill-invoice')
    expect(status).toBe(200)
    expect(Object.keys(body).sort()).toEqual(['data', 'request_id'])
    const detail = await apiGet<Skill>('/skills/skill-invoice')
    expect(detail.references).toHaveLength(1)
    expect(detail.references![0].profile_id).toBe('prof-finance')
    await expectApiError(apiGet('/skills/skill-nope'), 404, 'SKILL_NOT_FOUND')
  })

  it('display_name 可改；已发布技能 name 不可改（SKILL_NAME_IMMUTABLE）；空 PATCH 拒绝', async () => {
    const patched = await apiPatch<Skill>('/skills/skill-invoice', { display_name: '发票查询（新）' })
    expect(patched.display_name).toBe('发票查询（新）')
    await expectApiError(apiPatch('/skills/skill-invoice', { name: 'invoice-v2' }), 409, 'SKILL_NAME_IMMUTABLE')
    await expectApiError(apiPatch('/skills/skill-invoice', {}), 400, 'SKILL_UPDATE_EMPTY')
    // 仅草稿的技能允许改 name
    const renamed = await apiPatch<Skill>('/skills/skill-report', { name: 'report-gen-x' })
    expect(renamed.name).toBe('report-gen-x')
  })
})

describe('DELETE /skills/{id} —— 守卫与后端逐字同构', () => {
  it('SKILL_IN_USE：references（Profile 挂载）+ dependencies（技能依赖）双清单', async () => {
    const err = await expectApiError(apiDelete('/skills/skill-invoice'), 409, 'SKILL_IN_USE')
    expect(err.message).toBe('技能仍被 Profile 挂载或被其他技能依赖，禁止删除')
    const refs = err.details.references as Array<Record<string, unknown>>
    expect(refs).toHaveLength(1)
    expect(Object.keys(refs[0]).sort()).toEqual([
      'binding_id', 'enabled', 'pinned_version_id', 'priority',
      'profile_id', 'profile_name', 'profile_slug', 'version_policy',
    ])
    expect(refs[0]).toMatchObject({
      binding_id: 'skb-fin-invoice', profile_id: 'prof-finance',
      profile_name: '财务助手', profile_slug: 'finance-assistant',
      version_policy: 'follow_published', priority: 10, enabled: true,
    })
    const deps = err.details.dependencies as Array<Record<string, unknown>>
    expect(deps).toHaveLength(1)
    expect(deps[0]).toMatchObject({
      skill_id: 'skill-triage', skill_name: 'ticket-triage',
      skill_version_id: 'skv-triage-1', version: 1, version_constraint: '>=:1', optional: false,
    })
    // 守卫后技能仍在
    expect((await apiGet<Skill>('/skills/skill-invoice')).id).toBe('skill-invoice')
  })

  it('SKILL_PUBLISHED_IMMUTABLE：已发布版本清单 + replacement 指引（下架走 PATCH）', async () => {
    const err = await expectApiError(apiDelete('/skills/skill-legacy'), 409, 'SKILL_PUBLISHED_IMMUTABLE')
    expect(err.message).toContain('历史不可物理删除')
    expect(err.details.published_versions).toEqual([
      { version_id: 'skv-legacy-1', version: 1, published_at: expect.any(String) },
    ])
    expect(err.details.config_versions).toEqual([])
    expect(err.details.replacement).toEqual({ method: 'PATCH', path: '/api/v1/skills/skill-legacy' })
  })

  it('配置快照引用也触发 SKILL_PUBLISHED_IMMUTABLE（config_versions 清单）', async () => {
    configSkillSnapshots.push({ config_version_id: 'cv-test-1', skill_id: 'skill-report', skill_version_id: 'skv-report-1' })
    const err = await expectApiError(apiDelete('/skills/skill-report'), 409, 'SKILL_PUBLISHED_IMMUTABLE')
    const cvs = err.details.config_versions as Array<Record<string, unknown>>
    expect(cvs).toHaveLength(1)
    expect(cvs[0]).toMatchObject({ config_version_id: 'cv-test-1', skill_version_id: 'skv-report-1' })
  })

  it('无引用、无已发布版本、无快照 → 删除成功，随后 404', async () => {
    await apiDelete('/skills/skill-report')
    await expectApiError(apiGet('/skills/skill-report'), 404, 'SKILL_NOT_FOUND')
    expect((await apiList<Skill>('/skills')).total).toBe(3)
  })
})

describe('版本列表/创建 —— include_body 条件字段与创建守卫', () => {
  it('默认 desc 排序且无 body 键；include_body=true 才返回正文', async () => {
    const plain = await apiList<SkillVersionWithBody>('/skills/skill-invoice/versions')
    expect(plain.items.map((v) => v.version)).toEqual([2, 1])
    for (const v of plain.items) {
      for (const f of v.files ?? []) expect('body' in f).toBe(false)
    }
    const withBody = await apiList<SkillVersionWithBody>('/skills/skill-invoice/versions', { include_body: true })
    const v2 = withBody.items.find((v) => v.version === 2)!
    const entry = (v2.files ?? []).find((f) => f.rel_path === 'SKILL.md')!
    expect(entry.body).toContain('批量查询（v2 新增）')
    const triage = await apiList<SkillVersionWithBody>('/skills/skill-triage/versions', { include_body: true })
    const script = (triage.items[0]?.files ?? []).find((f) => f.rel_path === 'scripts/triage.py')!
    expect(script.content_kind).toBe('script')
    expect(script.body).toContain('def triage(')
  })

  it('创建草稿 201：版本号递增、based_on 回显、manifest 非空', async () => {
    const created = await apiPost<SkillVersionWithBody>('/skills/skill-invoice/versions', {
      skill_md: '# invoice-lookup v3\n\n更新说明。',
      files: [{ rel_path: 'scripts/batch.py', body: 'print("batch")\n' }],
      changelog: 'v3', based_on_version: 2,
    })
    expect(created.version).toBe(3)
    expect(created.status).toBe('draft')
    expect(created.based_on_version).toBe(2)
    expect(created.file_count).toBe(2)
    expect(created.manifest_sha256).toMatch(/^[0-9a-f]{64}$/)
  })

  it('创建守卫：白名单/保留路径/穿越/空入口/归档/based_on 不存在', async () => {
    const md = '# x\n\n正文。'
    await expectApiError(
      apiPost('/skills/skill-invoice/versions', { skill_md: md, files: [{ rel_path: 'scripts/run.exe', body: 'x' }] }),
      400, 'SKILL_FILE_TYPE_NOT_ALLOWED',
    )
    await expectApiError(
      apiPost('/skills/skill-invoice/versions', { skill_md: md, files: [{ rel_path: 'SKILL.md', body: 'x' }] }),
      400, 'SKILL_FILE_RESERVED_PATH',
    )
    await expectApiError(
      apiPost('/skills/skill-invoice/versions', { skill_md: md, files: [{ rel_path: '../escape.py', body: 'x' }] }),
      400, 'SKILL_FILE_PATH_INVALID',
    )
    await expectApiError(apiPost('/skills/skill-invoice/versions', { skill_md: '   ' }), 400, 'SKILL_ENTRY_INVALID')
    // 二进制判定镜像后端：脚本后缀 + 前 8 字符 %PDF- 魔数 → SKILL_FILE_INVALID
    await expectApiError(
      apiPost('/skills/skill-invoice/versions', {
        skill_md: md, files: [{ rel_path: 'scripts/evil.py', body: '%PDF-1.4 假装是脚本' }],
      }),
      400, 'SKILL_FILE_INVALID',
    )
    await expectApiError(apiPost('/skills/skill-legacy/versions', { skill_md: md }), 409, 'SKILL_ARCHIVED')
    await expectApiError(
      apiPost('/skills/skill-invoice/versions', { skill_md: md, based_on_version: 99 }),
      404, 'SKILL_VERSION_NOT_FOUND',
    )
  })
})

describe('发布 —— draft→published 与 409 守卫', () => {
  it('草稿发布成功：状态翻转 + published_at/published_by 回显', async () => {
    const published = await apiPost<SkillVersionWithBody>('/skills/skill-report/versions/1/publish')
    expect(published.status).toBe('published')
    expect(published.published_at).toBeTruthy()
    expect(published.published_by).toBe('usr-admin')
    const skill = await apiGet<Skill>('/skills/skill-report')
    expect(skill.latest_published_version).toBe(1)
  })

  it('重复发布 409 SKILL_VERSION_ALREADY_PUBLISHED；revoked 409；归档技能 409', async () => {
    await expectApiError(apiPost('/skills/skill-invoice/versions/1/publish'), 409, 'SKILL_VERSION_ALREADY_PUBLISHED')
    const v2 = skillVersions.find((v) => v.id === 'skv-invoice-2')!
    v2.status = 'revoked'
    await expectApiError(apiPost('/skills/skill-invoice/versions/2/publish'), 409, 'SKILL_VERSION_REVOKED')
    v2.status = 'draft'
    skills.find((s) => s.id === 'skill-invoice')!.status = 'archived'
    await expectApiError(apiPost('/skills/skill-invoice/versions/2/publish'), 409, 'SKILL_ARCHIVED')
  })

  it('含脚本但风险级别未达 privileged → 409 SKILL_RISK_UNDERSTATED（禁止低估风险）', async () => {
    await apiPost('/skills/skill-report/versions', {
      skill_md: '# report-gen\n\n带脚本的草稿。',
      files: [{ rel_path: 'scripts/gen.py', body: 'print(1)\n' }],
    })
    const err = await expectApiError(apiPost('/skills/skill-report/versions/2/publish'), 409, 'SKILL_RISK_UNDERSTATED')
    expect(err.message).toContain('privileged')
  })

  it('发布不存在的版本 404 SKILL_VERSION_NOT_FOUND', async () => {
    await expectApiError(apiPost('/skills/skill-report/versions/9/publish'), 404, 'SKILL_VERSION_NOT_FOUND')
  })
})

describe('依赖声明 —— 草稿可改、已发布不可变、自依赖/成环/约束/可满足', () => {
  it('GET 依赖清单回显被依赖技能与约束', async () => {
    const out = await apiGet<{ dependencies: Array<Record<string, unknown>> }>('/skills/skill-triage/dependencies?version=1')
    expect(out.dependencies).toHaveLength(1)
    expect(out.dependencies[0]).toMatchObject({
      depends_on_skill_id: 'skill-invoice', version_constraint: '>=:1', optional: false,
    })
  })

  it('已发布版本改依赖 409 SKILL_VERSION_IMMUTABLE；草稿可改', async () => {
    await expectApiError(
      apiPut('/skills/skill-triage/versions/1/dependencies', { dependencies: [] }),
      409, 'SKILL_VERSION_IMMUTABLE',
    )
    // 新建 triage 草稿 v2，再声明对 invoice 的依赖（invoice 有已发布 v1：可满足、无环）
    await apiPost('/skills/skill-triage/versions', { skill_md: '# ticket-triage v2\n\n草稿。' })
    const out = await apiPut<{ dependencies: Array<Record<string, unknown>> }>(
      '/skills/skill-triage/versions/2/dependencies',
      { dependencies: [{ depends_on_skill_id: 'skill-invoice', version_constraint: '>=:1', optional: false }] },
    )
    expect(out.dependencies).toHaveLength(1)
    expect(out.dependencies[0]).toMatchObject({ depends_on_skill_id: 'skill-invoice', version_constraint: '>=:1' })
  })

  it('自依赖/非法约束/不可满足/成环 —— 400 错误码逐一对应', async () => {
    const put = (deps: unknown[]) => apiPut('/skills/skill-invoice/versions/2/dependencies', { dependencies: deps })
    await expectApiError(put([{ depends_on_skill_id: 'skill-invoice', version_constraint: '>=:1' }]), 400, 'SKILL_DEPENDENCY_SELF')
    await expectApiError(put([{ depends_on_skill_id: 'skill-triage', version_constraint: '~=1' }]), 400, 'SKILL_DEPENDENCY_CONSTRAINT_INVALID')
    await expectApiError(put([{ depends_on_skill_id: 'skill-report', version_constraint: '>=:1' }]), 400, 'SKILL_DEPENDENCY_UNSATISFIED')
    await expectApiError(put([{ depends_on_skill_id: 'skill-triage', version_constraint: '>=:1' }]), 400, 'SKILL_DEPENDENCY_CYCLE')
    await expectApiError(put([{ depends_on_skill_id: 'skill-nope', version_constraint: '>=:1' }]), 404, 'SKILL_NOT_FOUND')
  })
})

describe('usage 引用面 + 挂载数据层错误码（W2-6 仅数据层，不做 UI）', () => {
  it('usage：Profile 引用按 priority 排序，解析版本如实', async () => {
    const usage = await apiGet<SkillUsage>('/skills/skill-invoice/usage')
    expect(usage.skill_id).toBe('skill-invoice')
    expect(usage.profile_count).toBe(1)
    expect((usage.profiles ?? [])[0]).toMatchObject({
      binding_id: 'skb-fin-invoice', profile_id: 'prof-finance',
      profile_name: '财务助手', profile_slug: 'finance-assistant',
      version_mode: 'latest', resolved_version: 1, sort_order: 10, enabled: true,
    })
    expect(usage.config_version_count).toBe(0)
    expect(usage.runtime_count).toBe(0)
    const triage = await apiGet<SkillUsage>('/skills/skill-triage/usage')
    expect((triage.profiles ?? [])[0]).toMatchObject({ version_mode: 'pinned', pinned_version: 1, resolved_version: 1 })
  })

  it('重复挂载 409 SKILL_DUPLICATE_MOUNT；latest 无已发布版本 409 SKILL_NO_PUBLISHED_VERSION', async () => {
    await expectApiError(
      apiPut('/profiles/prof-finance/skills', {
        skills: [
          { skill_id: 'skill-invoice', version_mode: 'latest' },
          { skill_id: 'skill-invoice', version_mode: 'latest' },
        ],
      }),
      409, 'SKILL_DUPLICATE_MOUNT',
    )
    const err = await expectApiError(
      apiPut('/profiles/prof-support/skills', { skills: [{ skill_id: 'skill-report', version_mode: 'latest' }] }),
      409, 'SKILL_NO_PUBLISHED_VERSION',
    )
    expect(err.message).toContain('不会下发草稿内容')
  })
})

describe('权限 —— 读 profiles:read / 写 profiles:write', () => {
  it('viewer 可读列表，写操作 403 FORBIDDEN 逐字文案', async () => {
    await apiPost('/auth/login', { username: 'viewer', password: DEMO_PASSWORD })
    try {
      expect((await apiList<Skill>('/skills')).total).toBe(4)
      const err = await expectApiError(apiPost('/skills', { name: 'viewer-skill' }), 403, 'FORBIDDEN')
      expect(err.message).toBe('权限不足：需要 profiles:write')
      await expectApiError(apiDelete('/skills/skill-report'), 403, 'FORBIDDEN')
    } finally {
      await apiPost('/auth/login', { username: 'admin', password: DEMO_PASSWORD })
    }
  })
})

// ---------------------------------------------------------------------------
// W2-fe-fix-R1（t_1481f7bb）M1/M2/M5：pydantic schema 校验镜像
// （超限 400 VALIDATION_ERROR + details.fields[{loc,type,msg}] 同形，禁放宽）
// ---------------------------------------------------------------------------
type FieldIssue = { loc: string[]; type: string; msg: string }
function fieldsOf(err: ApiError): FieldIssue[] {
  return (err.details?.fields ?? []) as FieldIssue[]
}

describe('W2-fe-fix M1 —— 挂载数上限 64（契约 ProfileSkillsPut.skills maxItems）', () => {
  it('64 个挂载受理；65 个 400 VALIDATION_ERROR（too_long，loc=body.skills，msg 含 64）', async () => {
    // enabled:false 挂载只校验技能存在（不要求已发布版本）——批量造 65 个技能
    const ids: string[] = []
    for (let i = 0; i < 65; i++) {
      const s = await apiPost<Skill>('/skills', { name: `bulk-m1-${String(i).padStart(2, '0')}` })
      ids.push(s.id)
    }
    const mounts = ids.map((id) => ({ skill_id: id, version_mode: 'latest', enabled: false }))
    const okRes = await apiPut<{ skills: unknown[] }>('/profiles/prof-support/skills', { skills: mounts.slice(0, 64) })
    expect(okRes.skills).toHaveLength(64)
    const err = await expectApiError(
      apiPut('/profiles/prof-support/skills', { skills: mounts }),
      400, 'VALIDATION_ERROR',
    )
    expect(err.message).toBe('请求参数校验失败')
    expect(fieldsOf(err)[0]).toMatchObject({ loc: ['body', 'skills'], type: 'too_long' })
    expect(fieldsOf(err)[0].msg).toContain('64')
    expect(fieldsOf(err)[0].msg).toContain('65')
  })
})

describe('W2-fe-fix M2 —— POST/PATCH 元数据长度校验（display_name≤128 / description≤1000 / labels≤20）', () => {
  it('POST 超限逐项 400 VALIDATION_ERROR fields[] 同形；多项超限一次收集；边界值受理', async () => {
    const e1 = await expectApiError(
      apiPost('/skills', { name: 'm2-dn-long', display_name: 'x'.repeat(129) }),
      400, 'VALIDATION_ERROR',
    )
    expect(fieldsOf(e1)).toEqual([
      { loc: ['body', 'display_name'], type: 'string_too_long', msg: 'String should have at most 128 characters' },
    ])
    const e2 = await expectApiError(
      apiPost('/skills', { name: 'm2-desc-long', description: 'x'.repeat(1001) }),
      400, 'VALIDATION_ERROR',
    )
    expect(fieldsOf(e2)).toEqual([
      { loc: ['body', 'description'], type: 'string_too_long', msg: 'String should have at most 1000 characters' },
    ])
    const e3 = await expectApiError(
      apiPost('/skills', { name: 'm2-labels-long', labels: Array.from({ length: 21 }, (_, i) => `l${i}`) }),
      400, 'VALIDATION_ERROR',
    )
    expect(fieldsOf(e3)).toEqual([
      { loc: ['body', 'labels'], type: 'too_long', msg: 'List should have at most 20 items after validation, not 21' },
    ])
    // pydantic 一次收集全部字段错误（非首错即停）
    const e4 = await expectApiError(
      apiPost('/skills', { name: 'm2-multi-long', display_name: 'x'.repeat(129), labels: Array.from({ length: 21 }, (_, i) => `l${i}`) }),
      400, 'VALIDATION_ERROR',
    )
    expect(fieldsOf(e4).map((f) => f.loc.join('.'))).toEqual(['body.display_name', 'body.labels'])
    // 边界值（128/1000/20）受理
    const ok = await apiPost<Skill>('/skills', {
      name: 'm2-boundary-ok',
      display_name: 'x'.repeat(128),
      description: 'x'.repeat(1000),
      labels: Array.from({ length: 20 }, (_, i) => `l${i}`),
    })
    expect(ok.display_name).toHaveLength(128)
    expect(ok.description).toHaveLength(1000)
    expect(ok.labels).toHaveLength(20)
  })

  it('PATCH 同形：display_name 129 → 400；128 → 200；null 视为未提供（后端同形 SKILL_UPDATE_EMPTY）', async () => {
    const e1 = await expectApiError(
      apiPatch('/skills/skill-invoice', { display_name: 'x'.repeat(129) }),
      400, 'VALIDATION_ERROR',
    )
    expect(fieldsOf(e1)[0]).toMatchObject({ loc: ['body', 'display_name'], type: 'string_too_long' })
    const ok = await apiPatch<Skill>('/skills/skill-invoice', { display_name: 'x'.repeat(128) })
    expect(ok.display_name).toHaveLength(128)
    // 后端 update_skill：None=未提供（不清空）；全 None → SKILL_UPDATE_EMPTY（skill_service.py:437-441）
    await expectApiError(apiPatch('/skills/skill-invoice', { display_name: null }), 400, 'SKILL_UPDATE_EMPTY')
  })
})

describe('W2-fe-fix M5 —— 二进制判定共用口径（脚本后缀 + 前 8 字符 %PDF- 魔数）', () => {
  it('含 \\x1f 的文本脚本受理（旧 C0 正则会误拒）；%PDF- 魔数脚本 400 SKILL_FILE_INVALID', async () => {
    const ok = await apiPost<SkillVersionWithBody>('/skills/skill-invoice/versions', {
      skill_md: '# m5 回归\n正文',
      files: [{ rel_path: 'scripts/ctrl.py', body: 'print(1)\u001f', content_kind: 'script' }],
    })
    expect(ok.version).toBe(3)
    const err = await expectApiError(
      apiPost('/skills/skill-invoice/versions', {
        skill_md: '# m5 回归\n正文',
        files: [{ rel_path: 'scripts/fake.py', body: '%PDF-1.4 fake', content_kind: 'script' }],
      }),
      400, 'SKILL_FILE_INVALID',
    )
    expect(err.message).toContain('技能脚本必须是文本脚本，不收二进制内容')
  })
})
