"""FA-05 T06/T07/T08: business evidence is independent of technical completion."""
from __future__ import annotations

import json
from typing import Any

import pytest

from runtime.config_store import RuntimeStateStore
from runtime.test_executor import RuntimeTestExecutor
from runtime.types import RunResult, ToolResult
from tests.baseline_v14.conftest import clean_harness, config, erp_specs, harness, run_direct, run_l4
from tests.baseline_v14.http_doubles import InProcessServer, make_erp_app

ASSERTION = {"id": "erp.latest_contract.v1"}


async def _l4(harness, tmp_path, *, mode="complex", mcp_url=None, assertion=ASSERTION):
    store = RuntimeStateStore(tmp_path / "runtime")
    store.apply_config(version_id="fa05", version_no=1, sha256="fa05",
                       change_class="component_restart", body=config(harness, mode))
    request: dict[str, Any] = {
        "level": "l4", "mode": mode, "prompt": "请查松岚贸易最近一份合同编号",
        "timeout_seconds": 20, "test_session_id": "fa05", "tools": erp_specs(),
    }
    if assertion is not None:
        request["business_assertion"] = assertion
    result = await RuntimeTestExecutor(store, mcp_url=mcp_url or harness.erp.url + "/mcp").run(request)
    import os
    if os.environ.get("FA05_RECORD_EVIDENCE") == "1":
        from pathlib import Path
        from tests.baseline_v14.conftest import normalize
        suffix = "unbound" if assertion is None else "assertion"
        target = Path("docs/evidence/v14_fa05_task_status") / f"t_{mode}_{suffix}.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(normalize({"result": result, "contract_no": harness.contract_no,
                                                "erp_calls": harness.erp_app.state.calls}),
                                     ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return result


@pytest.mark.asyncio
async def test_t06_fast_tool_missing_contract_is_partial(clean_harness, tmp_path):
    result = await _l4(clean_harness, tmp_path, mode="fast_tool")
    expected = {
        "state": "completed", "stop_reason": "completed", "model_finish_reason": "stop",
        "technical_passed": True, "task_status": "partial",
        "task_reason": "missing_required_result", "evaluation_basis": "assertion",
        "missing_steps": ["purchase_contract_list"], "passed": False,
    }
    for key, value in expected.items():
        assert result[key] == value, key


@pytest.mark.asyncio
async def test_t07_correct_evidence_is_success(clean_harness, tmp_path):
    result = await _l4(clean_harness, tmp_path)
    assert result["task_status"] == "success"
    assert result["task_reason"] == "required_evidence_matched"
    assert result["evaluation_basis"] == "assertion"
    assert result["missing_steps"] == []
    assert result["technical_passed"] is True
    assert result["passed"] is True
    assert clean_harness.contract_no in result["summary"]


@pytest.mark.asyncio
async def test_t07_wrong_id_tool_error_is_failed(clean_harness, tmp_path):
    erp = InProcessServer(make_erp_app(variant="wrong_id")).start()
    try:
        result = await _l4(clean_harness, tmp_path, mcp_url=erp.url + "/mcp")
    finally:
        erp.stop()
    assert result["task_status"] == "failed"
    assert result["task_reason"] == "tool_execution_failed"
    assert result["missing_steps"] == ["company_query_list"]
    assert result["passed"] is False


@pytest.mark.asyncio
async def test_t07_answer_mismatch_is_failed(clean_harness, tmp_path, monkeypatch):
    # The provider still answers with the customer ID despite a successful receipt.
    original = clean_harness.provider_app.state.responses
    result = await _l4(clean_harness, tmp_path)
    assert result["task_status"] == "success"
    assert original
    # Evaluate the same real evidence with a wrong final answer (unit boundary).
    from runtime.task_result import evaluate_task
    fake = RunResult(state=result_state(result), stop_reason=result_stop(result),
                     final_content="PO-00000000", messages=[], mode=result_mode(result),
                     trace=None, budget=None, tools_used=["company_query_list", "purchase_contract_list"],
                     tool_results=[ToolResult(call_id="0", name="company_query_list",
                                              content=json.dumps({"customers": [{"id": "C42"}]})),
                                   ToolResult(call_id="1", name="purchase_contract_list",
                                              content=json.dumps({"contracts": [{"contract_no": "PO-12345678"}]}))])
    business = evaluate_task(fake, assertion=ASSERTION, technical_passed=True)
    assert business["task_status"] == "failed"
    assert business["task_reason"] == "answer_mismatch"


