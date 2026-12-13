"""Independent FA-02 equivalence probe: dump per-round provider requests + results.

Run inside a worktree checkout with ``FA02_OUT`` set:

    FA02_OUT=/path/after.json .venv/bin/python -m pytest -o addopts="" -q \
        scripts/probes/fa02_equivalence_probe.py

Only synthetic loopback doubles are used. The same file can be copied into a baseline
worktree to produce an independently replayable before/after pair.
"""
from __future__ import annotations

import asyncio
import json
import os
import re

from tests.baseline_v14.conftest import clean_harness, harness, run_channel, run_direct


def _scrub(value, provider_url: str, erp_url: str):
    text = json.dumps(value, ensure_ascii=False, default=str)
    text = text.replace(provider_url, "<PROVIDER>").replace(erp_url, "<ERP>")
    text = re.sub(r"PO-\d{8}", "PO-<DYNAMIC>", text)
    text = re.sub(r"fa01-\d+", "fa01-<N>", text)
    text = re.sub(r"127\.0\.0\.1:\d+", "127.0.0.1:<PORT>", text)
    return json.loads(text)


def test_fa02_dump(clean_harness, tmp_path):
    cases = {}

    async def fast():
        return await run_channel(clean_harness, tmp_path / "fast", mode="fast_tool")

    async def complex_():
        return await run_channel(clean_harness, tmp_path / "complex", mode="complex")

    async def direct():
        return await run_direct(
            clean_harness, tmp_path / "direct", mode="complex", max_tool_rounds=0
        )

    async def default():
        return await run_direct(clean_harness, tmp_path / "default")

    scenarios = [
        ("direct_default", default()),
        ("wecom_fast_tool", fast()),
        ("wecom_complex", complex_()),
        ("direct_zero_budget", direct()),
    ]
    for name, coroutine in scenarios:
        result = asyncio.run(coroutine)
        cases[name] = {
            "requests": [
                _scrub(body, clean_harness.provider.url, clean_harness.erp.url)
                for body in clean_harness.requests
            ],
            "result": _scrub(result, clean_harness.provider.url, clean_harness.erp.url),
            "rpc_methods": list(clean_harness.erp_app.state.rpc_methods),
            "erp_calls": _scrub(
                clean_harness.erp_app.state.calls,
                clean_harness.provider.url,
                clean_harness.erp.url,
            ),
        }
        clean_harness.reset()

    out = os.environ["FA02_OUT"]
    with open(out, "w", encoding="utf-8") as handle:
        json.dump(cases, handle, ensure_ascii=False, indent=2, sort_keys=True)
    print(
        "WROTE",
        out,
        "cases",
        list(cases),
        "rounds",
        {key: len(value["requests"]) for key, value in cases.items()},
    )
    assert len(cases["wecom_fast_tool"]["requests"]) >= 1
