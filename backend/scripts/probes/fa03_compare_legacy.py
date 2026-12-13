#!/usr/bin/env python3
"""Compare complete FA-03 legacy result dumps leaf by leaf.

Only the four exact timing leaves are excluded from equality. The report keeps
both raw artifacts' key sets, leaf sets, timing presence and timing differences
visible so the exclusion is reviewable at the artifact layer.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

TIMING_LEAVES = ("elapsed_ms", "total_ms", "ttft_ms", "ttfv_ms")


def _walk(value: Any, path: tuple[str, ...] = ()):
    if isinstance(value, dict):
        if not value:
            yield ".".join(path), value
        for key, item in value.items():
            yield from _walk(item, (*path, str(key)))
    elif isinstance(value, list):
        if not value:
            yield ".".join(path), value
        for index, item in enumerate(value):
            yield from _walk(item, (*path, str(index)))
    else:
        yield ".".join(path), value


def _flatten(document: dict[str, Any]) -> dict[str, Any]:
    return dict(_walk(document))


def _without_timing(document: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in document.items() if key not in TIMING_LEAVES}


def _sha256(value: Any) -> str:
    raw = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def compare(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    before_leaves = _flatten(before)
    after_leaves = _flatten(after)
    only_in_before = sorted(set(before_leaves) - set(after_leaves))
    only_in_after = sorted(set(after_leaves) - set(before_leaves))
    only_top_level_in_before = sorted(set(before) - set(after))
    only_top_level_in_after = sorted(set(after) - set(before))
    timing_presence = {
        key: {"before": key in before, "after": key in after}
        for key in TIMING_LEAVES
    }
    missing_timing = sorted(
        key
        for key, presence in timing_presence.items()
        if not presence["before"] or not presence["after"]
    )

    timing_diffs: list[dict[str, Any]] = []
    hard_diffs: list[dict[str, Any]] = []
    for path in sorted(set(before_leaves) & set(after_leaves)):
        if before_leaves[path] == after_leaves[path]:
            continue
        item = {"path": path, "before": before_leaves[path], "after": after_leaves[path]}
        if path in TIMING_LEAVES:
            timing_diffs.append(item)
        else:
            hard_diffs.append(item)

    return {
        "comparison_scope": "complete result dict; exact timing leaves excluded from equality",
        "before_top_level_key_count": len(before),
        "after_top_level_key_count": len(after),
        "before_leaf_count": len(before_leaves),
        "after_leaf_count": len(after_leaves),
        "only_top_level_in_before": only_top_level_in_before,
        "only_top_level_in_after": only_top_level_in_after,
        "only_in_before": only_in_before,
        "only_in_after": only_in_after,
        "timing_leaf_paths_excluded": list(TIMING_LEAVES),
        "timing_leaf_presence": timing_presence,
        "missing_timing_leaves": missing_timing,
        "timing_diff_count": len(timing_diffs),
        "timing_diffs": timing_diffs,
        "hard_diff_count": len(hard_diffs),
        "hard_diffs": hard_diffs,
        "before_raw_sha256": _sha256(before),
        "after_raw_sha256": _sha256(after),
        "before_without_timing_sha256": _sha256(_without_timing(before)),
        "after_without_timing_sha256": _sha256(_without_timing(after)),
        "equal": not (
            only_top_level_in_before
            or only_top_level_in_after
            or only_in_before
            or only_in_after
            or missing_timing
            or hard_diffs
        ),
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("before", type=Path)
    parser.add_argument("after", type=Path)
    args = parser.parse_args()
    before = json.loads(args.before.read_text(encoding="utf-8"))
    after = json.loads(args.after.read_text(encoding="utf-8"))
    if not isinstance(before, dict) or not isinstance(after, dict):
        raise TypeError("legacy shape inputs must be complete result objects")
    report = compare(before, after)
    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    return 0 if report["equal"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