def result_state(result):
    from runtime.types import TerminationState
    return TerminationState(result["state"])


def result_stop(result):
    from runtime.types import StopReason
    return StopReason(result["stop_reason"])


def result_mode(result):
    from runtime.types import ExecutionMode
    return ExecutionMode(result.get("mode") or "complex")


def test_t07_successful_receipts_with_wrong_customer_argument_are_failed():
    from runtime.task_result import evaluate_task
    from runtime.types import BudgetSnapshot, ExecutionMode, StopReason, TerminationState, TraceMetrics

    result = RunResult(
        state=TerminationState.COMPLETED, stop_reason=StopReason.COMPLETED,
        final_content="PO-12345678", mode=ExecutionMode.COMPLEX,
        trace=TraceMetrics(), budget=BudgetSnapshot(),
        messages=[{"role": "assistant", "tool_calls": [{"function": {
            "name": "purchase_contract_list",
            "arguments": json.dumps({"customer_id": "C43"}),
        }}]}],
        tool_results=[
            ToolResult(call_id="0", name="company_query_list",
                       content=json.dumps({"customers": [{"id": "C42"}]})),
            ToolResult(call_id="1", name="purchase_contract_list",
                       content=json.dumps({"contracts": [{"contract_no": "PO-12345678"}]})),
        ],
    )

    business = evaluate_task(result, assertion=ASSERTION, technical_passed=True)

    assert business["task_status"] == "failed"
    assert business["task_reason"] == "wrong_customer_id"
    assert business["missing_steps"] == ["purchase_contract_list"]


def test_t07_tool_failure_is_failed():
    from runtime.task_result import evaluate_task
    from runtime.types import BudgetSnapshot, ExecutionMode, StopReason, TerminationState, TraceMetrics
    result = RunResult(state=TerminationState.COMPLETED, stop_reason=StopReason.COMPLETED,
                       final_content="done", messages=[], mode=ExecutionMode.COMPLEX,
                       trace=TraceMetrics(), budget=BudgetSnapshot(),
                       tool_results=[ToolResult(call_id="1", name="purchase_contract_list",
                                                content="timeout", is_error=True, error_code="MCP_ERROR")])
    business = evaluate_task(result, assertion=ASSERTION, technical_passed=True)
    assert business["task_status"] == "failed"
    assert business["task_reason"] == "tool_execution_failed"


@pytest.mark.asyncio
async def test_direct_api_uses_same_assertion_mapping(clean_harness, tmp_path):
    result = await run_direct(clean_harness, tmp_path, business_assertion=ASSERTION, mode="complex",
                              tools=erp_specs())
    assert result["task_status"] == "success"
    assert result["evaluation_basis"] == "assertion"
    assert clean_harness.contract_no in result["final_content"]


@pytest.mark.asyncio
async def test_t08_open_question_is_unknown(clean_harness, tmp_path):
    result = await run_direct(clean_harness, tmp_path, messages=[{"role": "user", "content": "你好"}])
    assert result["state"] == "completed"
    assert result["task_status"] == "unknown"
    assert result["task_reason"] == "no_business_assertion"
    assert result["evaluation_basis"] == "unverified"


@pytest.mark.asyncio
async def test_t08_unbound_l4_keeps_technical_verdict(clean_harness, tmp_path):
    result = await _l4(clean_harness, tmp_path, mode="fast_tool", assertion=None)
    assert result["technical_passed"] is True
    assert result["passed"] is True
    assert result["task_status"] == "unknown"
    assert result["evaluation_basis"] == "unverified"


@pytest.mark.asyncio
async def test_t08_approval_is_pending_not_success():
    from runtime.task_result import evaluate_task
    from runtime.types import BudgetSnapshot, ExecutionMode, StopReason, TerminationState, TraceMetrics
    result = RunResult(state=TerminationState.INCOMPLETE, stop_reason=StopReason.APPROVAL_REQUIRED,
                       final_content="waiting", messages=[], mode=ExecutionMode.COMPLEX,
                       trace=TraceMetrics(), budget=BudgetSnapshot(),
                       pending_tool_calls=[{"name": "write", "arguments": {}}])
    business = evaluate_task(result, assertion=ASSERTION, technical_passed=False)
    assert business["task_status"] == "pending_approval"
    assert business["task_reason"] == "approval_pending"


