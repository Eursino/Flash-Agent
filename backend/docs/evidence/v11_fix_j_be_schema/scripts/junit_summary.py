"""JUnit 交叉核对：把矩阵 XML 的 tests/failures/errors/skipped 累加起来（不靠日志末行）。"""

from __future__ import annotations

import sys
import xml.etree.ElementTree as ET
from pathlib import Path


def main() -> int:
    path = Path(sys.argv[1])
    root = ET.parse(path).getroot()
    suites = [root] if root.tag == "testsuite" else list(root.findall("testsuite"))
    totals = {"tests": 0, "failures": 0, "errors": 0, "skipped": 0}
    skipped_cases: list[str] = []
    failed_cases: list[str] = []
    for suite in suites:
        for key in totals:
            totals[key] += int(suite.get(key, 0))
        for case in suite.iter("testcase"):
            name = f"{case.get('classname', '')}::{case.get('name', '')}"
            if case.find("skipped") is not None:
                skipped_cases.append(name)
            if case.find("failure") is not None or case.find("error") is not None:
                failed_cases.append(name)
    print(f"file={path}")
    print(" ".join(f"{k}={v}" for k, v in totals.items()))
    print(f"failed_cases={len(failed_cases)}")
    for name in sorted(set(failed_cases))[:20]:
        print("FAILED", name)
    print(f"skipped_cases={len(set(skipped_cases))}")
    for name in sorted(set(skipped_cases))[:20]:
        print("SKIP", name)
    ok = totals["failures"] == 0 and totals["errors"] == 0
    print("verdict=" + ("GREEN" if ok else "RED"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
