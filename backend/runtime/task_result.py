"""Business-result evaluation, independent of Runner technical termination.

Only explicit assertions can produce ``success``. Free-form replies are unknown;
keywords and non-empty text are never evidence of business completion.
"""
from __future__ import annotations

import json
from typing import Any

TASK_STATUSES = frozenset({"success", "partial", "failed", "pending_approval", "unknown"})
EVALUATION_BASES = frozenset({"assertion", "tool_evidence", "unverified"})
UNKNOWN_EFFECT_CODES = frozenset({"", "MCP_ERROR", "TOOL_EXECUTION_FAILED", "EFFECT_OUTCOME_UNKNOWN",
                                  "LOCAL_EXEC_TIMEOUT"})


def business_fields(task_status: str = "unknown", task_reason: str = "not_evaluated",
                    evaluation_basis: str = "unverified", missing_steps: list[str] | None = None) -> dict[str, Any]:
    if task_status not in TASK_STATUSES or evaluation_basis not in EVALUATION_BASES:
        raise ValueError("invalid business result enum")
    return {"task_status": task_status, "task_reason": task_reason,
            "evaluation_basis": evaluation_basis, "missing_steps": list(missing_steps or [])}


def _payloads(result: Any) -> list[tuple[str, dict[str, Any]]]:
    values: list[tuple[str, dict[str, Any]]] = []
    for item in getattr(result, "tool_results", None) or []:
        try:
            payload = json.loads(item.content)
        except (TypeError, ValueError, AttributeError):
            continue
        if isinstance(payload, dict):
            values.append((str(item.name), payload))
    return values


def _arguments(result: Any) -> dict[str, list[dict[str, Any]]]:
    found: dict[str, list[dict[str, Any]]] = {}
    for message in getattr(result, "messages", None) or []:
        for call in message.get("tool_calls") or []:
            function = call.get("function") or {}
            try:
                args = json.loads(function.get("arguments") or "{}")
            except (TypeError, ValueError):
                continue
            if isinstance(args, dict):
                found.setdefault(str(function.get("name") or ""), []).append(args)
    return found


def _latest_contract(result: Any, assertion: dict[str, Any]) -> dict[str, Any]:
    receipts = _payloads(result)
    calls = _arguments(result)
    company = next((payload for name, payload in receipts if name == "company_query_list"), None)
    contract = next((payload for name, payload in receipts if name == "purchase_contract_list"), None)
    if company is None:
        return business_fields("partial", "missing_required_result", "assertion", ["company_query_list"])
    customers = company.get("customers") if isinstance(company.get("customers"), list) else []
    scenario = str(assertion.get("scenario") or "ok")
    if not customers:
        if scenario == "missing_customer":
            return business_fields("success", "clarified_empty_result", "assertion")
        return business_fields("partial", "customer_not_found", "assertion", ["company_query_list"])
    if len(customers) != 1:
        if scenario == "ambiguous_customer":
            return business_fields("success", "clarified_empty_result", "assertion")
        return business_fields("partial", "customer_ambiguous", "assertion", ["company_query_list"])
    customer_id = str(customers[0].get("id") or "")
    if not customer_id:
        return business_fields("partial", "missing_required_result", "assertion", ["company_query_list"])
    if contract is None:
        return business_fields("partial", "missing_required_result", "assertion", ["purchase_contract_list"])
    if any(not args.get("customer_id") or str(args.get("customer_id")) != customer_id
           for args in calls.get("purchase_contract_list") or []):
        return business_fields("failed", "wrong_customer_id", "assertion", ["purchase_contract_list"])
    contracts = contract.get("contracts") if isinstance(contract.get("contracts"), list) else []
    numbers = [str(item.get("contract_no") or "") for item in contracts if isinstance(item, dict)]
    numbers = [number for number in numbers if number]
    if not numbers:
        if scenario == "no_contract":
            return business_fields("success", "clarified_empty_result", "assertion")
        return business_fields("failed", "missing_required_result", "assertion", ["purchase_contract_list"])
    answer = str(getattr(result, "final_content", None) or "")
    if not any(number in answer for number in numbers):
        return business_fields("failed", "answer_mismatch", "assertion")
    return business_fields("success", "required_evidence_matched", "assertion")


