// @vitest-environment jsdom
/**
 * t_0977225d —— Profile 生效口径对齐（人类指令第 3 点）契约回归。
 *
 * 镜像对象（后端 t_e8b3677c）：
 *  - shared/protocols/profile_prompt.py：SOUL→AGENTS→SKILL 拼装、段头标记行、
 *    `\n\n---\n\n` 分隔、模型自述行（provider 段生成）、发布期超限拒绝 / 运行期截断保留自述行。
 *  - console/services/profile_inline_service.py：发布期内联 manifest（kind/path/version/sha256）、
 *    错误码逐字（PROFILE_NOT_FOUND 404 / PROFILE_INLINE_MANUAL / PROFILE_NO_PUBLISHED_ARTIFACT /
 *    PROFILE_ARTIFACT_SHA_MISMATCH 409 / PROFILE_PROMPT_TOO_LONG）。
 *  - console/services/config_service.py：validate 预检 `profile: …` 前缀；publish 内联写回 +
 *    sha256/etag 刷新；effective 三级继承 profile 整段替换（无则剔除）。
 *
 * 真实 MSW handlers × 真实 api client × 真实登录；SHA-256 用 node:crypto 独立复算，
 * 绝不拿 mock 自己的哈希自证。
 */
import { createHash, webcrypto } from 'node:crypto'
import { setActivePinia, createPinia } from 'pinia'
import { afterAll, beforeAll, beforeEach, afterEach, describe, expect, it, vi } from 'vitest'
import { setupServer } from 'msw/node'
import { apiPost, ApiError } from '@/api/client'
import { configApi } from '@/api/modules/config'
import { runtimesApi } from '@/api/modules/runtimes'
import { authHandlers } from '@/mocks/handlers/auth'
import { resourceHandlers } from '@/mocks/handlers/resources'
import { configHandlers } from '@/mocks/handlers/config'
import { opsHandlers } from '@/mocks/handlers/ops'
import { adminHandlers } from '@/mocks/handlers/admin'
import { deviceHandlers } from '@/mocks/handlers/device'
import {
  artifacts, configTemplates, configVersions, DEMO_PASSWORD, initDb, profiles, runtimes,
} from '@/mocks/db'
import {
  initSkillDb, skillBindings, skillVersions, configSkillSnapshots, configPrivilegedAcks,
} from '@/mocks/skillDb'
import { defaultRuntimeConfig } from '@/utils/configSchema'
import {
  assembleDocuments, buildSystemPrompt, documentHeader, effectiveProfileFromLayers,
  isSkillPromptPath, modelIdentityLine, normalizeVendor, detectVendor,
  PROFILE_PROMPT_MAX_CHARS, SECTION_SEPARATOR, TRUNCATION_MARKER,
  validateSkillFileBodyMirror,
} from '@/utils/profileInline'
import type { ConfigBody, ConfigVersion, Profile, ProfileArtifact } from '@/api/types'

vi.mock('@/views/LoginView.vue', () => ({ default: { render: () => null } }))

// jsdom 无 SubtleCrypto：用 Node webcrypto 补齐，保证 mock 与断言都走真实 SHA-256
if (!globalThis.crypto?.subtle) {
  Object.defineProperty(globalThis, 'crypto', { value: webcrypto, configurable: true })
}

const realSha = (text: string): string => createHash('sha256').update(text, 'utf8').digest('hex')

const server = setupServer(
  ...authHandlers,
  ...resourceHandlers,
  ...configHandlers,
  ...opsHandlers,
  ...adminHandlers,
  ...deviceHandlers,
)

async function login(username: string): Promise<void> {
  await apiPost('/auth/login', { username, password: DEMO_PASSWORD })
}

// ---------------------------------------------------------------------------
// A. 拼装/自述行/截断 —— profile_prompt.py 逐字镜像
// ---------------------------------------------------------------------------

