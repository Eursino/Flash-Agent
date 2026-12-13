"""FA-01/T01: v1.3.5 behavior, including known defects. Do not 'fix' these assertions."""
from __future__ import annotations

import pytest

from tests.baseline_v14.conftest import PROFILE_MARKER, run_channel, run_direct, run_l4, write_snapshot

QUESTION = "请查松岚贸易最近一份合同编号"


def counts(harness) -> tuple[int, int]:
    return len(harness.requests), len(harness.erp_app.state.calls)


@pytest.mark.asyncio
async def test_l4_complex_without_tools_passes_without_business_tools(clean_harness, tmp_path):
    h = clean_harness
    result = await run_l4(h, tmp_path, with_tools=False)
    assert result["passed"] is True
    assert result["summary"] == "缺少查询工具"
    assert counts(h) == (1, 0)
    assert [len(r.get("tools") or []) for r in h.requests] == [0]
    assert not any(PROFILE_MARKER in str(r.get("messages")) for r in h.requests)
    assert not any("reasoning_effort" in r for r in h.requests)
    write_snapshot("l4_complex_without_tools", h, budget=(6, 4), result=result)


@pytest.mark.asyncio
async def test_l4_complex_explicit_tools_completes_two_dependent_steps(clean_harness, tmp_path):
    h = clean_harness
    result = await run_l4(h, tmp_path)
    assert result["passed"] is True
    assert result["summary"] == h.contract_no
    assert counts(h) == (3, 2)
    assert [len(r.get("tools") or []) for r in h.requests] == [2, 2, 2]
    assert h.erp_app.state.calls == [
        {"name": "company_query_list", "arguments": {"customer_name": "松岚贸易"}},
        {"name": "purchase_contract_list", "arguments": {"customer_id": "C42"}},
    ]
    assert "C42" in h.requests[1]["messages"][-1]["content"]
    assert h.contract_no in h.requests[2]["messages"][-1]["content"]
    assert not any(PROFILE_MARKER in str(r.get("messages")) for r in h.requests)
    assert not any("reasoning_effort" in r for r in h.requests)
    write_snapshot("l4_complex_explicit_tools", h, budget=(6, 4), result=result)


@pytest.mark.asyncio
async def test_wecom_fast_tool_stops_after_customer_id(clean_harness, tmp_path):
    h = clean_harness
    result = await run_channel(h, tmp_path, mode="fast_tool")
    assert result["run_status"] == "completed"
    assert result["reply"] == "当前仅有客户 ID：C42"
    assert counts(h) == (2, 1)
    assert [len(r.get("tools") or []) for r in h.requests] == [2, 0]
    assert h.requests[1].get("tool_choice") == "none"
    assert "C42" in h.requests[1]["messages"][-1]["content"]
    assert PROFILE_MARKER in str(h.requests[0]["messages"])
    assert h.requests[0].get("reasoning_effort") == "medium"
    write_snapshot("wecom_fast_tool_partial", h, budget=(2, 1), result=result)


@pytest.mark.asyncio
async def test_wecom_complex_completes_two_dependent_steps(clean_harness, tmp_path):
    h = clean_harness
    result = await run_channel(h, tmp_path, mode="complex")
    assert result["run_status"] == "completed"
    assert result["reply"] == h.contract_no
    assert counts(h) == (3, 2)
    assert [len(r.get("tools") or []) for r in h.requests] == [2, 2, 2]
    assert PROFILE_MARKER in str(h.requests[0]["messages"])
    assert all(r.get("reasoning_effort") == "medium" for r in h.requests)
    # FA-11 will flip this discovery count.
    assert h.erp_app.state.rpc_methods.count("initialize") == 2
    assert h.erp_app.state.rpc_methods.count("tools/list") == 2
    write_snapshot("wecom_complex_complete", h, budget=(6, 4), result=result)


@pytest.mark.asyncio
async def test_direct_api_messages_only_defaults_to_fast_tool_without_tools(clean_harness, tmp_path):
    h = clean_harness
    result = await run_direct(h, tmp_path)
    assert result["mode"] == "fast_tool"
    assert result["final_content"] == "缺少查询工具"
    assert counts(h) == (1, 0)
    assert [len(r.get("tools") or []) for r in h.requests] == [0]
    write_snapshot("direct_api_messages_only", h, budget=(2, 1), result=result)
