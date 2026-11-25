"""迁移入口 ``pg_advisory_lock`` 单迁移者（v1.1 W4-3b，设计 §8 / 裁决选项 1）。

覆盖四项验收：

1. 固定 key 是设计常量 ``0x46414D4947524154``，且 > 2^31-1（与运行期
   ``pg_advisory_xact_lock(hashtext(text))`` 的 int4 空间零碰撞）；
2. **子进程级并发**：两个进程同库同 fresh schema 同时启动
   ``scripts/migrate_and_bootstrap.py`` → 均 exit 0、恰一个执行 DDL 迁移、
   另一个在 head 上跳过 upgrade、0 重复迁移 / 0 未知错误、schema 恰好一份；
3. **锁语义**：手工持锁时迁移子进程真的**阻塞在同一个 key 上**（``pg_locks``
   ``granted=false`` 且解码出的 key 相同），释放后立即完成；
4. **迁移前预检 fail-closed**：版本过低 / 缺必需扩展 / 库不可达 → exit 2 +
   中文文案，且**不回显 URL**（口令不出现）。

用例全部用**子进程**（不是 in-process 调用 ``main()``）：会话级 advisory lock 的语义与
「进程 = 连接 = 锁持有者」强相关，in-process 复用同一进程无法证伪。
"""

from __future__ import annotations

import importlib.util
import os
import secrets
import subprocess
import sys
import time
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.engine import make_url

from tests.conftest import PG_ADMIN_URL, alembic_config, pg_url_for_schema

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "migrate_and_bootstrap.py"

#: 设计常量（裁决 t_950891c8 选项 1 第 2 条）：ASCII "FAMIGRAT"。
DESIGN_LOCK_KEY = 0x46414D4947524154
#: ``hashtext`` 返回 int4，符号扩展后最大就到 2^31-1 —— 迁移 key 必须在其之外。
INT4_MAX = 2**31 - 1


def _expected_head() -> str:
    """代码侧 alembic head（不把 revision 名写死在用例里）。"""
    from alembic.script import ScriptDirectory

    head = ScriptDirectory.from_config(
        alembic_config("postgresql+psycopg://placeholder@localhost/placeholder")
    ).get_current_head()
    assert head, "alembic 迁移链没有 head"
    return head



