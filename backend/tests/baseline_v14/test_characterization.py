"""FA-04/09/11 characterization: FA-04 assertions now require safe termination."""
from __future__ import annotations

import pytest

from runtime.tool_selector import ToolSelector
from runtime.types import ToolSpec
from tests.baseline_v14.conftest import normalize, result_view, run_direct, write_snapshot
from tests.baseline_v14.scripts.scan_fa01_evidence import scan_evidence
from tests.baseline_v14.http_doubles import make_erp_app


@pytest.mark.asyncio
async def test_zero_round_override_is_honored(clean_harness, tmp_path):
    # FA-04: explicit 0 must mean zero, not configured complex 6/4.
    h = clean_harness
    result = await run_direct(h, tmp_path, mode="complex", tools=[
        {"name": "company_query_list", "read_only": True, "parameters": {"type": "object"}},
        {"name": "purchase_contract_list", "read_only": True, "parameters": {"type": "object"}},
    ], max_tool_rounds=0)
    assert result["budget"]["tool_rounds_limit"] == 0
    assert len(h.requests) == 1 and len(h.erp_app.state.calls) == 0
    assert not h.requests[0].get("tools")
    assert h.requests[0]["tool_choice"] == "none"
    assert result["state"] == "completed"
    write_snapshot("zero_budget_honored", h, budget=(6, 0), result=result)


@pytest.mark.asyncio
@pytest.mark.parametrize("override,stop_reason,finish_reason", [
    ("length", "output_truncated", "length"),
    ("eof", "stream_incomplete", None),
])
async def test_nonempty_truncated_or_unterminated_stream_is_incomplete(
    clean_harness, tmp_path, override, stop_reason, finish_reason
):
    # FA-04: length and EOF-without-finish must not become completed.
    h = clean_harness
    h.provider_app.state.stream_override = override
    result = await run_direct(h, tmp_path, mode="direct")
    assert result["final_content"].strip()
    assert result["state"] == "incomplete"
    assert result["succeeded"] is False
    assert result["stop_reason"] == stop_reason
    assert result["model_finish_reason"] == finish_reason
    assert result["trace"]["model_calls"] == 1
    write_snapshot(f"stream_{override}_incomplete", h, budget=(1, 0), result=result)


def test_alphabetical_truncation_excludes_both_erp_targets():
    # FA-09 will flip: business-relevant tools must not lose to alphabetical position.
    filler = [ToolSpec(name=f"aaa_{i:03d}", description="", parameters={}, read_only=True)
              for i in range(65)]
    erp = [ToolSpec(name=name, description="", parameters={}, read_only=True)
           for name in ("company_query_list", "purchase_contract_list")]
    selection = ToolSelector(max_tools=16).explain([*filler, *erp])
    assert len(selection.specs) == 16
    assert selection.excluded["company_query_list"] == "over_max_tools"
    assert selection.excluded["purchase_contract_list"] == "over_max_tools"


@pytest.mark.parametrize("seed", [7, 11, None])
def test_dynamic_contract_number_is_seeded_or_random(seed):
    if seed is None:
        numbers = [make_erp_app().state.contract_no for _ in range(20)]
        assert all(number.startswith("PO-") for number in numbers)
        assert all(len(number) == 11 and number[3:].isdigit() for number in numbers)
        assert len(set(numbers)) > 1
    else:
        a = make_erp_app(seed=seed)
        b = make_erp_app(seed=seed)
        assert a.state.contract_no.startswith("PO-")
        assert len(a.state.contract_no) == 11
        assert a.state.contract_no == b.state.contract_no
        assert a.state.contract_no != make_erp_app(seed=seed + 1).state.contract_no


@pytest.mark.asyncio
async def test_snapshot_reasoning_bytes_tracks_actual_chunks(clean_harness, tmp_path, monkeypatch):
    import json

    h = clean_harness
    h.provider_app.state.reasoning_override = True
    result = await run_direct(h, tmp_path)
    assert result["state"] == "completed"
    assert h.provider_app.state.responses[0]["reasoning_bytes"] == 0
    monkeypatch.setenv("FA01_RECORD_EVIDENCE", "1")
    monkeypatch.chdir(tmp_path)
    write_snapshot("no_reasoning_probe", h, budget=(2, 1), result=result)
    snapshot = json.loads((tmp_path / "docs/evidence/v14_fa01_baseline/no_reasoning_probe.json").read_text())
    assert snapshot["rounds"][0]["reasoning_bytes"] == 0


