"""Isolated FA-03 runtime-equivalent L4 execution.

The equivalent path deliberately reuses production conversation assembly, provider
adaptation and tool authorization, while replacing every tool execution with a
deterministic replay. Only synthetic request history is read; production sessions
are never consulted or written.
"""
from __future__ import annotations

import json
import os
import time
from typing import Any

from runtime.approvals import ToolApprovalPolicy
from runtime.channel_tools import build_channel_tool_catalog
from runtime.compat.vendor_adapter import VendorAdapter
from runtime.config_store import resolve_provider_identity
from runtime.conversation_builder import (
    ConversationBuildInput,
    RecordingProvider,
    build_conversation,
    config_snapshot_id,
    profile_summary,
    snapshot_configuration,
)
from runtime.modes import resolve_policy
from runtime.provider import OpenAICompatibleProvider
from runtime.provider_credentials import describe_api_key_source
from runtime.runner_factory import RunnerFactory, RunnerUnavailable
from runtime.tool_runtime import (
    classify_tool_semantics,
    resolve_authorized_tools,
    resolve_denied_tools,
    write_tools_allowed,
)
from runtime.tool_selector import ToolSelector
from runtime.types import ExecutionMode, RunRequest, ToolCall, ToolResult
from shared.protocols import tests as tests_protocol
from shared.protocols.config_merge import body_sha256
from shared.protocols.providers import coerce_token_limit
from shared.protocols.runner_policy import RUNNER_POLICY_FIELDS, visible_tools_limit


def _normalize_history(history: Any) -> list[dict[str, str]]:
    """Use the shared contract when present, with a compatible local fallback."""
    normalize: Any = getattr(tests_protocol, "normalize_synthetic_history", None)
    if callable(normalize):
        return normalize(history)
    if not isinstance(history, list):
        raise ValueError("synthetic_history 必须是数组")
    max_messages = int(getattr(tests_protocol, "SYNTHETIC_HISTORY_MAX_MESSAGES", 20))
    max_content = int(getattr(tests_protocol, "SYNTHETIC_HISTORY_MAX_CONTENT", 4000))
    if len(history) > max_messages:
        raise ValueError(f"synthetic_history 最多 {max_messages} 条")
    normalized: list[dict[str, str]] = []
    for index, item in enumerate(history):
        if not isinstance(item, dict):
            raise ValueError(f"synthetic_history[{index}] 必须是对象")
        role, content = item.get("role"), item.get("content")
        if role not in ("user", "assistant"):
            raise ValueError(f"synthetic_history[{index}].role 只能是 user/assistant")
        if not isinstance(content, str):
            raise ValueError(f"synthetic_history[{index}].content 必须是字符串")
        if len(content) > max_content:
            raise ValueError(f"synthetic_history[{index}].content 最多 {max_content} 字符")
        normalized.append({"role": role, "content": content})
    return normalized