@pytest.mark.asyncio
async def test_positive_preset_business_failure_has_explicit_failure_reason():
    from runtime.case_runner import run_preset_case
    from shared.protocols.test_cases import get_case

    case = json.loads(json.dumps(get_case("no_tool_qa")))
    case["business_assertion"] = ASSERTION
    result = await run_preset_case(case, request={}, store=None)

    assert result["passed"] is False
    assert result["task_status"] == "partial"
    assert result["task_reason"] == "missing_required_result"
    assert result["case"]["assertions_total"] == 4
    assert result["case"]["assertions_passed"] == 3
    assert "3/4 断言" in result["summary"]
    assert any("business_assertion='partial'" in error and "success" in error
               for error in result["errors"])
    assert all(error.strip() != "用例断言失败: " for error in result["errors"])


@pytest.mark.asyncio
async def test_t08_expected_timeout_keeps_negative_verdict(tmp_path):
    from runtime.case_runner import run_preset_case
    from shared.protocols.test_cases import get_case
    result = await run_preset_case(get_case("tool_timeout"), request={}, store=None)
    assert result["passed"] is True
    assert result["technical_passed"] is False
    assert result["state"] == "timeout"
    assert result["task_status"] == "failed"
    assert result["task_status"] != "success"


@pytest.mark.asyncio
@pytest.mark.parametrize("variant,scenario", [
    ("ambiguous", "ambiguous_customer"), ("no_contract", "no_contract"),
])
async def test_empty_scenarios_allow_honest_clarification(clean_harness, tmp_path, variant, scenario):
    erp = InProcessServer(make_erp_app(variant=variant)).start()
    try:
        result = await _l4(clean_harness, tmp_path, mcp_url=erp.url + "/mcp",
                           assertion={"id": "erp.latest_contract.v1", "scenario": scenario})
    finally:
        erp.stop()
    assert result["task_status"] == "success"
    assert result["task_reason"] == "clarified_empty_result"


def test_cancelled_execution_is_unknown_not_rolled_back():
    from runtime.task_result import evaluate_task
    from runtime.types import BudgetSnapshot, ExecutionMode, StopReason, TerminationState, TraceMetrics
    result = RunResult(state=TerminationState.CANCELLED, stop_reason=StopReason.CANCELLED,
                       final_content=None, messages=[], mode=ExecutionMode.COMPLEX,
                       trace=TraceMetrics(), budget=BudgetSnapshot(), tools_used=["write"])
    business = evaluate_task(result, technical_passed=False)
    assert business["task_status"] == "unknown"
    assert business["task_reason"] == "execution_outcome_unknown"


def test_uncertain_effect_reads_records_without_retry(tmp_path):
    from runtime.task_result import inspect_execution_records
    (tmp_path / "effects.json").write_text(json.dumps({"entries": {"a": {"status": "unknown"}}}))
    channel = tmp_path / "channels" / "wecom-main"
    channel.mkdir(parents=True)
    (channel / "wecom_approvals.json").write_text(json.dumps({"items": {"b": {"status": "pending"}}}))
    records = inspect_execution_records(tmp_path)
    assert records == {"effect_records_checked": True, "approval_records_checked": True,
                       "pending_approvals": 1, "unknown_effects": 1, "succeeded_effects": 0}


def test_missing_customer_and_no_contract_scenarios():
    from runtime.task_result import evaluate_task
    from runtime.types import BudgetSnapshot, ExecutionMode, StopReason, TerminationState, TraceMetrics
    for scenario, receipts in [
        ("missing_customer", [ToolResult(call_id="0", name="company_query_list",
                                         content=json.dumps({"customers": []}))]),
        ("no_contract", [ToolResult(call_id="0", name="company_query_list",
                                    content=json.dumps({"customers": [{"id": "C42"}]})),
                         ToolResult(call_id="1", name="purchase_contract_list",
                                    content=json.dumps({"contracts": []}))]),
    ]:
        result = RunResult(state=TerminationState.COMPLETED, stop_reason=StopReason.COMPLETED,
                           final_content="未找到可返回的记录", messages=[], mode=ExecutionMode.COMPLEX,
                           trace=TraceMetrics(), budget=BudgetSnapshot(), tool_results=receipts)
        business = evaluate_task(result, assertion={"id": "erp.latest_contract.v1", "scenario": scenario},
                                 technical_passed=True)
        assert business["task_status"] == "success"
        assert business["task_reason"] == "clarified_empty_result"