def test_answer_matches_receipt_uses_real_values_before_redaction(clean_harness):
    h = clean_harness
    h.requests.append({"messages": [{"role": "tool", "content":
                                   '{"contracts": [{"contract_no": "PO-12345678"}]}'}]})
    matched = result_view(h, {"summary": "PO-12345678"}, (6, 4))
    wrong = result_view(h, {"summary": "PO-99999999"}, (6, 4))
    assert matched["answer_matches_receipt"] is True
    assert wrong["answer_matches_receipt"] is False
    assert normalize(matched)["answer_matches_receipt"] is True
    assert matched["final_content"] is None


def test_secret_scan_is_readonly_and_includes_its_report(tmp_path):
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    env = tmp_path / "pg.env"
    env.write_text("PG_DATABASE=database\nPG_USER=user\nPG_SSLMODE=require\n"
                   "PG_OWNER_PASSWORD=synthetic-owner-value\nPG_APP_PASSWORD=synthetic-app-value\n"
                   "PG_BACKUP_PASSWORD=synthetic-backup-value\n")
    report_path = evidence / "secret_scan.json"
    report_path.write_text('{"previous": true}\n')
    clean = evidence / "case.json"
    clean.write_text('{"safe": true}\n')
    before = {path.name: path.read_bytes() for path in evidence.iterdir()}
    report = scan_evidence(evidence, env)
    assert report["files_scanned"] == 2 and report["secret_values_checked"] == 3
    assert report["result"] == "PASS"
    assert {path.name: path.read_bytes() for path in evidence.iterdir()} == before
    leaked = evidence / "leak.json"
    leaked.write_text("synthetic-owner-value\n")
    before = {path.name: path.read_bytes() for path in evidence.iterdir()}
    failed = scan_evidence(evidence, env)
    assert failed["result"] == "FAIL" and failed["match_count"] == 1
    assert {path.name: path.read_bytes() for path in evidence.iterdir()} == before
    report_path.write_text("synthetic-app-value\n")
    assert any(m["file"] == "secret_scan.json" for m in scan_evidence(evidence, env)["matches"])


def test_result_view_covers_l4_and_channel_shapes(clean_harness):
    h = clean_harness
    h.requests.extend([{}, {}, {}])
    h.erp_app.state.calls.extend([{}, {}])
    l4 = result_view(h, {"passed": True, "model_calls": 3, "tool_rounds": 2}, (6, 4))
    assert (l4["model_calls"], l4["tool_rounds"]) == (3, 2)
    assert l4["budget"] == {"model_calls": 6, "tool_rounds": 4}
    channel = result_view(h, {"run_status": "completed", "succeeded": True}, (6, 4))
    assert (channel["model_calls"], channel["tool_rounds"]) == (3, 2)
    direct = result_view(h, {"trace": {"model_calls": 1, "tool_rounds": 0},
                             "budget": {"tool_rounds_limit": 0}}, (1, 0))
    assert (direct["model_calls"], direct["tool_rounds"]) == (1, 0)
    assert direct["budget"] == {"tool_rounds_limit": 0}


@pytest.mark.asyncio
@pytest.mark.parametrize("variant,arguments,error_code", [
    ("wrong_id", {"customer_name": "松岚贸易"}, "WRONG_ID"),
    ("no_contract", {"customer_id": "C42"}, None),
    ("ambiguous", {"customer_name": "松岚贸易"}, None),
])
async def test_fixture_variants_are_independent_read_only_fixtures(variant, arguments, error_code):
    import httpx
    app = make_erp_app(variant=variant)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://erp") as client:
        listed = await client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert len(listed.json()["result"]["tools"]) == 2
        name = "purchase_contract_list" if "customer_id" in arguments else "company_query_list"
        response = await client.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                                  "params": {"name": name, "arguments": arguments}})
        result = response.json()["result"]
        assert result["structuredContent"].get("error_code") == error_code
        assert app.state.calls == [{"name": name, "arguments": arguments}]
