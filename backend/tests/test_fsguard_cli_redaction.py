"""fsguard 出口脱敏 + PG 入口分流的**跨矩阵**回归（v1.1 W3-ep：B-2 / M-2 / m-5）。

为什么单独一个文件（m-5）：``tests/test_fs_guard.py`` 整个文件标了 ``sqlite_only``，
PG 全量矩阵会把它整个排除；B-1 的 ``test_startup_log_uses_redacted_dsn`` 在 SQLite
矩阵里又因为 SQLite DSN 天然没有口令而**空转**（``if password:`` 之后一句不执行）。
本文件因此：

* 不标方言标记 → SQLite / PG 两条矩阵都会跑；
* 自带**合成口令**（不是 SQLite 那种无口令 DSN），所以两条矩阵里断言都是实的（非空转）；
* 用**子进程**跑 ``python -m console.db.fsguard``，复刻 entrypoint 的真实调用方式
  （logging 的 lastResort stderr、``print`` 的 stdout 都算泄漏面，进程内 caplog 抓不全）。

覆盖点：

- B-2：逃生阀 ``FA_DB_FS_GUARD_ENABLED=0`` + 带口令 PG DSN → stdout/stderr 口令 0 命中、
  无 ``user:pass@``（修复前 fsguard.py:331-338 的 WARNING 与 :426 的 SKIP 各命中 1 次）；
- M-2（W4-6 后口径）：``scripts/migrate_and_bootstrap.py`` **只接受** postgresql 且
  **完全不调用** fsguard；``sqlite*`` URL 在方言闸 exit 2 并指向存量导入工具
  （``scripts/migrate_sqlite_to_pg.py``），不会落到 Alembic/守卫；
- 分流口径：``fsguard.is_sqlite_url`` 仍是「``sqlite*`` 前缀 + 去空白」判定（W4-6 后入口
  已直接拒绝 ``sqlite*``，该判定保留给导入工具/CLI 使用，语义不变）。
"""

from __future__ import annotations

import os
import secrets
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
FSGUARD_LOGGER = "flashagent.console.db.fsguard"


def _cli_env() -> dict[str, str]:
    """entrypoint 同款环境：不允许外部 PYTHONPATH 帮 ``-m`` 找包。"""
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["FA_DB_FS_GUARD_ENABLED"] = "0"
    return env


def _run_fsguard_cli(database_url: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "console.db.fsguard", "--database-url", database_url],
        cwd=ROOT,
        env=_cli_env(),
        capture_output=True,
        text=True,
        timeout=180,
    )


# ---------------------------------------------------------------- B-2：CLI 出口脱敏
@pytest.mark.parametrize("scheme", ["postgresql+psycopg", "postgresql"])
def test_fsguard_cli_escape_hatch_does_not_leak_dsn_password(scheme: str) -> None:
    """B-2：逃生阀路径下 CLI 输出不得出现 DSN 口令 / ``user:pass@``。

    随机口令避免与日志里其它文本偶然相同（否则 ``in`` 判定会假绿/假红）。
    """
    password = "B2-" + secrets.token_hex(12) + "!x"
    user = "fa_redact_probe"
    dsn = f"{scheme}://{user}:{password}@db.internal.invalid:5432/flash_agent?sslmode=disable"

    proc = _run_fsguard_cli(dsn)
    stdout, stderr = proc.stdout, proc.stderr
    combined = stdout + stderr

    assert proc.returncode == 0, f"逃生阀应放行（exit 0），实际 {proc.returncode}\n{combined}"
    # 逃生阀确实生效（不是碰巧走了别的分支）
    assert "SKIP" in stdout, stdout
    assert "guard-disabled" in stdout, stdout
    assert "FA_DB_FS_GUARD_ENABLED=0" in stderr, stderr  # WARNING 仍在，只是脱敏
    # 泄漏断言（修复前 2 处命中：WARNING + SKIP 各 1）
    assert password not in combined, combined
    assert f"{user}:{password}@" not in combined, combined
    assert f"{user}:" not in combined, "userinfo 未整体抹掉：\n" + combined
    # 仍要保留可排障的信息（host:port/path），不要「脱敏到没线索」
    assert "db.internal.invalid:5432/flash_agent" in stdout, stdout


