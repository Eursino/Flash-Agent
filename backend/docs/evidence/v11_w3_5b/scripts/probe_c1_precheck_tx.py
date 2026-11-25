"""W3-5c C1_PRECHECK_TX 取证：启动预检「毕不留事务」（真实 PG 16.16）。

W3-5b 遗留问题：原先想用「在预检引擎上挂 ``before_cursor_execute`` 延迟 + 采样
``pg_stat_activity`` 的 active 行」来观察预检连接是否在事务里，但预检语句本身极快，
采样器几乎只能抓到 0 个样本（``C1_PRECHECK_TX=0/0``），结论不可依赖。

改用**同一把尺子做正控 + 断言**：
1. 正控（复现旧实现）：默认隔离级别下 ``engine.connect()`` 会 autobegin，写语句
   拿到的 ``RowExclusiveLock`` 不会释放 → ``pg_stat_activity.state='idle in
   transaction'`` 计数 = 1，且另一个连接的 DDL 被行锁挡到 ``lock_timeout``
   （``LockNotAvailable``）—— 这正是 W3-5b 类 1 的现场。
2. 新实现：``PostgresProfile.verify_startup`` 走 ``AUTOCOMMIT``，返回后同一查询
   计数 = 0，池无 checked-out 连接，同一张表的 DDL 立即可做。

连接标识：本探针引擎用独立 ``application_name='fa-probe-c1-tx'``，把度量限定在
自己建的连接上（PG 矩阵/其它 worker 的 ``flashagent-console`` 连接不参与计数）。

用法：
    FA_PROBE_ROOT=<worktree> <venv>/bin/python probe_c1_precheck_tx.py
输出（机器可读前缀）：
    C1_PRECHECK_TX_CONTROL_IDLE_IN_TX=<n>   旧实现（默认隔离级别）的 idle in transaction 连接数
    C1_PRECHECK_TX_CONTROL_DDL=<code>       旧实现下并发 DDL 结果（期望 LockNotAvailable）
    C1_PRECHECK_TX_AFTER_IDLE_IN_TX=<n>     新实现预检返回后的 idle in transaction 连接数（期望 0）
    C1_PRECHECK_TX_AFTER_POOL_CHECKEDOUT=<n> 预检返回后引擎池 checked-out 连接数（期望 0）
    C1_PRECHECK_TX_AFTER_DDL=<ok|err>       新实现下同一张表 DDL（期望 ok）
"""

from __future__ import annotations

import logging
import os
import sys
import uuid
from pathlib import Path

WT = Path(os.environ.get("FA_PROBE_ROOT") or "/opt/data/projects/flash-agent/.worktrees/t_d3a1286d")
sys.path.insert(0, str(WT))
os.environ["FA_ALLOW_INSECURE_PG"] = "1"
os.environ["FA_LAST_GOOD_PROBE"] = "0"
logging.getLogger("alembic").setLevel(logging.WARNING)

SECRET = Path(os.environ.get("FA_TEST_SECRET_DIR") or "/opt/data/projects/flash-agent/secret")
env: dict[str, str] = {}
for line in (SECRET / "pg.env").read_text().splitlines():
    if "=" not in line or line.strip().startswith("#"):
        continue
    key, value = line.split("=", 1)
    env[key.strip()] = value.strip()

from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402
from sqlalchemy.pool import NullPool  # noqa: E402

from tests.conftest import upgrade  # noqa: E402

PROBE_APP = "fa-probe-c1-tx"

base = (
    f"postgresql+psycopg://{env['PG_OWNER_USER']}:{env['PG_OWNER_PASSWORD']}"
    f"@{env['PG_HOST']}:{env['PG_PORT']}/{env['PG_DATABASE']}?sslmode=disable"
)
schema = "probe_c1tx_" + uuid.uuid4().hex[:8]
admin = create_engine(base, poolclass=NullPool)
with admin.begin() as conn:
    conn.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
url = make_url(base).update_query_dict({"options": f"-csearch_path={schema}"}).render_as_string(
    hide_password=False
)
upgrade(url, "head")

from console.db.dialect import get_profile  # noqa: E402


def _activity() -> list:
    """本探针应用的连接在 pg_stat_activity 里的行（pid/state/是否在事务）。"""
    with admin.connect() as conn:
        return conn.execute(
            text(
                """
                select pid, state, (xact_start is not null) as in_tx,
                       coalesce(left(query, 60), '') as last_query
                from pg_stat_activity
                where datname = current_database() and application_name = :app
                """
            ),
            {"app": PROBE_APP},
        ).fetchall()


def _idle_in_tx() -> int:
    return sum(1 for row in _activity() if row.state == "idle in transaction")


def _ddl(column: str) -> str:
    """另一个连接上做 DDL（lock_timeout=1s）；返回 ok 或异常类名。"""
    try:
        with admin.begin() as conn:
            conn.exec_driver_sql("SET LOCAL lock_timeout = 1000")
            conn.exec_driver_sql(
                f'ALTER TABLE "{schema}".fa_runtimes ADD COLUMN {column} integer'
            )
        return "ok"
    except Exception as exc:  # noqa: BLE001 - 取证脚本按类型名报告
        return type(getattr(exc, "orig", exc)).__name__


# ---------------------------------------------------------------- 正控：旧实现
control_engine = create_engine(
    url, poolclass=NullPool, connect_args={"application_name": PROBE_APP}
)
control = control_engine.connect()
control.exec_driver_sql("select pg_backend_pid()").scalar_one()
# 旧预检连接：一句话就在事务里；写语句的 RowExclusiveLock 在会话内滞留
control.exec_driver_sql(f'UPDATE "{schema}".fa_runtimes SET updated_at = updated_at WHERE false')
print(f"C1_PRECHECK_TX_CONTROL_IDLE_IN_TX={_idle_in_tx()}/1")
print(f"C1_PRECHECK_TX_CONTROL_DDL={_ddl('probe_c1_control')}")
control.rollback()
control.close()
control_engine.dispose()
print(f"C1_PRECHECK_TX_CONTROL_AFTER_CLOSE_IDLE_IN_TX={_idle_in_tx()}")
print(f"C1_PRECHECK_TX_CONTROL_AFTER_CLOSE_DDL={_ddl('probe_c1_control2')}")

# ---------------------------------------------------------------- 新实现：AUTOCOMMIT
profile = get_profile(url)
engine = profile.create_engine(url, connect_args={"application_name": PROBE_APP})
report = profile.verify_startup(engine, database_url=url)
print(f"C1_PRECHECK_TX_VERIFY_FAILURES={len(report.get('failures') or [])}")
print(f"C1_PRECHECK_TX_AFTER_IDLE_IN_TX={_idle_in_tx()}")
print(f"C1_PRECHECK_TX_AFTER_POOL_CHECKEDOUT={engine.pool.checkedout()}")
print(f"C1_PRECHECK_TX_AFTER_DDL={_ddl('probe_c1_after')}")
# 预检自己用完的连接（会话 SET 之后的 commit）不应留事务
with engine.connect() as conn:
    conn.exec_driver_sql("select 1")
print(f"C1_PRECHECK_TX_AFTER_APP_CONNECT_IDLE_IN_TX={_idle_in_tx()}")
engine.dispose()
print(f"C1_PRECHECK_TX_AFTER_DISPOSE_IDLE_IN_TX={_idle_in_tx()}")

with admin.begin() as conn:
    conn.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')
admin.dispose()
print("C1_PROBE_DONE=1")
