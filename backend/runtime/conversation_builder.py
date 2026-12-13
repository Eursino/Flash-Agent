"""Unified, side-effect-free conversation request construction.

Entry points own authentication, session persistence and channel side effects. This
module owns the common request shape: effective budget, context, catalog metadata,
configuration snapshot and post-adaptation per-round observations. It never reads a
session store; callers supply already-authorized identity/runtime/session values.

``build_conversation`` is a pure equivalent-test assembly function, not a replacement
for production ``_prepare``. FA-03 wires identity, authentication, synthetic history,
attachments and replay-only executor assembly through this builder; callers still
own session persistence and channel side effects. The builder accepts synthetic
history/attachment metadata through ``test_options`` and never reads a session store.
"""
from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from runtime.context_budget import ContextBudget, estimate_tokens, fit_context, is_reset_command
from runtime.modes import resolve_policy
from runtime.types import ExecutionMode, ModelCallRequest, ModelCallResponse, RunRequest, ToolSpec
from shared.protocols.providers import coerce_token_limit

logger = logging.getLogger(__name__)


def resolve_effective_budget(explicit: int | None, configured: int | None) -> int | None:
    """Resolve defaults only for missing values; explicit zero is authoritative."""
    return configured if explicit is None else explicit


def context_budget_with_prompt(budget: ContextBudget, system_prompt: str | None) -> ContextBudget:
    """Grow system budget to fit Profile, unless fixed costs exhaust the window."""
    if not system_prompt:
        return budget
    need = estimate_tokens(system_prompt)
    if need <= budget.system_prompt_tokens:
        return budget
    fixed = need + budget.tool_schema_tokens + budget.output_reserve + budget.min_history_tokens
    if fixed >= budget.total_tokens:
        logger.warning(
            "system_prompt (%d chars ≈ %d tokens) 超出上下文窗口 %d 的剩余空间，"
            "将按默认预算截断；请精简 Profile 或提高 context_window",
            len(system_prompt), need, budget.total_tokens,
        )
        return budget
    return ContextBudget(
        total_tokens=budget.total_tokens, system_prompt_tokens=need,
        tool_schema_tokens=budget.tool_schema_tokens,
        tool_result_max_tokens=budget.tool_result_max_tokens,
        output_reserve=budget.output_reserve, media_tokens=budget.media_tokens,
        compression_ratio=budget.compression_ratio, min_history_tokens=budget.min_history_tokens,
    )


def fit_conversation_context(messages: list[dict[str, Any]], *, budget: ContextBudget,
                             system_prompt: str | None, tools: list[dict[str, Any]],
                             pinned_tool_names: list[str] | None = None):
    """Shared history/tool Schema fitting entry for production and isolated L4."""
    return fit_context(messages, budget=budget, system_prompt=system_prompt, tools=tools,
                       pinned_tool_names=pinned_tool_names or [])


