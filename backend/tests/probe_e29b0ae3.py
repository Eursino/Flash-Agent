"""复审 r1 独立探针（不在 ``test_*.py`` 命名下，pytest 默认不收集）。

复现审查报告 ``docs/code_review_report_test004_005_r1.md`` 的关键探针，用于**独立于**
产品单测的取证：打印 ``PROBE`` 行，人工核对修复效果（不是复用被测单测的断言）。

运行方式（只读证据，不改产品代码）::

    .venv/bin/python -m pytest tests/probe_e29b0ae3.py -s -q -p no:cacheprovider | grep PROBE

凭据字面量在运行时随机拼出，避免被静态扫描误认为真实凭据。
"""

from __future__ import annotations

import json
import logging
import uuid

import pytest

from console.db.models import TestRun
from tests.test_test_cases_reports import (
    finish_run,
    make_run,
    make_runtime,
    policy_executor,
    post_case,
    runtime_executor,
    succeeded_payload,
)


class _OnlineHub:
    def is_online(self, kind: str, device_id: str) -> bool:  # noqa: ARG002
        return True


def _probe(line: str) -> None:
    print(f"PROBE {line}")


@pytest.mark.asyncio
async def test_probe_snapshot_path(seeded, client, admin_headers, tmp_path) -> None:
    """BLOCKER-1：7 个用例走真实下发路径（_collect_tests 形状）逐条结果。"""
    from console.control.plane import ControlPlane
    from shared.protocols.test_cases import PRESET_CASES

    runtime_id = make_runtime(seeded, "rt-probe-dispatch")
    run_ids = {}
    for case in PRESET_CASES:
        response = post_case(client, admin_headers, runtime_id, case["id"])
        assert response.status_code == 202, response.text
        run_ids[case["id"]] = response.json()["data"]["id"]
    plane = ControlPlane(seeded.state.session_factory, seeded.state.settings, hub=_OnlineHub())
    with seeded.state.session_factory() as db:
        specs = plane._collect_tests(db)
        db.commit()
    payloads = {spec.test_run_id: dict(spec.payload) for spec in specs}
    executor, _store = runtime_executor(tmp_path)
    passed: list[str] = []
    failed: list[str] = []
    for case_id, run_id in run_ids.items():
        result = await executor.run(payloads[run_id])
        detail = result["case"]
        _probe(
            f"snapshot_path_case: {case_id:20s} passed={str(result['passed']).lower():5s} "
            f"state={detail['run_state']}/{detail['stop_reason']} "
            f"tool_source={detail['tool_source']} "
            f"assertions={detail['assertions_passed']}/{detail['assertions_total']} "
            f"model_calls={result['model_calls']} tool_rounds={result['tool_rounds']} "
            f"recovery={result['recovery_calls']} total_ms={result['total_ms']}"
        )
        (passed if result["passed"] else failed).append(case_id)
    _probe(f"snapshot_path_summary: passed={len(passed)}/7 failed={failed}")


@pytest.mark.asyncio
async def test_probe_case_with_mcp_configured(tmp_path, monkeypatch) -> None:
    """MAJOR-2：部署配了 MCP 端点后，夹具用例仍走本地夹具（确定性）。"""
    import runtime.case_runner as case_runner
    from shared.protocols.test_cases import get_case

    def _explode(*args, **kwargs):  # noqa: ANN002, ANN003
        raise AssertionError("夹具用例不应构造 MCP 客户端")

    monkeypatch.setattr(case_runner, "McpHttpClient", _explode)
    executor, _store = policy_executor(tmp_path, mcp_url="http://mcp-stub.invalid/mcp")
    for case_id in ("single_mcp_read", "parallel_read_mcp", "tool_timeout"):
        case = get_case(case_id)
        result = await executor.run(
            {
                "level": case["level"],
                "case_id": case_id,
                "timeout_seconds": case["timeout_seconds"],
                "prompt": case["prompt"],
            }
        )
        detail = result["case"]
        _probe(
            f"case_with_mcp: {case_id:18s} passed={str(result['passed']).lower():5s} "
            f"tool_source={detail['tool_source']} state={detail['run_state']} "
            f"total_ms={result['total_ms']} tools_used={result['tools_used']}"
        )


