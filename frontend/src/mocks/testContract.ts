/**
 * Mock 侧 FA-03 / FA-05 契约镜像（演示数据，不参与真实判定）。
 * 逐条镜像后端，顺序与错误码保持一致：
 *  - console/api/routes/jobs.py：execution_profile 先做 Runtime capability 门控（409），
 *    再拒 explicit+profile_id（400），runtime_equivalent 要求已应用已发布配置（409）；
 *  - console/services/test_service.py::create_test_run：枚举 / L4 级别校验（400）；
 *  - console/services/test_service.py::business_result_view + serialize：旧记录缺业务字段时
 *    投影 unknown / not_evaluated / unverified / []（不改动存量 result）；
 *  - runtime/task_result.py::evaluate_task：技术判据与业务状态分离，无业务断言 → unknown。
 */
import type { CreateTestRequest, RuntimeInfo, TestResult, TestRun } from '@/api/types'

/** shared/protocols/tests.py */
export const EXECUTION_PROFILES: readonly string[] = ['runtime_equivalent', 'explicit']
export const RUNTIME_EQUIVALENT_CAPABILITY = 'test_execution_profile'
export const EXECUTION_PROFILE_LEVELS: readonly string[] = ['agent_e2e', 'release_smoke']

export interface MockError {
  status: number
  code: string
  message: string
}

/** 镜像 test_service.supports_execution_profile（capabilities 非数组 / 缺声明 → false） */
export function supportsExecutionProfile(runtime: RuntimeInfo | undefined | null): boolean {
  const capabilities = runtime?.capabilities
  return Array.isArray(capabilities) && capabilities.includes(RUNTIME_EQUIVALENT_CAPABILITY)
}

/** 镜像 jobs.py:88-99 需要的「已应用版本」事实：版本存在 + status=='published' + applied_body 非空 */
export interface AppliedVersionRef {
  status?: string | null
  body?: Record<string, unknown> | null
}

/** 镜像 create_test_run 的 execution_profile 校验分支（路由层在前，service 层在后） */
export function validateExecutionProfile(
  body: CreateTestRequest,
  runtime: RuntimeInfo | undefined | null,
  appliedVersion?: AppliedVersionRef | null,
): MockError | null {
  const profile = body.execution_profile
  // 省略字段 = 旧客户端行为：不门控、不改口径
  if (profile === null || profile === undefined) return null
  // R1-MINOR-2：非法枚举由 Pydantic 层（schemas.py:672 Literal）在路由/服务之前拦下，
  // 路由与 service 的枚举分支（test_service.py:72-76 的 400 INVALID_EXECUTION_PROFILE）不可达
  // → 校验前置到 capability 门控之前。
  // 裁决 t_80f111f9（选项 B · 实机口径）：取 400 VALIDATION_ERROR。
  // 依据：后端 errors.py:151-161 把 RequestValidationError 统一映射 400；本仓权威契约
  //（openapi_contract.py MINOR-11 确定性重写后）150 个 operation 中 0 个声明 FastAPI 默认的
  // 校验状态码（全部改写为 400），POST /runtimes/{runtime_id}/tests 只声明 202/400 —— 即“契约
  // 口径=默认校验状态码”的前提不成立，契约与实机同口径；与 ops.ts:163 timeout 越界（同为
  // RequestValidationError）一致。
  if (!EXECUTION_PROFILES.includes(profile)) {
    return { status: 400, code: 'VALIDATION_ERROR', message: '请求参数校验失败' }
  }
  if (!supportsExecutionProfile(runtime)) {
    return { status: 409, code: 'RUNTIME_CAPABILITY_UNSUPPORTED', message: 'Runtime 不支持 test_execution_profile' }
  }
  if (profile === 'explicit' && body.profile_id) {
    return { status: 400, code: 'PROFILE_REQUIRES_RUNTIME_EQUIVALENT', message: 'explicit 执行口径不接受 profile_id' }
  }
  if (profile === 'runtime_equivalent') {
    // R1-MINOR-2：镜像 jobs.py:88-99 —— 光有 applied_version_id 不够，版本必须存在、
    // status=='published' 且 applied_body 非空，否则 409 PROFILE_NOT_AVAILABLE_FOR_RUNTIME。
    const version = appliedVersion ?? null
    const appliedBody = version?.body ?? null
    if (
      !runtime?.applied_version_id ||
      version === null ||
      version.status !== 'published' ||
      !appliedBody
    ) {
      return { status: 409, code: 'PROFILE_NOT_AVAILABLE_FOR_RUNTIME', message: 'Runtime 没有已应用的已发布配置' }
    }
    // 演示简化（未镜像，刻意保留）：jobs.py:100-114 的「所选 Profile 必须属于当前 applied body」。
    // mock 的 Profile 资源（prof-*）与演示 applied body 内的 profile.profile_id（profile-applied）
    // 不同源，镜像后演示里任何显式选择都会被 409 拒掉；此处只校验版本/发布态/应用体非空。
  }
  if (!EXECUTION_PROFILE_LEVELS.includes(body.level)) {
    return { status: 400, code: 'EXECUTION_PROFILE_REQUIRES_L4', message: 'execution_profile 仅适用于 agent_e2e / release_smoke' }
  }
  return null
}

