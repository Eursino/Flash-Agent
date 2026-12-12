"""双矩阵「无回归」对账：本卡 XML vs 基线（v11_w3_fix = 分支 HEAD 10b9026 的矩阵）。

口径：
- failures/errors 必须都是 0（G7 门禁）；
- 基线里的每个用例在新矩阵里必须**仍然存在**（``baseline - new`` 为空）；
- ``new - baseline`` 只应包含本卡新增用例（``tests/test_fsguard_cli_redaction.py``）。

用法：<venv>/bin/python docs/evidence/v11_w3_ep/scripts/compare_matrices.py
"""

from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
EVIDENCE = ROOT / "docs" / "evidence" / "v11_w3_ep"
BASELINE = ROOT / "docs" / "evidence" / "v11_w3_fix"


def parse(path: Path) -> dict[str, object]:
    root = ET.parse(path).getroot()
    nodes = root.iter("testcase")
    cases: set[str] = set()
    skipped = 0
    for node in nodes:
        cases.add(f"{node.get('classname')}::{node.get('name')}")
        if node.find("skipped") is not None:
            skipped += 1
    suite = root.find("testsuite")
    assert suite is not None
    return {
        "path": str(path.relative_to(ROOT)),
        "tests": len(cases),
        "failures": int(suite.get("failures", "0")),
        "errors": int(suite.get("errors", "0")),
        "skipped": skipped,
        "time": float(suite.get("time", "0")),
        "cases": cases,
    }


def compare(label: str, baseline_path: Path, new_path: Path) -> dict[str, object]:
    base = parse(baseline_path)
    new = parse(new_path)
    added = sorted(new["cases"] - base["cases"])  # type: ignore[operator]
    missing = sorted(base["cases"] - new["cases"])  # type: ignore[operator]
    return {
        "matrix": label,
        "baseline": {k: base[k] for k in ("path", "tests", "failures", "errors", "skipped", "time")},
        "new": {k: new[k] for k in ("path", "tests", "failures", "errors", "skipped", "time")},
        "added_cases": added,
        "missing_vs_baseline": missing,
        "zero_failed": new["failures"] == 0 and new["errors"] == 0,
        "no_missing": not missing,
    }


def main() -> int:
    report = {
        "scope": "W3-ep 双矩阵无回归对账（基线 = v11_w3_fix @ 10b9026）",
        "matrices": [
            compare("sqlite", BASELINE / "sqlite_matrix.xml", EVIDENCE / "sqlite_matrix.xml"),
            compare("postgres", BASELINE / "postgres_matrix.xml", EVIDENCE / "postgres_matrix.xml"),
        ],
    }
    out = EVIDENCE / "matrix_compare.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    ok = all(m["zero_failed"] and m["no_missing"] for m in report["matrices"])
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
