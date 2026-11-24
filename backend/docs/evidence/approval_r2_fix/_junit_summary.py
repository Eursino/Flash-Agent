import sys
import xml.etree.ElementTree as ET

path = sys.argv[1]
root = ET.parse(path).getroot()
suite = root if root.tag == "testsuite" else root.find("testsuite")
print({k: suite.get(k) for k in ("tests", "failures", "errors", "skipped")})
bad = 0
for case in suite.iter("testcase"):
    for child in case:
        if child.tag in ("failure", "error"):
            bad += 1
            print("BAD", case.get("classname"), case.get("name"))
print("bad_total", bad)