describe('profile_prompt 镜像（拼装 / 自述行 / 超限策略）', () => {
  const docs = [
    { kind: 'SKILL', path: 'skills/invoice-lookup/SKILL.md', version: 1, sha256: 'c'.repeat(64), body: '技能正文' },
    { kind: 'SOUL', path: 'SOUL.md', version: 2, sha256: 'a'.repeat(64), body: '灵魂正文' },
    { kind: 'AGENTS', path: 'AGENTS.md', version: 1, sha256: 'b'.repeat(64), body: '代理正文' },
    { kind: 'USER', path: 'USER.md', version: 1, sha256: 'd'.repeat(64), body: '不应注入' },
    { kind: 'MEMORY', path: 'MEMORY.md', version: 1, sha256: 'e'.repeat(64), body: '不应注入' },
    { kind: 'SKILL', path: 'skills/notes.md', version: 1, sha256: 'f'.repeat(64), body: '非 SKILL.md 不注入' },
  ]

  it('SOUL→AGENTS→SKILL 排序 + 段头标记行 + 分隔行；USER/MEMORY/非法 SKILL 路径不注入', () => {
    const text = assembleDocuments({ documents: docs })
    const soul = `<!-- profile: SOUL SOUL.md v2 sha256=${'a'.repeat(64)} -->\n灵魂正文`
    const agents = `<!-- profile: AGENTS AGENTS.md v1 sha256=${'b'.repeat(64)} -->\n代理正文`
    const skill = `<!-- profile: SKILL skills/invoice-lookup/SKILL.md v1 sha256=${'c'.repeat(64)} -->\n技能正文`
    expect(text).toBe([soul, agents, skill].join(SECTION_SEPARATOR))
    expect(text).not.toContain('不应注入')
    expect(text).not.toContain('非 SKILL.md 不注入')
    expect(documentHeader(docs[1])).toBe(`<!-- profile: SOUL SOUL.md v2 sha256=${'a'.repeat(64)} -->`)
  })

  it('is_skill_prompt_path：skills/<name>/SKILL.md 才注入（name 非空）', () => {
    expect(isSkillPromptPath('skills/invoice-lookup/SKILL.md')).toBe(true)
    expect(isSkillPromptPath('skills/a/b/SKILL.md')).toBe(true)
    expect(isSkillPromptPath('skills/SKILL.md')).toBe(false)
    expect(isSkillPromptPath('skills//SKILL.md')).toBe(false)
    expect(isSkillPromptPath('SOUL.md')).toBe(false)
    expect(isSkillPromptPath('skills/x/OTHER.md')).toBe(false)
  })

  it('模型自述行由 provider 段生成（VENDOR_SPECS.label + 实际 model/base_url）', () => {
    expect(modelIdentityLine({ vendor: 'strata', model: 'mock-small', baseUrl: 'http://mock-llm:8090/v1' }))
      .toBe('你当前使用 Strata 的 mock-small（endpoint http://mock-llm:8090/v1）；被问到用什么模型时如实回答这个标识。')
    expect(modelIdentityLine({ vendor: 'llama-cpp', model: 'qwen2.5', baseUrl: 'http://127.0.0.1:8080/v1' }))
      .toContain('llama.cpp (OpenAI 兼容)')
    expect(modelIdentityLine({ vendor: '不存在的厂商', model: 'm', baseUrl: 'http://x/v1' }))
      .toContain('通用 OpenAI 兼容')
    expect(modelIdentityLine({ vendor: 'strata', model: 'm', baseUrl: '' })).toContain('endpoint 未配置')
    expect(modelIdentityLine({ vendor: 'strata', model: '', baseUrl: 'http://x' })).toBe('')
    // t_1f199678（v1.3.3）：deepseek vendor 自述行（BE VENDOR_SPECS.deepseek.label = DeepSeek）
    expect(modelIdentityLine({ vendor: 'deepseek', model: 'deepseek-chat', baseUrl: 'https://api.deepseek.com/v1' }))
      .toBe('你当前使用 DeepSeek 的 deepseek-chat（endpoint https://api.deepseek.com/v1）；被问到用什么模型时如实回答这个标识。')
  })

  it('normalize_vendor / detect_vendor 镜像', () => {
    expect(normalizeVendor('LLaMA-Cpp')).toBe('llama_cpp')
    expect(normalizeVendor(' vLLM ')).toBe('vllm')
    expect(normalizeVendor('openai')).toBe('generic')
    expect(normalizeVendor(null)).toBe('generic')
    expect(detectVendor({ baseUrl: 'http://strata-gw:9000/v1', model: 'm' })).toBe('strata')
    expect(detectVendor({ baseUrl: 'http://host:8080/v1', model: 'vllm-model' })).toBe('vllm')
    expect(detectVendor({ baseUrl: 'http://x/v1', model: 'm' })).toBe('openai_compatible')
    expect(detectVendor({ baseUrl: '', model: '' })).toBe('generic')
    expect(detectVendor({ hint: 'Strata', baseUrl: '', model: '' })).toBe('strata')
    // t_1f199678（v1.3.3）：deepseek 归一/探测镜像（BE f8b7aa3 探针逐组对拍）
    expect(normalizeVendor('DeepSeek')).toBe('deepseek')
    // 连字符别名不成立：deep_seek 不在 VENDORS，两侧同归 generic（BE 探针对拍）
    expect(normalizeVendor('DEEP-SEEK')).toBe('generic')
    expect(detectVendor({ baseUrl: 'https://api.deepseek.com/v1', model: 'deepseek-chat' })).toBe('deepseek')
    expect(detectVendor({ baseUrl: 'http://localhost:8000/v1', model: 'deepseek-r1' })).toBe('deepseek')
    expect(detectVendor({ baseUrl: 'https://api.openai.com/v1', model: 'deepseek-chat' })).toBe('deepseek')
    expect(detectVendor({ hint: 'DeepSeek', baseUrl: '', model: '' })).toBe('deepseek')
    expect(detectVendor({ baseUrl: 'https://api.deepseek.com/v1', model: 'm', hint: 'strata' })).toBe('strata')
  })

  it('发布期超限拒绝：PROFILE_PROMPT_TOO_LONG 文案/details 逐字（含自述行）', () => {
    const big = { documents: [{ kind: 'SOUL', path: 'SOUL.md', version: 1, sha256: 'a'.repeat(64), body: 'x'.repeat(PROFILE_PROMPT_MAX_CHARS) }] }
    const provider = { vendor: 'strata', model: 'mock-small', base_url: 'http://mock-llm:8090/v1' }
    try {
      buildSystemPrompt(big, provider)
      expect.unreachable('应当抛出 PROFILE_PROMPT_TOO_LONG')
    } catch (e) {
      const err = e as { status: number; code: string; message: string; details: { chars: number; limit: number } }
      expect(err.status).toBe(400)
      expect(err.code).toBe('PROFILE_PROMPT_TOO_LONG')
      expect(err.details.limit).toBe(PROFILE_PROMPT_MAX_CHARS)
      expect(err.message).toBe(`Profile 拼装后 ${err.details.chars} 字符，超过 system_prompt 上限 ${PROFILE_PROMPT_MAX_CHARS}（请精简 SOUL/AGENTS/Skills 或拆分 profile）`)
      expect(err.details.chars).toBeGreaterThan(PROFILE_PROMPT_MAX_CHARS)
    }
  })

  it('运行期兜底截断：保留完整自述行 + TRUNCATION_MARKER，总长不超上限', () => {
    const identity = modelIdentityLine({ vendor: 'strata', model: 'mock-small', baseUrl: 'http://mock-llm:8090/v1' })
    const big = { documents: [{ kind: 'SOUL', path: 'SOUL.md', version: 1, sha256: 'a'.repeat(64), body: 'x'.repeat(500) }] }
    const prompt = buildSystemPrompt(big, { vendor: 'strata', model: 'mock-small', base_url: 'http://mock-llm:8090/v1' }, { maxChars: 300, truncate: true })
    expect(prompt.length).toBeLessThanOrEqual(300)
    expect(prompt.endsWith(identity)).toBe(true)
    expect(prompt).toContain(TRUNCATION_MARKER)
  })

  it('三级继承 profile 整段替换：最高含 profile 层生效；空段忽略；全无则 undefined', () => {
    const low = { profile_id: 'prof-low' }
    const high = { profile_id: 'prof-high', documents: [{ kind: 'SOUL', path: 'SOUL.md', version: 1, sha256: 'a'.repeat(64), body: '高层' }] }
    expect(effectiveProfileFromLayers([{ body: { profile: low } as ConfigBody }, { body: { profile: high } as ConfigBody }]))
      .toEqual(high)
    expect(effectiveProfileFromLayers([{ body: { profile: high } as ConfigBody }, { body: { profile: {} } as ConfigBody }]))
      .toEqual(high)
    expect(effectiveProfileFromLayers([{ body: {} as ConfigBody }, { body: null }])).toBeUndefined()
  })
})

