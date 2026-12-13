#!/usr/bin/env python3
"""Dump the complete FA-03 legacy Runtime test result (no field projection).

Run from the repository root with the main venv Python:

    FA03_LEGACY_OUT="${TMPDIR:-/tmp}/fa03_legacy_shape_after.json" \\
      PYTHONPATH=$PWD /path/to/main/.venv/bin/python -m pytest \\
      -o addopts="" -q scripts/probes/fa03_legacy_shape_probe.py

The output is the full ``RuntimeTestExecutor.run()`` result, including the four
timing leaves. ``FA03_LEGACY_OUT`` must point outside this repository so replay
never rewrites archived evidence.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from runtime.config_store import RuntimeStateStore  # noqa: E402
from runtime.test_executor import RuntimeTestExecutor  # noqa: E402
from shared.protocols.config_merge import body_sha256  # noqa: E402
from tests.baseline_v14.conftest import (  # noqa: E402
    clean_harness,
    config as baseline_config,
    harness,
)


def _output_path() -> Path | None:
    raw = os.environ.get("FA03_LEGACY_OUT")
    if not raw:
        return None
    path = Path(raw).expanduser().resolve()
    if path.is_relative_to(ROOT.resolve()):
        raise ValueError("FA03_LEGACY_OUT must point outside the repository")
    return path


def test_fa03_legacy_shape_full_result(clean_harness, tmp_path) -> None:
    body = baseline_config(clean_harness, "direct")
    store = RuntimeStateStore(tmp_path / "legacy")
    store.apply_config(
        version_id="fa03-legacy-shape",
        version_no=1,
        sha256=body_sha256(body),
        change_class="component_restart",
        body=body,
    )
    result = asyncio.run(
        RuntimeTestExecutor(store, mcp_url=clean_harness.erp.url + "/mcp").run(
            {
                "level": "agent_e2e",
                "mode": "direct",
                "prompt": "legacy shape",
                "tools": [],
                "timeout_seconds": 20,
                "test_session_id": "test:fa03:legacy-shape-probe",
            }
        )
    )

    assert result["passed"] is True, result
    assert "execution_profile" not in result

    out = _output_path()
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(
            json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        print("FA03_LEGACY_WROTE", out, f"keys={len(result)}", "projection=false")