def _load_script_module():
    """按路径加载迁移脚本（模块名带前缀，避免与任何包同名）。"""
    spec = importlib.util.spec_from_file_location("migrate_and_bootstrap_under_test", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _env(db_url: str, **overrides: str) -> dict[str, str]:
    """子进程环境：复刻 entrypoint（清 PYTHONPATH，脚本自带 sys.path 引导）。"""
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env.pop("FA_PG_MIN_SERVER_VERSION", None)
    env.pop("FA_PG_REQUIRED_EXTENSIONS", None)
    env.update(
        {
            "FA_DATABASE_URL": db_url,
            "FA_ALLOW_INSECURE_PG": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
    )
    env.update(overrides)
    return env


def _argv(db_url: str) -> list[str]:
    return [
        sys.executable,
        str(SCRIPT),
        "--database-url",
        db_url,
        "--admin-username",
        "admin",
        "--admin-password",
        "W43b-" + secrets.token_urlsafe(18),
    ]


def _spawn(db_url: str, **overrides: str) -> subprocess.Popen[str]:
    return subprocess.Popen(
        _argv(db_url),
        cwd=ROOT,
        env=_env(db_url, **overrides),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _run(db_url: str, *, timeout: int = 300, **overrides: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        _argv(db_url),
        cwd=ROOT,
        env=_env(db_url, **overrides),
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _advisory_waiters(admin_engine, key: int) -> int:
    """``pg_locks`` 里**排队等**该 bigint advisory lock 的会话数（按 key 精确解码）。"""
    with admin_engine.connect() as conn:
        return int(
            conn.execute(
                text(
                    "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' "
                    "AND NOT granted "
                    "AND ((classid::bigint << 32) | objid::bigint) = :key"
                ),
                {"key": key},
            ).scalar_one()
        )


def test_lock_key_is_frozen_design_constant() -> None:
    """key 必须等于设计常量，且落在 int4 空间之外（与运行期 key 零碰撞）。"""
    module = _load_script_module()
    assert module.MIGRATION_LOCK_KEY == DESIGN_LOCK_KEY
    assert module.MIGRATION_LOCK_KEY == 5062412433265672532
    assert module.MIGRATION_LOCK_KEY > INT4_MAX
    # 运行期临界区 key 上界（符号扩展后的 int4）也不与之相交
    assert module.MIGRATION_LOCK_KEY not in range(-(INT4_MAX + 1), INT4_MAX + 1)


def test_preflight_rejects_missing_required_extension(pg_schema: str) -> None:
    """取锁之前预检：必需扩展缺失 → exit 2 + 中文文案（不落 DDL）。"""
    db_url = pg_url_for_schema(pg_schema)
    proc = _run(db_url, timeout=120, FA_PG_REQUIRED_EXTENSIONS="vector,w43b_absent_extension")
    combined = f"{proc.stdout}\n{proc.stderr}"
    assert proc.returncode == 2, combined[-4000:]
    assert "缺少必需扩展" in proc.stderr
    assert "w43b_absent_extension" in proc.stderr
    assert "[db-preflight] ERROR" in proc.stderr
    # fail-closed：连 alembic_version 都不该建
    assert "已取得迁移锁" not in proc.stdout


def test_preflight_rejects_low_server_version(pg_schema: str) -> None:
    """版本判据复用 ``min_server_version()``（env 可覆盖，不硬编码 16）。"""
    db_url = pg_url_for_schema(pg_schema)
    proc = _run(db_url, timeout=120, FA_PG_MIN_SERVER_VERSION="9999")
    combined = f"{proc.stdout}\n{proc.stderr}"
    assert proc.returncode == 2, combined[-4000:]
    assert "版本过低" in proc.stderr
    assert "server_version_num=" in proc.stderr
    assert "9999" in proc.stderr


def test_preflight_unreachable_database_does_not_echo_url() -> None:
    """连通性失败 → exit 2，且**不回显 URL / 口令**。"""
    secret = "W43bSecret-" + secrets.token_urlsafe(12)
    dead_url = make_url(PG_ADMIN_URL).set(
        host="127.0.0.1",
        port=1,
        password=secret,
        database="flashagent",
    )
    proc = _run(dead_url.render_as_string(hide_password=False), timeout=120)
    combined = f"{proc.stdout}\n{proc.stderr}"
    assert proc.returncode == 2, combined[-4000:]
    assert "无法连通数据库" in proc.stderr
    assert secret not in combined
    assert "127.0.0.1:1" not in combined


def test_waiter_blocks_on_same_key_then_proceeds(pg_schema: str, _pg_admin_engine) -> None:
    """锁语义探针：持锁期间迁移子进程阻塞在**同一 key** 上，释放后 exit 0。"""
    from sqlalchemy import create_engine
    from sqlalchemy.pool import NullPool

    db_url = pg_url_for_schema(pg_schema)
    holder_engine = create_engine(db_url, poolclass=NullPool, future=True)
    holder = holder_engine.connect().execution_options(isolation_level="AUTOCOMMIT")
    holder.execute(text("SELECT pg_advisory_lock(CAST(:key AS bigint))"), {"key": DESIGN_LOCK_KEY})
    proc = _spawn(db_url)
    try:
        deadline = time.time() + 60
        while time.time() < deadline and _advisory_waiters(_pg_admin_engine, DESIGN_LOCK_KEY) == 0:
            time.sleep(0.2)
        assert _advisory_waiters(_pg_admin_engine, DESIGN_LOCK_KEY) >= 1, (
            "迁移子进程没有在固定 key 上排队：advisory lock 未真正生效"
        )
        assert proc.poll() is None, "持锁期间迁移进程不应结束"
    finally:
        holder.execute(
            text("SELECT pg_advisory_unlock(CAST(:key AS bigint))"), {"key": DESIGN_LOCK_KEY}
        )
        holder.close()
        holder_engine.dispose()

    stdout, stderr = proc.communicate(timeout=300)
    combined = f"{stdout}\n{stderr}"
    assert proc.returncode == 0, combined[-4000:]
    assert "已取得迁移锁" in stdout
    assert "执行 alembic upgrade" in stdout
    assert "迁移完成：" in stdout
    with _pg_admin_engine.connect() as conn:
        head = conn.execute(
            text(f'SELECT version_num FROM "{pg_schema}".alembic_version')
        ).scalar_one()
    assert head == _expected_head()


def test_two_processes_same_fresh_db_run_one_migration(pg_schema: str, _pg_admin_engine) -> None:
    """并发用例：两进程同库同时启动 → 恰一个迁移，另一个等锁后幂等收尾，均 exit 0。"""
    db_url = pg_url_for_schema(pg_schema)
    procs = [_spawn(db_url), _spawn(db_url)]
    outputs = [proc.communicate(timeout=600) for proc in procs]
    combined = "\n".join(f"{out}\n{err}" for out, err in outputs)

    assert [proc.returncode for proc in procs] == [0, 0], combined[-6000:]
    # 恰一个执行 DDL 迁移；另一个重读 alembic current 后跳过 upgrade
    assert combined.count("[migrate] 执行 alembic upgrade") == 1, combined[-6000:]
    assert combined.count("跳过 upgrade") == 1, combined[-6000:]
    assert combined.count("[migrate] 已取得迁移锁") == 2
    assert combined.count("[migrate] 已释放迁移锁") == 2
    # 0 次重复迁移 / 0 次未知错误
    for signature in (
        "already exists",
        "DuplicateTable",
        "UniqueViolation",
        "UndefinedTable",
        "Traceback",
        "invalid interpolation syntax",
    ):
        assert combined.count(signature) == 0, f"出现重复迁移/未知错误签名 {signature!r}：{combined[-6000:]}"

    with _pg_admin_engine.connect() as conn:
        version_rows = conn.execute(
            text(f'SELECT version_num FROM "{pg_schema}".alembic_version')
        ).all()
        role_count = conn.execute(text(f'SELECT count(*) FROM "{pg_schema}".fa_roles')).scalar_one()
        table_count = conn.execute(
            text(
                "SELECT count(*) FROM information_schema.tables "
                "WHERE table_schema = :schema AND table_name LIKE 'fa_%'"
            ),
            {"schema": pg_schema},
        ).scalar_one()
    assert [row[0] for row in version_rows] == [_expected_head()]
    assert int(role_count) == 6  # 引导幂等：两进程各跑一次，角色仍恰好一份
    assert int(table_count) >= 30


def test_rerun_on_head_is_idempotent(pg_schema: str) -> None:
    """已在 head 时重跑：跳过 upgrade、exit 0、不重复建表。"""
    db_url = pg_url_for_schema(pg_schema)
    first = _run(db_url, timeout=300)
    assert first.returncode == 0, f"{first.stdout}\n{first.stderr}"[-4000:]
    second = _run(db_url, timeout=300)
    combined = f"{second.stdout}\n{second.stderr}"
    assert second.returncode == 0, combined[-4000:]
    assert "跳过 upgrade" in second.stdout
    assert "执行 alembic upgrade" not in second.stdout
    assert "roles_created=0" in second.stdout
