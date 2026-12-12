"""解析 junit xml：汇总 + 列出 skipped/failed 用例名。"""
from __future__ import annotations

import sys
import xml.etree.ElementTree as ET

tree = ET.parse(sys.argv[1])
suite = tree.getroot().find("testsuite")
print("tests=", suite.get("tests"), "failures=", suite.get("failures"),
      "errors=", suite.get("errors"), "skipped=", suite.get("skipped"), "time=", suite.get("time"))
for case in suite.iter("testcase"):
    if case.find("skipped") is not None:
        print("SKIPPED:", case.get("classname"), case.get("name"),
              "|", (case.find("skipped").get("message") or "")[:160])
    for tag in ("failure", "error"):
        node = case.find(tag)
        if node is not None:
            print(tag.upper() + ":", case.get("classname"), case.get("name"))
