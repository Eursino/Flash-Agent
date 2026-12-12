"""入口脚本与 URL 诊断（v1.1 W3-7，R3 **m-6 / m-7**）。

**m-7**：``deploy/entrypoint-console.sh`` 的 shell 分支此前只有开发证据脚本
（``docs/evidence/v11_w3_ep/scripts/probe_entrypoint_dialect.py``），不进 CI。本文件把
「PATH shim」做法固化成 pytest：``python`` / ``uvicorn`` 换成记录型脚本，在矩阵里
真实执行入口，覆盖

- PostgreSQL DSN → 直接迁移 + 启动（入口不再调用 fsguard）；
- SQLite URL → **入口拒绝**（exit 2 + 指向 `scripts/migrate_sqlite_to_pg.py`）：
  SQLite 运行时在 W3-7/W4-6 退役后 `migrate_and_bootstrap.py` 只接受 postgresql，
  入口若继续放行 `sqlite*` 就是把死分支留给运维；
- 迁移失败 → 入口 fail-closed 退出，绝不起 uvicorn；
- 空串 / 未设置 / 只有空白 / 非法 scheme → exit 2 + 中文文案，无 traceback、不回显口令。

**m-6**：``scripts/migrate_and_bootstrap.py`` 对空串/非法 scheme 的
``FA_DATABASE_URL`` 优雅拒绝（明确中文 fail-closed 文案，而不是 SQLAlchemy
``Could not parse SQLAlchemy URL`` traceback）。

守卫本身的语义（网络盘拒绝、内存库豁免）仍由 ``tests/test_fs_guard.py`` 覆盖。
"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
ENTRYPOINT = ROOT / "deploy" / "entrypoint-console.sh"

PY_SHIM = """#!/bin/sh
printf 'python %s\\n' "$*" >> "$ENTRY_LOG"
case "$*" in
  *scripts/migrate_and_bootstrap.py*)
    if [ -n "${SHIM_MIGRATE_EXIT:-}" ]; then
      printf 'python-exit %s\\n' "$SHIM_MIGRATE_EXIT" >> "$ENTRY_LOG"
      exit "$SHIM_MIGRATE_EXIT"
    fi
    ;;
