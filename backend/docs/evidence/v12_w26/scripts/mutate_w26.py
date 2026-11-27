"""W2-6 变异矩阵：对已提交树逐条注入缺陷 → 跑本卡用例 → 还原。

用法（在某个 pristine 副本根目录执行）::

    python mutate_w26.py --root <copy> --only m1,m3,m5

每条变异只做一次**文本替换**（old 必须唯一命中），跑完立刻用原文件覆盖还原。
输出 ``MUT <id> <name> failed=<n> passed=<n> exit=<code>``，供汇总。
"""
from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
from pathlib import Path

PYTHON = "/opt/data/projects/flash-agent/backend/flash-agent-backend/.venv/bin/python"
TEST_FILE = "tests/test_v12_w26_deprovision_purge.py"

SVC = "console/services/deprovision_service.py"
OPS = "console/api/routes/ops.py"
FLEET = "console/api/routes/fleet.py"
PLANE = "console/control/plane.py"

MUTATIONS: list[tuple[str, str, str, str, str]] = [
    ("m1", "卷默认保留被反转（默认 remove_volumes=True）", SVC,
     '    remove_volumes = body.get("remove_volumes", False)',
     '    remove_volumes = body.get("remove_volumes", True)'),
    ("m2", "remove_volumes=false 时给出卷名不再拒绝", SVC,
     "    if not remove_volumes and names:\n        # 卷默认保留：给了卷名却没说删卷，属于语义歧义 —— 明确拒绝而不是猜。",
     "    if False and not remove_volumes and names:\n        # 卷默认保留：给了卷名却没说删卷，属于语义歧义 —— 明确拒绝而不是猜。"),
    ("m3", "卷归属校验失效（允许删别人的卷）", SVC,
     "        foreign = [name for name in names if name not in owned]",
     "        foreign = [name for name in names if name not in owned and False]"),
    ("m4", "删卷不再要求二次确认", OPS,
     "    if intent.remove_volumes:\n        confirmation = confirmation_service.enforce(",
     "    if False and intent.remove_volumes:\n        confirmation = confirmation_service.enforce("),
    ("m5", "在线机器可直接 deprovision（先注销闸失效）", SVC,
     "    if runtime.status in ALLOWED_RUNTIME_STATUSES:\n        return",
     "    if True:\n        return"),
    ("m6", "拒绝时不给人工作业命令（人工回退失效）", SVC,
     '    fallback = manual_command(runtime_id, remove_volumes=remove_volumes,\n'
     '                              volume_names=volume_names)',
     '    fallback = ""'),
    ("m7", "purge 不再拦「容器可能还在」", FLEET,
     "    if state.may_exist and not force:",
     "    if False and state.may_exist and not force:"),
    ("m8", "force purge 不再要求超管", SVC,
     "    if RoleCode.SYSTEM_ADMIN not in roles:",
     "    if False and RoleCode.SYSTEM_ADMIN not in roles:"),
    ("m9", "force purge 不再二次确认/不写 purge_force 审计", FLEET,
     "    if force:\n        # 超管 + 二次确认（D8）：制造孤儿容器要有人为后果负责，且摘要绑定当前判定。",
     "    if False:\n        # 超管 + 二次确认（D8）：制造孤儿容器要有人为后果负责，且摘要绑定当前判定。"),
    ("m10", "下发给 Node 的 deprovision 段不再过滤未知键", SVC,
     "    return {key: section[key] for key in DEPROVISION_PAYLOAD_KEYS if key in section}",
     "    return dict(section)"),
    ("m11", "deprovision 成功后仍判定容器存在（purge 永久 409）", SVC,
     "        presence = PRESENCE_DEPROVISIONED",
     "        presence = PRESENCE_PROVISIONED"),
    ("m12", "幂等重放判定被移除（重放再要一次确认）", OPS,
     "    if replayed_op is not None:\n        response.status_code = 200\n"
     "        return ok(request, _operation_dict(replayed_op))\n\n"
     "    def _deny(exc: ApiError) -> None:\n        deprovision_service.audit_denied(",
     "    if False and replayed_op is not None:\n        response.status_code = 200\n"
     "        return ok(request, _operation_dict(replayed_op))\n\n"
     "    def _deny(exc: ApiError) -> None:\n        deprovision_service.audit_denied("),
    ("m13", "双权限退化成只校验 runtime 权限", OPS,
     "        principal.require_scoped(Permission.NODES_WRITE, resolve_node_scope_chain(db, node.id))\n    except ApiError as exc:\n        _deny(exc)\n        raise\n\n    state = deprovision_service.container_state(db, runtime_id)",
     "        pass\n    except ApiError as exc:\n        _deny(exc)\n        raise\n\n    state = deprovision_service.container_state(db, runtime_id)"),
    ("m14", "删卷时不再下发卷名（Node 侧删卷失效）", SVC,
     '    if intent.volume_names:\n        section["volume_names"] = list(intent.volume_names)',
     '    if False and intent.volume_names:\n        section["volume_names"] = list(intent.volume_names)'),
]


def run_one(root: Path, mutation: tuple[str, str, str, str, str]) -> dict:
    mid, name, rel, old, new = mutation
    path = root / rel
    original = path.read_text(encoding="utf-8")
    if original.count(old) != 1:
        return {"id": mid, "name": name, "status": f"BAD_PATTERN count={original.count(old)}"}
    backup = path.with_suffix(path.suffix + ".orig")
    shutil.copyfile(path, backup)
    try:
        path.write_text(original.replace(old, new), encoding="utf-8")
        env = {
            "PATH": "/usr/bin:/bin",
            "FA_TEST_DB_DIALECT": "postgres",
            "PYTHONPATH": str(root),
            "HOME": "/opt/data",
        }
        pg_env = Path("/opt/data/projects/flash-agent/secret/pg.env")
        values: dict[str, str] = {}
        for line in pg_env.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.strip().startswith("#"):
                key, value = line.split("=", 1)
                values[key.strip()] = value.strip()
        env["FA_TEST_PG_URL"] = (
            f"postgresql+psycopg://{values['PG_OWNER_USER']}:{values['PG_OWNER_PASSWORD']}"
            f"@{values['PG_HOST']}:{values['PG_PORT']}/{values['PG_DATABASE']}?sslmode=disable"
        )
        proc = subprocess.run(
            [PYTHON, "-m", "pytest", "-o", "addopts=", "-q", TEST_FILE],
            cwd=str(root), env=env, capture_output=True, text=True, timeout=1800,
        )
        tail = proc.stdout.strip().splitlines()[-1] if proc.stdout.strip() else ""
        failed = 0
        match = re.search(r"(\d+) failed", proc.stdout)
        if match:
            failed = int(match.group(1))
        passed = 0
        match = re.search(r"(\d+) passed", proc.stdout)
        if match:
            passed = int(match.group(1))
        return {"id": mid, "name": name, "failed": failed, "passed": passed,
                "exit": proc.returncode, "summary": tail, "status": "done"}
    finally:
        shutil.copyfile(backup, path)
        backup.unlink()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True)
    parser.add_argument("--only", default="")
    args = parser.parse_args(argv)
    root = Path(args.root)
    wanted = {item.strip() for item in args.only.split(",") if item.strip()}
    selection = [m for m in MUTATIONS if not wanted or m[0] in wanted]
    for mutation in selection:
        result = run_one(root, mutation)
        print(f"MUT {result}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
