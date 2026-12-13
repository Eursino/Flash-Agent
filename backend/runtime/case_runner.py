"""TEST-004 预置用例执行器（Runtime 侧，确定性夹具）。

为什么要有这个模块：预置用例不是「换个提示词再点一次测试」——它们要能**真实复现**
工具轮次、工具超时、错误 JSON、断连恢复、短上下文裁剪这些行为。所以在用例执行时：

- 模型响应由本地 ``httpx.MockTransport`` 生成的 **SSE 帧**提供，走的是**真实的**
  ``OpenAICompatibleProvider`` 解析路径（流式分帧、tool_calls 增量、usage），
  不是伪造一个 ``ModelCallResponse`` 对象直接塞给 Runner；
- 工具执行走**真实的** ``build_tool_executor`` 组合（含效果账本外层）；
- **工具来源由用例定义决定，不由部署环境决定**（MAJOR-2）：用例 ``tool_backend``
  为 ``fixture``（默认）时永远走本地只读夹具 —— 即使部署里配了 ``FA_MOCK_MCP_URL``
  也不会被真实 MCP 取代（否则「工具超时」用例在接了工具面的环境里彻底失去意义）；
  只有显式声明 ``tool_backend=mcp`` 的用例才连真实 MCP 端点；
- **用例执行与生产同一授权口径**（MAJOR-3）：``tools.allowed`` 显式列出时（含空
  列表），白名单外的用例工具既不下发给模型也不执行；走真实 MCP 时同时下发
  ``X-MCP-Allowed-Tools``（只含本用例获准的工具名）作为 MCP 侧第二层允许列表；
- 断言读真实 trace（model_calls / tool_rounds / recovery_calls / tools_used）与真实
  墙钟耗时，而不是读我们自己填的状态字段；
- 用例断言**决定** ``passed``：例如「工具超时」用例期望 state=timeout —— 真的被掐断
  才算通过，谎报成功一律 fail。
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from typing import Any, Callable

import httpx

from runtime.context_budget import ContextBudget, fit_context
from runtime.flash_runner import FlashRunner
from runtime.mcp_client import McpHttpClient
from runtime.provider import OpenAICompatibleProvider
from runtime.tool_runtime import (
    build_tool_executor,
    resolve_authorized_tools,
    resolve_denied_tools,
)
from runtime.tool_selector import ToolSelector
from runtime.types import (
    ExecutionMode,
    RunRequest,
    ToolCall,
    ToolResult,
    ToolSpec,
)
from shared.protocols import test_cases as cases_proto
from shared.protocols.runner_policy import visible_tools_limit

CASE_ENGINE_VERSION = "1.0"
#: 夹具 Provider 的 base_url 只是占位：httpx.MockTransport 不会发真实请求。
FIXTURE_BASE_URL = "http://case-fixture.invalid/v1"
CASE_ANSWER = "这是预置用例的确定性回答：已收到你的请求。"


class CaseExecutionError(ValueError):
    """用例定义不可执行（未知 usecase / 工具夹具缺失）。"""


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------
async def run_preset_case(
    case: dict[str, Any],
    *,
    request: dict[str, Any],
    store: Any = None,
    mcp_url: str = "",
    timeout: float = 40.0,
) -> dict[str, Any]:
    """按预置用例执行一次真实 run，并返回带断言结论的 payload。"""
    started = time.monotonic()
    config = _config(store)
    plan = _plan_tools(case, request, config=config, mcp_url=mcp_url)
    handlers, closeables = _build_handlers(plan.specs, timeout=timeout, mcp_url=plan.mcp_url)
    provider, transport, client = _build_provider(case, plan.specs, timeout=timeout)
    selector = ToolSelector(
        # 用例执行与生产路径同一授权口径（MAJOR-3）：授权集合 = 用例声明 ∩ tools.allowed，
        # 显式 deny 一律生效 —— 夹具不能绕过既有的工具授权语义。
        authorized=plan.authorized,
        denied=plan.denied,
        max_tools=visible_tools_limit((config.get("runner") or {})),
        read_only_only=str(case.get("tool_policy") or "read_only") == "read_only",
    )
    executor = build_tool_executor(
        handlers=handlers,
        write_tools=(),
        state_dir=getattr(store, "root", None),
        effect_timeout_seconds=timeout,
    )

    messages, context_detail = _prepare_messages(case, request)
    overrides = dict(case.get("runner_overrides") or {})
    runner = FlashRunner(provider, tool_executor=executor, selector=selector)
    run_request = RunRequest(
        messages=messages,
        mode=ExecutionMode(str(case.get("mode") or "fast_tool")),
        tool_specs=plan.specs,
        max_model_calls=overrides.get("max_model_calls"),
        max_tool_rounds=overrides.get("max_tool_rounds"),
        max_recovery_calls=overrides.get("max_recovery_calls"),
        temperature=0.2,
        max_tokens=512,
        timeout_seconds=float(case.get("timeout_seconds") or timeout),
        session_key=str(request.get("test_session_id") or ""),
        metadata={"test": True, "case_id": case.get("id")},
    )
    try:
        result = await runner.run(run_request)
    finally:
        await provider.aclose()
        await client.aclose()
        for closeable in closeables:
            await closeable.aclose()

    wall_ms = int((time.monotonic() - started) * 1000)
    trace = result.trace
    errors_from_run = [str(result.error)] if result.error else []
    ctx = {
        "state": result.state.value,
        "stop_reason": result.stop_reason.value,
        "answer": result.final_content or "",
        "errors": errors_from_run,
        "user_message": result.user_message or "",
        "model_calls": trace.model_calls,
        "tool_rounds": trace.tool_rounds,
        "recovery_calls": trace.recovery_calls,
        "tools_used": list(result.tools_used),
        "tool_results": list(result.tool_results),
        "elapsed_ms": wall_ms,
        "context_stats": context_detail.get("stats"),
        "latest_message_kept": bool(context_detail.get("latest_message_kept", True)),
        "transport_requests": transport.calls,
    }
    assertions = evaluate_expectations(case.get("expectations") or [], ctx)
    passed = bool(assertions) and all(item["ok"] for item in assertions)
    failures = [item for item in assertions if not item["ok"]]
    from runtime.task_result import evaluate_task
    technical_passed = result.succeeded
    assertion = case.get("business_assertion")
    business = evaluate_task(result, assertion=assertion if isinstance(assertion, dict) else None,
                             technical_passed=technical_passed)
    expected_states = {
        str(item.get("value")) for item in case.get("expectations") or []
        if str(item.get("name") or "").startswith("state") and item.get("value") is not None
    }
    negative = bool(case.get("negative")) or bool(expected_states - {"completed", "succeeded"}) or any(
        str(item.get("name") or "").startswith("stop_reason")
        and str(item.get("value") or "") not in {"completed", "stop"}
        for item in case.get("expectations") or []
    )
    if isinstance(assertion, dict) and not negative:
        passed = passed and technical_passed and business["task_status"] == "success"
        failures = [item for item in assertions if not item["ok"]]
        if business["task_status"] != "success":
            failures.append({"name": "business_assertion", "ok": False,
                             "actual": business["task_status"], "expected": "success"})

    errors = list(ctx["errors"])
    if plan.blocked:
        # 工具被授权口径挡住时如实说明：用例「未通过」的原因必须可解释，不能让人以为
        # 是引擎回归。断言会据此失败（工具没执行 → tools_used/tool_rounds 不达标）。
        errors.append(
            "用例工具未获授权，未下发/未执行: "
            + "; ".join(f"{item['name']}({item['reason']})" for item in plan.blocked)
        )
    if not passed:
        errors.append(
            "用例断言失败: "
            + "; ".join(f"{item['name']}={item['actual']!r}（期望 {item['expected']!r}）"
                        for item in failures)
        )
    payload: dict[str, Any] = {
        "status": "succeeded" if passed else "failed",
        "passed": passed,
        "errors": errors,
        "summary": (
            f"预置用例「{case.get('name')}」{'通过' if passed else '未通过'}"
            f"（{len(assertions) - len(failures)}/{len(assertions)} 断言）"
        ),
        "model_calls": trace.model_calls,
        "tool_rounds": trace.tool_rounds,
        "recovery_calls": trace.recovery_calls,
        "ttft_ms": trace.ttft_ms,
        "ttfv_ms": trace.ttfv_ms,
        "total_ms": wall_ms,
        "prompt_tokens": trace.prompt_tokens,
        "completion_tokens": trace.completion_tokens,
        "finish_reason": "stop" if passed else result.stop_reason.value,
        "state": result.state.value,
        "stop_reason": result.stop_reason.value,
        "model_finish_reason": result.model_finish_reason,
        "technical_passed": technical_passed,
        **business,
        "engine": result.engine,
        "tools_used": list(result.tools_used),
        "test_session_id": run_request.session_key,
        "case": {
            "id": case.get("id"),
            "name": case.get("name"),
            "requirement": case.get("requirement", "TEST-004"),
            "scenario": case.get("scenario"),
            "level": case.get("level"),
            "mode": case.get("mode"),
            "tool_backend": plan.tool_backend,
            "tool_source": plan.tool_source,
            # 被授权口径挡下、未下发的工具（含原因）；空列表 = 用例声明全部获准。
            "blocked_tools": plan.blocked,
            "engine_version": CASE_ENGINE_VERSION,
            "expectations": assertions,
            "assertions_total": len(assertions),
            "assertions_passed": len(assertions) - len(failures),
            "run_state": result.state.value,
            "stop_reason": result.stop_reason.value,
            "technical_passed": technical_passed,
            **business,
            "tools_used": list(result.tools_used),
            "tool_results": [
                {
                    "name": item.name,
                    "is_error": bool(item.is_error),
                    "error_code": item.error_code,
                    "elapsed_ms": item.elapsed_ms,
                }
                for item in result.tool_results
            ],
            "transport_requests": transport.calls,
            "context": context_detail,
        },
    }
    if store is not None:
        try:
            store.record_execution(
                model_calls=trace.model_calls,
                tool_rounds=trace.tool_rounds,
                ttft_ms=trace.ttft_ms,
                ttfv_ms=trace.ttfv_ms,
                total_ms=wall_ms,
                success=passed,
                recovery_calls=trace.recovery_calls,
            )
        except Exception:  # pragma: no cover - 遥测失败不能影响用例结论
            pass
    return payload


# ---------------------------------------------------------------------------
# 夹具装配
# ---------------------------------------------------------------------------
def _config(store: Any) -> dict[str, Any]:
    if store is None:
        return {}
    try:
        return store.effective_config() or {}
    except Exception:  # pragma: no cover - 无配置时按空处理
        return {}


@dataclass(slots=True)
class _ToolPlan:
    """用例工具计划：走哪套后端 + 哪些工具获准下发/执行。

    - ``tool_backend`` / ``tool_source``：由**用例定义**决定（MAJOR-2），环境不再改变它；
    - ``authorized``：用例声明与 ``tools.allowed`` 的交集（执行期再校验一次）；
    - ``blocked``：被授权口径挡下、因此不下发也不执行的工具及原因（MAJOR-3）；
    - ``mcp_url``：实际要连的 MCP 端点（夹具用例恒为空）。
    """

    specs: list[ToolSpec]
    tool_backend: str
    tool_source: str
    authorized: frozenset[str]
    denied: frozenset[str]
    blocked: list[dict[str, str]]
    mcp_url: str


def _plan_tools(
    case: dict[str, Any],
    request: dict[str, Any],
    *,
    config: dict[str, Any],
    mcp_url: str,
) -> _ToolPlan:
    """用例声明的工具名 → ToolSpec 列表，并按生产授权口径裁剪。

    工具来源只看用例：``tool_backend=fixture``（默认）即使部署配了 MCP 端点也走本地
    夹具；``tool_backend=mcp`` 才连真实 MCP，且未配置端点时**结构化失败**而不是静默
    降级到夹具（否则报告里的 ``tool_source`` 会骗人）。

    授权：``tools.allowed`` 的严格语义（M-02）在用例路径同样生效 —— 显式非空白名单
    里的工具才允许下发/执行；``denied`` 一律生效。三态说明：

    - ``allowed`` 为 ``None``（未配置该键）→ 不做工具级限制；
    - ``allowed`` 为非空集合 → 用例工具必须在内，否则不下发也不执行；
    - ``allowed`` 为空列表（控制台默认配置「未配置任何工具」）→ 生产 Agent 路径等于
      全禁；**夹具用例**声明的工具是 Runtime 内建只读夹具（进程内固定返回、不建 MCP
      客户端、无外部面），按内建允许处理，否则默认部署下 3 个工具类用例永远判红；
      **真实 MCP 用例**在空白名单下仍然全禁（一个外部调用都不发）。
    """
    try:
        backend = cases_proto.case_tool_backend(case)
    except ValueError as exc:
        raise CaseExecutionError(str(exc)) from exc
    if backend == cases_proto.TOOL_BACKEND_MCP and not mcp_url:
        raise CaseExecutionError(
            f"用例 {case.get('id')!r} 声明 tool_backend=mcp，但 Runtime 未配置 MCP 端点"
        )
    real_mcp = backend == cases_proto.TOOL_BACKEND_MCP
    server = "mcp" if real_mcp else "case_fixture"
    allowed = resolve_authorized_tools(config)
    denied = resolve_denied_tools(config)
    requested = {
        str((item or {}).get("name")): item
        for item in (request.get("tools") or [])
        if isinstance(item, dict) and item.get("name")
    }
    specs: list[ToolSpec] = []
    blocked: list[dict[str, str]] = []
    for raw_name in case.get("tools") or []:
        name = str(raw_name)
        fixture = cases_proto.FIXTURE_TOOLS.get(name)
        if fixture is None:
            raise CaseExecutionError(f"用例引用了未知工具夹具: {name}")
        reason = None
        if name in denied:
            reason = "denied"
        elif allowed is not None and name not in allowed:
            # 显式白名单（非空）：白名单外一律不下发/不执行。
            # 空白名单：夹具用例按内建允许，真实 MCP 用例全禁 —— 见 docstring 的三态说明。
            if allowed or real_mcp:
                reason = "not_authorized"
        if reason is not None:
            blocked.append({"name": name, "reason": reason})
            continue
        base = dict(fixture["spec"])
        override = requested.get(name) or {}
        specs.append(
            ToolSpec(
                name=name,
                description=str(override.get("description") or base.get("description") or ""),
                parameters=override.get("parameters") or base.get("parameters") or {},
                read_only=bool(base.get("read_only", True)),
                server=server,
            )
        )
    return _ToolPlan(
        specs=specs,
        tool_backend=backend,
        tool_source="mcp" if backend == cases_proto.TOOL_BACKEND_MCP else "local_fixture",
        # 执行期授权集合 = 已获准的用例工具（空集 = 一个都不许执行，不会退化成「不限制」）。
        authorized=frozenset(spec.name for spec in specs),
        denied=denied,
        blocked=blocked,
        mcp_url=mcp_url if backend == cases_proto.TOOL_BACKEND_MCP else "",
    )


def _build_handlers(
    specs: list[ToolSpec], *, timeout: float, mcp_url: str
) -> tuple[dict[str, Callable[[dict[str, Any]], Any]], list[Any]]:
    handlers: dict[str, Callable[[dict[str, Any]], Any]] = {}
    closeables: list[Any] = []
    client: McpHttpClient | None = None
    if mcp_url and specs:
        # MCP 侧第二层允许列表（MAJOR-3）：只下发本用例真正获准的工具名（最窄集合），
        # 与 Runtime 侧的选择器构成两层防线。
        client = McpHttpClient(
            mcp_url,
            timeout_seconds=timeout,
            allowed_tools={spec.name for spec in specs},
        )
        closeables.append(client)
    for spec in specs:
        fixture = cases_proto.FIXTURE_TOOLS[spec.name]
        if client is not None:
            handlers[spec.name] = _mcp_handler(client, spec.name)
            continue
        delay_ms = int(fixture.get("__delay_ms__") or 0)
        handlers[spec.name] = _fixture_handler(spec.name, delay_ms=delay_ms)
    return handlers, closeables


def _fixture_handler(name: str, *, delay_ms: int = 0) -> Callable[[dict[str, Any]], Any]:
    result = cases_proto.FIXTURE_TOOLS[name]["result"]

    async def handler(arguments: dict[str, Any]) -> Any:
        if delay_ms:
            await asyncio.sleep(delay_ms / 1000.0)
        return {**result, "__arguments__": arguments}

    return handler


def _mcp_handler(client: McpHttpClient, name: str) -> Callable[[dict[str, Any]], Any]:
    async def handler(arguments: dict[str, Any]) -> Any:
        result: ToolResult = await client.call_tool(
            ToolCall(id=f"case-{name}", name=name, arguments=arguments)
        )
        if result.is_error:
            raise RuntimeError(result.content)
        return result.content

    return handler


class _SseTransport:
    """确定性 SSE 响应脚本（真实 Provider 解析路径，不发真实网络请求）。"""

    def __init__(self, case: dict[str, Any], specs: list[ToolSpec]) -> None:
        self.case = case
        self.specs = specs
        self.calls = 0
        self.model = "case-fixture-model"

    # -- httpx.MockTransport handler --
    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        scenario = str(self.case.get("scenario") or cases_proto.SCENARIO_TEXT)
        if scenario == cases_proto.SCENARIO_DISCONNECT_ONCE and self.calls == 1:
            raise httpx.ConnectError("connection reset by peer (case fixture)", request=request)
        if scenario == cases_proto.SCENARIO_MALFORMED:
            # 真实 Provider 的 ``_stream`` 会尝试 json.loads 每一帧 → 结构化解析错误。
            return _response(["data: {not-json}", "data: [DONE]"])
        if scenario in {cases_proto.SCENARIO_TOOL_ONCE, cases_proto.SCENARIO_SLOW_TOOL}:
            if self.calls == 1 and self.specs:
                return _response(_tool_frames(self.model, [(0, self.specs[0].name)]))
            return _response(_text_frames(self.model, CASE_ANSWER))
        if scenario == cases_proto.SCENARIO_PARALLEL_TOOLS and self.calls == 1:
            pairs = [(index, spec.name) for index, spec in enumerate(self.specs[:2])]
            return _response(_tool_frames(self.model, pairs))
        return _response(_text_frames(self.model, CASE_ANSWER))


def _build_provider(
    case: dict[str, Any], specs: list[ToolSpec], *, timeout: float
) -> tuple[OpenAICompatibleProvider, _SseTransport, httpx.AsyncClient]:
    transport = _SseTransport(case, specs)
    client = httpx.AsyncClient(transport=httpx.MockTransport(transport), timeout=timeout)
    provider = OpenAICompatibleProvider(
        base_url=FIXTURE_BASE_URL,
        model=transport.model,
        api_key="",  # 夹具不需要密钥：报告里也不该出现任何密钥字段
        timeout_seconds=timeout,
        client=client,
    )
    return provider, transport, client


# ---------------------------------------------------------------------------
# 消息与上下文裁剪
# ---------------------------------------------------------------------------
def _prepare_messages(
    case: dict[str, Any], request: dict[str, Any]
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    prompt = str(request.get("prompt") or case.get("prompt") or "ping")
    context = case.get("context")
    if not isinstance(context, dict):
        return [{"role": "user", "content": prompt}], {}
    window = int(context.get("window_tokens") or 4096)
    history_count = max(0, int(context.get("history_messages") or 0))
    pad_chars = max(1, int(context.get("pad_chars") or 200))
    system_chars = max(0, int(context.get("system_prompt_chars") or 0))
    pad = "上下文填充。" * (pad_chars // 6 + 1)
    messages: list[dict[str, Any]] = []
    for index in range(history_count):
        role = "user" if index % 2 == 0 else "assistant"
        messages.append({"role": role, "content": f"历史#{index + 1}: {pad[:pad_chars]}"})
    messages.append({"role": "user", "content": prompt})
    system_prompt = ("系统提示词。" * (system_chars // 6 + 1))[:system_chars] or None
    fitted = fit_context(messages, budget=ContextBudget.for_window(window), system_prompt=system_prompt)
    latest_kept = bool(fitted.messages) and fitted.messages[-1].get("content") == prompt
    detail = {
        "budget": fitted.stats.get("budget"),
        "stats": fitted.stats,
        "latest_message_kept": latest_kept,
        "sent_messages": len(fitted.messages),
        "input_messages": len(messages),
    }
    return fitted.messages, detail


# ---------------------------------------------------------------------------
# 断言
# ---------------------------------------------------------------------------
def evaluate_expectations(
    expectations: list[dict[str, Any]], ctx: dict[str, Any]
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for item in expectations or []:
        name = str(item.get("name") or "")
        try:
            ok, actual, expected = _CHECK[name](item, ctx)
        except KeyError:
            ok, actual, expected = False, None, f"未知断言 {name}"
        results.append(
            {
                "name": name,
                "ok": bool(ok),
                "expected": expected,
                "actual": actual,
            }
        )
    return results


def _compare(actual: Any, op: str, value: Any) -> tuple[bool, Any, Any]:
    try:
        left, right = float(actual), float(value)
    except (TypeError, ValueError):
        return False, actual, f"{op} {value}"
    if op == "==":
        return left == right, actual, f"== {value}"
    if op == ">=":
        return left >= right, actual, f">= {value}"
    if op == "<=":
        return left <= right, actual, f"<= {value}"
    if op == ">":
        return left > right, actual, f"> {value}"
    return False, actual, f"非法比较符 {op}"


def _check_answer_present(item: dict[str, Any], ctx: dict[str, Any]) -> tuple[bool, Any, Any]:
    answer = str(ctx.get("answer") or "").strip()
    return bool(answer), answer[:60], "非空答案"


def _check_answer_absent(item: dict[str, Any], ctx: dict[str, Any]) -> tuple[bool, Any, Any]:
    answer = str(ctx.get("answer") or "").strip()
    return not answer, answer[:60], "空答案"


def _check_state(item: dict[str, Any], ctx: dict[str, Any]) -> tuple[bool, Any, Any]:
    return ctx.get("state") == item.get("value"), ctx.get("state"), item.get("value")


def _check_stop_reason(item: dict[str, Any], ctx: dict[str, Any]) -> tuple[bool, Any, Any]:
    return (
        ctx.get("stop_reason") == item.get("value"),
        ctx.get("stop_reason"),
        item.get("value"),
    )


def _check_metric(key: str) -> Callable[[dict[str, Any], dict[str, Any]], tuple[bool, Any, Any]]:
    def check(item: dict[str, Any], ctx: dict[str, Any]) -> tuple[bool, Any, Any]:
        op = str(item.get("op") or "==")
        return _compare(ctx.get(key), op, item.get("value"))

    return check


def _check_error_contains(item: dict[str, Any], ctx: dict[str, Any]) -> tuple[bool, Any, Any]:
    needle = str(item.get("value") or "")
    joined = " | ".join(str(err) for err in ctx.get("errors") or [])
    return needle in joined, joined[:200], f"错误信息包含 {needle!r}"


def _check_user_message_contains(
    item: dict[str, Any], ctx: dict[str, Any]
) -> tuple[bool, Any, Any]:
    needle = str(item.get("value") or "")
    message = str(ctx.get("user_message") or "")
    return needle in message, message[:120], f"回执包含 {needle!r}"


def _check_tools_used_contains_all(
    item: dict[str, Any], ctx: dict[str, Any]
) -> tuple[bool, Any, Any]:
    expected = [str(name) for name in item.get("value") or []]
    used = [str(name) for name in ctx.get("tools_used") or []]
    return all(name in used for name in expected), used, f"包含 {expected}"


def _check_tool_results_count(
    item: dict[str, Any], ctx: dict[str, Any]
) -> tuple[bool, Any, Any]:
    return _compare(len(ctx.get("tool_results") or []), str(item.get("op") or ">="), item.get("value"))


def _check_elapsed_within(item: dict[str, Any], ctx: dict[str, Any]) -> tuple[bool, Any, Any]:
    limit = float(item.get("value") or 0)
    elapsed = float(ctx.get("elapsed_ms") or 0)
    return elapsed <= limit, int(elapsed), f"<= {int(limit)}ms"


def _check_context_fitted(item: dict[str, Any], ctx: dict[str, Any]) -> tuple[bool, Any, Any]:
    stats = ctx.get("context_stats") or {}
    fitted = bool(
        stats.get("dropped_messages")
        or stats.get("truncated_tool_results")
        or stats.get("dropped_tools")
        or stats.get("system_prompt_truncated")
        or stats.get("compressed")
    )
    detail = {
        "dropped_messages": stats.get("dropped_messages"),
        "truncated_tool_results": stats.get("truncated_tool_results"),
        "system_prompt_truncated": stats.get("system_prompt_truncated"),
        "compressed": stats.get("compressed"),
        "within_budget": stats.get("within_budget"),
    }
    return fitted and bool(stats.get("within_budget", True)), detail, "裁剪真实发生且在预算内"


def _check_latest_message_kept(item: dict[str, Any], ctx: dict[str, Any]) -> tuple[bool, Any, Any]:
    return ctx.get("latest_message_kept") is True, ctx.get("latest_message_kept"), True


_CHECK: dict[str, Callable[[dict[str, Any], dict[str, Any]], tuple[bool, Any, Any]]] = {
    "answer_present": _check_answer_present,
    "answer_absent": _check_answer_absent,
    "state_equals": _check_state,
    "stop_reason_equals": _check_stop_reason,
    "model_calls": _check_metric("model_calls"),
    "tool_rounds": _check_metric("tool_rounds"),
    "recovery_calls": _check_metric("recovery_calls"),
    "tools_used_count": lambda item, ctx: _compare(
        len(ctx.get("tools_used") or []), str(item.get("op") or "=="), item.get("value")
    ),
    "tools_used_contains_all": _check_tools_used_contains_all,
    "tool_results_count": _check_tool_results_count,
    "error_contains": _check_error_contains,
    "user_message_contains": _check_user_message_contains,
    "elapsed_within_ms": _check_elapsed_within,
    "context_fitted": _check_context_fitted,
    "latest_message_kept": _check_latest_message_kept,
}


# ---------------------------------------------------------------------------
# SSE 帧
# ---------------------------------------------------------------------------
def _response(lines: list[str]) -> httpx.Response:
    body = "\n\n".join(lines) + "\n\n"
    return httpx.Response(200, content=body.encode("utf-8"),
                          headers={"content-type": "text/event-stream"})


def _chunk(delta: dict[str, Any], finish_reason: str | None = None) -> str:
    payload = {
        "id": "chatcmpl-case-fixture",
        "object": "chat.completion.chunk",
        "model": "case-fixture-model",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }
    return "data: " + json.dumps(payload, ensure_ascii=False)


def _text_frames(model: str, text: str) -> list[str]:
    return [
        _chunk({"role": "assistant", "content": text}),
        _chunk({}, "stop"),
        "data: " + json.dumps(
            {
                "id": "chatcmpl-case-fixture",
                "object": "chat.completion.chunk",
                "model": model,
                "choices": [],
                "usage": {"prompt_tokens": 32, "completion_tokens": 16, "total_tokens": 48},
            },
            ensure_ascii=False,
        ),
        "data: [DONE]",
    ]


def _tool_frames(model: str, pairs: list[tuple[int, str]]) -> list[str]:
    frames: list[str] = [_chunk({"role": "assistant", "content": ""})]
    for index, name in pairs:
        fixture = cases_proto.FIXTURE_TOOLS[name]
        arguments = json.dumps(fixture.get("arguments") or {}, ensure_ascii=False)
        frames.append(
            _chunk(
                {
                    "tool_calls": [
                        {
                            "index": index,
                            "id": f"call_case_{index}_{name}",
                            "type": "function",
                            "function": {"name": name, "arguments": ""},
                        }
                    ]
                }
            )
        )
        frames.append(
            _chunk(
                {
                    "tool_calls": [
                        {"index": index, "function": {"arguments": arguments}}
                    ]
                }
            )
        )
    frames.append(_chunk({}, "tool_calls"))
    frames.append("data: [DONE]")
    return frames


__all__ = ["CASE_ENGINE_VERSION", "CaseExecutionError", "evaluate_expectations", "run_preset_case"]