def merge_session_messages(incoming: list[dict[str, Any]],
                             history: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Retain history plus only the last incoming turn; drop duplicate retry tails."""
    messages = [dict(message) for message in incoming]
    if not messages:
        return [dict(message) for message in history]
    trimmed = [dict(message) for message in history]
    last = messages[-1]
    content = str(last.get("content") or "")
    if last.get("role") == "user" and content:
        while trimmed and trimmed[-1].get("role") == "user" and str(
            trimmed[-1].get("content") or ""
        ) == content:
            trimmed.pop()
    return [*trimmed, last]


def profile_summary(system_prompt: str | None) -> dict[str, Any]:
    text = system_prompt or ""
    return {
        "version": "inline" if text else "none",
        "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest() if text else None,
        "chars": len(text),
        "tokens": estimate_tokens(text),
    }


def _test_options_summary(options: dict[str, Any]) -> dict[str, Any]:
    """Expose only counts/names from test options, never history or replay content."""
    attachments = options.get("attachments")
    replay = options.get("tool_replay")
    attachment_types = sorted({
        str(item.get("content_type") or item.get("type") or "unknown")
        for item in attachments or []
        if isinstance(item, dict)
    })
    return {
        "synthetic_history_messages": len(options.get("synthetic_history") or []),
        "attachments_count": len(attachments) if isinstance(attachments, list) else 0,
        "attachment_types": attachment_types,
        "tool_replay_tools": sorted(str(name) for name in replay) if isinstance(replay, dict) else [],
    }


def tool_catalog_summary(catalog: dict[str, Any], *, authorized: list[str] | None,
                         denied: list[str], max_visible_tools: int) -> dict[str, Any]:
    """Summarize the real pipeline: Schema fit, write policy, then ToolSelector."""
    policy_excluded = dict(catalog.get("policy_excluded") or {})
    schema_dropped = dict(catalog.get("schema_dropped") or {})
    discovered = int(catalog.get("discovered") or 0)
    builtin = int(catalog.get("builtin") or 0)
    pre_policy = int(catalog.get("pre_policy") or discovered + builtin)
    after_schema = max(0, pre_policy - len(schema_dropped))
    remaining = after_schema
    stage_details: dict[str, int] = {
        "pre_policy": pre_policy,
        "after_schema": remaining,
    }
    ordered_reasons = (
        ("after_write_policy", "write_policy"),
        ("after_duplicate", "duplicate"),
        ("after_denied", "denied"),
        ("after_authorized", "not_authorized"),
        ("after_task_scope", "not_in_task_scope"),
        ("after_read_only", "write_tool_blocked"),
    )
    counted_reasons = {"write_policy", "over_max_tools"}
    for stage_name, reason in ordered_reasons:
        counted_reasons.add(reason)
        remaining -= sum(1 for value in policy_excluded.values() if value == reason)
        stage_details[stage_name] = max(0, remaining)
    other_excluded = sum(1 for value in policy_excluded.values() if value not in counted_reasons)
    remaining -= other_excluded
    stage_details["after_other_policy"] = max(0, remaining)
    remaining -= sum(1 for value in policy_excluded.values() if value == "over_max_tools")
    stage_details["after_visible_limit"] = max(0, remaining)
    return {
        "discovered": discovered, "builtin": builtin,
        # Macro stages retain the existing list shape while matching production order.
        "stages": [pre_policy, after_schema, max(0, remaining)],
        "stage_details": stage_details,
        "visible_limit": max_visible_tools,
        "authorized_count": len(authorized) if authorized is not None else None,
        "denied_count": len(denied),
        "excluded": {**policy_excluded, **schema_dropped},
    }


def snapshot_configuration(*, config: dict[str, Any], entrypoint: str,
                           engine: str, adaptation: dict[str, Any],
                           resolved_provider: dict[str, Any] | None = None,
                           timeout_seconds: float | None = None,
                           context_window: int | None = None,
                           effective_runner: dict[str, Any] | None = None) -> dict[str, Any]:
    """Freeze non-secret effective configuration for this run only."""
    provider = dict(config.get("provider") or {})
    runner = dict(config.get("runner") or {})
    configured_runner = {
        "mode": runner.get("mode"),
        "max_model_calls": runner.get("max_model_calls"),
        "max_tool_rounds": runner.get("max_tool_rounds"),
        "max_recovery_calls": runner.get("max_recovery_calls", 0),
    }
    effective_runner_values = dict(effective_runner or configured_runner)
    provider.pop("api_key", None)
    if resolved_provider:
        provider.update(resolved_provider)
    return {
        "version_id": config.get("version_id"), "entrypoint": entrypoint,
        "engine_requested": engine, "engine_actual": engine, "fallback_reason": None,
        "provider": {"base_url": provider.get("base_url"), "model": provider.get("model"),
                     "vendor": provider.get("vendor")},
        "generation": {"max_tokens": coerce_token_limit(provider.get("max_tokens"), 1024),
                       "temperature": float(provider.get("temperature", 0.2)),
                       "timeout_seconds": timeout_seconds,
                       "context_window": context_window if context_window is not None
                       else provider.get("context_window")},
        "runner": {
            **configured_runner,
            "configured": dict(configured_runner),
            "effective": effective_runner_values,
        },
        "thinking": {"enable_thinking": provider.get("enable_thinking"),
                     "reasoning_effort": provider.get("reasoning_effort")},
        "adaptation": dict(adaptation),
    }


def config_snapshot_id(snapshot: dict[str, Any]) -> str:
    encoded = json.dumps(snapshot, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:16]


def _without_secret_keys(value: Any) -> Any:
    """Recursively drop credential fields from an already deep-copied JSON value."""
    if isinstance(value, dict):
        return {
            key: _without_secret_keys(item)
            for key, item in value.items()
            if key not in {"api_key", "api_key_ref"}
        }
    if isinstance(value, list):
        return [_without_secret_keys(item) for item in value]
    return value


@dataclass(slots=True)
class ConversationBuildInput:
    identity: dict[str, Any]
    runtime: dict[str, Any]
    session: dict[str, Any]
    user_message: dict[str, Any]
    entrypoint: str
    system_prompt: str | None = None
    tool_specs: Sequence[ToolSpec | dict[str, Any]] = field(default_factory=list)
    context_window: int | None = None
    catalog: dict[str, Any] = field(default_factory=dict)
    authorized: list[str] | None = None
    denied: list[str] = field(default_factory=list)
    max_visible_tools: int = 16
    config_snapshot: dict[str, Any] = field(default_factory=dict)
    test_options: dict[str, Any] = field(default_factory=dict)
    pinned_tool_names: list[str] = field(default_factory=list)


@dataclass(slots=True)
class BuiltConversation:
    run_request: RunRequest
    config_snapshot: dict[str, Any]
    config_snapshot_id: str
    context_summary: dict[str, Any]
    tool_catalog_summary: dict[str, Any]
    test_options: dict[str, Any] = field(default_factory=dict)


def build_run_request(
    *, messages: list[dict[str, Any]], mode: str | ExecutionMode,
    tool_specs: list[ToolSpec], max_model_calls: int | None, max_tool_rounds: int | None,
    runner_config: dict[str, Any], provider_config: dict[str, Any],
    session_key: str = "", timeout_seconds: float = 60.0,
    approved_tool_calls: list[dict[str, Any]] | None = None,
    write_authorized: bool = False, tool_risk_registry: dict[str, str] | None = None,
) -> RunRequest:
    """Build the runner request; budget defaults remain in exactly one place."""
    return RunRequest(
        messages=messages, mode=ExecutionMode(mode), tool_specs=tool_specs,
        max_model_calls=resolve_effective_budget(max_model_calls, runner_config.get("max_model_calls")),
        max_tool_rounds=resolve_effective_budget(max_tool_rounds, runner_config.get("max_tool_rounds")),
        max_recovery_calls=runner_config.get("max_recovery_calls", 0),
        temperature=float(provider_config.get("temperature", 0.2)),
        max_tokens=coerce_token_limit(provider_config.get("max_tokens"), 1024),
        session_key=session_key, timeout_seconds=timeout_seconds,
        approved_tool_calls=list(approved_tool_calls or []), write_authorized=write_authorized,
        tool_risk_registry=dict(tool_risk_registry or {}),
    )


def _normalize_tool_spec(tool: ToolSpec | dict[str, Any]) -> ToolSpec:
    """Accept native ToolSpec objects or flat/OpenAI-shaped dictionaries.

    Native objects are returned unchanged so safety metadata is never reconstructed.
    Dictionary inputs keep explicit metadata from the outer object; ``to_openai()``
    alone cannot carry metadata, so missing read/write evidence remains fail-closed.
    """
    if isinstance(tool, ToolSpec):
        return tool
    function = tool.get("function")
    source = function if isinstance(function, dict) else tool
    metadata = tool if isinstance(function, dict) else source
    read_only = bool(metadata.get("read_only", source.get("read_only", False)))
    risk_level = str(
        metadata.get("risk_level")
        or source.get("risk_level")
        or ("read_only" if read_only else "privileged")
    )
    idempotency_fields = metadata.get("idempotency_fields", source.get("idempotency_fields"))
    if idempotency_fields is not None:
        idempotency_fields = tuple(str(value) for value in idempotency_fields)
    return ToolSpec(
        name=str(source.get("name") or ""),
        description=str(source.get("description") or ""),
        parameters=source.get("parameters") or {"type": "object", "properties": {}},
        read_only=read_only,
        server=str(metadata.get("server") or source.get("server") or "local"),
        risk_level=risk_level,
        read_only_evidence=metadata.get("read_only_evidence", source.get("read_only_evidence")),
        idempotency_fields=idempotency_fields,
        dedupe=bool(metadata.get("dedupe", source.get("dedupe", True))),
    )


async def build_conversation(inp: ConversationBuildInput) -> BuiltConversation:
    """Build a pure equivalent-test conversation from validated, isolated inputs.

    Synthetic history and attachment/replay metadata are accepted through
    ``test_options``; media injection and executor assembly remain caller concerns.
    """
    session = dict(inp.session)
    synthetic_history = "synthetic_history" in inp.test_options
    raw_history = (
        inp.test_options.get("synthetic_history")
        if synthetic_history
        else session.get("history")
    )
    history = [dict(message) for message in raw_history or []]
    user = dict(inp.user_message)
    if is_reset_command(str(user.get("content") or "")):
        history = []
    else:
        content = str(user.get("content") or "")
        while history and history[-1].get("role") == "user" and str(
            history[-1].get("content") or ""
        ) == content:
            history.pop()
    messages = merge_session_messages([user], history)
    window = inp.context_window or 32768
    budget = context_budget_with_prompt(ContextBudget.for_window(window), inp.system_prompt)
    normalized_specs = [_normalize_tool_spec(tool) for tool in inp.tool_specs]
    schemas = [spec.to_openai() for spec in normalized_specs]
    fitted = fit_conversation_context(
        messages, budget=budget, system_prompt=inp.system_prompt, tools=schemas,
        pinned_tool_names=inp.pinned_tool_names,
    )
    allowed_names = {(tool.get("function") or tool).get("name") for tool in fitted.tools}
    fitted_specs = [spec for spec in normalized_specs if spec.name in allowed_names]
    run_request = build_run_request(
        messages=fitted.messages, mode=session.get("mode") or "fast_tool",
        tool_specs=fitted_specs, max_model_calls=session.get("max_model_calls"),
        max_tool_rounds=session.get("max_tool_rounds"),
        runner_config=inp.runtime.get("runner") or {}, provider_config=inp.runtime.get("provider") or {},
        session_key=str(session.get("session_key") or ""),
        timeout_seconds=float(session.get("timeout_seconds") or 60.0),
    )
    snapshot = _without_secret_keys(json.loads(json.dumps(
        inp.config_snapshot, ensure_ascii=False, sort_keys=True, default=str
    )))
    snapshot_id = hashlib.sha256(json.dumps(
        snapshot, ensure_ascii=False, sort_keys=True, default=str
    ).encode("utf-8")).hexdigest()[:16]
    options_summary = _test_options_summary(inp.test_options)
    catalog = dict(inp.catalog)
    catalog["schema_dropped"] = {
        **dict(catalog.get("schema_dropped") or {}),
        **{
            str(name): "schema_budget"
            for name in fitted.stats.get("dropped_tool_names") or []
        },
    }
    summary = {
        "entrypoint": inp.entrypoint,
        "history_source": "synthetic" if synthetic_history or "history" in session else "none",
        "message_count": len(fitted.messages), "input_message_count": len(messages),
        "trimmed_messages": int(fitted.stats.get("dropped_messages") or 0),
        "profile": profile_summary(inp.system_prompt), "context": dict(fitted.stats),
        "window": window, "test_options": options_summary,
    }
    return BuiltConversation(
        run_request=run_request, config_snapshot=snapshot, config_snapshot_id=snapshot_id,
        context_summary=summary,
        tool_catalog_summary=tool_catalog_summary(
            catalog, authorized=inp.authorized, denied=inp.denied,
            max_visible_tools=inp.max_visible_tools,
        ),
        test_options=options_summary,
    )


def _redacted_round(payload: dict[str, Any], adaptation: dict[str, Any]) -> dict[str, Any]:
    messages = payload.get("messages") or []
    tools = payload.get("tools") or []
    generation = {key: payload[key] for key in (
        "model", "max_tokens", "temperature", "reasoning_effort", "stream", "stream_options"
    ) if key in payload}
    return {
        "tool_names": [str((tool.get("function") or tool).get("name") or "") for tool in tools],
        "tool_choice": payload.get("tool_choice"),
        "roles": [str(message.get("role") or "") for message in messages],
        # Presence only: random call ids and all message content stay out of evidence.
        "tool_call_ids": ["<call_id>"] * sum(
            len(message.get("tool_calls") or []) for message in messages
        ),
        "tool_result_refs": ["<tool_call_id>"] * sum(
            1 for message in messages if message.get("role") == "tool"
        ),
        "generation": generation,
        "adaptation": {"applied": list(adaptation.get("applied") or []),
                       "unsupported": adaptation.get("unsupported") or [],
                       "conflicts": adaptation.get("conflicts") or []},
    }


class RecordingProvider:
    """Delegate transport unchanged, observing the final adapted request per round."""

    supports_streaming = True

    def __init__(self, provider: Any, *, effective_budget: dict[str, int] | None = None) -> None:
        self.provider = provider
        self.rounds: list[dict[str, Any]] = []
        self.effective_budget = dict(effective_budget or {})

    @property
    def adapter(self) -> Any:
        return self.provider.adapter

    @property
    def last_adaptation(self) -> dict[str, Any]:
        return getattr(self.provider, "last_adaptation", {})

    async def complete(self, request: ModelCallRequest, **kwargs: Any) -> ModelCallResponse:
        payload_fn = getattr(self.provider, "_payload", None)
        adaptation = getattr(self.provider, "last_adaptation", {})
        observed: dict[str, Any] | None = None
        if callable(payload_fn):
            payload = payload_fn(request)
            adaptation = getattr(self.provider, "last_adaptation", adaptation)
            observed = _redacted_round(payload, adaptation)
            observed["effective_budget"] = dict(self.effective_budget)
            self.rounds.append(observed)
        response = await self.provider.complete(request, **kwargs)
        if observed is not None:
            observed["finish_reason"] = response.finish_reason
            observed["stream_incomplete"] = response.stream_incomplete
        return response

    async def aclose(self) -> None:
        await self.provider.aclose()
