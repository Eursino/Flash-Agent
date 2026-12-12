"""从 JUnit XML 累加 tests/failures/errors/skipped，并列出失败用例（证据核对用）。"""

from __future__ import annotations

import sys
import xml.etree.ElementTree as ET
from pathlib import Path


def main(argv: list[str]) -> int:
    for raw in argv[1:]:
        path = Path(raw)
        if not path.exists():
            print(f"{path}: MISSING")
            continue
        root = ET.parse(path).getroot()
        suites = [root] if root.tag == "testsuite" else list(root.iter("testsuite"))
        totals = {"tests": 0, "failures": 0, "errors": 0, "skipped": 0}
        failed: list[str] = []
        for suite in suites:
            for key in totals:
                totals[key] += int(suite.get(key, "0") or 0)
        for case in root.iter("testcase"):
            if case.find("failure") is not None or case.find("error") is not None:
                failed.append(f"{case.get('classname')}::{case.get('name')}")
        print(f"{path.name}: tests={totals['tests']} failures={totals['failures']} "
              f"errors={totals['errors']} skipped={totals['skipped']}")
        for name in failed:
            print(f"  RED {name}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
