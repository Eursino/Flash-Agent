"""交叉核对 JUnit XML 的计数（与日志末行比对，防止「末行好看、XML 里却有失败」）。

    python docs/evidence/v121_fix_max_tokens/scripts/parse_junit.py <xml> [<xml> ...]
"""
from __future__ import annotations

import sys
import xml.etree.ElementTree as ET
from pathlib import Path


def main() -> int:
    status = 0
    for arg in sys.argv[1:]:
        path = Path(arg)
        root = ET.parse(path).getroot()
        suites = [root] if root.tag == "testsuite" else list(root.iter("testsuite"))
        totals = {"tests": 0, "failures": 0, "errors": 0, "skipped": 0}
        for suite in suites:
            for key in totals:
                totals[key] += int(suite.get(key, 0))
        cases = [case for suite in suites for case in suite.iter("testcase")]
        failed_cases = [
            case.get("classname", "") + "::" + case.get("name", "")
            for case in cases
            if case.find("failure") is not None or case.find("error") is not None
        ]
        new_card_cases = [name for name in failed_cases if "v121_max_tokens" in name]
        print(
            f"{path.name}: tests={totals['tests']} failures={totals['failures']} "
            f"errors={totals['errors']} skipped={totals['skipped']} "
            f"testcases_seen={len(cases)}"
        )
        if failed_cases:
            status = 1
            print("  failed cases:")
            for name in failed_cases[:40]:
                print(f"   - {name}")
        if new_card_cases:
            print(f"  !! 本卡用例失败 {len(new_card_cases)} 条")
    return status


if __name__ == "__main__":
    raise SystemExit(main())