def inspect_execution_records(state_dir: str | Any) -> dict[str, Any]:
    """Read effect/approval records without changing or replaying any write."""
    from pathlib import Path
    root = Path(state_dir) if state_dir else None
    result: dict[str, Any] = {"effect_records_checked": False, "approval_records_checked": False,
                              "pending_approvals": 0, "unknown_effects": 0, "succeeded_effects": 0}
    if root is None:
        return result
    try:
        payload = json.loads((root / "effects.json").read_text(encoding="utf-8"))
        entries = (payload.get("entries") or {}).values()
        result["effect_records_checked"] = True
        result["unknown_effects"] = sum(item.get("status") == "unknown" for item in entries)
        result["succeeded_effects"] = sum(item.get("status") == "succeeded" for item in entries)
    except (OSError, ValueError, AttributeError):
        pass
    approval_paths = sorted((root / "channels").glob("*/wecom_approvals.json"))
    for path in approval_paths:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            items = (payload.get("items") or {}).values()
            result["pending_approvals"] += sum(item.get("status") == "pending" for item in items)
            result["approval_records_checked"] = True
        except (OSError, ValueError, AttributeError):
            continue
    return result


def evaluate_task(result: Any, *, assertion: dict[str, Any] | None = None,
                  technical_passed: bool | None = None) -> dict[str, Any]:
    """Return only business fields; callers combine them with their own verdict."""
    if getattr(result, "approval_required", False):
        return business_fields("pending_approval", "approval_pending", "tool_evidence")
    failed_receipts = [item for item in getattr(result, "tool_results", None) or [] if item.is_error]
    uncertain = any(str(getattr(item, "error_code", "") or "") in UNKNOWN_EFFECT_CODES
                    for item in failed_receipts)
    state = str(getattr(getattr(result, "state", None), "value", "") or "")
    stop = str(getattr(getattr(result, "stop_reason", None), "value", "") or "")
    if uncertain and not assertion and (state in {"cancelled", "timeout", "incomplete"} or stop in {
        "cancelled", "timeout", "provider_error", "stream_incomplete", "output_truncated"
    }):
        return business_fields("unknown", "effect_outcome_unknown", "tool_evidence")
    if failed_receipts:
        if assertion:
            failed_names = {str(item.name) for item in failed_receipts}
            missing = [name for name in ("company_query_list", "purchase_contract_list")
                       if name in failed_names]
            return business_fields("failed", "tool_execution_failed", "assertion", missing)
        return business_fields("failed", "tool_execution_failed", "tool_evidence")
    if state == "cancelled" or stop == "cancelled":
        return business_fields("unknown", "execution_outcome_unknown", "tool_evidence")
    if assertion and str(assertion.get("id") or "") == "erp.latest_contract.v1" and assertion.get("scenario") in {
        "missing_customer", "ambiguous_customer", "no_contract"
    }:
        return _latest_contract(result, assertion)
    if state in {"cancelled", "timeout", "incomplete"} or stop in {
        "cancelled", "timeout", "provider_error", "stream_incomplete", "output_truncated"
    }:
        if uncertain:
            return business_fields("unknown", "effect_outcome_unknown", "tool_evidence")
        return business_fields("failed", "execution_incomplete", "tool_evidence")
    if technical_passed is False:
        return business_fields("failed", "technical_check_failed", "tool_evidence")
    if not assertion:
        return business_fields("unknown", "no_business_assertion", "unverified")
    assertion_id = str(assertion.get("id") or assertion.get("name") or "")
    if assertion_id == "erp.latest_contract.v1":
        return _latest_contract(result, assertion)
    return business_fields("unknown", "unsupported_assertion", "unverified")
