"""列出 JUnit XML 里被跳过的用例（W4-3 证据辅助）。用法：python list_skips.py <xml>"""

from __future__ import annotations

import sys
import xml.etree.ElementTree as ET

tree = ET.parse(sys.argv[1])
for case in tree.iter("testcase"):
    skipped = case.find("skipped")
    if skipped is not None:
        print(f"{case.get('classname')}::{case.get('name')} | {skipped.get('message')}")