/** 镜像 business_result_view：只投影结论，不改写存量 result（缺键才兜底，存量为 null 则原样） */
export function businessResultView(result: TestResult | null | undefined): TestResult {
  const view: TestResult = {
    task_status: 'unknown',
    task_reason: 'not_evaluated',
    evaluation_basis: 'unverified',
    missing_steps: [],
  }
  if (!result) return view
  if ('task_status' in result) view.task_status = result.task_status
  if ('task_reason' in result) view.task_reason = result.task_reason
  if ('evaluation_basis' in result) view.evaluation_basis = result.evaluation_basis
  if ('missing_steps' in result) view.missing_steps = result.missing_steps
  if ('technical_passed' in result) view.technical_passed = result.technical_passed
  if ('model_finish_reason' in result) view.model_finish_reason = result.model_finish_reason
  return view
}

/** 镜像 serialize()：result = {**result, **business_result_view(result)}（test_service.py:427-447） */
export function projectTestOut(test: TestRun): TestRun {
  // R1-MINOR-3：后端对空 result 也恒执行投影（_load(result_json) → {} 兜底），
  // 出参 result 永远是含业务四字段的对象；mock 不得在 result 为空时原样透传。
  const stored = test.result ?? {}
  return { ...test, result: { ...stored, ...businessResultView(test.result) } }
}

/**
 * 镜像 runtime/task_result.py::evaluate_task：技术判据与业务状态分离。
 * simulate 为演示开关注（'timeout' | 'tool_failed' | 'fail' | ''），镜像后端按 stop_reason
 * 分派原因码：超时/取消 → execution_incomplete，工具失败 → tool_execution_failed，
 * 仅当技术判据不成立才落到 technical_check_failed（不得一律 technical_check_failed）。
 */
export function evaluateBusinessResult(technicalPassed: boolean, simulate = ''): TestResult {
  if (simulate === 'timeout') {
    return {
      task_status: 'failed',
      task_reason: 'execution_incomplete',
      evaluation_basis: 'tool_evidence',
      missing_steps: [],
      technical_passed: false,
    }
  }
  if (simulate === 'tool_failed') {
    return {
      task_status: 'failed',
      task_reason: 'tool_execution_failed',
      evaluation_basis: 'tool_evidence',
      missing_steps: [],
      technical_passed: false,
    }
  }
  if (!technicalPassed) {
    return {
      task_status: 'failed',
      task_reason: 'technical_check_failed',
      evaluation_basis: 'tool_evidence',
      missing_steps: [],
      technical_passed: false,
    }
  }
  // 无业务断言：即使技术通过、非空回答，业务状态仍为 unknown（不得推断成功）
  return {
    task_status: 'unknown',
    task_reason: 'no_business_assertion',
    evaluation_basis: 'unverified',
    missing_steps: [],
    technical_passed: true,
  }
}

export interface ExecutionProfileResultInput {
  profile: string
  modelSource: 'fixture' | 'runtime'
  /** 请求侧（显式工具/预算/Profile） */
  requestedTools: string[]
  requestedMode: string | null
  requestedProfileId: string | null
  /** 实际侧（生效配置/授权工具/有效预算） */
  visibleTools: string[]
  effectiveMode: string
  effectiveBudget: { max_model_calls: number; max_tool_rounds: number; max_recovery_calls: number }
}

/**
 * 镜像 runtime/test_executor.py::_execution_differences 的结果字段形状
 * （演示值：结构同后端，数值取自请求/演示常量）。
 */
export function buildExecutionProfileResult(input: ExecutionProfileResultInput): TestResult {
  const flags: string[] = []
  // 镜像后端 requested_mode is None：只有调用方**省略** mode 才是「模式取自生效配置」；
  // 显式指定了 mode（哪怕与生效值不同）不得标记 mode_from_config。
  if (!input.requestedMode) flags.push('mode_from_config')
  const toolsDiffer = input.requestedTools.join(',') !== input.visibleTools.join(',')
  // 镜像后端两条独立 if：tools_filtered 与 tools_from_config 可同时追加（requested=[] 且可见非空）
  if (toolsDiffer) flags.push('tools_filtered')
  if (!input.requestedTools.length && input.visibleTools.length) flags.push('tools_from_config')
  if (!input.visibleTools.length) flags.push('zero_tools_model_only')

  const result: TestResult = {
    execution_profile: input.profile as TestResult['execution_profile'],
    model_source: input.modelSource,
    visible_tools: input.visibleTools,
    effective_budget: input.effectiveBudget,
    differences: {
      mode: {
        requested: input.requestedMode,
        effective: input.effectiveMode,
        // 镜像后端：requested_mode is not None and requested_mode != effective（省略 mode 不算差异）
        differs: input.requestedMode !== null && input.requestedMode !== input.effectiveMode,
      },
      tools: {
        requested: input.requestedTools,
        visible: input.visibleTools,
        differs: toolsDiffer,
      },
      budget: {
        requested: null,
        effective: input.effectiveBudget,
        differs: false,
      },
      profile: {
        requested: input.requestedProfileId,
        effective: input.requestedProfileId ?? 'profile-applied',
        differs: false,
      },
      flags,
    },
  }
  if (input.profile === 'runtime_equivalent') {
    // 镜像 equivalent_l4._profile_summary：脱敏摘要（不含 Profile 正文/历史）
    result.profile = {
      profile_id: input.requestedProfileId ?? 'profile-applied',
      version: 'v1',
      digest: 'mock-digest',
      prompt_hash: 'mock-prompt-hash',
      prompt_chars: 1280,
      prompt_tokens: 320,
    }
  }
  if (!input.visibleTools.length) {
    result.zero_tool_reason = 'model_only'
    result.display_note = '本次仅测模型回复'
  }
  return result
}
