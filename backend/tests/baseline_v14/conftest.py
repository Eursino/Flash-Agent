from __future__ import annotations

import json
import os
import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.baseline_v14.http_doubles import (
    CUSTOMER_ID,
    PROFILE_MARKER,
    InProcessServer,
    make_erp_app,
    make_provider_app,
)


@dataclass
class Harness:
    provider: InProcessServer
    erp: InProcessServer
    provider_app: Any
    erp_app: Any

    @property
    def requests(self) -> list[dict[str, Any]]:
        return self.provider_app.state.requests

    @property
    def contract_no(self) -> str:
        return self.erp_app.state.contract_no

    def reset(self) -> None:
        self.provider_app.state.requests = []
        self.provider_app.state.responses = []
        self.erp_app.state.calls = []
        self.erp_app.state.rpc_methods = []
        self.provider_app.state.stream_override = None
        self.provider_app.state.reasoning_override = False


@pytest.fixture(scope="session")
def harness() -> Harness:
    provider = InProcessServer(make_provider_app()).start()
    erp = InProcessServer(make_erp_app()).start()
    try:
        yield Harness(provider, erp, provider.server.config.app, erp.server.config.app)
    finally:
        provider.stop()
        erp.stop()


@pytest.fixture
def clean_harness(harness: Harness, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Harness:
    harness.reset()
    monkeypatch.setenv("FA_RUNTIME_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("FA_MCP_URL", harness.erp.url + "/mcp")
    monkeypatch.delenv("FA_MOCK_MCP_URL", raising=False)
    monkeypatch.delenv("FA_ALLOW_WRITE_TOOLS", raising=False)
    monkeypatch.setenv("FA_LOCAL_EXEC_ENABLED", "0")
    monkeypatch.setenv("FA_ALLOW_INSECURE_INTERNAL", "1")
    return harness


def config(harness: Harness, mode: str = "complex") -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "runner": {"engine": "flash", "mode": mode, "max_model_calls": 6,
                   "max_tool_rounds": 4, "max_recovery_calls": 0, "max_visible_tools": 16},
        "provider": {"base_url": harness.provider.url + "/v1", "model": "fa01-model",
                     "vendor": "strata", "reasoning_effort": "medium",
                     "enable_thinking": True},
        "tools": {"allowed": ["company_query_list", "purchase_contract_list"],
                  "local_exec": {"enabled": False}, "http_request": {"enabled": False}},
        "profile": {"documents": [{"kind": "SOUL", "path": "SOUL.md", "version": 1,
                                    "body": PROFILE_MARKER,
                                    "sha256": hashlib.sha256(PROFILE_MARKER.encode()).hexdigest()}]},
        "channels": [],
    }


def erp_specs() -> list[dict[str, Any]]:
    return [
        {"name": "company_query_list", "description": "按客户名查客户 ID", "read_only": True,
         "parameters": {"type": "object", "properties": {"customer_name": {"type": "string"}},
                        "required": ["customer_name"]}},
        {"name": "purchase_contract_list", "description": "按客户 ID 查合同", "read_only": True,
         "parameters": {"type": "object", "properties": {"customer_id": {"type": "string"}},
                        "required": ["customer_id"]}},
    ]


def normalize(value: Any) -> Any:
    text = json.dumps(value, ensure_ascii=False, default=str)
    import re
    return json.loads(re.sub(r"PO-\d{8}", "PO-<DYNAMIC>", text))


def receipt_contract_numbers(harness: Harness, result: dict[str, Any]) -> set[str]:
    contents = [m.get("content") for body in harness.requests for m in body.get("messages") or []
                if m.get("role") == "tool"]
    contents.extend(r.get("content") for r in result.get("tool_results") or [])
    numbers: set[str] = set()
    for content in contents:
        if not isinstance(content, str):
            continue
        try:
            payload = json.loads(content)
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        for contract in payload.get("contracts") or []:
            if contract.get("contract_no"):
                numbers.add(str(contract["contract_no"]))
    return numbers


def result_view(harness: Harness, result: Any, budget: tuple[int, int]) -> dict[str, Any]:
    if not isinstance(result, dict):
        result = result.as_dict() if hasattr(result, "as_dict") else {"value": str(result)}
    trace = result.get("trace") or {}
    answer = result.get("final_content", result.get("reply", result.get("summary")))
    receipts = receipt_contract_numbers(harness, result)
    return {
        "answer_matches_receipt": bool(receipts) and str(answer or "") in receipts,
        "succeeded": result.get("succeeded"), "state": result.get("state"),
        "final_content": result.get("final_content", result.get("reply")),
        "mode": result.get("mode"), "run_status": result.get("run_status"),
        "passed": result.get("passed"),
        "budget": result.get("budget") or (
            {"model_calls": budget[0], "tool_rounds": budget[1]} if "passed" in result else None),
        "model_calls": trace.get("model_calls", result.get(
            "model_calls", len(harness.requests))),
        "tool_rounds": trace.get("tool_rounds", result.get(
            "tool_rounds", len(harness.erp_app.state.calls))),
        "stop_reason": result.get("stop_reason"),
        "tool_results": [{"name": r.get("name"), "content": r.get("content"),
                          "is_error": r.get("is_error")} for r in result.get("tool_results") or []],
    }


def write_snapshot(case: str, harness: Harness, *, budget: tuple[int, int], result: Any) -> None:
    """Write only when FA01_RECORD_EVIDENCE=1; normal pytest runs are read-only.

    Random PO numbers and ports are normalized. No request/response headers or credentials
    are ever copied into evidence.
    """
    if os.environ.get("FA01_RECORD_EVIDENCE") != "1":
        return
    rounds = []
    for index, body in enumerate(harness.requests):
        messages = body.get("messages") or []
        response = harness.provider_app.state.responses[index]
        rounds.append({
            "round": index + 1,
            "tools_count": len(body.get("tools") or []),
            "tool_choice": body.get("tool_choice"),
            "roles": [m.get("role") for m in messages],
            "tool_calls": response["tool_calls"],
            "tool_call_arguments": response["tool_call_arguments"],
            "tool_messages": [{"name": m.get("name"), "content": m.get("content")}
                              for m in messages if m.get("role") == "tool"],
            "finish_reason": response["finish_reason"],
            "reasoning_bytes": response.get("reasoning_bytes", 0),
            "effective_budget": {"model_calls": budget[0], "tool_rounds": budget[1]},
            "profile_marker_present": PROFILE_MARKER in json.dumps(messages, ensure_ascii=False),
            "vendor_reasoning_patch_present": "reasoning_effort" in body,
            "reasoning_effort_present": body.get("reasoning_effort") == "medium",
        })
    view = result_view(harness, result, budget)
    document = {"case": case, "baseline": "f0f220a", "rounds": rounds,
                "mcp_methods": harness.erp_app.state.rpc_methods,
                "erp_calls": harness.erp_app.state.calls, "result": view}
    target = Path("docs/evidence/v14_fa01_baseline") / f"{case}.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(normalize(document), ensure_ascii=False, indent=2) + "\n",
                      encoding="utf-8")