def _failure(code: str, message: str, **extra: Any) -> dict[str, Any]:
    return {
        "status": "failed",
        "passed": False,
        "errors": [f"{code}: {message}"],
        "error_code": code,
        "summary": message,
        "finish_reason": code.lower(),
        "model_calls": 0,
        "tool_rounds": 0,
        "execution_profile": "runtime_equivalent",
        "model_source": "runtime",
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


def _effective_entry(store: Any, config: dict[str, Any]) -> dict[str, Any]:
    applied = store.applied or {}
    if applied.get("body") == config:
        return applied
    return store.last_good or applied


def _equivalent_write_approval_required(
    config: dict[str, Any], options: dict[str, Any]
) -> bool:
    """Resolve the channel approval context reproduced by an equivalent L4 run."""
    if "write_approval_required" in options:
        return bool(options["write_approval_required"])
    for channel in config.get("channels") or []:
        if not isinstance(channel, dict):
            continue
        if channel.get("type") not in {"wecom", "wecom_ws"} and channel.get("channel_type") not in {
            "wecom", "wecom_ws"
        }:
            continue
        settings = channel.get("settings")
        if isinstance(settings, dict):
            return bool(settings.get("write_approval_required", True))
    # ChannelRunContext defaults to approval-required; equivalent L4 mirrors that
    # default unless the applied channel config or an explicit probe option says otherwise.
    return True


def _snapshot_mismatches(
    request: dict[str, Any],
    *,
    config: dict[str, Any],
    entry: dict[str, Any],
) -> list[dict[str, Any]]:
    profile = config.get("profile")
    expected = {
        "config_version_id": entry.get("version_id"),
        "config_sha256": body_sha256(config),
        "profile_id": profile.get("profile_id") if isinstance(profile, dict) else None,
        "profile_digest": body_sha256(profile) if isinstance(profile, dict) else None,
        "profile_version": entry.get("version_no"),
    }
    return [
        {"field": key, "expected": expected[key], "actual": request.get(key)}
        for key in expected
        if key in request and request.get(key) != expected[key]
    ]


def _profile_summary(
    config: dict[str, Any], entry: dict[str, Any], system_prompt: str
) -> dict[str, Any]:
    profile = config.get("profile")
    prompt = profile_summary(system_prompt)
    return {
        "profile_id": profile.get("profile_id") if isinstance(profile, dict) else None,
        "version": entry.get("version_no"),
        "digest": body_sha256(profile) if isinstance(profile, dict) else None,
        "prompt_hash": prompt["sha256"],
        "prompt_chars": prompt["chars"],
        "prompt_tokens": prompt["tokens"],
        # Keep the builder's established aliases for report consumers.
        "sha256": prompt["sha256"],
        "chars": prompt["chars"],
        "tokens": prompt["tokens"],
    }


class ReplayToolExecutor:
    """Execute no business code: every allowed tool call receives replay content."""

    def __init__(
        self,
        selector: ToolSelector,
        replay: dict[str, Any],
        *,
        known_tools: set[str],
    ) -> None:
        self.selector = selector
        self.replay = dict(replay)
        self.known_tools = frozenset(known_tools)

    async def execute(self, call: ToolCall) -> ToolResult:
        try:
            self.selector.guard(call.name)
        except PermissionError:
            return ToolResult(
                call_id=call.id,
                name=call.name,
                content="工具未授权，已拒绝执行",
                is_error=True,
                error_code="TOOL_NOT_AUTHORIZED",
            )
        if call.name not in self.known_tools:
            return ToolResult(
                call_id=call.id,
                name=call.name,
                content=f"未知工具: {call.name}",
                is_error=True,
                error_code="TOOL_NOT_FOUND",
            )
        if call.name in self.replay:
            value = self.replay[call.name]
            content = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        else:
            content = json.dumps(
                {
                    "dry_run": True,
                    "mocked": True,
                    "tool": call.name,
                    "arguments": call.arguments,
                    "side_effects": "suppressed",
                    "note": "此调用为 Runtime 等价测试回放，未产生业务副作用。",
                },
                ensure_ascii=False,
            )
        return ToolResult(call_id=call.id, name=call.name, content=content)


def _snapshot(
    *,
    config: dict[str, Any],
    entry: dict[str, Any],
    runner_conf: dict[str, Any],
    identity: dict[str, str],
    adapter: VendorAdapter,
    run_request: RunRequest,
    effective_budget: dict[str, int],
    profile: dict[str, Any],
    visible_tools: list[str],
    adaptation: dict[str, Any],
    timeout: float,
    window: int,
    provider_injected: bool,
) -> dict[str, Any]:
    snapshot = snapshot_configuration(
        config=config,
        entrypoint="equivalent_l4",
        engine=str(runner_conf.get("engine") or os.environ.get("FA_RUNNER_MODE", "flash")),
        adaptation=adaptation,
        resolved_provider={
            "base_url": identity["base_url"],
            "model": identity["model"],
            "vendor": adapter.vendor,
            "enable_thinking": adapter.enable_thinking,
            "reasoning_effort": adapter.reasoning_effort,
        },
        timeout_seconds=timeout,
        context_window=window,
        effective_runner={
            "mode": run_request.mode.value,
            "max_model_calls": effective_budget["max_model_calls"],
            "max_tool_rounds": effective_budget["max_tool_rounds"],
            "max_recovery_calls": effective_budget["max_recovery_calls"],
        },
    )
    snapshot["version_id"] = entry.get("version_id")
    snapshot["generation"]["max_tokens"] = run_request.max_tokens
    snapshot["generation"]["temperature"] = run_request.temperature
    snapshot["provider"]["extra_params"] = adapter.extra_params
    snapshot["profile"] = dict(profile)
    snapshot["visible_tool_names"] = list(visible_tools)
    snapshot["effective_budget"] = dict(effective_budget)
    snapshot["provider_injected"] = provider_injected
    snapshot["deviations"] = ["provider_injected"] if provider_injected else []
    return snapshot


async def run_equivalent_l4(
    executor: Any, request: dict[str, Any], timeout: float
) -> dict[str, Any]:
    """Run one isolated equivalent test using only request-supplied synthetic history."""
    # Imported lazily to keep RuntimeTestExecutor's legacy import graph acyclic.
    from runtime.test_executor import _execution_differences

    started = time.monotonic()
    store = executor.store
    config = store.effective_config()
    if not config:
        return _failure("NO_CONFIG", "缺少配置，无法运行 Runtime 等价测试")
    entry = _effective_entry(store, config)
    mismatches = _snapshot_mismatches(request, config=config, entry=entry)
    if mismatches:
        return _failure(
            "PROFILE_SNAPSHOT_MISMATCH",
            "Console 下发的配置/Profile 快照与 Runtime 当前生效配置不一致",
            details={"mismatches": mismatches},
        )

    session_id = str(request.get("test_session_id") or "")
    if not session_id.startswith("test:"):
        return _failure(
            "TEST_SESSION_ID_INVALID",
            "runtime_equivalent 的 test_session_id 必须以 'test:' 开头",
        )

    raw_options = request.get("test_options")
    if raw_options is None:
        raw_options = {}
    if not isinstance(raw_options, dict):
        return _failure("TEST_OPTIONS_INVALID", "test_options 必须是对象")
    options = dict(raw_options)
    raw_history = (
        options["synthetic_history"]
        if "synthetic_history" in options
        else request.get("synthetic_history", [])
    )
    try:
        history = _normalize_history(raw_history)
    except ValueError as exc:
        return _failure("SYNTHETIC_HISTORY_INVALID", str(exc))
    options["synthetic_history"] = history
    replay = options.get("tool_replay")
    if replay is None:
        replay = {}
    if not isinstance(replay, dict):
        return _failure("TOOL_REPLAY_INVALID", "test_options.tool_replay 必须是对象")

    runner_conf = dict(config.get("runner") or {})
    for key, value in (request.get("runner_policy") or {}).items():
        if key in RUNNER_POLICY_FIELDS and value is not None:
            runner_conf[key] = value
    mode_value = request.get("mode")
    if mode_value is None:
        mode_value = runner_conf.get("mode") or "fast_tool"
    try:
        mode = ExecutionMode(mode_value)
    except ValueError:
        return _failure("INVALID_MODE", f"未知执行模式: {mode_value}")

    provider_conf = config.get("provider") or {}
    identity = resolve_provider_identity(provider_conf)
    adapter = VendorAdapter.from_config(provider_conf)
    system_prompt = store.channel_system_prompt()
    window = coerce_token_limit(provider_conf.get("context_window"), 32768)
    profile = _profile_summary(config, entry, system_prompt)

    # Reuse the exact app-bound local tool builder used by the WeCom channel,
    # then apply the same write-reachability decision before conversation assembly.
    from runtime.service import build_local_tools

    local_specs = [
        tool.to_spec()
        for tool in build_local_tools(config, runtime_store=executor.store)
    ]
    write_approval_required = _equivalent_write_approval_required(config, options)
    write_tools_enabled = write_tools_allowed() or write_approval_required
    catalog_config = dict(config)
    catalog_config["runner"] = runner_conf
    catalog = await build_channel_tool_catalog(
        catalog_config,
        timeout_seconds=timeout,
        mcp_url=executor.mcp_url or None,
        extra_specs=local_specs,
        write_tools_enabled=write_tools_enabled,
    )
    if catalog.discovery_status == "error":
        return _failure(
            "MCP_DISCOVERY_FAILED",
            "Runtime 等价测试的工具发现失败，拒绝降级为无工具模型测试",
            details={"error": catalog.discovery_error},
        )
    specs = list(catalog.specs)
    if not write_tools_enabled:
        semantics = classify_tool_semantics(
            discovered=specs,
            builtin=local_specs,
            scope={spec.name for spec in specs},
        )
        protected_names = set(semantics.write) | set(semantics.unverified)
        builtin_write_names = {spec.name for spec in local_specs if not spec.read_only}
        blocked_names = protected_names | builtin_write_names
        specs = [spec for spec in specs if spec.name not in blocked_names]
        catalog.excluded.update({name: "write_policy" for name in blocked_names})
    pinned_tool_names = [
        spec.name
        for spec in specs
        if spec.server in {"local", "builtin"} and spec.effective_risk_level == "privileged"
    ]
    provider_injected = executor._provider_factory is not None
    preliminary_request = RunRequest(
        messages=[],
        mode=mode,
        max_model_calls=runner_conf.get("max_model_calls"),
        max_tool_rounds=runner_conf.get("max_tool_rounds"),
        max_recovery_calls=runner_conf.get("max_recovery_calls", 0),
    )
    preliminary_budget = _resolved_budget(preliminary_request)
    preliminary_snapshot = _snapshot(
        config=config,
        entry=entry,
        runner_conf=runner_conf,
        identity=identity,
        adapter=adapter,
        run_request=preliminary_request,
        effective_budget=preliminary_budget,
        profile=profile,
        visible_tools=[spec.name for spec in specs],
        adaptation={},
        timeout=timeout,
        window=window,
        provider_injected=provider_injected,
    )
    built = await build_conversation(
        ConversationBuildInput(
            identity={"subject": "runtime_equivalent", "runtime_id": entry.get("version_id")},
            runtime={"runner": runner_conf, "provider": provider_conf},
            session={
                "history": history,
                "mode": mode.value,
                "session_key": session_id,
                "timeout_seconds": timeout,
                "max_model_calls": runner_conf.get("max_model_calls"),
                "max_tool_rounds": runner_conf.get("max_tool_rounds"),
            },
            user_message={"role": "user", "content": str(request.get("prompt") or "请回复 pong")},
            entrypoint="equivalent_l4",
            system_prompt=system_prompt,
            tool_specs=specs,
            context_window=window,
            catalog={
                "discovered": catalog.discovered,
                "builtin": catalog.builtin,
                "pre_policy": catalog.pre_policy,
                "policy_excluded": catalog.excluded,
            },
            authorized=(
                None
                if resolve_authorized_tools(config) is None
                else sorted(resolve_authorized_tools(config) or [])
            ),
            denied=sorted(resolve_denied_tools(config)),
            max_visible_tools=visible_tools_limit(runner_conf),
            config_snapshot=preliminary_snapshot,
            test_options=options,
            pinned_tool_names=pinned_tool_names,
        )
    )
    selector = ToolSelector(
        authorized=resolve_authorized_tools(config),
        denied=resolve_denied_tools(config),
        max_tools=visible_tools_limit(runner_conf),
        read_only_only=False,
    )
    projected = selector.explain(built.run_request.tool_specs)
    built.run_request.tool_specs = list(projected.specs)
    visible_tools = [spec.name for spec in projected.specs]
    effective_budget = _resolved_budget(built.run_request)

    api_key, key_source = await executor._resolve_api_key(config)
    if executor._provider_factory is not None:
        provider = executor._provider_factory(config, timeout)
    else:
        provider = OpenAICompatibleProvider(
            base_url=identity["base_url"],
            model=identity["model"],
            api_key=api_key,
            timeout_seconds=timeout,
            vendor=adapter.vendor,
            enable_thinking=adapter.enable_thinking,
            reasoning_effort=adapter.reasoning_effort,
            extra_params=adapter.extra_params,
        )
    recording_provider = RecordingProvider(provider, effective_budget=effective_budget)
    snapshot = _snapshot(
        config=config,
        entry=entry,
        runner_conf=runner_conf,
        identity=identity,
        adapter=adapter,
        run_request=built.run_request,
        effective_budget=effective_budget,
        profile=profile,
        visible_tools=visible_tools,
        adaptation=recording_provider.last_adaptation,
        timeout=timeout,
        window=window,
        provider_injected=provider_injected,
    )
    snapshot["test_options"] = dict(built.test_options)
    snapshot_id = config_snapshot_id(snapshot)
    tool_catalog = {
        **built.tool_catalog_summary,
        "visible_tools": list(visible_tools),
        "discovery_status": catalog.discovery_status,
        "discovery_error": catalog.discovery_error,
        "excluded": {**built.tool_catalog_summary.get("excluded", {}), **projected.excluded},
    }
    conversation = {
        **built.context_summary,
        "config_snapshot_id": snapshot_id,
        "config_snapshot": snapshot,
        "visible_tool_names": list(visible_tools),
        "tool_catalog": tool_catalog,
        "effective_budget": dict(effective_budget),
        "request_rounds": recording_provider.rounds,
    }
    run_request = built.run_request
    run_request.write_authorized = True
    run_request.metadata = {"test": True, "conversation": conversation}
    engine = str(runner_conf.get("engine") or os.environ.get("FA_RUNNER_MODE", "flash"))
    factory = RunnerFactory(
        provider=recording_provider,
        tool_executor=ReplayToolExecutor(
            selector,
            replay,
            known_tools=set(visible_tools),
        ),
        selector=selector,
        engine=engine,
        approval_policy=ToolApprovalPolicy(write_authorized=True, dry_run=True),
    )
    try:
        result = await factory.run(run_request, engine=engine, allow_fallback=False)
    except RunnerUnavailable as exc:
        return _failure(
            "RUNNER_UNAVAILABLE",
            "Runtime 等价测试拒绝静默回退到其他执行引擎",
            details={"requested_engine": engine, "error": str(exc)},
        )
    finally:
        await recording_provider.aclose()

    snapshot["adaptation"] = recording_provider.last_adaptation
    snapshot["engine_actual"] = result.engine
    snapshot["fallback_reason"] = result.metadata.get("fallback_reason")
    snapshot_id = config_snapshot_id(snapshot)
    conversation["config_snapshot_id"] = snapshot_id
    conversation["config_snapshot"] = snapshot
    run_request.metadata["conversation"] = conversation
    trace = result.trace
    passed = (
        result.succeeded
        and trace.model_calls >= 1
        and trace.model_calls <= effective_budget["max_model_calls"]
        and bool((result.final_content or "").strip())
    )
    payload: dict[str, Any] = {
        "status": "succeeded" if passed else "failed",
        "passed": passed,
        "errors": [] if passed else [result.error or result.stop_reason.value],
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
        "engine": result.engine,
        "dry_run": True,
        "tool_execution": "replay",
        "tools_used": result.tools_used,
        "summary": (result.final_content or "")[:200],
        "test_session_id": session_id,
        "execution_profile": "runtime_equivalent",
        "model_source": "runtime",
        "profile": profile,
        "config_snapshot": snapshot,
        "config_snapshot_id": snapshot_id,
        "tool_catalog": tool_catalog,
        "visible_tools": visible_tools,
        "effective_budget": effective_budget,
        "differences": _execution_differences(
            request,
            run_request,
            visible_tools=visible_tools,
            effective_budget=effective_budget,
            profile=config.get("profile"),
            provider_injected=provider_injected,
            engine_requested=engine,
            engine_actual=result.engine,
            fallback_reason=result.metadata.get("fallback_reason"),
        ),
        "conversation": conversation,
        "dry_run_summary": {
            "tool_execution": "replay",
            "side_effects": "suppressed",
            "calls": len(result.tool_results),
        },
        "provider_auth": describe_api_key_source(
            provider_conf, key_source, resolved=bool(api_key)
        ),
    }
    if not visible_tools:
        payload["zero_tool_reason"] = "model_only"
        payload["display_note"] = "本次仅测模型回复"
    store.record_execution(
        model_calls=trace.model_calls,
        tool_rounds=trace.tool_rounds,
        ttft_ms=trace.ttft_ms,
        ttfv_ms=trace.ttfv_ms,
        total_ms=trace.total_ms,
        success=passed,
        recovery_calls=trace.recovery_calls,
        dry_run=True,
    )
    store.append_session_turn(
        session_id,
        [
            {"role": "user", "content": str(request.get("prompt") or "")},
            {"role": "assistant", "content": result.final_content or ""},
        ],
        test=True,
    )
    if request.get("save_transcript"):
        payload["transcript"] = [
            {"role": message.get("role"), "content": (message.get("content") or "")[:500]}
            for message in result.messages
        ]
    payload["elapsed_ms"] = int((time.monotonic() - started) * 1000)
    return payload
