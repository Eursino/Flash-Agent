"""Runtime 侧测试执行器：L1~L4，全部在隔离 test_session 中运行（TEST-001~003）。

- 写工具默认 Mock：``tool_policy=mock_write_tools`` 时写工具**不下发真实执行**，
  返回带 ``mocked=true`` 的确定性结果；``read_only`` 策略则直接过滤写工具 Schema；
- ``model_calls`` / ``tool_rounds`` 取自 flash 内核 trace 的**实际计数**，不是估算；
- 测试会话写入独立的 ``test_sessions/``，绝不写生产 Session。
"""

from __future__ import annotations

import json
import time
from typing import Any, Callable

from runtime.config_store import RuntimeStateStore
from runtime.case_runner import run_preset_case
from runtime.comparison import Comparison, compare_engines
from runtime.dry_run import DryRunToolExecutor, summarize_tool_results
from runtime.flash_runner import FlashRunner
from runtime.mcp_client import McpError, McpHttpClient
from runtime.modes import resolve_policy
from runtime.provider import ChatProvider, OpenAICompatibleProvider
from runtime.provider_credentials import (
    SecretLookup,
    describe_api_key_source,
    resolve_provider_api_key,
)
from runtime.runner_factory import RunnerFactory
from runtime.tool_runtime import (
    build_tool_executor,
    classify_tool_semantics,
    resolve_authorized_tools,
    resolve_denied_tools,
)
from runtime.tool_selector import ToolSelector
from runtime.types import ExecutionMode, RunRequest, ToolCall, ToolResult, ToolSpec
from shared.protocols import tests as tests_protocol
from shared.protocols.config_schema import config_errors
from shared.protocols.providers import coerce_token_limit
from shared.protocols.runner_policy import RUNNER_POLICY_FIELDS, visible_tools_limit
from shared.protocols.tests import TestLevel

RUNTIME_VERSION = "0.1.0"
EXECUTION_PROFILES = getattr(tests_protocol, "EXECUTION_PROFILES", ("runtime_equivalent", "explicit"))


def _failure_payload(code: str, message: str, **extra: Any) -> dict[str, Any]:
    """Structured test failure without exposing exception internals to callers."""
    return {
        "status": "failed",
        "passed": False,
        "errors": [f"{code}: {message}"],
        "error_code": code,
        "summary": message,
        "finish_reason": code.lower(),
        "model_calls": 0,
        "tool_rounds": 0,
        **extra,
    }


def _resolved_budget(run_request: RunRequest) -> dict[str, int]:
    policy = resolve_policy(
        run_request.mode,
        max_model_calls=run_request.max_model_calls,
        max_tool_rounds=run_request.max_tool_rounds,
        max_recovery_calls=run_request.max_recovery_calls,
    )
    return {
        "max_model_calls": policy.max_model_calls,
        "max_tool_rounds": policy.max_tool_rounds,
        "max_recovery_calls": policy.max_recovery_calls,
    }