// ---------------------------------------------------------------------------
// B. validate / publish / effective —— config_service + profile_inline_service 镜像
// ---------------------------------------------------------------------------

describe('配置发布 Profile 内联（真实 MSW handlers）', () => {
  let snapshot: {
    versions: ConfigVersion[]; templates: typeof configTemplates;
    artifacts: ProfileArtifact[]; profiles: Profile[];
    runtimes: Array<{ id: string; desired_version_id: string | null; applied_version_id: string | null; last_good_version_id: string | null; effective_config_sha256: string | null }>
  }

  // W2-6（D3）：模拟回填完成后的状态 —— legacy kind='SKILL' 制品行从 db 移除，
  // 技能改由 skillDb 绑定解析（initSkillDb 已种子 skb-fin-invoice → prof-finance）。
  let legacyFinanceSkill: (typeof artifacts)[number] | null = null
  let bindingsSnapshot: typeof skillBindings = []

  beforeAll(async () => {
    await initDb()
    await initSkillDb()
    const legacyIdx = artifacts.findIndex((a) => a.profile_id === 'prof-finance' && a.kind === 'SKILL')
    if (legacyIdx >= 0) legacyFinanceSkill = artifacts.splice(legacyIdx, 1)[0]
    bindingsSnapshot = JSON.parse(JSON.stringify(skillBindings))
    server.listen({ onUnhandledRequest: 'error' })
    setActivePinia(createPinia())
    await login('admin')
    snapshot = {
      versions: JSON.parse(JSON.stringify(configVersions)),
      templates: JSON.parse(JSON.stringify(configTemplates)),
      artifacts: JSON.parse(JSON.stringify(artifacts)),
      profiles: JSON.parse(JSON.stringify(profiles)),
      runtimes: runtimes.map((r) => ({
        id: r.id, desired_version_id: r.desired_version_id ?? null,
        applied_version_id: r.applied_version_id ?? null,
        last_good_version_id: r.last_good_version_id ?? null,
        effective_config_sha256: r.effective_config_sha256 ?? null,
      })),
    }
  })
  afterAll(() => server.close())
  beforeEach(() => {
    configVersions.splice(0, configVersions.length, ...JSON.parse(JSON.stringify(snapshot.versions)))
    configTemplates.splice(0, configTemplates.length, ...JSON.parse(JSON.stringify(snapshot.templates)))
    artifacts.splice(0, artifacts.length, ...JSON.parse(JSON.stringify(snapshot.artifacts)))
    profiles.splice(0, profiles.length, ...JSON.parse(JSON.stringify(snapshot.profiles)))
    skillBindings.splice(0, skillBindings.length, ...JSON.parse(JSON.stringify(bindingsSnapshot)))
    configSkillSnapshots.splice(0, configSkillSnapshots.length)
    configPrivilegedAcks.clear()
    for (const s of snapshot.runtimes) {
      const r = runtimes.find((x) => x.id === s.id)
      if (r) Object.assign(r, s)
    }
  })
  afterEach(async () => { await login('admin') })

  /** 建 runtime 作用域模板 + 草稿版本（body 带 profile 引用），返回版本 */
  async function mkVersion(profileRef: Record<string, unknown> | null, name: string): Promise<ConfigVersion> {
    const rtId = runtimes[0].id
    const tpl = await configApi.templates.create({
      name, scope_type: 'runtime', scope_id: rtId,
      body: { ...defaultRuntimeConfig(), ...(profileRef ? { profile: profileRef } : {}) } as ConfigBody,
    })
    return configApi.versions.create({
      template_id: tpl.id,
      body: { ...defaultRuntimeConfig(), ...(profileRef ? { profile: profileRef } : {}) } as ConfigBody,
      change_summary: 'profile 口径对齐用例',
    })
  }

  it('引用 prof-finance：validate 通过 → publish 内联 manifest（真实 sha256，draft v2 不入选）', async () => {
    const v = await mkVersion({ profile_id: 'prof-finance' }, 'profile-内联-happy')
    const beforeSha = v.body_sha256
    const validation = await configApi.versions.validate(v.id)
    expect(validation.valid).toBe(true)
    expect(validation.errors).toEqual([])

    const res = await configApi.versions.publish(v.id)
    const profile = res.version.body.profile
    expect(profile).toBeTruthy()
    expect(profile!.profile_id).toBe('prof-finance')
    expect(profile!.profile_slug).toBe('finance-assistant')
    expect(profile!.profile_name).toBe('财务助手')
    // 已发布制品：SOUL v1（draft v2 不入选）/ AGENTS v1；SKILL 来自绑定解析（W2-6 D3：invoice-lookup v1 已发布版）
    const invBody = skillVersions.find((x) => x.id === 'skv-invoice-1')!.files.find((f) => f.rel_path === 'SKILL.md')!.body
    expect(profile!.manifest).toEqual([
      { kind: 'SOUL', path: 'SOUL.md', version: 1, sha256: realSha(artifacts.find((a) => a.id === 'art-fin-soul-1')!.body ?? '') },
      { kind: 'AGENTS', path: 'AGENTS.md', version: 1, sha256: realSha(artifacts.find((a) => a.id === 'art-fin-agents-1')!.body ?? '') },
      { kind: 'SKILL', path: 'skills/invoice-lookup/SKILL.md', version: 1, sha256: realSha(invBody) },
    ])
    // documents 正文逐字 = 制品原文 / 技能版本文件正文；prompt_chars = 文档段字符数（不含自述行）
    const documentsText = assembleDocuments({ documents: profile!.documents })
    expect(profile!.prompt_chars).toBe(documentsText.length)
    expect(profile!.prompt_limit).toBe(PROFILE_PROMPT_MAX_CHARS)
    expect(profile!.assembled_sha256).toBe(realSha(documentsText))
    expect(profile!.documents!.map((d) => d.body)).toEqual([
      artifacts.find((a) => a.id === 'art-fin-soul-1')!.body,
      artifacts.find((a) => a.id === 'art-fin-agents-1')!.body,
      invBody,
    ])
    // 内联写回版本快照：sha256/etag 同步刷新
    expect(res.version.body_sha256).not.toBe(beforeSha)
    expect(res.version.etag).toBe(res.version.body_sha256)
    expect(res.affected_runtime_ids).toContain(runtimes[0].id)
  })

  it('slug 引用与 profile_id 等价', async () => {
    const v = await mkVersion({ slug: 'finance-assistant' }, 'profile-内联-slug')
    expect((await configApi.versions.validate(v.id)).valid).toBe(true)
    const res = await configApi.versions.publish(v.id)
    expect(res.version.body.profile?.profile_id).toBe('prof-finance')
  })

  it('未知 profile 引用：validate 报 profile: 前缀错误（PROFILE_NOT_FOUND 文案）', async () => {
    const v = await mkVersion({ profile_id: 'prof-不存在' }, 'profile-内联-404')
    const validation = await configApi.versions.validate(v.id)
    expect(validation.valid).toBe(false)
    expect(validation.errors).toEqual(['profile: 配置 body.profile 引用的 Profile 不存在'])
    // 未通过校验不可发布
    await expect(configApi.versions.publish(v.id)).rejects.toMatchObject({ status: 409, code: 'VERSION_NOT_VALIDATED' })
  })

  it('只有 draft 制品的 profile：validate 报「没有任何已发布」（PROFILE_NO_PUBLISHED_ARTIFACT 文案）', async () => {
    profiles.push({
      id: 'prof-draft-only', name: '仅草稿', slug: 'draft-only', description: '',
      created_by: 'usr-editor', created_at: new Date().toISOString(), updated_at: new Date().toISOString(),
    })
    artifacts.push({
      id: 'art-draft-only', profile_id: 'prof-draft-only', kind: 'SOUL', path: 'SOUL.md', version: 1,
      sha256: realSha('草稿'), body: '草稿', status: 'draft', created_by: 'usr-editor',
      created_at: new Date().toISOString(), published_at: null,
    })
    const v = await mkVersion({ profile_id: 'prof-draft-only' }, 'profile-内联-仅草稿')
    const validation = await configApi.versions.validate(v.id)
    expect(validation.valid).toBe(false)
    expect(validation.errors[0]).toBe('profile: Profile「仅草稿」没有任何已发布的 SOUL/AGENTS/Skills，发布后不会生效于对话；请先在 Profile 编辑器发布制品或挂载已发布技能')
  })

  it('手写 documents/manifest：拒绝（PROFILE_INLINE_MANUAL 文案），内联只能由发布期生成', async () => {
    const v = await mkVersion({
      documents: [{ kind: 'SOUL', path: 'SOUL.md', version: 1, sha256: 'a'.repeat(64), body: '手写' }],
    }, 'profile-内联-手写')
    const validation = await configApi.versions.validate(v.id)
    expect(validation.valid).toBe(false)
    expect(validation.errors[0]).toBe('profile: body.profile 只能引用 profile_id / slug；内联内容由发布期按已发布制品生成，不接受手写 documents/manifest')
  })

  it('制品 sha256 与内容不符：publish 409 PROFILE_ARTIFACT_SHA_MISMATCH', async () => {
    const v = await mkVersion({ profile_id: 'prof-finance' }, 'profile-内联-sha不符')
    expect((await configApi.versions.validate(v.id)).valid).toBe(true)
    const art = artifacts.find((a) => a.id === 'art-fin-soul-1')!
    art.sha256 = 'deadbeef'.repeat(8)
    try {
      await configApi.versions.publish(v.id)
      expect.unreachable('应当 409 拒绝')
    } catch (e) {
      const err = e as ApiError
      expect(err.status).toBe(409)
      expect(err.code).toBe('PROFILE_ARTIFACT_SHA_MISMATCH')
      expect(err.message).toContain('sha256 与内容不符，拒绝内联')
    }
  })

  // --- W2-6（SKILL-006）：D3 legacy 拒绝 / privileged ack 门禁 / 快照冻结 ---------

  it('D3：legacy kind=SKILL 残留 → validate 报 SKILL_LEGACY_BACKFILL_REQUIRED，publish 409（不做双读）', async () => {
    expect(legacyFinanceSkill).toBeTruthy()
    artifacts.push(JSON.parse(JSON.stringify(legacyFinanceSkill)))
    const v = await mkVersion({ profile_id: 'prof-finance' }, 'profile-内联-legacy残留')
    const validation = await configApi.versions.validate(v.id)
    expect(validation.valid).toBe(false)
    expect(validation.errors[0]).toContain('legacy')
    expect(validation.issues?.[0]?.code).toBe('SKILL_LEGACY_BACKFILL_REQUIRED')
    // validate 失败 → 版本非 validated，publish 被状态机门禁拦截（D3 在 validate 期 fail-closed）
    await expect(configApi.versions.publish(v.id)).rejects.toMatchObject({ status: 409, code: 'VERSION_NOT_VALIDATED' })
  })

  it('W2-6：privileged 技能（含脚本 ticket-triage）→ 首发 409 SKILL_PRIVILEGED_ACK_REQUIRED，ack 重发成功并冻结快照', async () => {
    skillBindings.push({ id: 'skb-test-triage', profile_id: 'prof-finance', skill_id: 'skill-triage', version_policy: 'pinned', pinned_version_id: 'skv-triage-1', priority: 20, enabled: true })
    const v = await mkVersion({ profile_id: 'prof-finance' }, 'profile-内联-privileged')
    expect((await configApi.versions.validate(v.id)).valid).toBe(true)
    // 未带 ack 首发：在任何写之前拒绝（版本仍为 validated，可安全重发）
    await expect(configApi.versions.publish(v.id)).rejects.toMatchObject({ status: 409, code: 'SKILL_PRIVILEGED_ACK_REQUIRED' })
    const res = await configApi.versions.publish(v.id, { acknowledge_privileged_skills: true })
    const profile = res.version.body.profile!
    // 脚本文件进 skill_files（只参与落盘，不进 system_prompt）
    expect(profile.skill_files?.map((f) => f.path)).toContain('skills/ticket-triage/scripts/triage.py')
    // 快照冻结 + ack 三列（Console 内部记录，不进 wire —— ADR-002）
    expect(configSkillSnapshots.some((s) => s.config_version_id === v.id && s.skill_id === 'skill-triage')).toBe(true)
    expect(configPrivilegedAcks.has(v.id)).toBe(true)
    expect(JSON.stringify(res.version)).not.toContain('privileged_ack')
  })

  it('生效配置：runtime 覆盖层发布后 body.profile 整段下发（manifest 与版本快照一致）', async () => {
    const v = await mkVersion({ profile_id: 'prof-finance' }, 'profile-内联-effective')
    await configApi.versions.validate(v.id)
    const res = await configApi.versions.publish(v.id)
    const effective = await runtimesApi.effectiveConfig(runtimes[0].id)
    expect(effective.body.profile).toEqual(res.version.body.profile)
    expect(effective.layers.some((l) => l.scope_type === 'runtime')).toBe(true)
  })

  it('无 profile 的版本：发布不改写 body（不虚构内联）', async () => {
    const v = await mkVersion(null, 'profile-内联-无profile')
    const before = JSON.stringify(v.body)
    expect((await configApi.versions.validate(v.id)).valid).toBe(true)
    const res = await configApi.versions.publish(v.id)
    expect(JSON.stringify(res.version.body)).toBe(before)
    expect(res.version.body.profile).toBeUndefined()
    expect(res.version.body_sha256).toBe(v.body_sha256)
  })
})

