"""v1.2 W4-R2-FIX-BE7 变异取证：逐组破坏承重实现 → 对应探针必须转红 → 逐字节还原。

用法（worktree 根目录）：
    FA_TEST_PG_URL=... FA_TEST_DB_DIALECT=postgres PYTHONPATH=$PWD \
      .venv/bin/python docs/evidence/v12_w4_r2_fix_be7/scripts/mutate_probe.py

每组变异：应用 → 跑选择器（预期 ≥1 failed）→ 还原 → sha256 与原件比对。
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", ".."))
GUARD = os.path.join(ROOT, "console/services/revocation_guard.py")
CONFIG = os.path.join(ROOT, "console/services/config_service.py")
NEW = "tests/test_v12_w4_r2b7_conditional_update.py"

MUTATIONS = [
    {
        "id": "m1_status_unconditional",
        "desc": "guard_device_status 丢掉 ``status != 'revoked'`` 谓词（退化回无条件覆盖）",
        "file": GUARD,
        "old": """    model, missing_code, missing_message, revoked_code, revoked_message = _device_spec(
        device_type
    )
    result = db.execute(
        update(model)
        .where(model.id == device_id, model.status != "revoked")""",
        "new": """    model, missing_code, missing_message, revoked_code, revoked_message = _device_spec(
        device_type
    )
    result = db.execute(
        update(model)
        .where(model.id == device_id)""",
        "selectors": [
            f"{NEW}::test_receipt_after_revoke_commits_is_rejected_with_zero_writes",
            "tests/test_v12_w4_r2b3_toctou_atomic.py",
        ],
    },
    {
        "id": "m2_no_publish_prelock",
        "desc": "publish_version 不再在写 A/V 之前预锁 R（回到 A→V→R 的旧边）",
        "file": CONFIG,
        "old": "    revocation_guard.guard_runtime_rows(db, [runtime.id for runtime in targets])\n",
        "new": "",
        "selectors": [
            f"{NEW}::test_no_deadlock_receipt_vs_publish",
            f"{NEW}::test_multi_runtime_prelock_is_ascending_before_first_av_write",
        ],
    },
    {
        "id": "m3_lock_upgrade_to_for_update",
        "desc": "闸在条件 UPDATE 之后再补一把 ``SELECT ... FOR UPDATE``（回到 BE3 的锁强度）",
        "file": GUARD,
        "old": """    row = _reload_row(db, model, device_id)
    if result.rowcount == 0:
        if row is None:
            raise ApiError(404, missing_code, missing_message)
        if allow_revoked:
            return None
        raise ApiError(403, revoked_code, revoked_message)
    return row""",
        "new": """    db.execute(select(model).where(model.id == device_id).with_for_update())
    row = _reload_row(db, model, device_id)
    if result.rowcount == 0:
        if row is None:
            raise ApiError(404, missing_code, missing_message)
        if allow_revoked:
            return None
        raise ApiError(403, revoked_code, revoked_message)
    return row""",
        "selectors": [
            f"{NEW}::test_guard_lock_is_compatible_with_fk_key_share",
            f"{NEW}::test_no_deadlock_add_members_vs_publish",
        ],
    },
    {
        "id": "m4_no_rollback_prelock",
        "desc": "rollback_runtime 退回 ``db.get``（撤销 R 第一，V→R 与回执 R→V 成环）",
        "file": CONFIG,
        "old": """    runtime = revocation_guard.guard_runtime_row(db, runtime_id)
    if runtime is None:
        raise ApiError(404, "RUNTIME_NOT_FOUND", "Runtime 不存在")
    current = runtime.desired_version_id""",
        "new": """    runtime = db.get(Runtime, runtime_id)
    if runtime is None:
        raise ApiError(404, "RUNTIME_NOT_FOUND", "Runtime 不存在")
    current = runtime.desired_version_id""",
        "selectors": [f"{NEW}::test_no_deadlock_receipt_vs_rollback"],
    },
]


def sha256(path: str) -> str:
    with open(path, "rb") as handle:
        return hashlib.sha256(handle.read()).hexdigest()


def run_pytest(selectors: list[str]) -> tuple[int, str]:
    cmd = [
        sys.executable,
        "-m",
        "pytest",
        "-o",
        "addopts=",
        "-q",
        "-p",
        "no:randomly",
        *selectors,
    ]
    proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=1800)
    tail = "\n".join((proc.stdout or "").strip().splitlines()[-6:])
    return proc.returncode, tail


def main() -> int:
    failures = 0
    for mutation in MUTATIONS:
        path = mutation["file"]
        original = open(path, encoding="utf-8").read()
        before_sha = sha256(path)
        if mutation["old"] not in original:
            print(f"[{mutation['id']}] SETUP-FAIL: 锚点不在文件里")
            failures += 1
            continue
        mutated = original.replace(mutation["old"], mutation["new"], 1)
        try:
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(mutated)
            code, tail = run_pytest(mutation["selectors"])
        finally:
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(original)
        restored = sha256(path) == before_sha
        red = code != 0
        print(
            f"[{mutation['id']}] {'RED(承重)' if red else 'GREEN(不承重!)'} "
            f"restored_sha={restored} | {mutation['desc']}"
        )
        print(f"    {tail.replace(chr(10), ' | ')[:400]}")
        if not red or not restored:
            failures += 1
    print(f"MUTATION_SUMMARY load_bearing={len(MUTATIONS) - failures}/{len(MUTATIONS)}")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