def _execution_differences(
    request: dict[str, Any],
    run_request: RunRequest,
    *,
    visible_tools: list[str],
    effective_budget: dict[str, int],
    profile: dict[str, Any] | None = None,
    provider_injected: bool = False,
    engine_requested: str | None = None,
    engine_actual: str | None = None,
    fallback_reason: str | None = None,
) -> dict[str, Any]:
    """Explain how the actual isolated run differs from the caller's request."""
    requested_tools = [
        str(item.get("name") or "")
        for item in request.get("tools") or []
        if isinstance(item, dict) and item.get("name")
    ]
    policy_request = request.get("runner_policy") or {}
    requested_budget = {
        key: request.get(key, policy_request.get(key))
        for key in ("max_model_calls", "max_tool_rounds", "max_recovery_calls")
    }
    requested_mode = request.get("mode")
    requested_profile = request.get("profile_id")
    effective_profile = (profile or {}).get("profile_id")
    flags: list[str] = []
    if requested_mode is None:
        flags.append("mode_from_config")
    if requested_tools != visible_tools:
        flags.append("tools_filtered")
    if not requested_tools and visible_tools:
        flags.append("tools_from_config")
    if any(
        value is not None and value != effective_budget[key]
        for key, value in requested_budget.items()
    ):
        flags.append("budget_clamped")
    if requested_profile != effective_profile:
        flags.append("profile_from_config" if requested_profile is None else "profile_mismatch")
    if not requested_tools and not visible_tools:
        flags.append("zero_tools_model_only")
    if provider_injected:
        flags.append("provider_injected")
    differences = {
        "mode": {
            "requested": requested_mode,
            "effective": run_request.mode.value,
            "differs": requested_mode is not None and requested_mode != run_request.mode.value,
        },
        "tools": {
            "requested": requested_tools,
            "visible": list(visible_tools),
            "differs": requested_tools != visible_tools,
        },
        "budget": {
            "requested": requested_budget,
            "effective": dict(effective_budget),
            "differs": any(
                value is not None and value != effective_budget[key]
                for key, value in requested_budget.items()
            ),
        },
        "profile": {
            "requested": requested_profile,
            "effective": effective_profile,
            "differs": requested_profile != effective_profile,
        },
        "flags": flags,
    }
    if engine_requested is not None:
        differences["engine"] = {
            "requested": engine_requested,
            "effective": engine_actual,
            "fallback_reason": fallback_reason,
            "differs": engine_requested != engine_actual or bool(fallback_reason),
        }
    return differences


