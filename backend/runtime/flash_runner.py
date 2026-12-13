"""FlashRunner：确定性的快速执行内核（FR-002~FR-008）。

设计要点：
- **单次循环、显式预算**：每次 Provider 请求前预占预算，请求发出即 commit；
- 不在 Provider 内部隐式重试；恢复请求（网络重试 / 空响应补答）显式计数；
- `direct`：不下发工具 Schema、`tool_choice="none"`、恰好 1 次请求；
- `fast_tool`：首轮可请求工具，回填后第二轮禁止新工具；
- 任何预算/轮次耗尽都返回 `incomplete` + 结构化 `stop_reason`，绝不谎报成功。
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Any, Protocol

from runtime.approvals import (
    APPROVAL_REQUIRED_RISKS,
    CallFingerprintError,
    ToolApprovalPolicy,
    authoritative_risk_level,
    call_fingerprint,
    canonical_call,
    highest_risk,
    pending_tool_payload,
    tool_risk_level,
)
from runtime.budget import BudgetExhausted, StrictModelBudget
from runtime.compat.tool_text_fallback import (
    TextToolParseResult,
    parse_text_tool_calls,
)
from runtime.modes import ModePolicy, resolve_policy
from runtime.provider import ChatProvider, ProviderError
from runtime.tool_selector import ToolSelector
from runtime.trace import TraceRecorder
from runtime.types import (
    BudgetKind,
    ExecutionMode,
    ModelCallRequest,
    ModelCallResponse,
    RunRequest,
    RunResult,
    StopReason,
    TerminationState,
    ToolCall,
    ToolResult,
    ToolSpec,
)
from shared.protocols.providers import VENDOR_DEEPSEEK

logger = logging.getLogger(__name__)

USER_MESSAGE_BUDGET = "本次执行已达到预算上限，任务未能完成。可缩小问题范围或申请更高预算后重试。"
USER_MESSAGE_TOOL_BUDGET = "本次执行已达到工具调用轮次上限，任务未能完成。"
USER_MESSAGE_PROVIDER = "模型服务暂时不可用，本次执行未完成。"
USER_MESSAGE_TIMEOUT = "本次执行超时，任务未完成。"
USER_MESSAGE_EMPTY = "模型未返回有效内容，本次执行未完成。"
USER_MESSAGE_TRUNCATED = "模型输出已被截断，以下仅为部分结果，本次执行未完成。"
USER_MESSAGE_TRUNCATED_EMPTY = "模型输出已达到长度上限，本次未返回有效内容，请重试或缩小问题范围。"
USER_MESSAGE_STREAM_INCOMPLETE = "模型响应流未完整结束，以下仅为部分结果，本次执行未完成。"
USER_MESSAGE_STREAM_INCOMPLETE_EMPTY = "模型响应流未完整结束，本次未返回有效内容，请重试或缩小问题范围。"
USER_MESSAGE_INVALID_TOOL_ARGUMENTS = "模型返回了残缺的工具参数，已拒绝执行，本次执行未完成。"
USER_MESSAGE_APPROVAL = "该操作涉及业务写入，已挂起等待人工审批；批准后才会真正执行。"
USER_MESSAGE_UNRESOLVED_TOOL = (
    "模型把工具调用写成了文本（DSML/工具标签），但无法安全解析或当前配置不允许调用；"
    "本次执行未完成，未执行任何工具。请检查工具是否已下发（runner.mode / tools.* 配置）。"
)


class ToolExecutor(Protocol):
    async def execute(self, call: ToolCall) -> ToolResult: ...


class MappingToolExecutor:
    """把工具名映射到可调用对象（测试与本地 Mock MCP 使用）。"""

    def __init__(self, handlers: dict[str, Callable[[dict[str, Any]], Any]]) -> None:
        self.handlers = handlers

    async def execute(self, call: ToolCall) -> ToolResult:
        started = time.monotonic()
        handler = self.handlers.get(call.name)
        if handler is None:
            return ToolResult(
                call_id=call.id, name=call.name, content=f"未知工具: {call.name}",
                is_error=True, error_code="TOOL_NOT_FOUND",
                elapsed_ms=int((time.monotonic() - started) * 1000),
            )
        try:
            value = handler(call.arguments)
            if asyncio.iscoroutine(value):
                value = await value
            content = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
            return ToolResult(
                call_id=call.id, name=call.name, content=content,
                elapsed_ms=int((time.monotonic() - started) * 1000),
            )
        except Exception as exc:  # 工具异常不冒泡，转成结构化错误回填给模型
            return ToolResult(
                call_id=call.id, name=call.name, content=f"工具执行失败: {type(exc).__name__}",
                is_error=True, error_code="TOOL_EXECUTION_FAILED",
                elapsed_ms=int((time.monotonic() - started) * 1000),
            )


class FlashRunner:
    engine = "flash"

    def __init__(
        self,
        provider: ChatProvider,
        *,
        tool_executor: ToolExecutor | None = None,
        selector: ToolSelector | None = None,
        clock: Callable[[], float] | None = None,
        approval_policy: ToolApprovalPolicy | None = None,
    ) -> None:
        self.provider = provider
        self.tool_executor = tool_executor or MappingToolExecutor({})
        self.selector = selector or ToolSelector()
        self._clock = clock
        #: 风险级审批策略（AUD-003）。None = 只读执行器（历史行为：不挂起）。
        self.approval_policy = approval_policy

    async def run(self, request: RunRequest) -> RunResult:
        policy = resolve_policy(
            request.mode,
            max_model_calls=request.max_model_calls,
            max_tool_rounds=request.max_tool_rounds,
            max_recovery_calls=request.max_recovery_calls,
        )
        budget = StrictModelBudget(
            max_model_calls=policy.max_model_calls,
            max_tool_rounds=policy.max_tool_rounds,
            max_recovery_calls=policy.max_recovery_calls,
        )
        trace = TraceRecorder(self._clock)
        trace.start()

        try:
            if request.timeout_seconds and request.timeout_seconds > 0:
                async with asyncio.timeout(request.timeout_seconds):
                    return await self._run_loop(request, policy, budget, trace)
            return await self._run_loop(request, policy, budget, trace)
        except TimeoutError:
            return self._result(
                request, policy, budget, trace,
                state=TerminationState.TIMEOUT, stop_reason=StopReason.TIMEOUT,
                final_content=None, messages=list(request.messages),
                user_message=USER_MESSAGE_TIMEOUT,
            )
        except asyncio.CancelledError:
            return self._result(
                request, policy, budget, trace,
                state=TerminationState.CANCELLED, stop_reason=StopReason.CANCELLED,
                final_content=None, messages=list(request.messages),
                user_message="执行已取消。",
            )
        except Exception as exc:  # 兜底：不得把内部异常报告为成功
            return self._result(
                request, policy, budget, trace,
                state=TerminationState.FAILED, stop_reason=StopReason.INTERNAL_ERROR,
                final_content=None, messages=list(request.messages),
                error=f"{type(exc).__name__}: {exc}",
                user_message=USER_MESSAGE_PROVIDER,
            )

    # --- 主循环 ---
    async def _run_loop(
        self,
        request: RunRequest,
        policy: ModePolicy,
        budget: StrictModelBudget,
        trace: TraceRecorder,
    ) -> RunResult:
        messages: list[dict[str, Any]] = [dict(message) for message in request.messages]
        tools_used: list[str] = []
        tool_results: list[ToolResult] = []
        round_index = 0

        if not budget.can_call_model():
            return self._result(
                request, policy, budget, trace,
                state=TerminationState.INCOMPLETE, stop_reason=StopReason.BUDGET_EXHAUSTED,
                final_content=None, messages=messages,
                tools_used=tools_used, tool_results=tool_results,
                user_message=USER_MESSAGE_BUDGET,
            )

        # 审批通过后的重放（AUD-001）：先把人已批准的那批工具调用**真实执行**，把结果
        # 作为 tool 消息回填给模型，再让模型作答 —— 这样「批准 → 有工具调用 → 有业务
        # 结果」才是闭环，而不是只把状态改成 executed。
        if request.approved_tool_calls:
            resumed = await self._replay_approved_calls(
                request, policy, budget, trace, messages, tools_used, tool_results
            )
            if resumed is not None:
                return resumed
            round_index = 1

        while True:
            tool_schemas, tool_choice = self._tools_for_round(request, policy, round_index)

            response, error, stop = await self._call_model(
                request=request,
                policy=policy,
                budget=budget,
                trace=trace,
                messages=messages,
                tools=tool_schemas,
                tool_choice=tool_choice,
            )
            if stop is not None:
                return self._result(
                    request, policy, budget, trace,
                    state=TerminationState.INCOMPLETE, stop_reason=stop,
                    final_content=None, messages=messages,
                    tools_used=tools_used, tool_results=tool_results,
                    user_message=(
                        USER_MESSAGE_TOOL_BUDGET
                        if stop is StopReason.TOOL_BUDGET_EXHAUSTED
                        else USER_MESSAGE_BUDGET
                    ),
                )
            if error is not None:
                return self._result(
                    request, policy, budget, trace,
                    state=TerminationState.FAILED, stop_reason=StopReason.PROVIDER_ERROR,
                    final_content=None, messages=messages,
                    tools_used=tools_used, tool_results=tool_results,
                    error=f"{error.kind}: {error}",
                    user_message=USER_MESSAGE_PROVIDER,
                )
            assert response is not None

            if response.stream_incomplete:
                return self._result(
                    request, policy, budget, trace,
                    state=TerminationState.INCOMPLETE,
                    stop_reason=StopReason.STREAM_INCOMPLETE,
                    final_content=response.content, messages=messages,
                    tools_used=tools_used, tool_results=tool_results,
                    user_message=(
                        USER_MESSAGE_STREAM_INCOMPLETE_EMPTY
                        if not response.content
                        else USER_MESSAGE_STREAM_INCOMPLETE
                    ),
                )
            if response.finish_reason == "length":
                return self._result(
                    request, policy, budget, trace,
                    state=TerminationState.INCOMPLETE,
                    stop_reason=StopReason.OUTPUT_TRUNCATED,
                    final_content=response.content, messages=messages,
                    tools_used=tools_used, tool_results=tool_results,
                    user_message=(
                        USER_MESSAGE_TRUNCATED_EMPTY
                        if not response.content
                        else USER_MESSAGE_TRUNCATED
                    ),
                )

            # P0（诊断 §9.1/§9.2）：模型把工具调用写成 content 文本时，先做兜底解析。
            # 解析成功 → 走下面**同一条**审批/执行链路；解析失败 / 工具未知 / 当前阶段
            # 禁止工具 → 显式「未解析工具意图」，绝不静默 COMPLETED。
            response, parsed_intent, blocked = self._apply_text_tool_fallback(
                request, policy, budget, trace, messages, tools_used, tool_results,
                response, round_index,
            )
            self._log_response_diagnostics(
                response, tool_schemas, tool_choice, parsed_intent
            )
            if blocked is not None:
                return blocked

            invalid_calls = [
                call.id for call in response.tool_calls
                if "__unparsed__" in call.arguments
            ]
            if invalid_calls:
                logger.warning("invalid tool arguments rejected call_ids=%s", invalid_calls)
                return self._result(
                    request, policy, budget, trace,
                    state=TerminationState.INCOMPLETE,
                    stop_reason=StopReason.INVALID_TOOL_ARGUMENTS,
                    final_content=response.content, messages=messages,
                    tools_used=tools_used, tool_results=tool_results,
                    error=f"INVALID_TOOL_ARGUMENTS: {invalid_calls}",
                    user_message=USER_MESSAGE_INVALID_TOOL_ARGUMENTS,
                )

            if not response.tool_calls:
                content = (response.content or "").strip()
                if not content:
                    return self._result(
                        request, policy, budget, trace,
                        state=TerminationState.INCOMPLETE, stop_reason=StopReason.MAX_ITERATIONS,
                        final_content=response.content, messages=messages,
                        tools_used=tools_used, tool_results=tool_results,
                        user_message=USER_MESSAGE_EMPTY,
                    )
                messages.append({"role": "assistant", "content": response.content})
                return self._result(
                    request, policy, budget, trace,
                    state=TerminationState.COMPLETED, stop_reason=StopReason.COMPLETED,
                    final_content=response.content, messages=messages,
                    tools_used=tools_used, tool_results=tool_results,
                )

            # 模型请求了工具：先判断当前轮是否允许工具
            if policy.max_tool_rounds == 0:
                return self._result(
                    request, policy, budget, trace,
                    state=TerminationState.INCOMPLETE,
                    stop_reason=StopReason.TOOL_BUDGET_EXHAUSTED,
                    final_content=response.content, messages=messages,
                    tools_used=tools_used, tool_results=tool_results,
                    user_message=USER_MESSAGE_TOOL_BUDGET,
                )
            if not policy.allow_tools or (
                policy.forbid_tools_after_first_round and round_index >= 1
            ):
                return self._result(
                    request, policy, budget, trace,
                    state=TerminationState.INCOMPLETE, stop_reason=StopReason.MAX_ITERATIONS,
                    final_content=response.content, messages=messages,
                    tools_used=tools_used, tool_results=tool_results,
                    user_message="模型在禁止工具的阶段仍请求了工具调用，已终止以避免越权执行。",
                )
            # 风险级审批闸门（AUD-003 替换关键词启发式）：**整批预扫**，只要有一个工具
            # 属于 business_write/privileged，就整批挂起、一个都不执行 —— 绝不出现
            # 「先写了一半再问人要授权」。待审批调用原样（call_id + 参数）带出去，
            # 批准后由 ``_replay_approved_calls`` 重放。
            pending = self._pending_approvals(
                request,
                response.tool_calls,
                reasoning_content=(
                    response.reasoning_content if self._reasoning_passback_enabled() else None
                ),
            )
            if pending:
                return self._result(
                    request, policy, budget, trace,
                    state=TerminationState.INCOMPLETE,
                    stop_reason=StopReason.APPROVAL_REQUIRED,
                    final_content=response.content, messages=messages,
                    tools_used=tools_used, tool_results=tool_results,
                    pending_tool_calls=pending,
                    user_message=USER_MESSAGE_APPROVAL,
                )
            try:
                budget.start_tool_round()
            except BudgetExhausted:
                return self._result(
                    request, policy, budget, trace,
                    state=TerminationState.INCOMPLETE,
                    stop_reason=StopReason.TOOL_BUDGET_EXHAUSTED,
                    final_content=response.content, messages=messages,
                    tools_used=tools_used, tool_results=tool_results,
                    user_message=USER_MESSAGE_TOOL_BUDGET,
                )

            trace.begin_tool_round()
            messages.append(self._assistant_tool_call_message(response))
            for call in response.tool_calls:
                result = await self._execute_tool(call)
                tool_results.append(result)
                if not result.is_error:
                    tools_used.append(call.name)
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call.id,
                        "name": call.name,
                        "content": result.content,
                    }
                )
            trace.end_tool_round()
            round_index += 1

    def _tools_for_round(
        self, request: RunRequest, policy: ModePolicy, round_index: int
    ) -> tuple[list[dict[str, Any]] | None, str | dict | None]:
        if not policy.allow_tools or policy.max_model_calls == 0 or policy.max_tool_rounds == 0:
            return None, "none"
        if policy.forbid_tools_after_first_round and round_index >= 1:
            return None, "none"
        specs: list[ToolSpec] = self.selector.select(request.tool_specs)
        if not specs:
            # 没有可用工具时明确传 tool_choice=none，避免模型幻觉调用
            return None, "none"
        return [spec.to_openai() for spec in specs], policy.tool_choice

    # --- 文本工具调用兜底（诊断 §9.1/§9.2） ---
    def _vendor_name(self) -> str:
        """Provider 适配后的 vendor（只读诊断用；未知 = 空串）。"""
        adapter = getattr(self.provider, "adapter", None)
        return str(getattr(adapter, "vendor", "") or "").lower()

    def _reasoning_passback_enabled(self) -> bool:
        """是否需要在回传消息里回填 ``reasoning_content``（DeepSeek 思考模式）。"""
        return self._vendor_name() == VENDOR_DEEPSEEK

    def _text_tool_known(self, request: RunRequest, name: str) -> bool:
        """文本解析出的工具名是否「已声明且已授权」。

        只认**精确匹配**（不做别名/模糊匹配）：工具名必须出现在本轮可见 Schema 或服务端
        权威风险注册表里，且通过 ``ToolSelector`` 的授权检查；否则 fail-closed。
        """
        declared = name in request.tool_risk_registry or any(
            spec.name == name for spec in request.tool_specs
        )
        return declared and self.selector.is_allowed(name)

    def _apply_text_tool_fallback(
        self,
        request: RunRequest,
        policy: ModePolicy,
        budget: StrictModelBudget,
        trace: TraceRecorder,
        messages: list[dict[str, Any]],
        tools_used: list[str],
        tool_results: list[ToolResult],
        response: ModelCallResponse,
        round_index: int,
    ) -> tuple[ModelCallResponse, TextToolParseResult | None, RunResult | None]:
        """``tool_calls`` 为空且 content 命中工具文本时的唯一兜底入口。

        返回 ``(response, parsed_intent, blocked)``：

        - 未命中工具文本 → 原样返回（``parsed_intent=None``）；
        - 命中但全部位于「文档示例/代码引用」区域 → 原样返回（MINOR-2：示例不审批、
          不执行），只记一条 WARN + 诊断；
        - 命中且安全解析 → 替换成结构化 ``tool_calls``，由调用方继续走**同一条**
          审批/执行链路（本地 privileged 工具照样挂起审批）；
        - **混合态**（结构化 ``tool_calls`` 与真实文本调用同时出现）→ 合并到同一批
          调用里一起过审批，绝不静默丢弃文本意图（MINOR-3）；文本意图未知/坏参数
          时整轮按未解析处理（fail-closed）；
        - 命中但无法安全解析 / 工具未知 / 当前阶段禁止工具 → ``blocked`` 为
          ``UNRESOLVED_TOOL_INTENT`` 结果（**不执行、不猜参数、不报 COMPLETED**）。
        """
        if not response.content:
            return response, None, None
        parsed = parse_text_tool_calls(response.content)
        if not parsed.detected:
            return response, None, None
        if parsed.examples_only:
            # MINOR-2：明确标注的示例（文档/代码引用）不是调用意向 —— 不审批、不执行。
            logger.warning(
                "text tool markup is a documentation example (forms=%s, content_bytes=%s); "
                "not parsed, no approval, no execution",
                parsed.forms,
                len((response.content or "").encode("utf-8")),
            )
            return response, parsed, None
        if response.tool_calls:
            # MINOR-3：结构化 tool_calls 与文本调用并存 —— 不静默丢弃文本意图。
            return self._apply_mixed_text_intent(
                request, policy, budget, trace, messages, tools_used, tool_results,
                response, parsed,
            )
        parsed_names = [call.name for call in parsed.calls]
        logger.warning(
            "text tool intent detected forms=%s parsed_tools=%s error=%s",
            parsed.forms, parsed_names, parsed.error,
        )
        if parsed.error or not parsed.calls:
            blocked = self._unresolved_tool_intent_result(
                request, policy, budget, trace, messages, tools_used, tool_results,
                response,
                reason=f"parse_failed:{parsed.error or 'no_call'}",
                parsed=parsed,
            )
            return response, parsed, blocked
        if not policy.allow_tools or (
            policy.forbid_tools_after_first_round and round_index >= 1
        ):
            blocked = self._unresolved_tool_intent_result(
                request, policy, budget, trace, messages, tools_used, tool_results,
                response,
                reason="tools_forbidden_in_this_phase",
                parsed=parsed,
            )
            return response, parsed, blocked
        unknown = [
            call for call in parsed.calls if not self._text_tool_known(request, call.name)
        ]
        if unknown:
            rejected = [
                ToolResult(
                    call_id=call.id,
                    name=call.name,
                    content="工具未声明或未授权，已拒绝执行",
                    is_error=True,
                    error_code="TOOL_NOT_FOUND",
                )
                for call in unknown
            ]
            blocked = self._unresolved_tool_intent_result(
                request, policy, budget, trace, messages, tools_used, tool_results,
                response,
                reason=f"unknown_tool:{[call.name for call in unknown]}",
                parsed=parsed,
                extra_tool_results=rejected,
            )
            return response, parsed, blocked
        # 解析成功：清掉文本里的工具片段（保留可见说明），交给下面的审批/执行链路。
        return replace(
            response,
            tool_calls=parsed.calls,
            content=parsed.residual_content,
        ), parsed, None

    def _apply_mixed_text_intent(
        self,
        request: RunRequest,
        policy: ModePolicy,
        budget: StrictModelBudget,
        trace: TraceRecorder,
        messages: list[dict[str, Any]],
        tools_used: list[str],
        tool_results: list[ToolResult],
        response: ModelCallResponse,
        parsed: TextToolParseResult,
    ) -> tuple[ModelCallResponse, TextToolParseResult | None, RunResult | None]:
        """结构化 ``tool_calls`` 与文本调用**同时出现**时的显式处理（MINOR-3）。

        旧实现 ``if response.tool_calls: return`` 会把文本意图**静默丢弃**，run 仍报
        COMPLETED —— 这正是本卡要消灭的「静默成功」在混合形态下的残留。现在的策略：

        - 文本意图无法安全解析 / 工具未知 → 整轮 ``UNRESOLVED_TOOL_INTENT``
          （fail-closed：宁可如实报未完成，也不假装只有结构化那部分）；
        - 文本意图安全可解析 → **合并**到同一批调用，一起走同一条审批/执行链路，
          并记 WARN + 诊断（``text_tool_intent_merged``）证明没有被丢弃。
        """
        structured_names = [call.name for call in response.tool_calls]
        if parsed.error or not parsed.calls:
            blocked = self._unresolved_tool_intent_result(
                request, policy, budget, trace, messages, tools_used, tool_results,
                response,
                reason=f"mixed_parse_failed:{parsed.error or 'no_call'}",
                parsed=parsed,
            )
            return response, parsed, blocked
        unknown = [
            call for call in parsed.calls if not self._text_tool_known(request, call.name)
        ]
        if unknown:
            blocked = self._unresolved_tool_intent_result(
                request, policy, budget, trace, messages, tools_used, tool_results,
                response,
                reason=f"mixed_unknown_tool:{[call.name for call in unknown]}",
                parsed=parsed,
            )
            return response, parsed, blocked
        logger.warning(
            "mixed tool intent: structured=%s text=%s -> merged into one batch "
            "(no silent drop)",
            structured_names,
            [call.name for call in parsed.calls],
        )
        merged = [*response.tool_calls, *parsed.calls]
        return (
            replace(response, tool_calls=merged, content=parsed.residual_content),
            parsed,
            None,
        )

    def _unresolved_tool_intent_result(
        self,
        request: RunRequest,
        policy: ModePolicy,
        budget: StrictModelBudget,
        trace: TraceRecorder,
        messages: list[dict[str, Any]],
        tools_used: list[str],
        tool_results: list[ToolResult],
        response: ModelCallResponse,
        *,
        reason: str,
        parsed: TextToolParseResult,
        extra_tool_results: list[ToolResult] | None = None,
    ) -> RunResult:
        """显式「未解析工具意图」：保留原文 + 结构化原因，绝不报 COMPLETED。"""
        detail = {
            "reason": reason,
            "forms": list(parsed.forms),
            "parsed_tools": [call.name for call in parsed.calls],
            "raw_content_bytes": len((response.content or "").encode("utf-8")),
        }
        logger.warning("unresolved tool intent: %s", detail)
        return self._result(
            request, policy, budget, trace,
            state=TerminationState.INCOMPLETE,
            stop_reason=StopReason.UNRESOLVED_TOOL_INTENT,
            final_content=response.content,
            messages=messages,
            tools_used=tools_used,
            tool_results=[*tool_results, *(extra_tool_results or [])],
            error=f"UNRESOLVED_TOOL_INTENT: {reason}",
            user_message=USER_MESSAGE_UNRESOLVED_TOOL,
            metadata_extra={"text_tool_intent": detail},
        )

    def _log_response_diagnostics(
        self,
        response: ModelCallResponse,
        tools: list[dict[str, Any]] | None,
        tool_choice: str | dict | None,
        parsed: TextToolParseResult | None,
    ) -> None:
        """每次模型响应记一行**不含密钥**的诊断（诊断 §9.4：5 分钟定位）。"""
        text_calls = [
            call.id for call in response.tool_calls
            if str(call.id).startswith("call_text_")
        ]
        logger.info(
            "flash_runner response vendor=%s tools_count=%s tool_choice=%s "
            "finish_reason=%s content_bytes=%s tool_calls=%s "
            "text_tool_intent_detected=%s text_tool_calls_parsed=%s "
            "text_tool_intent_examples_only=%s text_tool_intent_merged=%s",
            self._vendor_name() or "unknown",
            len(tools or []),
            tool_choice,
            response.finish_reason,
            len((response.content or "").encode("utf-8")),
            len(response.tool_calls),
            bool(parsed and parsed.detected),
            len(parsed.calls) if parsed else 0,
            bool(parsed and parsed.examples_only),
            bool(text_calls) and len(text_calls) < len(response.tool_calls),
        )

    def _assistant_tool_call_message(self, response: ModelCallResponse) -> dict[str, Any]:
        return _assistant_tool_call_message(
            response,
            reasoning_content=(
                response.reasoning_content if self._reasoning_passback_enabled() else None
            ),
        )

    async def _execute_tool(self, call: ToolCall, *, approved: bool = False) -> ToolResult:
        if "__unparsed__" in call.arguments:
            return ToolResult(
                call_id=call.id, name=call.name, content="工具参数残缺，已拒绝执行",
                is_error=True, error_code="INVALID_TOOL_ARGUMENTS",
            )
        try:
            self.selector.guard(call.name)
        except PermissionError:
            return ToolResult(
                call_id=call.id, name=call.name, content="工具未授权，已拒绝执行",
                is_error=True, error_code="TOOL_NOT_AUTHORIZED",
            )
        result = await self.tool_executor.execute(call)
        return result

    # --- 风险级审批（AUD-001/003） ---
    def _spec_for(self, request: RunRequest, name: str) -> ToolSpec | None:
        for spec in request.tool_specs:
            if spec.name == name:
                return spec
        return None

    def _pending_approvals(
        self,
        request: RunRequest,
        calls: list[ToolCall],
        *,
        reasoning_content: str | None = None,
    ) -> list[dict[str, Any]]:
        """本批工具调用里需要「执行前人工审批」的调用（空 = 全部可直通）。

        ``approval_policy is None`` 表示该执行器没有风险级信息（历史只读路径）：
        不挂起，保持旧行为。``write_authorized=True`` 时整体直通（通道关闭审批 /
        Dry Run）；处于审批单范围模式（``authorized_calls``）时，**只有审批单列出的
        那一次调用**直通（MAJOR-1：范围不得扩散到整个任务）。

        MAJOR-N2（security）：风险级来自 ``request.tool_risk_registry``（服务端权威
        注册表，**不受上下文预算裁剪影响**），``tool_specs`` 只用来补全待审批回执的
        描述。spec 缺失（Schema 被预算裁掉 / 工具未声明）一律 fail-closed 到
        ``privileged`` —— 绝不会因为「模型看不到工具定义」就免审批执行。

        R4（调和）：调用本身（``ToolCall``）直接交给策略层，由 ``canonical_call``
        规范化后判定 —— 校验边界与执行边界用的是同一份规范调用。
        """
        if self.approval_policy is None or not calls:
            return []
        pending: list[dict[str, Any]] = []
        for call in calls:
            spec = self._spec_for(request, call.name)
            risk = authoritative_risk_level(
                call.name, registry=request.tool_risk_registry, spec=spec
            )
            if spec is not None:
                # 定义与注册表应一致；取较高者（注册表更权威，绝不因可见 Schema 降级）
                risk = highest_risk([risk, tool_risk_level(spec)])
            if spec is None and risk in APPROVAL_REQUIRED_RISKS:
                logger.warning(
                    "tool %s has no visible spec (context budget trimmed?) but "
                    "authoritative risk is %s -> approval gate keeps %s",
                    call.name, risk, risk,
                )
            # BLOCKER-1：按 **call_id + 内容** 判断 —— privileged 只有「人批准过的那一次
            # 调用」才直通；同一次执行里模型继续发出的新调用会重新挂起待审批。
            # MAJOR-N1：凭据绑定「工具名 + 规范化参数」，同 id 换参视为未批准（策略侧记 WARN）。
            # R4：把调用整体交给策略层，规范化（别名/类型）与执行端同一口径。
            gate = self.approval_policy.required_risk(
                spec if spec is not None else {"read_only": False},
                call,
                risk_level=risk,
            )
            if gate is None:
                continue
            pending.append(
                pending_tool_payload(
                    call,
                    gate,
                    spec=spec,
                    reasoning_content=reasoning_content,
                    # MINOR-2：文本来源的调用在审批单上标注，审批人可区分
                    # 「模型原生 tool_calls」与「content 文本解析出来的调用」。
                    source=(
                        "text_fallback"
                        if str(getattr(call, "id", "") or "").startswith("call_text_")
                        else None
                    ),
                )
            )
        return pending

    async def _replay_approved_calls(
        self,
        request: RunRequest,
        policy: ModePolicy,
        budget: StrictModelBudget,
        trace: TraceRecorder,
        messages: list[dict[str, Any]],
        tools_used: list[str],
        tool_results: list[ToolResult],
    ) -> RunResult | None:
        """重放已批准的工具调用；返回 ``RunResult`` 表示在这里终止（预算/策略不许）。

        R3 MAJOR-N1（安全）：执行边界**不得**再按原始键名取值。``runtime.service._prepare``
        已把 ``approved_tool_calls`` 规范成 ``{name, call_id, arguments}``，这里再用同一个
        :func:`runtime.approvals.canonical_call` 取一次（纵深防御：其它内部调用方也可能
        直接构造 ``RunRequest``）—— 校验与执行看到的必须是**同一份**规范调用。
        """
        calls: list[ToolCall] = []
        #: 与 ``calls`` 一一对应的**规范形态**审批单条目（一次性消费按内容精确核销）。
        approved_refs: list[dict[str, Any]] = []
        for index, item in enumerate(request.approved_tool_calls):
            try:
                canonical = canonical_call(item)
            except CallFingerprintError as exc:
                # 无法规范化 → 绝不「空参执行」，也不许静默丢弃：如实报错（fail-closed）。
                logger.warning(
                    "approved call not canonicalizable, not executed index=%s error=%s",
                    index,
                    exc,
                )
                tool_results.append(
                    ToolResult(
                        call_id=f"approved-invalid-{index}",
                        name="",
                        content=f"已批准调用无法规范化，未执行：{exc}",
                        is_error=True,
                        error_code="APPROVED_CALL_INVALID",
                    )
                )
                continue
            name = canonical["name"]
            if not name:
                logger.warning("approved call without tool name, not executed index=%s", index)
                tool_results.append(
                    ToolResult(
                        call_id=canonical["call_id"] or f"approved-invalid-{index}",
                        name="",
                        content="已批准调用缺少工具名，未执行。",
                        is_error=True,
                        error_code="APPROVED_CALL_INVALID",
                    )
                )
                continue
            # call_id 缺失时用**调用自身指纹**派生稳定 id（不用位置序号）：同一审批单
            # 反复重放必须落到同一个效果账本键，否则一次审批可被重放成多次真实写。
            call_id = canonical["call_id"] or f"approved-{call_fingerprint(canonical)[:16]}"
            calls.append(
                ToolCall(id=call_id, name=name, arguments=dict(canonical["arguments"]))
            )
            approved_refs.append(canonical)
        if not calls:
            return None
        try:
            budget.start_tool_round()
        except BudgetExhausted:
            return self._result(
                request, policy, budget, trace,
                state=TerminationState.INCOMPLETE,
                stop_reason=StopReason.TOOL_BUDGET_EXHAUSTED,
                final_content=None, messages=messages,
                tools_used=tools_used, tool_results=tool_results,
                user_message=USER_MESSAGE_TOOL_BUDGET,
            )
        trace.begin_tool_round()
        # DeepSeek 思考模式要求回填上一轮 assistant 的 reasoning_content（诊断 §8 风险项）。
        # 待审批回执里透传了它（``pending_tool_payload`` 可选键），重放时原样带上；
        # 其它 vendor / 旧回执缺省 → 不写该键，保持既有消息形状。
        replay_reasoning = None
        if self._reasoning_passback_enabled():
            replay_reasoning = next(
                (
                    str(item.get("reasoning_content"))
                    for item in request.approved_tool_calls
                    if isinstance(item, dict) and item.get("reasoning_content")
                ),
                None,
            )
        messages.append(
            _assistant_tool_calls_message(calls, reasoning_content=replay_reasoning)
        )
        for call, approved_ref in zip(calls, approved_refs):
            # 人已批准：执行端不再重复挂起，但仍要过 selector 的**授权**校验。
            # MAJOR-N1：凭据**一次性消费** —— 无论这次重放成功、执行前失败（如 workdir 非法，
            # 效果账本会把该条目删掉允许重试）还是被拒，凭据都立即失效。模型后续再发同一个
            # call_id（无论参数是否相同）都必须重新挂起审批，不存在「重试即免审」的路径。
            # R4：按**审批单条目的规范形态**核销（无 call_id 的调用也能精确消费）。
            try:
                result = await self._execute_tool(call, approved=True)
            finally:
                if self.approval_policy is not None:
                    self.approval_policy.consume_approved(approved_ref)
            tool_results.append(result)
            if not result.is_error:
                tools_used.append(call.name)
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call.id,
                    "name": call.name,
                    "content": result.content,
                }
            )
        trace.end_tool_round()
        return None

    async def _call_model(
        self,
        *,
        request: RunRequest,
        policy: ModePolicy,
        budget: StrictModelBudget,
        trace: TraceRecorder,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        tool_choice: str | dict | None,
    ) -> tuple[ModelCallResponse | None, ProviderError | None, StopReason | None]:
        """执行一次逻辑模型调用（含受控恢复）。"""
        attempt = 0
        last_response: ModelCallResponse | None = None
        while True:
            is_recovery = attempt > 0
            try:
                reservation = budget.reserve_model_call(recovery=is_recovery)
            except BudgetExhausted as exc:
                if last_response is not None:
                    return last_response, None, None
                return (
                    None,
                    None,
                    StopReason.RECOVERY_EXHAUSTED
                    if exc.kind is BudgetKind.RECOVERY_CALLS
                    else StopReason.BUDGET_EXHAUSTED,
                )

            trace.begin_request()
            budget.record_physical_request()
            if is_recovery:
                trace.mark_recovery_call()
            model_request = ModelCallRequest(
                messages=messages,
                tools=tools,
                tool_choice=tool_choice,
                temperature=request.temperature,
                max_tokens=request.max_tokens,
                stream=request.stream,
            )
            try:
                response = await self.provider.complete(
                    model_request,
                    on_token=lambda text: trace.on_token(text, visible=True),
                    on_reasoning=lambda text: trace.on_token(text, visible=False),
                )
            except ProviderError as exc:
                budget.commit(reservation)  # 请求确实发出过
                trace.end_request()
                trace.record_model_finish_reason(None)
                if exc.retryable and budget.can_call_model(recovery=True):
                    attempt += 1
                    continue
                return None, exc, None
            except Exception as exc:  # 未预期异常按 Provider 错误处理，不重试
                budget.commit(reservation)
                trace.end_request()
                trace.record_model_finish_reason(None)
                return None, ProviderError(f"{type(exc).__name__}: {exc}", kind="unexpected"), None

            budget.commit(reservation)
            trace.end_request()
            trace.record_model_finish_reason(response.finish_reason)
            trace.add_usage(response.usage)

            # 空响应恢复（FR-007：独立恢复预算；Fast 默认 0 → 不重试）
            if (
                not response.content
                and not response.tool_calls
                and budget.can_call_model(recovery=True)
            ):
                last_response = response
                attempt += 1
                continue
            return response, None, None

    # --- 结果构造 ---
    def _result(
        self,
        request: RunRequest,
        policy: ModePolicy,
        budget: StrictModelBudget,
        trace: TraceRecorder,
        *,
        state: TerminationState,
        stop_reason: StopReason,
        final_content: str | None,
        messages: list[dict[str, Any]],
        tools_used: list[str] | None = None,
        tool_results: list[ToolResult] | None = None,
        error: str | None = None,
        user_message: str = "",
        pending_tool_calls: list[dict[str, Any]] | None = None,
        metadata_extra: dict[str, Any] | None = None,
    ) -> RunResult:
        metrics = trace.finish()
        finish_reasons = list(trace.model_finish_reasons)
        try:
            budget.assert_physical_consistency()
        except RuntimeError as exc:  # 隐式越界视为内部错误，标记为 failed
            state = TerminationState.FAILED
            stop_reason = StopReason.INTERNAL_ERROR
            error = str(exc)
        return RunResult(
            state=state,
            stop_reason=stop_reason,
            final_content=final_content,
            messages=messages,
            mode=policy.mode,
            trace=metrics,
            budget=budget.snapshot(),
            tools_used=tools_used or [],
            tool_results=tool_results or [],
            error=error,
            user_message=user_message,
            engine=self.engine,
            pending_tool_calls=list(pending_tool_calls or []),
            model_finish_reason=finish_reasons[-1] if finish_reasons else None,
            metadata={
                "policy": {
                    "mode": policy.mode.value,
                    "max_model_calls": policy.max_model_calls,
                    "max_tool_rounds": policy.max_tool_rounds,
                    "max_recovery_calls": policy.max_recovery_calls,
                },
                "session_key": request.session_key,
                "model_finish_reasons": finish_reasons,
                **dict(metadata_extra or {}),
            },
        )


def _assistant_tool_call_message(
    response: ModelCallResponse, *, reasoning_content: str | None = None
) -> dict[str, Any]:
    message: dict[str, Any] = {
        "role": "assistant",
        "content": response.content or "",
        "tool_calls": [
            {
                "id": call.id,
                "type": "function",
                "function": {
                    "name": call.name,
                    "arguments": json.dumps(call.arguments, ensure_ascii=False),
                },
            }
            for call in response.tool_calls
        ],
    }
    if reasoning_content:
        # DeepSeek 思考模式：上一轮 assistant 的 reasoning_content 必须原样回传。
        message["reasoning_content"] = reasoning_content
    return message


def _assistant_tool_calls_message(
    calls: list[ToolCall], *, reasoning_content: str | None = None
) -> dict[str, Any]:
    """审批重放用：把「人已批准的那批工具调用」还原成 assistant 轮（call_id 不变）。"""
    message: dict[str, Any] = {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": call.id,
                "type": "function",
                "function": {
                    "name": call.name,
                    "arguments": json.dumps(call.arguments, ensure_ascii=False),
                },
            }
            for call in calls
        ],
    }
    if reasoning_content:
        message["reasoning_content"] = reasoning_content
    return message
