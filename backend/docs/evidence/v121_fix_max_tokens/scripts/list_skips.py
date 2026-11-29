"""列出 JUnit XML 里被跳过的用例（核对 8 条 skip 都是既有的环境类 skip）。"""
from __future__ import annotations

import sys
import xml.etree.ElementTree as ET

root = ET.parse(sys.argv[1]).getroot()
suites = [root] if root.tag == "testsuite" else list(root.iter("testsuite"))
for suite in suites:
    for case in suite.iter("testcase"):
        skipped = case.find("skipped")
        if skipped is not None:
            print(f"{case.get('classname','')}::{case.get('name','')} :: {skipped.get('message','')}")