class RuntimeTestExecutor:
    def __init__(
        self,
        store: RuntimeStateStore,
        *,
        mcp_url: str = "",
        provider_factory: Callable[[dict[str, Any], float], ChatProvider] | None = None,
        env_provider: dict[str, Any] | None = None,
        secret_lookup: SecretLookup | None = None,
    ) -> None:
        self.store = store
        self.mcp_url = mcp_url
        self._provider_factory = provider_factory
        self._env_provider = env_provider or {}
        #: DEF-PV001-01：``api_key_ref`` 取值回调（与生产 /v1/execute 同一解析口径）。
        #: 由 ``RuntimeControlClient`` 注入 Console 设备身份客户端；未注入时该路径不可用。
        self._secret_lookup = secret_lookup
        #: 最近一次密钥来源快照（含引用名/来源类型，**不含明文**），失败回执也带上。
        self._last_provider_auth: dict[str, Any] = {}

    # --- 入口 ---
    async def run(self, request: dict[str, Any]) -> dict[str, Any]:
        level = str(request.get("level") or TestLevel.AGENT_E2E.value)
        timeout = float(request.get("timeout_seconds") or 40)
        started = time.monotonic()
        execution_profile = request.get("execution_profile")
        if execution_profile is not None and execution_profile not in EXECUTION_PROFILES:
            payload = _failure_payload(
                "EXECUTION_PROFILE_INVALID",
                f"execution_profile 必须是 {list(EXECUTION_PROFILES)}",
                execution_profile=execution_profile,
            )
            payload["level"] = level
            payload["elapsed_ms"] = int((time.monotonic() - started) * 1000)
            return payload
        model_source = "runtime"
        try:
            # TEST-004：预置用例优先（用例自带场景/断言，参数已由 Console 预填）。
            case = self.resolve_case(request)
            if case is not None:
                model_source = "fixture"
                payload = await self._run_case(request, case, timeout)
            elif level == TestLevel.HEALTH.value:
                payload = self._health(level)
            elif level == TestLevel.PROVIDER.value:
                payload = await self._provider_check(request, timeout)
            elif level == TestLevel.MCP.value:
                payload = await self._mcp_check(request, timeout)
            elif execution_profile == "runtime_equivalent":
                from runtime.equivalent_l4 import run_equivalent_l4

                payload = await run_equivalent_l4(self, request, timeout)
            else:
                payload = await self._agent_run(request, timeout)
        except Exception as exc:  # 结构化失败，不抛给控制通道
            payload = {
                "status": "failed",
                "passed": False,
                "errors": [f"{type(exc).__name__}: {exc}"],
                "summary": "测试执行异常",
                "model_calls": 0,
                "tool_rounds": 0,
                "model_source": model_source,
            }
            if execution_profile is not None:
                payload["execution_profile"] = execution_profile
            if self._last_provider_auth:
                # 401 类失败的排障关键：密钥来自哪个引用/来源（不含明文）。
                payload["provider_auth"] = dict(self._last_provider_auth)
        if execution_profile is not None:
            payload.setdefault("execution_profile", execution_profile)
            payload.setdefault("model_source", model_source)
        payload.setdefault("level", level)
        payload["elapsed_ms"] = int((time.monotonic() - started) * 1000)
        return payload

    # --- TEST-004 预置用例 ---
    def resolve_case(self, request: dict[str, Any]) -> dict[str, Any] | None:
        """解析本次请求绑定的预置用例（请求体快照优先，其次按 ``case_id`` 查库内定义）。"""
        from shared.protocols.test_cases import get_case

        case = request.get("case")
        if isinstance(case, dict) and case.get("id"):
            return dict(case)
        case_id = str(request.get("case_id") or "").strip()
        if not case_id:
            return None
        resolved = get_case(case_id)
        if resolved is None:
            raise ValueError(f"未知预置用例: {case_id}")
        return resolved

    async def _run_case(
        self, request: dict[str, Any], case: dict[str, Any], timeout: float
    ) -> dict[str, Any]:
        """真实执行预置用例并回填断言结论（详见 ``runtime.case_runner``）。"""
        payload = await run_preset_case(
            case,
            request=request,
            store=self.store,
            mcp_url=self.mcp_url,
            timeout=timeout,
        )
        payload["model_source"] = "fixture"
        if request.get("execution_profile") is not None:
            payload["execution_profile"] = request["execution_profile"]
        detail = dict(payload.get("case") or {})
        detail["runtime_version"] = RUNTIME_VERSION
        # 用例结论可能「通过」而底层 run 是 timeout/failed（例如工具超时用例），
        # 两个事实都要留在结果里，报告据此如实展示，绝不把超时说成成功。
        detail["case_passed"] = payload.get("passed")
        payload["case"] = detail
        if request.get("test_session_id"):
            self.store.append_session_turn(
                str(request["test_session_id"]),
                [
                    {
                        "role": "user",
                        "content": str(request.get("prompt") or case.get("prompt") or ""),
                    },
                    {
                        "role": "assistant",
                        "content": (
                            f"[预置用例 {case.get('id')}] "
                            f"{payload.get('summary') or ''}"
                        ),
                    },
                ],
                test=True,
            )
        return payload

    # --- L1 ---
    def _health(self, level: str) -> dict[str, Any]:
        config = self.store.effective_config()
        errors: list[str] = []
        if not config:
            errors.append("没有已应用的配置（last_good 为空）")
        else:
            # t_9bd98757（MINOR-5）：与 Console 下发前的判定**同一个入口** ——
            # ``config_schema.config_errors``（关键字段 + 契约 Schema + 单位文案 + http 语义；
            # 内部先 ``sync_token_bounds()`` 现取 env 上限、再把 K/M 单位字符串归一成 int）。
            # 原来直接 ``Draft202012Validator``：字符串完全跳过 maximum（``999M`` 0 错误）、
            # 非法单位报英文正则文案 —— 与 Console 的结论分叉。
            errors.extend(config_errors(config))
            if not (config.get("provider") or {}).get("base_url"):
                errors.append("provider.base_url 未配置")
        summary = self.store.config_summary()
        return {
            "status": "succeeded" if not errors else "failed",
            "passed": not errors,
            "errors": errors,
            "model_calls": 0,
            "tool_rounds": 0,
            "ttft_ms": None,
            "ttfv_ms": None,
            "total_ms": 0,
            "finish_reason": "stop" if not errors else "config_invalid",
            "summary": "配置已加载且 Provider 可用" if not errors else "配置检查未通过",
            "config": summary,
        }

    # --- L2 ---
    async def _provider_check(self, request: dict[str, Any], timeout: float) -> dict[str, Any]:
        config = self.store.effective_config() or {}
        # DEF-PV001-01：与生产 /v1/execute 同一密钥解析口径（api_key_ref→密钥管理→Bearer）。
        api_key, key_source = await self._resolve_api_key(config)
        provider = self._build_provider(config, timeout, api_key=api_key)
        started = time.monotonic()
        try:
            response = await provider.complete(
                _direct_request("请回复 pong", timeout=timeout)
            )
        finally:
            await provider.aclose()
        elapsed = int((time.monotonic() - started) * 1000)
        content = (response.content or "").strip()
        passed = bool(content)
        return {
            "status": "succeeded" if passed else "failed",
            "passed": passed,
            "errors": [] if passed else ["Provider 未返回内容"],
            "model_calls": 1,
            "tool_rounds": 0,
            "ttft_ms": response.ttft_ms,
            "ttfv_ms": response.ttft_ms,
            "total_ms": elapsed,
            "finish_reason": response.finish_reason,
            "summary": f"Provider 连通（model={getattr(provider, 'model', '')}）",
            # 排障用：密钥来源（引用名/来源类型），不含明文。
            "provider_auth": describe_api_key_source(
                (config.get("provider") or {}), key_source, resolved=bool(api_key)
            ),
        }

    # --- L3 ---
    async def _mcp_check(self, request: dict[str, Any], timeout: float) -> dict[str, Any]:
        url = self.mcp_url or str(request.get("mcp_url") or "")
        if not url:
            return {
                "status": "failed", "passed": False,
                "errors": ["未配置 MCP 端点"], "model_calls": 0, "tool_rounds": 0,
                "finish_reason": "mcp_not_configured", "summary": "MCP 未配置",
            }
        client = McpHttpClient(url, timeout_seconds=timeout)
        try:
            spec_list = await client.list_tools()
        except McpError as exc:
            return {
                "status": "failed", "passed": False, "errors": [str(exc)],
                "model_calls": 0, "tool_rounds": 0, "finish_reason": "mcp_error",
                "summary": "MCP 工具发现失败",
            }
        finally:
            await client.aclose()
        names = [spec.name for spec in spec_list]
        passed = len(names) > 0
        return {
            "status": "succeeded" if passed else "failed",
            "passed": passed,
            "errors": [] if passed else ["MCP 未暴露任何工具"],
            "model_calls": 0,
            "tool_rounds": 1 if passed else 0,
            "finish_reason": "stop",
            "tools": names[:32],
            "summary": f"MCP 可用，发现 {len(names)} 个工具",
        }

    # --- L4 ---
    async def _agent_run(self, request: dict[str, Any], timeout: float) -> dict[str, Any]:
        config = self.store.effective_config()
        if not config:
            return {
                "status": "failed", "passed": False, "errors": ["没有可用配置"],
                "model_calls": 0, "tool_rounds": 0, "finish_reason": "no_config",
                "summary": "缺少配置，无法运行 Agent 测试",
            }
        runner_conf = dict(config.get("runner") or {})
        # UI-12：测试中心可以在**发布之前**用候选策略试跑（POST /runner-policy/test）。
        # 候选只允许覆盖策略字段，其余 runner 键（engine 等）仍来自生效配置 ——
        # 测试不能成为绕过下发链路改引擎/恢复预算的后门。
        for key, value in (request.get("runner_policy") or {}).items():
            if key in RUNNER_POLICY_FIELDS and value is not None:
                runner_conf[key] = value
        mode = ExecutionMode(str(request.get("mode") or runner_conf.get("mode") or "fast_tool"))
        policy = str(request.get("tool_policy") or "mock_write_tools")
        # FR-013：Dry Run（只读工具真实执行 / 写工具 mock）+ flash vs native 对比。
        dry_run = bool(request.get("dry_run"))
        compare_requested = [
            str(item) for item in (request.get("compare_engines") or []) if str(item)
        ]
        # MAJOR-3（测试中心口径）：对比执行跑多次，非 Dry Run 会让同一业务写被执行
        # 多次；测试中心没有人类确认交互（也没有确认闸），因此强制 Dry Run 并如实回执。
        compare_forced_dry_run = bool(compare_requested) and not bool(request.get("dry_run"))
        if compare_forced_dry_run:
            dry_run = True
        specs = _tool_specs(request.get("tools") or [])
        # DEF-PV001-01：与生产路径同一密钥解析口径（api_key_ref→密钥管理→Bearer）。
        api_key, key_source = await self._resolve_api_key(config)
        # BLOCKER-1（DryRun）：与生产路径同源 —— 只读白名单才是直通面，其余（写/冲突/未知）
        # 按写处理 fail-closed。
        declared: dict[str, bool | None] = {}
        for item in request.get("tools") or []:
            raw_name = str(item.get("name") or "")
            if not raw_name:
                continue
            declared[raw_name] = bool(item["read_only"]) if "read_only" in item else None
        semantics = classify_tool_semantics(
            declared=declared, scope={spec.name for spec in specs}
        )
        provider = self._build_provider(config, timeout, api_key=api_key)
        mcp_client = None
        handlers: dict[str, Callable[[dict[str, Any]], Any]] = {}
        # BLOCKER-R2-1（测试中心同口径）：**只有可信只读**（semantics.read_only）的工具
        # 才装配真实 MCP 处理器。``spec.read_only`` 在 payload 缺省时是 True，拿它决定
        # 是否真实出网等于「没声明就当只读」—— 与审查打穿的是同一条 fail-open。
        write_surface = {spec.name for spec in specs if spec.name in semantics.blocked}
        if self.mcp_url:
            mcp_client = McpHttpClient(self.mcp_url, timeout_seconds=timeout)
            for spec in specs:
                if spec.name in semantics.read_only:
                    handlers[spec.name] = _mcp_handler(mcp_client, spec.name)
        for spec in specs:
            if spec.name not in write_surface:
                continue
            # Dry Run：写工具一律由 ``DryRunToolExecutor`` 拦截成带 dry_run 标记的
            # mock（不装 handler，拦截失效时只会得到 TOOL_NOT_FOUND，不会真的写）。
            if dry_run:
                continue
            # 写工具默认 Mock：不执行真实副作用（TEST-002）
            if policy == "mock_write_tools":
                handlers[spec.name] = _mock_write_handler(spec.name)
            # read_only 策略下写工具不会进入 Schema（selector 过滤）
        selector = ToolSelector(
            # Dry Run 需要写工具进入 Schema（否则「模型计划写入」看不见），由执行层 mock。
            read_only_only=(policy == "read_only" and not dry_run),
            # UI-12：可见工具上限来自配置（0 = 不暴露工具），与生产执行路径同源。
            max_tools=visible_tools_limit(runner_conf),
            denied=resolve_denied_tools(config),
            authorized=resolve_authorized_tools(config),
        )
        # C-04：测试执行路径同样包 NonIdempotentWriteGuard（真实执行写工具时最多成功一次）；
        # 被 Mock 的写工具没有副作用，不计入效果账本（避免把 Mock 回放当成真实写入）。
        real_write_tools = {
            spec.name
            for spec in specs
            if spec.name in write_surface and spec.name in handlers
            and policy != "mock_write_tools" and not dry_run
        }
        executor = build_tool_executor(
            handlers=handlers,
            write_tools=real_write_tools,
            state_dir=self.store.root,
            effect_timeout_seconds=timeout,
        )
        if dry_run:
            executor = DryRunToolExecutor(
                executor,
                read_tools=semantics.read_only,
                unverified_tools=semantics.unverified,
            )
        engine = str(runner_conf.get("engine") or "flash")
        factory = RunnerFactory(
            provider=provider, tool_executor=executor, selector=selector, engine=engine
        )
        messages = _build_messages(request)
        run_request = RunRequest(
            messages=messages,
            mode=mode,
            tool_specs=specs,
            max_model_calls=runner_conf.get("max_model_calls"),
            max_tool_rounds=runner_conf.get("max_tool_rounds"),
            max_recovery_calls=runner_conf.get("max_recovery_calls", 0),
            temperature=float((config.get("provider") or {}).get("temperature", 0.2)),
            max_tokens=coerce_token_limit((config.get("provider") or {}).get("max_tokens"), 1024),
            timeout_seconds=timeout,
            session_key=str(request.get("test_session_id") or ""),
            metadata={"test": True, "business_assertion": request.get("business_assertion")},
        )
        comparison: Comparison | None = None
        try:
            if compare_requested:
                # 同任务逐引擎执行；native 不可用时如实降级（结果里带 degraded 原因）。
                comparison = await compare_engines(
                    factory, run_request, engines=compare_requested, dry_run=dry_run
                )
                result = comparison.primary_result()
            else:
                result = await factory.run(run_request, engine=engine)
        finally:
            await provider.aclose()
            if mcp_client is not None:
                await mcp_client.aclose()
        if result is None:
            return {
                "status": "failed",
                "passed": False,
                "errors": [
                    f"{item['engine']}: {item.get('degraded_reason') or item.get('error')}"
                    for item in ((comparison.summary().get("runs") if comparison else None) or [])
                ] or ["对比执行没有产生任何引擎结果"],
                "model_calls": 0,
                "tool_rounds": 0,
                "engine": engine,
                "dry_run": dry_run,
                "comparison": comparison.summary() if comparison else None,
                "finish_reason": "no_engine_available",
                "summary": "对比执行的所有引擎均不可用",
            }
        trace = result.trace
        visible_tools = [spec.name for spec in selector.select(run_request.tool_specs)]
        effective_budget = _resolved_budget(run_request)
        payload = {
            "status": "succeeded" if result.succeeded else "failed",
            "passed": False,
            "errors": [] if result.succeeded else [result.error or result.stop_reason.value],
            "model_calls": trace.model_calls,
            "tool_rounds": trace.tool_rounds,
            "recovery_calls": trace.recovery_calls,
            "ttft_ms": trace.ttft_ms,
            "ttfv_ms": trace.ttfv_ms,
            "total_ms": trace.total_ms,
            "prompt_tokens": trace.prompt_tokens,
            "completion_tokens": trace.completion_tokens,
            "finish_reason": "stop" if result.succeeded else result.stop_reason.value,
            "state": result.state.value,
            "stop_reason": result.stop_reason.value,
            "model_finish_reason": result.model_finish_reason,
            "engine": result.engine,
            "dry_run": dry_run,
            # MAJOR-3：对比请求没给 dry_run 时被强制为 Dry Run —— 如实回执，不静默改语义。
            "compare_forced_dry_run": compare_forced_dry_run,
            "tools_used": result.tools_used,
            "summary": (result.final_content or "")[:200],
            "test_session_id": request.get("test_session_id"),
            # 排障用：密钥来源（引用名/来源类型），不含明文。
            "provider_auth": describe_api_key_source(
                (config.get("provider") or {}), key_source, resolved=bool(api_key)
            ),
        }
        if request.get("execution_profile") is not None:
            payload["execution_profile"] = request["execution_profile"]
            payload["model_source"] = "runtime"
            payload["visible_tools"] = visible_tools
            payload["effective_budget"] = effective_budget
            payload["differences"] = _execution_differences(
                request,
                run_request,
                visible_tools=visible_tools,
                effective_budget=effective_budget,
                provider_injected=self._provider_factory is not None,
            )
            if not visible_tools:
                payload["zero_tool_reason"] = "model_only"
                payload["display_note"] = "本次仅测模型回复"
        if dry_run:
            payload["dry_run_summary"] = summarize_tool_results(
                result.tool_results, unverified_tools=semantics.unverified
            )
        if comparison is not None:
            payload["comparison"] = comparison.summary()
        budget_model = runner_conf.get("max_model_calls") or 2
        technical_passed = (
            result.succeeded
            and trace.model_calls >= 1
            and trace.model_calls <= int(budget_model)
            and bool((result.final_content or "").strip())
        )
        from runtime.task_result import evaluate_task
        assertion = request.get("business_assertion")
        business = evaluate_task(result, assertion=assertion if isinstance(assertion, dict) else None,
                                 technical_passed=technical_passed)
        payload["technical_passed"] = technical_passed
        payload.update(business)
        payload["passed"] = technical_passed and (
            business["task_status"] == "success" if isinstance(assertion, dict) else True
        )
        if not payload["passed"] and not payload["errors"]:
            payload["errors"] = ["测试判据未满足（完成度/预算/可见答案/业务断言）"]
        self.store.record_execution(
            model_calls=trace.model_calls,
            tool_rounds=trace.tool_rounds,
            ttft_ms=trace.ttft_ms,
            ttfv_ms=trace.ttfv_ms,
            total_ms=trace.total_ms,
            success=payload["passed"],
            recovery_calls=trace.recovery_calls,
            dry_run=dry_run,
        )
        if request.get("test_session_id"):
            self.store.append_session_turn(
                str(request["test_session_id"]),
                [
                    {"role": "user", "content": str(request.get("prompt") or "")},
                    {"role": "assistant", "content": result.final_content or ""},
                ],
                test=True,
            )
        if request.get("save_transcript"):
            payload["transcript"] = [
                {"role": m.get("role"), "content": (m.get("content") or "")[:500]}
                for m in result.messages
            ]
        return payload

    # --- Provider ---
    async def _resolve_api_key(self, config: dict[str, Any]) -> tuple[str, str]:
        """统一密钥解析：``api_key_ref`` 优先于 env，明文永不进日志（DEF-PV001-01）。"""
        provider_conf = config.get("provider") or {}
        value, source = await resolve_provider_api_key(
            provider_conf,
            secret_lookup=self._secret_lookup,
            injected_api_key=str(self._env_provider.get("api_key") or ""),
        )
        # 认证类失败（401）时也要能回答「密钥从哪来」：来源快照随结果/异常回执带走。
        self._last_provider_auth = describe_api_key_source(
            provider_conf, source, resolved=bool(value)
        )
        return value, source

    def _build_provider(
        self, config: dict[str, Any], timeout: float, *, api_key: str = ""
    ) -> ChatProvider:
        if self._provider_factory is not None:
            return self._provider_factory(config, timeout)
        provider_conf = config.get("provider") or {}
        base_url = provider_conf.get("base_url") or self._env_provider.get("base_url")
        model = provider_conf.get("model") or self._env_provider.get("model")
        if not base_url or not model:
            raise RuntimeError("provider 配置缺失")
        return OpenAICompatibleProvider(
            base_url=base_url,
            model=model,
            api_key=api_key,
            timeout_seconds=timeout,
        )