// ---------------------------------------------------------------------------
// W2-fe-fix-R1（t_1481f7bb）M5：二进制判定与 mocks/handlers/skills.ts 共用口径
// （脚本后缀 + 前 8 字符含 %PDF- 魔数；删除自创 C0 控制字符正则）
// ---------------------------------------------------------------------------
describe('W2-fe-fix M5 —— validateSkillFileBodyMirror 二进制判定（%PDF- 魔数口径）', () => {
  it('含 \\x1f 的文本脚本受理（旧 C0 正则误拒；后端 validate_skill_file_body 只查 NUL + %PDF-）', () => {
    expect(validateSkillFileBodyMirror('skills/demo/scripts/run.py', 'print(1)\u001f')).toBe('print(1)\u001f')
    expect(validateSkillFileBodyMirror('skills/demo/scripts/run.py', 'a\u0001b\u0008c')).toBe('a\u0001b\u0008c')
  })

  it('.py 前 8 字符含 %PDF- 魔数 → 拒收（旧实现放行）', () => {
    expect(() => validateSkillFileBodyMirror('skills/demo/scripts/run.py', '%PDF-1.4 fake'))
      .toThrow('技能脚本必须是文本脚本，不收二进制内容')
  })

  it('非脚本后缀不做二进制判定（SKILL.md 可含 %PDF- 字样）；NUL 仍拒收', () => {
    expect(validateSkillFileBodyMirror('skills/demo/SKILL.md', '%PDF- 只是字面量')).toBe('%PDF- 只是字面量')
    expect(() => validateSkillFileBodyMirror('skills/demo/SKILL.md', 'a\u0000b'))
      .toThrow('技能文件内容不允许 NUL 字符（只收文本脚本）')
  })
})