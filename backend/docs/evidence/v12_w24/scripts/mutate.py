"""W2-4 变异测试：对 ad33083 逐条注入缺陷，跑证伪用例集，要求每条都变红。"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

REPO = Path("/opt/data/projects/flash-agent/backend/flash-agent-backend")
WT = REPO / ".worktrees/t_f316d40e"
PY = REPO / ".venv/bin/python"
ROOT = Path("/opt/data/profiles/backend_dev/cache/scratch/w24_ev")
BASE_COMMIT = "ab869c4"   # W2-3 tip（本卡基线）
HEAD_COMMIT = "ad33083"   # 本卡代码提交
TEST_FILE = "tests/test_v12_w24_runtime_registry.py"

MUTATIONS = [
    (
        "M1_registry_priority_inverted",
        "node/supervisor.py",
        [("            if binding is not None:", "            if binding is not None and not self.config.fallback_container_enabled:")],
    ),
    (
        "M2_fallback_disabled",
        "node/supervisor.py",
        [("            elif self.config.fallback_container_enabled and self.config.container:",
          "            elif False:")],
    ),
    (
        "M3_label_guard_ignores_runtime",
        "node/control_client.py",
        [("                        runtime_id=runtime_id,\n                        allow_missing=action == \"deprovision\",",
          "                        runtime_id=None,\n                        allow_missing=action == \"deprovision\",")],
    ),
    (
        "M4_deprovision_name_guard_removed",
        "node/supervisor.py",
        [("            declared = str(dep.get(\"container_name\") or \"\").strip()\n"
          "            if target is not None and declared and declared != target.container:\n"
          "                raise CommandRejected(\n"
          "                    f\"容器名与 runtime_id 寻址不一致（{declared} ≠ {target.container}），\"\n"
          "                    \"拒绝执行（防越权）\"\n"
          "                )",
          "            declared = \"\""),
         ("        declared = str(payload.get(\"container_name\") or \"\").strip()\n"
          "        if declared and declared != target.container:\n"
          "            raise CommandRejected(\n"
          "                f\"容器名与 runtime_id 寻址不一致（{declared} ≠ {target.container}），拒绝执行（防越权）\"\n"
          "            )",
          "        declared = \"\"")],
    ),
    (
        "M5_duplicate_binding_allowed",
        "node/runtime_registry.py",
        [("                if other_id != rid and binding.container == name:", "                if False:")],
    ),
    (
        "M6_corrupt_registry_silently_reset",
        "node/runtime_registry.py",
        [("        try:\n            payload = json.loads(raw)\n        except ValueError as exc:\n"
          "            raise RuntimeRegistryError(\n"
          "                f\"注册表 JSON 损坏（{self._path}），fail-closed 拒绝启动: {exc}\"\n"
          "            ) from exc",
          "        try:\n            payload = json.loads(raw)\n        except ValueError:\n"
          "            payload = {\"version\": REGISTRY_VERSION, \"runtimes\": {}}")],
    ),
    (
        "M7_provision_skips_registry_write",
        "node/control_client.py",
        [("                if result.ok:\n                    result = self._record_provision_binding(result, runtime_id)",
          "                if False:\n                    result = self._record_provision_binding(result, runtime_id)")],
    ),
    (
        "M8_registry_file_mode_0644",
        "node/runtime_registry.py",
        [("            os.chmod(tmp, 0o600)", "            os.chmod(tmp, 0o644)")],
    ),
    (
        "M9_capacity_count_always_zero",
        "node/runtime_registry.py",
        [("            if not exclude_runtime_id:\n                return len(self._bindings)",
          "            if not exclude_runtime_id:\n                return 0")],
    ),
    (
        "M10_deprovision_skips_unregister",
        "node/supervisor.py",
        [("                unregistered = registry.unregister(target.runtime_id)",
          "                unregistered = False")],
    ),
]


def export(commit: str, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        ["git", "-C", str(REPO), "archive", commit], capture_output=True, check=True
    )
    with tempfile.NamedTemporaryFile(suffix=".tar") as handle:
        handle.write(proc.stdout)
        handle.flush()
        with tarfile.open(handle.name) as tar:
            tar.extractall(dest)


def run_tests(workdir: Path, extra_args: list[str]) -> tuple[int, str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(workdir)
    proc = subprocess.run(
        [str(PY), "-m", "pytest", "-o", "addopts=", *extra_args, TEST_FILE, "-q"],
        cwd=workdir, env=env, capture_output=True, text=True,
    )
    tail = [line for line in proc.stdout.strip().splitlines() if line.strip()][-1:] or [""]
    return proc.returncode, tail[0], proc.stdout + proc.stderr


def main() -> int:
    ROOT.mkdir(parents=True, exist_ok=True)
    logs = ROOT / "logs"
    shutil.rmtree(logs, ignore_errors=True)
    logs.mkdir(parents=True, exist_ok=True)
    results: list[dict] = []

    baseline = ROOT / "baseline_ab869c4"
    shutil.rmtree(baseline, ignore_errors=True)
    export(BASE_COMMIT, baseline)
    # 证伪用例是**本卡新增**的：把用例拷进基线树再跑，证明「旧代码 + 新用例 = 红」。
    shutil.copy2(WT / TEST_FILE, baseline / TEST_FILE)
    code, line, log = run_tests(baseline, [])
    (logs / "baseline_ab869c4.log").write_text(log, encoding="utf-8")
    results.append({"id": "baseline_ab869c4", "returncode": code, "summary": line,
                    "killed": code != 0})
    print(json.dumps(results[-1], ensure_ascii=False))

    for name, relpath, edits in MUTATIONS:
        target_dir = ROOT / name
        shutil.rmtree(target_dir, ignore_errors=True)
        export(HEAD_COMMIT, target_dir)
        path = target_dir / relpath
        text = path.read_text(encoding="utf-8")
        for old, new in edits:
            if text.count(old) != 1:
                print(f"{name}: 变异锚点命中 {text.count(old)} 次（期望 1）: {relpath}")
                return 2
            text = text.replace(old, new)
        path.write_text(text, encoding="utf-8")
        code, line, log = run_tests(target_dir, [])
        (logs / f"{name}.log").write_text(log, encoding="utf-8")
        entry = {"id": name, "file": relpath, "returncode": code,
                 "summary": line, "killed": code != 0}
        results.append(entry)
        print(json.dumps(entry, ensure_ascii=False))

    summary_path = ROOT / "mutation_summary.json"
    summary_path.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    survivors = [entry["id"] for entry in results if not entry["killed"]]
    print("SURVIVORS:", survivors)
    return 0 if not survivors else 1


if __name__ == "__main__":
    sys.exit(main())
