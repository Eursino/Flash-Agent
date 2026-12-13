"""FA-03 T02/T03 equivalence probe using only in-process synthetic doubles.

Run from the repository root with the main venv Python:

    FA03_OUT=/path/fa03_t02.json PYTHONPATH=$PWD .venv/bin/python -m pytest \
        -o addopts="" -q scripts/probes/fa03_equivalence_probe.py

The probe compares the first production-adapted model request from the WeCom
callback and runtime_equivalent L4 paths under the same applied configuration,
authorization and synthetic history. Tool execution is replay-only on L4; the
WeCom side uses the in-process ERP double. No external network is used.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from runtime.config_store import RuntimeStateStore  # noqa: E402
from runtime.service import create_app  # noqa: E402
from runtime.test_executor import RuntimeTestExecutor  # noqa: E402
from shared.protocols.config_merge import body_sha256  # noqa: E402
from tests.baseline_v14.conftest import (  # noqa: E402
    clean_harness,
    config as baseline_config,
    harness,
)

PROMPT = "请查松岚贸易最近一份合同编号"
HISTORY = [
    {"role": "user", "content": "synthetic prior question"},
    {"role": "assistant", "content": "synthetic prior answer"},
]
REPLAY = {
    "company_query_list": {"customers": [{"id": "C42"}]},
    "purchase_contract_list": {"contracts": [{"contract_no": "PO-FA03-REPLAY"}]},
}


def _scrub(value: Any, provider_url: str, erp_url: str) -> Any:
    text = json.dumps(value, ensure_ascii=False, default=str)
    text = text.replace(provider_url, "<PROVIDER>").replace(erp_url, "<ERP>")
    text = re.sub(r"PO-\d{8}", "PO-<DYNAMIC>", text)
    text = re.sub(r"127\.0\.0\.1:\d+", "127.0.0.1:<PORT>", text)
    return json.loads(text)


def _store(root: Path, body: dict[str, Any]) -> RuntimeStateStore:
    store = RuntimeStateStore(root)
    store.apply_config(
        version_id="fa03-t02",
        version_no=7,
        sha256=body_sha256(body),
        change_class="component_restart",
        body=body,
    )
    return store


def _first_round_view(request: dict[str, Any]) -> dict[str, Any]:
    return {
        "model": request.get("model"),
        "max_tokens": request.get("max_tokens"),
        "temperature": request.get("temperature"),
        "reasoning_effort": request.get("reasoning_effort"),
        "enable_thinking": request.get("enable_thinking"),
        "stream": request.get("stream"),
        "tool_choice": request.get("tool_choice"),
        "tool_names": [str((tool.get("function") or tool).get("name") or "")
                       for tool in request.get("tools") or []],
        "roles": [str(message.get("role") or "") for message in request.get("messages") or []],
    }


def _conversation(result: dict[str, Any]) -> dict[str, Any]:
    value = result.get("conversation")
    if value is None:
        value = (result.get("metadata") or {}).get("conversation")
    assert isinstance(value, dict), "conversation evidence missing"
    return value


async def _run_wecom(harness, root: Path) -> dict[str, Any]:
    from runtime.channels.runner_result import ChannelRunContext

    body = baseline_config(harness, "complex")
    body["profile"]["profile_id"] = "profile-fa03-t02"
    store = _store(root, body)
    session_key = "wecom-main|fa03-t02|chat-1"
    store.append_session_turn(session_key, HISTORY)
    app = create_app(store=store, state_dir=str(root), enable_channels=True)
    result = await app.state.channel_manager._approval_runner(
        session_key, PROMPT, ChannelRunContext()
    )
    return result.as_dict()


async def _run_equivalent(harness, root: Path) -> dict[str, Any]:
    body = baseline_config(harness, "complex")
    body["profile"]["profile_id"] = "profile-fa03-t02"
    store = _store(root, body)
    store.append_session_turn(
        "production-session",
        [{"role": "user", "content": "PRODUCTION_SECRET_MUST_NOT_APPEAR"}],
    )
    production_before = {
        path.name: path.read_bytes() for path in (store.root / "sessions").iterdir()
    }
    executor = RuntimeTestExecutor(store, mcp_url=harness.erp.url + "/mcp")
    request = {
        "level": "agent_e2e",
        "execution_profile": "runtime_equivalent",
        "mode": "complex",
        "prompt": PROMPT,
        "tools": [],
        "timeout_seconds": 20,
        "test_session_id": "test:fa03:t02",
        "synthetic_history": HISTORY,
        "profile_id": "profile-fa03-t02",
        "config_version_id": "fa03-t02",
        "config_sha256": body_sha256(body),
        "profile_digest": body_sha256(body["profile"]),
        "profile_version": 7,
        "test_options": {"tool_replay": REPLAY},
    }
    result = await executor.run(request)
    production_after = {
        path.name: path.read_bytes() for path in (store.root / "sessions").iterdir()
    }
    assert production_after == production_before
    assert result["conversation"]["history_source"] == "synthetic"
    assert "PRODUCTION_SECRET_MUST_NOT_APPEAR" not in json.dumps(result, ensure_ascii=False)
    return result


def test_fa03_t02_equivalence_and_t03_data_plane(clean_harness, tmp_path) -> None:
    cases: dict[str, Any] = {}

    async def wecom() -> dict[str, Any]:
        return await _run_wecom(clean_harness, tmp_path / "wecom")

    async def equivalent() -> dict[str, Any]:
        return await _run_equivalent(clean_harness, tmp_path / "equivalent")

    wecom_result = asyncio.run(wecom())
    wecom_requests = list(clean_harness.requests)
    clean_harness.reset()
    equivalent_result = asyncio.run(equivalent())
    equivalent_requests = list(clean_harness.requests)

    assert wecom_result["state"] == "completed", wecom_result
    assert equivalent_result["passed"] is True, equivalent_result
    assert len(wecom_requests) >= 1 and len(equivalent_requests) >= 1

    wecom_round = _first_round_view(wecom_requests[0])
    equivalent_round = _first_round_view(equivalent_requests[0])
    assert equivalent_round == wecom_round

    wecom_conversation = _conversation(wecom_result)
    equivalent_conversation = _conversation(equivalent_result)
    wecom_profile = wecom_conversation["context"]["profile"]
    equivalent_profile = equivalent_result["profile"]
    assert equivalent_profile["profile_id"] == "profile-fa03-t02"
    assert equivalent_profile["prompt_hash"] == wecom_profile["sha256"]
    assert equivalent_profile["prompt_chars"] == wecom_profile["chars"]
    assert equivalent_result["effective_budget"] == wecom_conversation["request_rounds"][0][
        "effective_budget"
    ]
    assert equivalent_result["visible_tools"] == wecom_round["tool_names"]
    assert equivalent_result["tool_execution"] == "replay"
    assert clean_harness.erp_app.state.calls == []
    assert "tools/call" not in clean_harness.erp_app.state.rpc_methods

    cases["t02"] = {
        "wecom_first_round": _scrub(wecom_round, clean_harness.provider.url, clean_harness.erp.url),
        "equivalent_first_round": _scrub(
            equivalent_round, clean_harness.provider.url, clean_harness.erp.url
        ),
        "profile": {
            "wecom": wecom_profile,
            "equivalent": {
                key: equivalent_profile[key]
                for key in ("profile_id", "version", "digest", "prompt_hash", "prompt_chars")
            },
        },
        "effective_budget": equivalent_result["effective_budget"],
        "visible_tools": equivalent_result["visible_tools"],
        "production_history_unchanged": True,
        "replay_only": True,
        "erp_business_calls": 0,
        "passed": True,
    }

    clean_harness.reset()
    explicit = asyncio.run(_run_explicit_zero(clean_harness, tmp_path / "explicit"))
    assert explicit["visible_tools"] == []
    assert explicit["zero_tool_reason"] == "model_only"
    assert explicit["display_note"] == "本次仅测模型回复"
    assert "zero_tools_model_only" in explicit["differences"]["flags"]
    cases["t03_data_plane"] = {
        "execution_profile": explicit["execution_profile"],
        "visible_tools": explicit["visible_tools"],
        "zero_tool_reason": explicit["zero_tool_reason"],
        "display_note": explicit["display_note"],
        "differences": explicit["differences"],
        "passed": True,
    }

    out = os.environ.get("FA03_OUT")
    if out:
        Path(out).write_text(
            json.dumps(cases, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        print("WROTE", out, "T02_first_round_equal=True", "T03_zero_tools=True")


async def _run_explicit_zero(harness, root: Path) -> dict[str, Any]:
    body = baseline_config(harness, "direct")
    store = _store(root, body)
    executor = RuntimeTestExecutor(store, mcp_url=harness.erp.url + "/mcp")
    return await executor.run(
        {
            "level": "agent_e2e",
            "execution_profile": "explicit",
            "mode": "direct",
            "prompt": PROMPT,
            "tools": [],
            "timeout_seconds": 20,
            "test_session_id": "test:fa03:t03",
        }
    )