@pytest.mark.asyncio
async def test_probe_allowlist(tmp_path) -> None:
    """MAJOR-3：白名单外的工具不下发/不执行；真实 MCP 头带最窄允许集合。"""
    from runtime.mcp_client import McpHttpClient
    from shared.protocols.test_cases import get_case

    executor, _store = policy_executor(tmp_path, allowed=["some_other_tool"])
    case = get_case("single_mcp_read")
    result = await executor.run(
        {
            "level": case["level"],
            "case_id": "single_mcp_read",
            "timeout_seconds": case["timeout_seconds"],
            "prompt": case["prompt"],
        }
    )
    detail = result["case"]
    _probe(
        f"allowlist_bypass: passed={str(result['passed']).lower()} "
        f"tools_used={result['tools_used']} blocked={detail['blocked_tools']} "
        f"errors={result['errors'][-1:]}"
    )
    header_client = McpHttpClient("http://mcp-stub.invalid/mcp", allowed_tools={"search_docs"})
    _probe(
        "mcp_headers: has_allowed_header="
        f"{'X-MCP-Allowed-Tools' in header_client._headers()} "
        f"value={header_client._headers().get('X-MCP-Allowed-Tools')}"
    )


def test_probe_export(seeded, client, admin_headers, caplog) -> None:
    """MAJOR-4 / MINOR-5 / MINOR-6 / MINOR-7：导出行为逐项取证。"""
    from console.services import test_report_service as srv

    runtime_id = make_runtime(seeded, "rt-probe-export")
    case_run = make_run(seeded, runtime_id, case_id="no_tool_qa")
    finish_run(seeded, case_run, succeeded_payload(model_calls=1, tool_rounds=0, total_ms=30))
    for _ in range(60):
        other = make_run(seeded, runtime_id)
        finish_run(seeded, other, succeeded_payload())

    filtered = client.get(
        f"/api/v1/runtimes/{runtime_id}/tests/export",
        params={"case_id": "no_tool_qa", "limit": 1},
        headers=admin_headers,
    )
    _probe(
        f"filtered_export: status={filtered.status_code} "
        f"scanned={filtered.headers.get('x-export-scanned')} "
        f"runs={[item['id'] for item in json.loads(filtered.content)['runs']] if filtered.status_code == 200 else None}"
    )

    github_pat = "ghp_" + uuid.uuid4().hex[:20]
    aws_akid = "AKIA" + uuid.uuid4().hex[:16].upper()
    hex_key = uuid.uuid4().hex
    token_run = make_run(seeded, runtime_id, case_id="no_tool_qa")
    payload = succeeded_payload(model_calls=1, tool_rounds=0, total_ms=30)
    payload.update(
        {
            "status": "failed",
            "passed": False,
            "state": "failed",
            "stop_reason": "provider_error",
            "errors": [f"上游 401: {github_pat} {aws_akid} {hex_key}"],
        }
    )
    finish_run(seeded, token_run, payload)
    token_export = client.get(
        f"/api/v1/tests/{token_run}/export", headers=admin_headers
    )
    text = token_export.content.decode("utf-8")
    _probe(
        f"uncovered_token_formats: present={{github_pat:{github_pat in text}, "
        f"aws_akid:{aws_akid in text}, hex32:{hex_key in text}}} their_scan={len(srv.scan_text(text))}"
    )

    weird_key = "sk-" + uuid.uuid4().hex[:16]
    key_run = make_run(seeded, runtime_id, case_id="no_tool_qa")
    with seeded.state.session_factory() as db:
        run = db.get(TestRun, key_run)
        request = json.loads(run.request_json or "{}")
        request["runner_policy"] = {weird_key: "pinned-value"}
        run.request_json = json.dumps(request, ensure_ascii=False)
        db.commit()
    key_export = client.get(f"/api/v1/runtimes/{runtime_id}/tests/export", headers=admin_headers)
    _probe(
        f"sensitive_key_name: status={key_export.status_code} "
        f"key_echo={weird_key in key_export.content.decode('utf-8')}"
    )

    with caplog.at_level(logging.WARNING, logger="flashagent.console.api.deps"):
        read_export = client.get(
            f"/api/v1/runtimes/{runtime_id}/tests/export", headers=admin_headers
        )
    _probe(
        f"read_only_export: status={read_export.status_code} "
        f"write_warnings={[r.getMessage() for r in caplog.records if 'read request performed write' in r.getMessage()]}"
    )