async def run_l4(harness: Harness, tmp_path: Path, *, with_tools: bool = True):
    from runtime.config_store import RuntimeStateStore
    from runtime.test_executor import RuntimeTestExecutor

    root = tmp_path / "runtime"
    store = RuntimeStateStore(root)
    store.apply_config(version_id="fa01", version_no=1, sha256="fa01",
                       change_class="component_restart", body=config(harness))
    request: dict[str, Any] = {"level": "l4", "mode": "complex", "prompt": "请查松岚贸易最近一份合同编号",
                               "timeout_seconds": 20, "test_session_id": "fa01-l4"}
    if with_tools:
        request["tools"] = erp_specs()
    return await RuntimeTestExecutor(store, mcp_url=harness.erp.url + "/mcp").run(request)


async def run_channel(harness: Harness, tmp_path: Path, *, mode: str):
    from runtime.channels.runner_result import ChannelRunContext
    from runtime.config_store import RuntimeStateStore
    from runtime.service import create_app

    root = tmp_path / "runtime"
    store = RuntimeStateStore(root)
    store.apply_config(version_id="fa01", version_no=1, sha256="fa01",
                       change_class="component_restart", body=config(harness, mode))
    app = create_app(store=store, state_dir=str(root), enable_channels=True)
    result = await app.state.channel_manager._approval_runner(
        "wecom-main|fa01|chat-1", "请查松岚贸易最近一份合同编号", ChannelRunContext())
    return result.as_dict()


async def run_direct(harness: Harness, tmp_path: Path, **extra: Any):
    from runtime.config_store import RuntimeStateStore
    from runtime.service import create_app

    root = tmp_path / "runtime"
    store = RuntimeStateStore(root)
    store.apply_config(version_id="fa01", version_no=1, sha256="fa01",
                       change_class="component_restart", body=config(harness))
    app = create_app(store=store, state_dir=str(root), enable_channels=False)
    payload = {"messages": [{"role": "user", "content": "请查松岚贸易最近一份合同编号"}], **extra}
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://fa01.local") as client:
        response = await client.post("/v1/execute", json=payload)
    assert response.status_code == 200, response.text
    return response.json()