esac
exit 0
"""

UVICORN_SHIM = """#!/bin/sh
printf 'uvicorn %s\\n' "$*" >> "$ENTRY_LOG"
exit 0
"""

#: 一次性口令（不落仓库；断言输出里绝不出现）。
PG_PASSWORD = "W37-Only-Test-Dsn"


def _write_shims(base: Path) -> Path:
    bin_dir = base / "shim-bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    for name, body in (("python", PY_SHIM), ("uvicorn", UVICORN_SHIM)):
        path = bin_dir / name
        path.write_text(body, encoding="utf-8")
        path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return bin_dir


def _run_entrypoint(
    tmp_path: Path,
    *,
    database_url: str | None,
    extra_env: dict[str, str] | None = None,
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """执行入口脚本；``database_url=None`` 表示**完全不设置**该环境变量。"""
    shim_bin = _write_shims(tmp_path)
    log = tmp_path / "entrypoint.log"
    log.write_text("", encoding="utf-8")
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"PYTHONPATH", "FA_DATABASE_URL", "FA_DB_FS_GUARD_ENABLED"}
    }
    env.update(
        {
            "PATH": f"{shim_bin}:{env.get('PATH', '/usr/bin:/bin')}",
            "ENTRY_LOG": str(log),
            "PYTHONDONTWRITEBYTECODE": "1",
            "FA_BOOTSTRAP_ADMIN_USERNAME": "admin",
            "FA_BOOTSTRAP_ADMIN_PASSWORD": "",
        }
    )
    if database_url is not None:
        env["FA_DATABASE_URL"] = database_url
    if extra_env:
        env.update(extra_env)
    proc = subprocess.run(
        ["sh", str(ENTRYPOINT)],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    return proc, log.read_text(encoding="utf-8").splitlines()


def _combined(proc: subprocess.CompletedProcess[str]) -> str:
    return proc.stdout + proc.stderr


def _pg_dsn() -> str:
    return f"postgresql+psycopg://fa_probe:{PG_PASSWORD}@db.internal.invalid:5432/flash_agent"


def test_entrypoint_pg_dsn_skips_fsguard_and_reaches_migrate(tmp_path: Path) -> None:
    """PG DSN：入口不跑 fsguard，先迁移再启动 uvicorn（M-2 口径保持）。"""
    proc, steps = _run_entrypoint(tmp_path, database_url=_pg_dsn())

    assert proc.returncode == 0, _combined(proc)
    assert not any("console.db.fsguard" in line for line in steps), steps
    assert any("scripts/migrate_and_bootstrap.py" in line for line in steps), steps
    assert any(line.startswith("uvicorn ") for line in steps), steps
    # DSN 不能出现在入口输出里（口令/ userinfo）
    assert PG_PASSWORD not in _combined(proc)


def test_entrypoint_rejects_sqlite_url_and_points_to_import_tool(tmp_path: Path) -> None:
    """SQLite 运行时退役：入口对 `sqlite*` fail-closed，并指向存量导入工具。"""
    sqlite_url = f"sqlite:///{tmp_path / 'console.db'}"
    proc, steps = _run_entrypoint(tmp_path, database_url=sqlite_url)
    combined = _combined(proc)

    assert proc.returncode == 2, combined
    assert "不受支持" in proc.stderr, proc.stderr
    assert "SQLite 运行时已退役" in proc.stderr, proc.stderr
    assert "scripts/migrate_sqlite_to_pg.py" in proc.stderr, proc.stderr
    # 拒绝时绝不再跑到迁移/启动，也不回显 URL（可能带路径/口令）
    assert steps == [], steps
    assert sqlite_url not in combined
    assert "Traceback" not in combined


def test_entrypoint_fails_closed_when_migration_fails(tmp_path: Path) -> None:
    """迁移失败 → 入口以同码退出且**不**启动 uvicorn（set -e 语义）。"""
    proc, steps = _run_entrypoint(tmp_path, database_url=_pg_dsn(), extra_env={"SHIM_MIGRATE_EXIT": "7"})

    assert proc.returncode == 7, _combined(proc)
    assert any("python-exit 7" in line for line in steps), steps
    assert not any(line.startswith("uvicorn ") for line in steps), steps


def test_entrypoint_rejects_empty_database_url(tmp_path: Path) -> None:
    """m-6：``FA_DATABASE_URL=""``（已设置但为空）→ exit 2 + 明确文案，不落 traceback。"""
    proc, steps = _run_entrypoint(tmp_path, database_url="")

    assert proc.returncode == 2, _combined(proc)
    assert "FA_DATABASE_URL 为空" in proc.stderr, proc.stderr
    assert "Traceback" not in _combined(proc)
    assert steps == [], steps


def test_entrypoint_rejects_unset_database_url(tmp_path: Path) -> None:
    """m-6：变量完全未设置也不得报 ``parameter not set``（旧的 ``set -u`` 裸崩）。"""
    proc, steps = _run_entrypoint(tmp_path, database_url=None)

    assert proc.returncode == 2, _combined(proc)
    assert "FA_DATABASE_URL 为空" in proc.stderr, proc.stderr
    assert "parameter not set" not in _combined(proc)
    assert steps == [], steps


@pytest.mark.parametrize("raw", ["   ", "\t\n"])
def test_entrypoint_rejects_blank_database_url(tmp_path: Path, raw: str) -> None:
    """只有空白也按空串处理（不能落到「方言不受支持」的误导文案）。"""
    proc, steps = _run_entrypoint(tmp_path, database_url=raw)

    assert proc.returncode == 2, _combined(proc)
    assert "FA_DATABASE_URL 为空" in proc.stderr, proc.stderr
    assert steps == [], steps


@pytest.mark.parametrize(
    "url",
    [
        "mysql://fa_probe:secret@db.internal.invalid:3306/flash_agent",
        "oracle+oracledb://fa_probe:secret@db.internal.invalid/x",
        "not-a-url",
    ],
)
def test_entrypoint_rejects_unsupported_scheme_without_echoing_url(tmp_path: Path, url: str) -> None:
    """m-6：非法 scheme → exit 2 + 方言文案；URL 内容（口令）不回显。"""
    proc, steps = _run_entrypoint(tmp_path, database_url=url)
    combined = _combined(proc)

    assert proc.returncode == 2, combined
    assert "不受支持" in proc.stderr, proc.stderr
    assert "secret" not in combined
    assert url not in combined
    assert "Traceback" not in combined
    assert steps == [], steps


# --------------------------------------------------------------- m-6：迁移脚本侧
def _run_migrate(database_url: str) -> subprocess.CompletedProcess[str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"PYTHONPATH", "FA_DATABASE_URL", "FA_DB_FS_GUARD_ENABLED"}
    }
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "migrate_and_bootstrap.py"),
            "--database-url",
            database_url,
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )


@pytest.mark.parametrize("raw", ["", "   "])
def test_migrate_script_rejects_empty_url_with_chinese_message(raw: str) -> None:
    proc = _run_migrate(raw)
    combined = proc.stdout + proc.stderr

    assert proc.returncode == 2, combined
    assert "[db-url] ERROR" in proc.stderr, proc.stderr
    assert "为空" in proc.stderr, proc.stderr
    assert "Traceback" not in combined, combined


def test_migrate_script_rejects_unsupported_scheme_without_traceback() -> None:
    proc = _run_migrate("mysql://fa_probe:secret@db.internal.invalid:3306/flash_agent")
    combined = proc.stdout + proc.stderr

    assert proc.returncode == 2, combined
    assert "不受支持" in proc.stderr, proc.stderr
    assert "secret" not in combined, combined
    assert "Traceback" not in combined, combined


def test_migrate_script_rejects_unparsable_url_without_traceback() -> None:
    proc = _run_migrate("这不是一个 URL")
    combined = proc.stdout + proc.stderr

    assert proc.returncode == 2, combined
    assert "无法解析" in proc.stderr, proc.stderr
    assert "Traceback" not in combined, combined
