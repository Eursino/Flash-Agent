"""脚本「直接执行」回归（DEF-012）。

背景：``python scripts/migrate_and_bootstrap.py`` 会让 ``sys.path[0]`` 变成
``<repo>/scripts``（镜像里是 ``/app/scripts``），**不包含仓库根 / ``/app``**。
任何 ``console.*`` 延迟导入都会 ``ModuleNotFoundError``。pytest 以仓库根为
rootdir 运行，``console`` 天然可导入，所以进程内单测永远测不出这个缺陷。

本测试因此必须用 **子进程** 复刻 entrypoint 的真实执行方式：

* 命令：``<python> scripts/<script>.py ...``
* cwd：仓库根（模拟镜像 ``WORKDIR /app``）
* 环境：**清除 PYTHONPATH**（任何外部注入都不允许掩盖缺陷）

修复前 ``test_migrate_and_bootstrap_runs_without_pythonpath`` 必然失败
（``No module named 'console'``），修复后通过 —— 这是该缺陷的唯一有效回归。

DEF-012 快审（MINOR-01/02/03）后的强化：

* MINOR-01：``--help`` 在 argparse 处就退出，根本没走到 ``console.*`` 导入，
  对 DEF-012 **零区分力**（父提交上同样全绿）。现在三个脚本都走**真实执行路径**：
  迁移真跑、OpenAPI 真导出、备份演练真跑；另外补一条 AST 断言覆盖 ``scripts/`` 全目录
  （guard 必须先于项目内导入），这才是能证伪的实现不变式。
* MINOR-02：不再把口令字面量固化进 git，用每次运行生成的一次性随机口令。
* MINOR-03：``_local_temp_dir()`` 支持 ``FA_DEF012_TMPDIR`` 指定已知本地盘，并在
  ``FA_DEF012_REQUIRE_TESTS=1`` 时**不许 skip**（CI 上根盘是网络盘时不让回归静默失效）。
"""

from __future__ import annotations

import ast
import os
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

# 顶层 scripts/*.py 中「直接被 entrypoint / 运维人员执行」且会 import console.* 的脚本。
# probe_* 属于证据脚本（在 main() 内按 --root 动态插 path），不在此列。
DIRECT_EXEC_SCRIPTS = [
    "migrate_and_bootstrap.py",
    "backup_restore_drill.py",
    "export_openapi.py",
]

#: 项目内包：这些顶层包只能通过仓库根可导入。
PROJECT_PACKAGES = frozenset({"console", "shared", "runtime", "node", "mocks"})


def _entrypoint_env() -> dict[str, str]:
    """entrypoint 同款环境：不允许 PYTHONPATH 帮忙。"""
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    return env


