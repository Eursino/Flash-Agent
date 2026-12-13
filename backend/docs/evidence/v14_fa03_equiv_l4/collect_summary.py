"""Summarize FA-03 JUnit evidence without test bodies or credentials."""
from __future__ import annotations

import json
import platform
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def summarize(path: Path) -> dict[str, object]:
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
    matrix = ROOT / "postgres_matrix.xml"
    if not matrix.exists():
        raise SystemExit("postgres_matrix.xml missing")
    report = {"python": platform.python_version(), "postgres_matrix": summarize(matrix)}
    (ROOT / "postgres_matrix_summary.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
