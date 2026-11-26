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

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url

from tests.conftest import PG_ADMIN_URL, alembic_config, pg_url_for_schema

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "migrate_and_bootstrap.py"

#: 设计常量（裁决 t_950891c8 选项 1 第 2 条）：ASCII "FAMIGRAT"。
DESIGN_LOCK_KEY = 0x46414D4947524154
#: ``hashtext`` 返回 int4，符号扩展后最大就到 2^31-1 —— 迁移 key 必须在其之外。
INT4_MAX = 2**31 - 1
#: A-4（W4-3b R1）：head 版迁移应建出的 ``fa_*`` 表数 —— **精确值**，不用 ``>=``。
#: 弱断言（``>= 30``）在漏建 6 张表时仍然是绿。与 ORM 元数据的同源校验见
#: ``test_fa_table_inventory_matches_metadata``（漂移时先在那里失败）。
EXPECTED_FA_TABLES = 36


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


def _argv(db_url: str, revision: str = "head") -> list[str]:
    return [
        sys.executable,
        str(SCRIPT),
        "--database-url",
        db_url,
        "--admin-username",
        "admin",
        "--admin-password",
        "W43b-" + secrets.token_urlsafe(18),
        "--revision",
        revision,
    ]


def _spawn(db_url: str, *, revision: str = "head", **overrides: str) -> subprocess.Popen[str]:
    return subprocess.Popen(
        _argv(db_url, revision),
        cwd=ROOT,
        env=_env(db_url, **overrides),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _run(
    db_url: str, *, timeout: int = 300, revision: str = "head", **overrides: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        _argv(db_url, revision),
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
    # A-4（W4-3b R1）：精确表数不变量（不是 ``>= 30`` —— 漏建 6 张表时弱断言仍绿）
    assert int(table_count) == EXPECTED_FA_TABLES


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


# ---------------------------------------------------------------------------
# W4-3c（W4-3b R1）：A-1 释放日志真实性 / A-2 等锁上限与等待期日志 / A-4 精确表数
# ---------------------------------------------------------------------------


def test_fa_table_inventory_matches_metadata() -> None:
    """A-4：精确表数与 ORM 元数据**同源**（漂移时先在这里失败，不必等 PG 矩阵）。"""
    from console.db import models  # noqa: F401 - 触发元数据注册
    from console.db.base import Base

    names = sorted(name for name in Base.metadata.tables if name.startswith("fa_"))
    assert len(names) == EXPECTED_FA_TABLES, f"元数据 fa_* 表数={len(names)}，与常量不符：{names}"


def test_lock_acquisition_failure_never_claims_release(capsys: pytest.CaptureFixture[str]) -> None:
    """A-1：取锁失败（库不可达）→ ``MigrationLockError``，且**不打印**「已释放迁移锁」。

    基线缺陷（R1 M-2/A-1）：``finally`` 只要 ``connection`` 非 None 就 unlock 并打印
    「已释放」，取锁本身抛错时也照打 —— 日志与事实不符，排障会误以为曾持锁。
    """
    module = _load_script_module()
    secret = "W43cSecret-" + secrets.token_urlsafe(12)
    dead = make_url(PG_ADMIN_URL).set(
        host="127.0.0.1", port=1, password=secret, database="flashagent"
    )
    with pytest.raises(module.MigrationLockError) as excinfo:
        with module.migration_lock(dead.render_as_string(hide_password=False)):
            pytest.fail("取锁失败时不应进入临界区（fail-closed）")

    captured = capsys.readouterr()
    combined = captured.out + captured.err
    assert "已释放迁移锁" not in combined, f"取锁失败却声明「已释放」：{combined!r}"
    assert "已取得迁移锁" not in combined
    assert secret not in combined  # 失败文案不回显口令
    assert "127.0.0.1:1" not in combined
    assert "无法取得迁移" in str(excinfo.value)


def test_lock_wait_timeout_is_bounded_and_logged(pg_schema: str, _pg_admin_engine) -> None:
    """A-2：持锁者不释放 → 等待方先有等待日志、再按 lock_timeout 超时 exit 2。

    基线缺陷：无 ``lock_timeout`` / 无等待期日志 → 容器入口静默 hang（只能靠编排层杀容器）。
    """
    from sqlalchemy import create_engine
    from sqlalchemy.pool import NullPool

    db_url = pg_url_for_schema(pg_schema)
    holder_engine = create_engine(db_url, poolclass=NullPool, future=True)
    holder = holder_engine.connect().execution_options(isolation_level="AUTOCOMMIT")
    holder.execute(text("SELECT pg_advisory_lock(CAST(:key AS bigint))"), {"key": DESIGN_LOCK_KEY})
    holder_pid = holder.execute(text("SELECT pg_backend_pid()")).scalar_one()
    try:
        proc = _run(db_url, timeout=120, FA_MIGRATION_LOCK_TIMEOUT_SECONDS="2")
    finally:
        holder.execute(
            text("SELECT pg_advisory_unlock(CAST(:key AS bigint))"), {"key": DESIGN_LOCK_KEY}
        )
        holder.close()
        holder_engine.dispose()

    assert proc.returncode == 2, f"{proc.stdout}\n{proc.stderr}"
    assert "开始获取迁移锁" in proc.stdout  # 等待期有输出（不再静默 hang）
    assert "最长等待 2s" in proc.stdout
    assert "等待迁移锁超时（2s" in proc.stderr
    assert f"当前持有者 pid={holder_pid}" in proc.stderr  # 排障线索：持有者 pid
    # fail-closed：既没取到锁、也没声明释放、更没落 DDL
    assert "已取得迁移锁" not in proc.stdout
    assert "已释放迁移锁" not in proc.stdout
    assert "执行 alembic upgrade" not in proc.stdout
    with _pg_admin_engine.connect() as conn:
        created = conn.execute(
            text(
                "SELECT count(*) FROM information_schema.tables WHERE table_schema = :schema"
            ),
            {"schema": pg_schema},
        ).scalar_one()
    assert int(created) == 0, f"超时后仍落了 DDL（{created} 张表）"


def test_invalid_lock_timeout_env_fails_closed(pg_schema: str) -> None:
    """A-2 守卫：``FA_MIGRATION_LOCK_TIMEOUT_SECONDS`` 非法 → exit 2（不猜等待策略）。"""
    db_url = pg_url_for_schema(pg_schema)
    proc = _run(db_url, timeout=120, FA_MIGRATION_LOCK_TIMEOUT_SECONDS="not-a-number")
    combined = f"{proc.stdout}\n{proc.stderr}"
    assert proc.returncode == 2, combined[-4000:]
    assert "FA_MIGRATION_LOCK_TIMEOUT_SECONDS 必须是正整数" in proc.stderr
    assert "已取得迁移锁" not in proc.stdout


def test_lock_released_when_migration_fails_midway(pg_schema: str) -> None:
    """M-3/A-1：**已持锁**后中途失败 → 先「已取得」再「已释放」，锁确实回到空闲。

    R1 M-3 指出失败释放路径无自动化守护（行为正确但无回归用例）；同时覆盖 A-1
    修复后「只有 acquired=True 才声明释放」的正向分支。
    """
    from sqlalchemy import create_engine
    from sqlalchemy.pool import NullPool

    db_url = pg_url_for_schema(pg_schema)
    proc = _run(db_url, timeout=300, revision="w43c_no_such_revision")
    assert proc.returncode != 0, f"不存在的 revision 不应 exit 0：{proc.stdout}"
    assert "已取得迁移锁" in proc.stdout
    assert "已释放迁移锁" in proc.stdout
    assert proc.stdout.index("已取得迁移锁") < proc.stdout.index("已释放迁移锁")

    engine = create_engine(db_url, poolclass=NullPool, future=True)
    try:
        conn = engine.connect().execution_options(isolation_level="AUTOCOMMIT")
        try:
            acquired = conn.execute(
                text("SELECT pg_try_advisory_lock(CAST(:key AS bigint))"),
                {"key": DESIGN_LOCK_KEY},
            ).scalar()
            assert acquired is True, "失败路径没有释放迁移锁（pg_try_advisory_lock=false）"
            conn.execute(
                text("SELECT pg_advisory_unlock(CAST(:key AS bigint))"), {"key": DESIGN_LOCK_KEY}
            )
        finally:
            conn.close()
    finally:
        engine.dispose()