def _direct_request(prompt: str, *, timeout: float) -> Any:
    from runtime.types import ModelCallRequest

    return ModelCallRequest(
        messages=[{"role": "user", "content": prompt}],
        stream=False,
    )


def _build_messages(request: dict[str, Any]) -> list[dict[str, Any]]:
    prompt = str(request.get("prompt") or "请回复 pong")
    return [{"role": "user", "content": prompt}]


def _tool_specs(raw: list[dict[str, Any]]) -> list[ToolSpec]:
    specs: list[ToolSpec] = []
    for item in raw[:32]:
        name = str(item.get("name") or "")
        if not name:
            continue
        specs.append(
            ToolSpec(
                name=name,
                description=str(item.get("description") or ""),
                parameters=item.get("parameters") or {"type": "object", "properties": {}},
                read_only=bool(item.get("read_only", True)),
            )
        )
    return specs


def _mock_write_handler(name: str) -> Callable[[dict[str, Any]], Any]:
    def handler(arguments: dict[str, Any]) -> dict[str, Any]:
        return {
            "mocked": True,
            "tool": name,
            "side_effects": "suppressed",
            "arguments": arguments,
        }

    return handler


def _mcp_handler(client: McpHttpClient, name: str) -> Callable[[dict[str, Any]], Any]:
    async def handler(arguments: dict[str, Any]) -> Any:
        result: ToolResult = await client.call_tool(
            ToolCall(id=f"test-{name}", name=name, arguments=arguments)
        )
        if result.is_error:
            raise RuntimeError(result.content)
        return result.content

    return handler


def sanitized_config(config: dict[str, Any] | None) -> dict[str, Any]:
    """对外的配置视图：隐去任何疑似密钥字段（测试报告/日志安全）。"""
    if not config:
        return {}
    payload = json.loads(json.dumps(config))
    provider = payload.get("provider") or {}
    if provider.get("api_key"):
        provider["api_key"] = "***"
    return payload
