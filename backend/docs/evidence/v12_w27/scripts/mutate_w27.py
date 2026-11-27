"""v1.2 F1 W2-7 变异矩阵：逐条注入缺陷 → 跑本卡用例 → 覆盖还原。

只改**已提交**的工作树文件，每条用 ``git checkout -- <path>`` 还原（不 add/commit）。
输出：mutation_matrix.log / mutation_summary.json（stdout 同内容）。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
PYTHON = os.environ.get("PYTHON") or sys.executable
TEST_FILE = "tests/test_v12_w27_protocol_payload.py"
LOG_DIR = ROOT / "docs" / "evidence" / "v12_w27" / "logs"

MUTATIONS = [
    (
        "M1",
        "心跳不再上报 capabilities",
        "node/control_client.py",
        '                            "capabilities": list(NODE_CAPABILITIES),\n',
        '                            "capabilities_removed_by_mutation": True,\n',
    ),
    (
        "M2",
        "旧 Node NACK 不再降级（classify_rejection 恒 None）",
        "shared/protocols/provisioning.py",
        "    if operation_type not in CONTAINER_OPERATION_TYPES:\n        return None\n",
        "    return None\n    if operation_type not in CONTAINER_OPERATION_TYPES:\n        return None\n",
    ),
    (
        "M3",
        "共享 schema 不再拒绝未知键",
        "shared/protocols/provisioning.py",
        "    unknown = sorted(str(key) for key in set(value) - allowed)\n    if unknown:\n",
        "    unknown = []  # mutation\n    if unknown:\n",
    ),
    (
        "M4",
        "控制面下发前不再校验段形状",
        "console/control/plane.py",
        "                    provisioning_protocol.validate_section(\n"
        "                        operation.operation_type, payload.get(operation.operation_type)\n"
        "                    )\n",
        "                    pass  # mutation: skip section validation\n",
    ),
    (
        "M5",
        "Console 心跳不再落库 Node 能力",
        "console/services/runtime_service.py",
        '    if "capabilities" in payload:\n',
        '    if False and "capabilities" in payload:  # mutation\n',
    ),
    (
        "M6",
        "Node _precheck 不再做共享 schema 闸",
        "node/control_client.py",
        "        if action in provisioning_protocol.CONTAINER_OPERATION_TYPES:\n",
        "        if False and action in provisioning_protocol.CONTAINER_OPERATION_TYPES:\n",
    ),
]


def run_tests(tag: str) -> tuple[int, int, str]:
    env = dict(os.environ)
    env.setdefault("PYTHONPATH", str(ROOT))
    proc = subprocess.run(
        [PYTHON, "-m", "pytest", "-o", "addopts=", "-q", TEST_FILE],
        cwd=str(ROOT), env=env, capture_output=True, text=True,
    )
    output = proc.stdout + proc.stderr
    (LOG_DIR / f"mutation_{tag}.log").write_text(output, encoding="utf-8")
    failed = output.count(" failed")
    passed = 0
    for line in output.splitlines():
        if " passed" in line:
            part = line.strip().split()[0]
            if part.isdigit():
                passed = int(part)
    return proc.returncode, passed, output.strip().splitlines()[-1] if output.strip() else ""


def main() -> int:
    results = []
    lines = ["# v1.2 W2-7 变异矩阵", ""]
    for tag, description, rel_path, old, new in MUTATIONS:
        path = ROOT / rel_path
        original = path.read_text(encoding="utf-8")
        if old not in original:
            results.append({"id": tag, "desc": description, "status": "PATCH_MISS"})
            lines.append(f"{tag} PATCH_MISS {description}")
            continue
        path.write_text(original.replace(old, new, 1), encoding="utf-8")
        try:
            code, passed, summary = run_tests(tag)
        finally:
            subprocess.run(["git", "checkout", "--", rel_path], cwd=str(ROOT), check=True)
        killed = code != 0
        results.append({
            "id": tag, "desc": description, "path": rel_path,
            "status": "KILLED" if killed else "SURVIVOR",
            "pytest_exit": code, "passed": passed, "summary": summary,
        })
        lines.append(f"{tag} {'KILLED' if killed else 'SURVIVOR'} {description} :: {summary}")
        print(lines[-1], flush=True)

    survivors = [row for row in results if row["status"] != "KILLED"]
    lines.append("")
    lines.append(f"SURVIVORS: {[row['id'] for row in survivors]}")
    (LOG_DIR / "mutation_matrix.log").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (LOG_DIR / "mutation_summary.json").write_text(
        json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return 0 if not survivors else 1


if __name__ == "__main__":
    raise SystemExit(main())