def test_fsguard_cli_guard_enabled_pg_dsn_fails_closed_without_leaking() -> None:
    """守卫开着 + PG DSN：fail-closed exit 1，且错误信息不含口令（当前方言名足够排障）。"""
    password = "B2f-" + secrets.token_hex(12)
    dsn = f"postgresql+psycopg://fa_probe:{password}@db.internal.invalid:5432/flash_agent"

    env = _cli_env()
    env.pop("FA_DB_FS_GUARD_ENABLED")
    proc = subprocess.run(
        [sys.executable, "-m", "console.db.fsguard", "--database-url", dsn],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    combined = proc.stdout + proc.stderr
    assert proc.returncode == 1, combined
    assert "仅支持 SQLite" in proc.stderr, proc.stderr
    assert password not in combined, combined
    assert "fa_probe:" not in combined, combined


# ---------------------------------------------------------------- M-2：迁移脚本分流
def test_is_sqlite_url_matches_historical_sqlite_prefix() -> None:
    """``is_sqlite_url`` 保留「``sqlite*`` 前缀 + 去空白」口径（入口已改为拒绝 sqlite*，判定供导入工具用）。"""
    from console.db.fsguard import is_sqlite_url

    assert is_sqlite_url("sqlite:////data/flash_agent_console.db")
    assert is_sqlite_url("sqlite:///./var/x.db")
    assert is_sqlite_url("sqlite+pysqlite:////data/x.db")
    assert is_sqlite_url("  SQLITE:////data/x.db  ")
    assert not is_sqlite_url("postgresql+psycopg://u:p@h:5432/db")
    assert not is_sqlite_url("")
    assert not is_sqlite_url(None)  # type: ignore[arg-type]


def test_migrate_script_does_not_call_fsguard_on_pg_dsn(monkeypatch, capsys, pg_schema: str) -> None:
    """M-2：PG DSN 下迁移脚本不得调用只认 SQLite 的存储守卫（fsguard 已随 W4-6 收敛为导入工具 CLI）。

    v1.1 W4-3b：迁移入口新增「迁移前预检 + 会话级 advisory lock」，两者都需要**真实可达**的
    PG（不可达库现在按设计 fail-closed `exit 2`，见裁决选项 1 第 3 条）。因此本用例改用
    隔离 schema 的真实 DSN：预检与取锁都真跑，`command.upgrade` / bootstrap 仍被 mock
    （本用例只关心「PG 路径不碰 fsguard」）。
    """
    from console.db import base as db_base
    from console.db import bootstrap as bootstrap_module
    from console.db import fsguard
    from scripts import migrate_and_bootstrap
    from tests.conftest import pg_url_for_schema

    calls: dict[str, object] = {}

    class _Session:
        def __enter__(self) -> _Session:
            return self

        def __exit__(self, *_exc) -> bool:
            return False

        def commit(self) -> None:
            calls["committed"] = True

    monkeypatch.setattr(
        fsguard,
        "assert_database_storage_local",
        lambda *a, **k: pytest.fail("PG 路径不得调用 fsguard（只认 SQLite 的存储守卫）"),
    )
    def _fake_engine(url: str) -> object:
        calls["engine_url"] = url
        return object()

    monkeypatch.setattr(
        migrate_and_bootstrap.command, "upgrade", lambda cfg, rev: calls.setdefault("upgrade", rev)
    )
    monkeypatch.setattr(db_base, "create_db_engine", _fake_engine)
    monkeypatch.setattr(db_base, "create_session_factory", lambda engine: _Session)
    monkeypatch.setattr(
        bootstrap_module,
        "bootstrap",
        lambda session, admin_username=None, admin_password=None: SimpleNamespace(
            roles_created=6, admin_created=True, admin_username="admin"
        ),
    )

    dsn = pg_url_for_schema(pg_schema)
    code = migrate_and_bootstrap.main(
        ["--database-url", dsn, "--admin-username", "admin", "--admin-password", "pw"]
    )

    err = capsys.readouterr().err
    assert code == 0, err
    assert calls["upgrade"] == "head"
    # 入口级的方言闸只认 SQLite 历史库；PG 路径既不守卫也不打 fsguard 的 SKIP 日志
    assert "fsguard" not in err.lower()


def test_migrate_script_rejects_sqlite_dsn_before_guard_or_migration(monkeypatch, tmp_path, capsys) -> None:
    """SQLite 已退役：迁移脚本在**方言闸**就 exit 2（不再走 fsguard，也不跑 Alembic）。"""
    from console.db import fsguard
    from scripts import migrate_and_bootstrap

    monkeypatch.setattr(
        fsguard,
        "assert_database_storage_local",
        lambda *a, **k: pytest.fail("SQLite 退役后迁移脚本不应再调用 fsguard"),
    )
    code = migrate_and_bootstrap.main(["--database-url", f"sqlite:///{tmp_path / 'console.db'}"])
    err = capsys.readouterr().err

    assert code == 2
    assert "[db-url] ERROR" in err
    assert "不受支持" in err
    assert "SQLite 已退役" in err
    assert "migrate_sqlite_to_pg.py" in err
