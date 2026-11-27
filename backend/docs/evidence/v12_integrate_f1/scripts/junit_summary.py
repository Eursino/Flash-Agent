"""汇总 JUnit XML：总数/失败/错误/跳过 + 跳过用例名（用于矩阵数字交叉核对）。"""
from __future__ import annotations

import sys
import xml.etree.ElementTree as ET


def main() -> int:
    path = sys.argv[1]
    root = ET.parse(path).getroot()
    suites = [root] if root.tag == "testsuite" else list(root)
    totals = {"tests": 0, "failures": 0, "errors": 0, "skipped": 0}
    skipped: list[str] = []
    failed: list[str] = []
    for suite in suites:
        for key in totals:
            totals[key] += int(suite.get(key) or 0)
        for case in suite.iter("testcase"):
            name = f"{case.get('classname')}::{case.get('name')}"
            if case.find("skipped") is not None:
                skipped.append((name, (case.find("skipped").get("message") or "")[:160]))
            if case.find("failure") is not None or case.find("error") is not None:
                failed.append(name)
    print("totals =", totals)
    print("failed =", len(failed))
    for item in failed:
        print("  FAILED", item)
    print("skipped =", len(skipped))
    for name, message in skipped:
        print("  SKIPPED", name, "::", message)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
