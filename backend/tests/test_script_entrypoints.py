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
"""

from __future__ import annotations

import os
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


def _entrypoint_env() -> dict[str, str]:
    """entrypoint 同款环境：不允许 PYTHONPATH 帮忙。"""
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    return env


def _run(argv: list[str], timeout: int = 300) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        cwd=ROOT,
        env=_entrypoint_env(),
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _local_temp_dir() -> Path | None:
    """开一个「本地盘」临时目录。

    启动守卫（``console/db/fsguard.py``）会拒绝把热库放在 NFS/网络盘上，这是
    有意为之的 fail-closed 行为，与本缺陷无关；因此这里先用同一守卫探测，
    找不到本地盘目录时让用例 skip（而不是把守卫的正常拒绝误报成回归失败）。
    """
    from console.db.fsguard import StorageFilesystemError, assert_database_storage_local

    for base in ("/tmp",):
        try:
            path = Path(tempfile.mkdtemp(prefix="fa-def012-", dir=base))
        except OSError:
            continue
        try:
            assert_database_storage_local(f"sqlite:///{path / 'probe.db'}")
        except StorageFilesystemError:
            shutil.rmtree(path, ignore_errors=True)
            continue
        return path
    return None


def test_migrate_and_bootstrap_runs_without_pythonpath() -> None:
    """entrypoint 的真实调用：无 PYTHONPATH、cwd=/app、直接执行脚本文件。"""
    workdir = _local_temp_dir()
    if workdir is None:
        pytest.skip("本机没有可用于热库的本地盘临时目录（fsguard 会拒绝网络盘）")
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
                "Passw0rd!2026",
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
    if workdir is None:
        pytest.skip("本机没有可用于热库的本地盘临时目录（fsguard 会拒绝网络盘）")
    assert workdir is not None
    cli_db = workdir / "cli.db"
    env_db = workdir / "env.db"
    try:
        env = _entrypoint_env()
        env["FA_DATABASE_URL"] = f"sqlite:///{env_db}"
        proc = subprocess.run(
            [
                sys.executable,
                "scripts/migrate_and_bootstrap.py",
                "--database-url",
                f"sqlite:///{cli_db}",
                "--admin-username",
                "admin",
                "--admin-password",
                "Passw0rd!2026",
            ],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=300,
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


@pytest.mark.parametrize("script", DIRECT_EXEC_SCRIPTS)
def test_direct_exec_scripts_can_import_console(script: str) -> None:
    """所有「直接执行 + import console」的脚本都必须自带 sys.path 引导。

    ``--help`` 会在 argparse 处退出，但足以证明脚本在 import 阶段就能找到
    ``console``（DEF-012 的失败点就在 import 阶段）。
    """

    proc = _run([sys.executable, f"scripts/{script}", "--help"], timeout=120)
    combined = f"{proc.stdout}\n{proc.stderr}"
    assert "ModuleNotFoundError" not in combined, f"{script}:\n{combined[-4000:]}"
    assert proc.returncode == 0, f"{script} exit={proc.returncode}\n{combined[-4000:]}"
