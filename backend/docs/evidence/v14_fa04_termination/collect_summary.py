#!/usr/bin/env python3
"""Summarize FA-04 JUnit evidence without embedding credentials or test bodies."""
from __future__ import annotations

import argparse
import json
import platform
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent
XML_FILES = {
    "before": ROOT / "before.xml",
    "after": ROOT / "after.xml",
    "zero_budget_after": ROOT / "zero_budget_after.xml",
    "stream_after": ROOT / "stream_after.xml",
    "focused": ROOT / "fa04_focused.xml",
    "targeted_regression": ROOT / "targeted_regression.xml",
    "approval_budget_regression": ROOT / "approval_budget_regression.xml",
    "postgres_matrix": ROOT / "matrix" / "postgres_matrix.xml",
}


def summarize(path: Path) -> dict:
    root = ET.parse(path).getroot()
    suites = [root] if root.tag == "testsuite" else list(root.findall("testsuite"))
    counts = {"tests": 0, "failures": 0, "errors": 0, "skipped": 0}
    skips: list[dict[str, str]] = []
    for suite in suites:
        for key in counts:
            counts[key] += int(suite.attrib.get(key, 0))
        for case in suite.findall("testcase"):
            skipped = case.find("skipped")
            if skipped is not None:
                skips.append({
                    "test": f"{case.attrib.get('classname', '')}::{case.attrib.get('name', '')}",
                    "reason": skipped.attrib.get("message", ""),
                })
    counts["passed"] = counts["tests"] - counts["failures"] - counts["errors"] - counts["skipped"]
    return {**counts, "skips": skips}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, help="write report here; omit for read-only stdout")
    args = parser.parse_args()
    result = {
        "python": platform.python_version(),
        "suites": {},
        "before_after": {},
    }
    for name, path in XML_FILES.items():
        if path.exists():
            result["suites"][name] = summarize(path)
        else:
            result["suites"][name] = {"missing": str(path.name)}
    for name in ("before", "after"):
        path = XML_FILES[name]
        if not path.exists():
            continue
        root = ET.parse(path).getroot()
        statuses = {}
        for case in root.iter("testcase"):
            test_id = f"{case.attrib.get('classname', '')}::{case.attrib.get('name', '')}"
            status = "passed"
            if case.find("failure") is not None:
                status = "failed"
            elif case.find("error") is not None:
                status = "error"
            elif case.find("skipped") is not None:
                status = "skipped"
            statuses[test_id] = status
        result["before_after"][name] = statuses
    if args.output is not None:
        args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result["suites"], ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
