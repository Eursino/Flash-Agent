#!/usr/bin/env python3
"""Parse JUnit evidence and compare the PG matrix with the FA-05 baseline."""
from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[3]
EVIDENCE = ROOT / "docs/evidence/v14_fa05_fix_r1"
BASELINE = ROOT / "docs/evidence/v14_fa05_task_status/postgres_matrix.xml"
RENAME = {
    "tests.test_fa05_runtime::test_t07_wrong_customer_id_is_failed":
    "tests.test_fa05_runtime::test_t07_wrong_id_tool_error_is_failed",
}


def summarize(path: Path) -> dict:
    root = ET.parse(path).getroot()
    cases = list(root.iter("testcase"))
    failures = sum(len(case.findall("failure")) for case in cases)
    errors = sum(len(case.findall("error")) for case in cases)
    skipped = sum(len(case.findall("skipped")) for case in cases)
    skip_reasons = sorted({(node.get("message") or "").splitlines()[0]
                           for case in cases for node in case.findall("skipped")})
    return {"tests": len(cases), "passed": len(cases) - failures - errors - skipped,
            "failures": failures, "errors": errors, "skipped": skipped,
            "skip_reasons": skip_reasons,
            "duration_seconds": round(sum(float(s.get("time", 0)) for s in root.iter("testsuite")), 2)}


def identities(path: Path) -> set[str]:
    return {f"{case.get('classname')}::{case.get('name')}" for case in ET.parse(path).getroot().iter("testcase")}


def main() -> int:
    names = ["focused", "fa01_fa04", "preset_cases", "targeted", "postgres_matrix"]
    report: dict[str, Any] = {name: summarize(EVIDENCE / f"{name}.xml") for name in names}
    before = identities(BASELINE)
    after = identities(EVIDENCE / "postgres_matrix.xml")
    mapped_before = {RENAME.get(item, item) for item in before}
    report["matrix_delta"] = {
        "added": sorted(after - mapped_before), "removed": sorted(mapped_before - after),
        "renamed": RENAME,
    }
    report["verdict"] = "PASS" if all(
        item["failures"] == 0 and item["errors"] == 0 for item in report.values()
        if isinstance(item, dict) and "failures" in item
    ) and not report["matrix_delta"]["removed"] else "FAIL"
    (EVIDENCE / "verification_summary.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["verdict"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
