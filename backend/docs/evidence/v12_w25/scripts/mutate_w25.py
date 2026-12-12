"""W2-5 变异矩阵：逐条注入缺陷 → 跑本卡用例 → 必须变红（证伪用例真的在防护）。

用法（在 worktree 根执行，环境里需带 FA_TEST_PG_URL）：
    PYTHONPATH=$PWD python scripts/mutate_w25.py                 # 全部变异
    PYTHONPATH=$PWD python scripts/mutate_w25.py M7             # 只跑指定变异

每条变异可含**多处**替换（模拟一次真实回归，例如「只校验 runtime 权限、忘了 Node 权限」），
每处替换都可精确回滚；跑 ``tests/test_v12_w25_console_provision.py`` 并写
``mutation_summary.json``（SURVIVORS 必须为空）。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = next(
    parent for parent in Path(__file__).resolve().parents if (parent / "pyproject.toml").exists()
)
TEST_FILE = "tests/test_v12_w25_console_provision.py"
PYTHON = os.environ.get("PYTHON_BIN") or sys.executable

# (name, [(rel_path, old, new), ...], note)
MUTATIONS: list[tuple[str, list[tuple[str, str, str]], str]] = [
    (
        "M1-whitelist-stripped",
        [(
            "console/services/provision_service.py",
            "    section = {key: spec[key] for key in PROVISION_PAYLOAD_KEYS if key in spec}",
            "    section = dict(spec)",
        )],
        "console 下发不再按白名单过滤 provision 段（未知键透传）",
    ),
    (
        "M2-no-confirmation-gate",
        [(
            "console/services/confirmation_service.py",
            '    "runtime.provision": GatedAction(',
            '    "runtime.provision.disabled": GatedAction(',
        )],
        "确认闸门不再登记 runtime.provision（等于该动作无需二次确认）",
    ),
    (
        "M3-no-idempotent-replay",
        [(
            "console/api/routes/ops.py",
            "    replayed_op = operation_service.find_replay(",
            "    replayed_op = None and operation_service.find_replay(",
        )],
        "路由不再先判定幂等重放（重放会重新走确认/建 Operation）",
    ),
    (
        "M4-no-capacity-gate",
        [("console/services/provision_service.py", "    if managed >= capacity:", "    if False:")],
        "容量预检失效（超限仍建 Operation）",
    ),
    (
        "M5-no-capability-gate",
        [(
            "console/services/provision_service.py",
            "    if CAPABILITY_CONTAINER_PROVISION not in node_capabilities(node):",
            "    if False:",
        )],
        "旧 Node 能力缺失不再拦截",
    ),
    (
        "M6-token-persisted",
        [(
            "console/services/provision_service.py",
            '    "FA_RUNTIME_WORKSPACE": enrollment_protocol.RUNTIME_WORKSPACE_DIR,',
            '    "FA_RUNTIME_WORKSPACE": enrollment_protocol.RUNTIME_WORKSPACE_DIR,\n'
            '        "FA_ENROLLMENT_TOKEN": "leaked-plaintext-token",',
        )],
        "把令牌明文写进 request_json（库里长期留存）",
    ),
    (
        "M7-drop-node-permission",
        [
            (
                "console/api/routes/ops.py",
                "    principal.require(Permission.NODES_WRITE)",
                "    pass",
            ),
            (
                "console/api/routes/ops.py",
                "        principal.require_scoped(\n"
                "            Permission.NODES_WRITE, resolve_node_scope_chain(db, node.id)\n"
                "        )",
                "        pass",
            ),
        ],
        "双权限退化成「只校验 runtime 权限」",
    ),
    (
        "M8-wrong-labels",
        [(
            "console/services/provision_service.py",
            '        "com.flashagent.node_id": node_id,',
            '        "com.flashagent.node_id": "wrong-node",',
        )],
        "Label 与 Node 期望值不一致（Node 侧会拒，Console 侧契约用例也红）",
    ),
    (
        "M9-token-injected-wrong",
        [(
            "console/services/provision_service.py",
            '    env["FA_ENROLLMENT_TOKEN"] = token.raw_token',
            '    env["FA_ENROLLMENT_TOKEN"] = "***"',
        )],
        "控制面下发的令牌不是本次签发的那一枚（Runtime 无法注册）",
    ),
    (
        "M10-audit-token-id-dropped",
        [(
            "console/api/routes/ops.py",
            '            "operation_status": operation.status,\n'
            '            "token_id": issued.token_id if issued is not None else None,',
            '            "operation_status": operation.status,\n            "token_id": None,',
        )],
        "成功审计的 after 快照丢 token_id（审计无法追溯令牌）",
    ),
    (
        "M11-open-operation-gate-reversed",
        [(
            "console/services/provision_service.py",
            "    if existing is None:\n        return\n    raise ApiError(",
            "    if existing is not None:\n        return\n    raise ApiError(",
        )],
        "并发闸反向（有在途操作反而放行）",
    ),
    (
        "M12-replay-not-before-gate",
        [(
            "console/api/routes/ops.py",
            "    if replayed_op is not None:\n        response.status_code = 200\n"
            "        return ok(request, _operation_dict(replayed_op))",
            "    if False:\n        response.status_code = 200\n"
            "        return ok(request, _operation_dict(replayed_op))",
        )],
        "重放判定失效（重放会要求第二次确认 → 幂等不可用）",
    ),
]


def run_tests() -> tuple[int, int, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT)
    proc = subprocess.run(
        [PYTHON, "-m", "pytest", "-o", "addopts=", TEST_FILE, "-q", "--tb=no"],
        cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=900,
    )
    output = proc.stdout or ""
    failed = sum(1 for line in output.splitlines() if line.startswith("FAILED "))
    errors = sum(1 for line in output.splitlines() if line.startswith("ERROR "))
    tail = (output.strip().splitlines() or [""])[-1]
    return failed, errors, tail


def main() -> int:
    selected = {name for name in sys.argv[1:] if name}
    results = []
    for name, changes, note in MUTATIONS:
        if selected and name not in selected:
            continue
        originals: list[tuple[Path, str]] = []
        ok = True
        for rel, old, new in changes:
            path = ROOT / rel
            original = path.read_text(encoding="utf-8")
            originals.append((path, original))
            if old not in original:
                ok = False
                break
            path.write_text(original.replace(old, new, 1), encoding="utf-8")
        if not ok:
            for path, original in originals:
                path.write_text(original, encoding="utf-8")
            results.append({"name": name, "status": "PATTERN_MISSING", "note": note})
            print(f"{name}: PATTERN_MISSING")
            continue
        try:
            failed, errors, tail = run_tests()
        finally:
            for path, original in originals:
                path.write_text(original, encoding="utf-8")
        killed = failed + errors > 0
        results.append({
            "name": name,
            "status": "KILLED" if killed else "SURVIVED",
            "failed": failed,
            "errors": errors,
            "tail": tail,
            "note": note,
        })
        print(f"{name}: {'KILLED' if killed else 'SURVIVED'} failed={failed} errors={errors}")

    summary = {
        "mutations": results,
        "survivors": [item["name"] for item in results if item["status"] == "SURVIVED"],
    }
    (ROOT / "mutation_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print("SURVIVORS:", summary["survivors"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
