#!/usr/bin/env python3
"""Compare two FA-02 equivalence probe dumps without observation/timing noise."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

_TIMING_KEYS = {"first_visible_answer_ms", "total_ms", "ttfb_ms", "ttft_ms", "ttfv_ms"}


def _without_observations(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: _without_observations(item)
            for key, item in value.items()
            if key != "conversation" and key not in _TIMING_KEYS
        }
    if isinstance(value, list):
        return [_without_observations(item) for item in value]
    return value


def _diff(before: Any, after: Any, path: str = "") -> list[dict[str, Any]]:
    if type(before) is not type(after):
        return [{"path": path, "before": type(before).__name__, "after": type(after).__name__}]
    if isinstance(before, dict):
        differences: list[dict[str, Any]] = []
        for key in sorted(before.keys() | after.keys()):
            child = f"{path}/{key}"
            if key not in before:
                differences.append({"path": child, "before": "<missing>", "after": "added"})
            elif key not in after:
                differences.append({"path": child, "before": "removed", "after": "<missing>"})
            else:
                differences.extend(_diff(before[key], after[key], child))
        return differences
    if isinstance(before, list):
        differences = []
        if len(before) != len(after):
            differences.append({"path": f"{path}/len", "before": len(before), "after": len(after)})
        for index, (left, right) in enumerate(zip(before, after)):
            differences.extend(_diff(left, right, f"{path}/{index}"))
        return differences
    if before != after:
        return [{"path": path, "before": before, "after": after}]
    return []


def _conversation(result: dict[str, Any]) -> dict[str, Any] | None:
    value = result.get("conversation")
    if value is None:
        value = (result.get("metadata") or {}).get("conversation")
    return value if isinstance(value, dict) else None


def compare(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    cases: dict[str, Any] = {}
    for name in sorted(before.keys() | after.keys()):
        left = before.get(name) or {}
        right = after.get(name) or {}
        request_diffs = _diff(left.get("requests"), right.get("requests"), "requests")
        result_diffs = _diff(
            _without_observations(left.get("result")),
            _without_observations(right.get("result")),
            "result",
        )
        cases[name] = {
            "requests_before": len(left.get("requests") or []),
            "requests_after": len(right.get("requests") or []),
            "request_diffs": request_diffs,
            "result_diffs_excluding_conversation_and_timing": result_diffs,
            "rpc_methods_equal": left.get("rpc_methods") == right.get("rpc_methods"),
            "erp_calls_equal": left.get("erp_calls") == right.get("erp_calls"),
            "conversation_before": _conversation(left.get("result") or {}) is not None,
            "conversation_after": _conversation(right.get("result") or {}) is not None,
        }
    return {
        "cases": cases,
        "request_diff_count": sum(len(case["request_diffs"]) for case in cases.values()),
        "result_diff_count": sum(
            len(case["result_diffs_excluding_conversation_and_timing"])
            for case in cases.values()
        ),
        "passed": all(
            not case["request_diffs"]
            and not case["result_diffs_excluding_conversation_and_timing"]
            and case["rpc_methods_equal"]
            and case["erp_calls_equal"]
            for case in cases.values()
        ),
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("before", type=Path)
    parser.add_argument("after", type=Path)
    args = parser.parse_args()
    report = compare(
        json.loads(args.before.read_text(encoding="utf-8")),
        json.loads(args.after.read_text(encoding="utf-8")),
    )
    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
