"""Compile FA-03 Python deliverables and enforce the repository line-length limit."""
from __future__ import annotations

import py_compile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
FILES = [
    "console/api/routes/jobs.py",
    "console/api/schemas.py",
    "console/control/plane.py",
    "console/services/test_service.py",
    "runtime/channel_tools.py",
    "runtime/control_client.py",
    "runtime/conversation_builder.py",
    "runtime/equivalent_l4.py",
    "runtime/service.py",
    "runtime/test_executor.py",
    "shared/protocols/tests.py",
    "scripts/probes/fa03_equivalence_probe.py",
    "tests/test_fa03_console.py",
    "tests/test_fa03_integration.py",
    "tests/test_fa03_runtime.py",
]

compiled = 0
long_lines: list[dict[str, object]] = []
for relative in FILES:
    path = ROOT / relative
    py_compile.compile(str(path), doraise=True)
    compiled += 1
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if len(line) > 110:
            long_lines.append({"file": relative, "line": number, "length": len(line)})

print({"files_compiled": compiled, "long_line_count": len(long_lines), "long_lines": long_lines})
raise SystemExit(1 if long_lines else 0)