def _run(argv: list[str], timeout: int = 300,
         env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        cwd=ROOT,
        env=env or _entrypoint_env(),
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _ephemeral_password() -> str:
    """MINOR-02：一次性随机口令（不再把口令字面量写进仓库）。"""
    return f"Def012-{secrets.token_urlsafe(18)}"


def _local_temp_dir():
    """开一个「本地盘」临时目录。

    启动守卫（``console/db/fsguard.py``）会拒绝把热库放在 NFS/网络盘上，这是
    有意为之的 fail-closed 行为，与本缺陷无关；因此这里先用同一守卫探测。

    MINOR-03：候选目录依次为 ``FA_DEF012_TMPDIR``（显式指定，CI 用）、``/tmp``、
    cwd 下的 ``var/``；全部不可用时：
    * ``FA_DEF012_REQUIRE_TESTS=1`` → **失败**（不允许静默 skip）；
    * 否则 skip，并在 skip 原因里写清探测过哪些目录。
    """
    from console.db.fsguard import StorageFilesystemError, assert_database_storage_local

    candidates: list[Path] = []
    explicit = os.environ.get("FA_DEF012_TMPDIR")
    if explicit:
        candidates.append(Path(explicit))
    candidates.extend([Path("/tmp"), ROOT / "var" / "tmp"])
    tried: list[str] = []
    for base in candidates:
        tried.append(str(base))
        try:
            base.mkdir(parents=True, exist_ok=True)
            path = Path(tempfile.mkdtemp(prefix="fa-def012-", dir=base))
        except OSError:
            continue
        try:
            assert_database_storage_local(f"sqlite:///{path / 'probe.db'}")
        except StorageFilesystemError:
            shutil.rmtree(path, ignore_errors=True)
            continue
        return path
    reason = f"没有可用于热库的本地盘临时目录（已探测 {tried}；可用 FA_DEF012_TMPDIR 指定）"
    if os.environ.get("FA_DEF012_REQUIRE_TESTS") == "1":
        pytest.fail(reason)
    pytest.skip(reason)


def test_migrate_and_bootstrap_runs_without_pythonpath() -> None:
    """entrypoint 的真实调用：无 PYTHONPATH、cwd=/app、直接执行脚本文件。"""
    workdir = _local_temp_dir()
    assert workdir is not None  # 供类型检查器收窄（pytest.skip 会抛异常）
    try:
        db_path = workdir / "console.db"
        proc = _run(
            [
                sys.executable,
                "scripts/migrate_and_bootstrap.py",
                "--database-url",
                f"sqlite:///{db_path}",
                "--admin-username",
                "admin",
                "--admin-password",
                _ephemeral_password(),
            ]
        )
        combined = f"{proc.stdout}\n{proc.stderr}"
        assert "ModuleNotFoundError" not in combined, combined[-4000:]
        assert proc.returncode == 0, f"exit={proc.returncode}\n{combined[-4000:]}"
        assert "迁移完成" in proc.stdout, proc.stdout[-2000:]
        assert db_path.exists() and db_path.stat().st_size > 0
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def test_cli_database_url_wins_over_env() -> None:
    """``--database-url`` 必须压过 ``FA_DATABASE_URL``（env.py 优先级陷阱）。

    镜像里 ``FA_DATABASE_URL`` 恒有值（Dockerfile ENV）。若脚本只写 alembic.ini，
    env.py 会按「``-x db_url`` > FA_DATABASE_URL > ini」取到 env 的值：迁移写入 A 库、
    bootstrap 写 B 库 → ``no such table: fa_roles``（docker 跑人类复现命令时实测）。
    """
    workdir = _local_temp_dir()
    assert workdir is not None
    cli_db = workdir / "cli.db"
    env_db = workdir / "env.db"
    try:
        env = _entrypoint_env()
        env["FA_DATABASE_URL"] = f"sqlite:///{env_db}"
        proc = _run(
            [
                sys.executable,
                "scripts/migrate_and_bootstrap.py",
                "--database-url",
                f"sqlite:///{cli_db}",
                "--admin-username",
                "admin",
                "--admin-password",
                _ephemeral_password(),
            ],
            env=env,
        )
        combined = f"{proc.stdout}\n{proc.stderr}"
        assert proc.returncode == 0, f"exit={proc.returncode}\n{combined[-4000:]}"
        assert "迁移完成" in proc.stdout, proc.stdout[-2000:]
        # 迁移必须落在 --database-url 指向的库，而不是 FA_DATABASE_URL 指向的库
        assert cli_db.exists() and cli_db.stat().st_size > 0
        assert not env_db.exists(), "FA_DATABASE_URL 指向的库被写入了（--database-url 被覆盖）"
        with sqlite3.connect(cli_db) as conn:
            names = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "fa_roles" in names, sorted(names)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def test_export_openapi_runs_without_pythonpath() -> None:
    """MINOR-01：真实执行 ``export_openapi.py``（``--help`` 到不了导入语句）。"""
    workdir = _local_temp_dir()
    assert workdir is not None
    try:
        project_out = workdir / "openapi.json"
        repo_out = workdir / "openapi_repo.json"
        proc = _run(
            [
                sys.executable,
                "scripts/export_openapi.py",
                "--output",
                str(project_out),
                "--repo-output",
                str(repo_out),
            ]
        )
        combined = f"{proc.stdout}\n{proc.stderr}"
        assert "ModuleNotFoundError" not in combined, combined[-4000:]
        assert proc.returncode == 0, f"exit={proc.returncode}\n{combined[-4000:]}"
        # 真的导出了契约（不只是没崩）
        assert project_out.exists() and repo_out.exists()
        assert '"paths"' in project_out.read_text(encoding="utf-8")
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def test_backup_restore_drill_runs_without_pythonpath() -> None:
    """MINOR-01：真实执行 ``backup_restore_drill.py``（全链路演练，退出码 0）。"""
    workdir = _local_temp_dir()
    assert workdir is not None
    try:
        drill_dir = workdir / "drill"
        report = workdir / "drill_report.json"
        proc = _run(
            [
                sys.executable,
                "scripts/backup_restore_drill.py",
                "--workdir",
                str(drill_dir),
                "--report",
                str(report),
            ],
            timeout=600,
        )
        combined = f"{proc.stdout}\n{proc.stderr}"
        assert "ModuleNotFoundError" not in combined, combined[-4000:]
        assert proc.returncode == 0, f"exit={proc.returncode}\n{combined[-4000:]}"
        assert report.exists(), "演练报告未生成"
        assert '"passed": true' in report.read_text(encoding="utf-8").replace("True", "true")
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def _script_files() -> list[Path]:
    return sorted(
        path for path in (ROOT / "scripts").rglob("*.py") if path.is_file()
    )


def _project_import_lines(tree: ast.AST) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if root in PROJECT_PACKAGES:
                    found.append((node.lineno, alias.name))
        elif isinstance(node, ast.ImportFrom):
            if node.level:  # 相对导入
                continue
            root = (node.module or "").split(".")[0]
            if root in PROJECT_PACKAGES:
                found.append((node.lineno, node.module or ""))
    return found


def _sys_path_guard_line(tree: ast.AST) -> int | None:
    """最早一处 ``sys.path.insert(...)`` 的行号（DEF-012 的引导写法）。"""
    lines: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not isinstance(func, ast.Attribute) or func.attr not in {"insert", "append"}:
            continue
        value = func.value
        if (
            isinstance(value, ast.Attribute)
            and value.attr == "path"
            and isinstance(value.value, ast.Name)
            and value.value.id == "sys"
        ):
            lines.append(node.lineno)
    return min(lines) if lines else None


def test_all_scripts_insert_repo_root_before_project_imports() -> None:
    """MINOR-01：``scripts/`` 全目录的实现不变式 —— guard 必须先于项目内导入。

    这是对「--help 用例无区分力」的替代：静态判定不看执行到哪一行，只要求
    ``sys.path.insert(...)`` 出现在**所有** ``console/shared/runtime/node/mocks`` 导入之前。
    任何脚本删掉引导块、或把导入挪到引导之前，这里都会失败。
    """
    assert _script_files(), "scripts/ 下没有找到任何脚本"
    problems: list[str] = []
    for path in _script_files():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        imports = _project_import_lines(tree)
        if not imports:
            continue
        guard = _sys_path_guard_line(tree)
        first_import = min(line for line, _ in imports)
        if guard is None:
            problems.append(f"{path.relative_to(ROOT)}: 无 sys.path 引导，最早项目导入 line {first_import}")
        elif guard > first_import:
            problems.append(
                f"{path.relative_to(ROOT)}: 引导 line {guard} 晚于项目导入 line {first_import}"
            )
    assert not problems, "脚本缺少 sys.path 引导（DEF-012）：\n" + "\n".join(problems)


@pytest.mark.parametrize("script", DIRECT_EXEC_SCRIPTS)
def test_direct_exec_scripts_expose_cli(script: str) -> None:
    """保留一条轻量冒烟：三个脚本都能以 ``--help`` 启动（不替代上面的真实执行）。"""
    proc = _run([sys.executable, f"scripts/{script}", "--help"], timeout=120)
    combined = f"{proc.stdout}\n{proc.stderr}"
    assert "ModuleNotFoundError" not in combined, f"{script}:\n{combined[-4000:]}"
    assert proc.returncode == 0, f"{script} exit={proc.returncode}\n{combined[-4000:]}"
