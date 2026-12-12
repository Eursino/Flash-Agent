"""BE4 变异探针：逐组变异 → 跑定向用例 → 还原（`replay.sh mutate`）。

每组变异都必须让**产品侧用例**转红（MINOR-2 的「变异可红」+ MINOR-1 的锁序回归）。
变异只改工作树文件，`finally` 里逐字节写回原文，跑完 `git status --short` 必须干净。
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
PY = os.environ.get(
    "FA_PYTHON", "/opt/data/projects/flash-agent/backend/flash-agent-backend/.venv/bin/python"
)
TEST = "tests/test_v12_w4_r2b3_toctou_atomic.py"

MUTATIONS = [
    (
        "m1-去掉populate_existing（BE3 m2）",
        "console/services/revocation_guard.py",
        "        .execution_options(populate_existing=True)",
        "        .execution_options()",
        ["test_guard_rereads_status_under_lock"],
    ),
    (
        "m2-RuntimeHELLO退回db.get（BE3 m4）",
        "console/control/handlers.py",
        "        runtime = revocation_guard.lock_runtime_for_write(db, device_id)\n        prior_status",
        "        runtime = db.get(Runtime, device_id)\n"
        "        if runtime is None or runtime.status == \"revoked\":\n"
        "            raise ApiError(403, \"RUNTIME_REVOKED\", \"Runtime 已注销\")\n"
        "        prior_status",
        ["test_runtime_hello_vs_concurrent_revoke_keeps_terminal"],
    ),
    (
        "m3-NodeHELLO退回db.get",
        "console/control/handlers.py",
        "        node = revocation_guard.lock_node_for_write(db, device_id)\n        node_prior_status",
        "        node = db.get(Node, device_id)\n"
        "        if node is None or node.status == \"revoked\":\n"
        "            raise ApiError(403, \"NODE_REVOKED\", \"Node 已注销\")\n"
        "        node_prior_status",
        ["test_node_hello_vs_concurrent_revoke_keeps_terminal"],
    ),
    (
        "m4-Node心跳退回db.get",
        "console/services/runtime_service.py",
        "    node = revocation_guard.lock_node_for_write(db, device_id)\n    # BE3：Node 心跳同口径",
        "    node = db.get(Node, device_id)\n"
        "    if node is None or node.status == \"revoked\":\n"
        "        from console.api.errors import ApiError\n"
        "        raise ApiError(403, \"NODE_REVOKED\", \"Node 已注销\")\n"
        "    # BE3：Node 心跳同口径",
        ["test_node_heartbeat_vs_concurrent_revoke_keeps_terminal"],
    ),
    (
        "m5-回滚去掉R行锁（BE4 MINOR-1 回归）",
        "console/services/config_service.py",
        "    runtime = revocation_guard.lock_runtime_row(db, runtime_id)",
        "    runtime = db.get(Runtime, runtime_id)",
        ["test_receipt_vs_rollback_keeps_unified_lock_order"],
    ),
]


def main() -> int:
    failures = 0
    for name, rel, old, new, tests in MUTATIONS:
        path = ROOT / rel
        original = path.read_text(encoding="utf-8")
        if old not in original:
            print(f"[{name}] SKIP: 锚点未命中 {rel}")
            failures += 1
            continue
        path.write_text(original.replace(old, new, 1), encoding="utf-8")
        try:
            args = [PY, "-m", "pytest", "-o", "addopts=", TEST, "-q", "-k", " or ".join(tests)]
            result = subprocess.run(
                args, cwd=ROOT, env=dict(os.environ), capture_output=True, text=True, timeout=600
            )
            summary = [
                line for line in result.stdout.splitlines() if "passed" in line or "failed" in line
            ]
            print(f"[{name}] exit={result.returncode} {summary[-1] if summary else ''}")
            if result.returncode == 0:
                print(f"[{name}] ⚠ 变异未被用例捕获")
                failures += 1
        finally:
            path.write_text(original, encoding="utf-8")
        status = subprocess.run(
            ["git", "status", "--short", rel], cwd=ROOT, capture_output=True, text=True
        )
        print(f"[{name}] 还原后 git status: {status.stdout.strip() or '(clean)'}")
    print(f"MUTATION_FAILURES={failures}")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
