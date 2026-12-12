"""迁移 + 引导脚本（生产用一次性命令，不在应用启动时自动执行）。

用法：
    python scripts/migrate_and_bootstrap.py \
        --database-url "postgresql+psycopg://user:pass@host:5432/flashagent?sslmode=require" \
        --admin-username admin --admin-password '从环境变量/密管注入'

执行顺序（v1.1 W4-3b，设计 §8 / 裁决 t_950891c8 选项 1）：

1. ``--database-url`` 方言/格式校验（exit 2，中文文案，不回显 URL）；
2. **迁移前预检**（取锁之前）：``SELECT 1`` 连通性 + ``server_version_num`` 版本 +
   ``required_extensions()`` 必需扩展 —— 复用 :mod:`console.db.dialect.postgres` 的判据
   （含 ``FA_PG_MIN_SERVER_VERSION`` / ``FA_PG_REQUIRED_EXTENSIONS`` 覆盖语义），失败 exit 2；
3. **会话级 ``pg_advisory_lock``**（固定 key，独立 autocommit 连接，不走业务连接池、
   不与 alembic/bootstrap 共用）包住 ``alembic upgrade`` + 引导全程，``finally`` 释放；
4. 取锁后**重读** ``alembic_version``：已在目标 revision 则跳过 upgrade（并发启动时
   即「等待者」语义——前一迁移者已完成），随后照常执行幂等引导。

并发启动安全：同一库的两个迁移进程只有一个执行 DDL，另一个等锁后在 head 上幂等收尾，
两个进程都 exit 0（不再需要「不要并发起多个迁移」的人工护栏）。
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Connection, make_url
from sqlalchemy.pool import NullPool

ROOT = Path(__file__).resolve().parents[1]

#: v1.1 D1=A / W4-6：唯一发布目标是 PostgreSQL（SQLite 已退役；历史库导入走
#: ``scripts/migrate_sqlite_to_pg.py``，本脚本不再对 SQLite 执行 Alembic）。
SUPPORTED_BACKENDS = ("postgresql",)

#: 迁移互斥锁的**固定** key（会话级 ``pg_advisory_lock``，设计 §8 / 裁决选项 1）。
#:
#: ``0x46414D4947524154`` = ASCII ``"FAMIGRAT"`` = 十进制 5062412433265672532。
#: **碰撞分析**：运行期临界区走 ``pg_advisory_xact_lock(hashtext(text))``，``hashtext``
#: 返回 int4；进入单参（bigint）锁空间时符号扩展至 ``[-2^31, 2^31-1]``。本常量
#: 5062412433265672532 > 2^31-1，因此与运行期任何 key **不可能碰撞**——迁移锁不会被
#: 业务流量挡住，业务临界区也不会被迁移挡住。
MIGRATION_LOCK_KEY = 0x46414D4947524154

#: 迁移工具专用连接的握手超时（秒），与 ``PostgresProfile`` 默认值同口径。
CONNECT_TIMEOUT_SECONDS = 10
#: 等迁移锁的**默认**上限（秒）。可用 ``FA_MIGRATION_LOCK_TIMEOUT_SECONDS`` 覆盖。
#:
#: W4-3c（W4-3b R1 A-2）：取锁原来既无 ``lock_timeout`` 也无等待期日志 —— 持锁者
#: 卡在别处（upgrade 被数据库锁/长事务阻塞）而不是退出时，后到进程会无限阻塞且零输出，
#: 容器入口表现为静默 hang，只能靠编排层超时杀容器。默认 15 分钟远大于一次真实全量
#: 迁移的耗时，超时即判定持有者卡死 → ``MigrationLockError`` → exit 2（编排层可重试）。
LOCK_WAIT_TIMEOUT_SECONDS_DEFAULT = 900
#: PG SQLSTATE：``lock_not_available`` —— 等锁被 ``lock_timeout`` 打断（非凭据信息）。
LOCK_NOT_AVAILABLE_SQLSTATE = "55P03"
#: ``pg_stat_activity`` / ``pg_locks`` 里的连接标识，便于排障时认出迁移连接。
MIGRATION_APPLICATION_NAME = "flashagent-migrate"

# DEF-012：本脚本以「直接执行」方式运行（entrypoint：`python scripts/migrate_and_bootstrap.py`），
# 此时 sys.path[0] 是 <repo>/scripts（镜像内 /app/scripts），**不含仓库根 / /app**，
# 之后任何 `from console.*` 都会 ModuleNotFoundError（旧版首次 import 在 alembic 之后，
# env.py 已把 console 灌进 sys.modules，所以长期未暴露；fsguard 提前到迁移之前即崩）。
# 这里显式插入 ROOT：优先级高于 Dockerfile ENV / 外部 PYTHONPATH，任何启动方式都生效。
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


class MigrationLockError(RuntimeError):
    """迁移 advisory lock 获取失败（fail-closed；消息不含凭据）。"""


def validate_database_url(raw: str) -> str | None:
    """``--database-url`` 的方言/格式校验；返回中文错误文案，合法返回 ``None``。

    v1.1 W3-7（R3 m-6）：过去「空串」与「非法 scheme」会被 fsguard 判成
    「非 SQLite → SKIP」，然后落进 SQLAlchemy 的
    ``Could not parse SQLAlchemy URL`` traceback（仍是 fail-closed，但诊断信息退化）。
    这里在**任何**库操作之前优雅拒绝：exit 2 + 明确文案，且**不回显 URL**
    （可能含 userinfo/口令）。
    """
    url = (raw or "").strip()
    if not url:
        return (
            "FA_DATABASE_URL 为空（未设置、空串或只有空白）：拒绝启动（fail-closed）。"
            "合法取值：postgresql+psycopg://…（唯一发布目标；SQLite 已退役）"
        )
    try:
        backend = make_url(url).get_backend_name().lower()
    except Exception:  # noqa: BLE001 - 解析失败一律 fail-closed，且不回显 URL 内容
        return (
            "FA_DATABASE_URL 无法解析为合法的数据库 URL：拒绝启动（fail-closed）。"
            "请检查 scheme://user:pass@host/db 形式（URL 内容不回显）"
        )
    if backend not in SUPPORTED_BACKENDS:
        return (
            f"FA_DATABASE_URL 的方言 {backend!r} 不受支持：仅 postgresql"
            "（v1.1 唯一发布目标；SQLite 已退役，历史库请用 scripts/migrate_sqlite_to_pg.py）"
        )
    return None


def alembic_config(database_url: str) -> Config:
    # MINOR-05（DEF-012 快审）：用 alembic 官方构造参数传 ``cmd_opts``，不再事后覆盖
    # 私有属性 ``cfg.cmd_opts``（那会丢弃调用方已有的 ``-x``，并让大版本升级变成隐性回归）。
    # env.py 的 URL 优先级是 `-x db_url` > FA_DATABASE_URL 环境变量 > alembic.ini。
    # 镜像里 FA_DATABASE_URL 恒有值（Dockerfile ENV），只设 ini 会被环境变量**静默覆盖**：
    # 迁移落到 env 指向的库、bootstrap 写 --database-url 指向的库 → "no such table: fa_roles"
    # （docker 复现人类命令 sqlite:////tmp/t.db 时实测命中）。显式 -x 让 CLI 参数真正优先。
    cfg = Config(
        str(ROOT / "alembic.ini"),
        cmd_opts=argparse.Namespace(x=[f"db_url={database_url}"]),
    )
    cfg.set_main_option("script_location", str(ROOT / "console" / "migrations"))
    # ``Config.set_main_option`` 走 configparser（BasicInterpolation）：URL 里的 ``%``
    # （口令百分号编码、``options=-csearch_path%3D<schema>`` 之类）必须先转义成 ``%%``，
    # 否则 ``command.upgrade`` 读 section 时抛
    # ``ValueError: invalid interpolation syntax``（异常文本含整条 URL，即回显口令；
    # W4-3b 新增并发用例时实测复现）。真正的连接 URL 由 ``-x db_url`` 原样传给 env.py
    # （不经 configparser），所以转义只影响这处占位值。
    # W4-3c（W4-3b R1 A-3）：转义实现收敛到 ``console.db.alembic_url``，演练脚本与
    # e2e harness 共用同一份，避免第三/第四次漏改旁路入口。
    from console.db.alembic_url import set_alembic_url

    set_alembic_url(cfg, database_url)
    return cfg


def _migration_engine(database_url: str):
    """迁移工具专用的**独立**引擎（``NullPool``：不缓存、不共享业务连接池）。"""
    return create_engine(
        database_url,
        poolclass=NullPool,
        future=True,
        connect_args={
            "connect_timeout": CONNECT_TIMEOUT_SECONDS,
            "application_name": MIGRATION_APPLICATION_NAME,
        },
    )


def preflight_postgres(database_url: str) -> str | None:
    """迁移前预检（取锁**之前**）：返回中文错误文案，全部就绪返回 ``None``。

    设计 §8 / 裁决选项 1 第 3 条：过去 PG 的连通性/版本/扩展预检只在 uvicorn
    lifespan（``PostgresProfile.verify_startup``）里做——那是**迁移之后**，
    版本过低/缺 ``vector`` 的库会先在 DDL 中途炸掉（甚至留下半迁移 schema）。
    这里提前到 upgrade 之前 fail-closed：

    1. ``SELECT 1`` 连通性；
    2. ``server_version_num >= min_server_version()``；
    3. ``required_extensions()`` 全部已安装。

    判据**复用** :mod:`console.db.dialect.postgres` 的两个函数（不硬编码 16），
    ``FA_PG_MIN_SERVER_VERSION`` / ``FA_PG_REQUIRED_EXTENSIONS`` 的 env 覆盖语义与
    启动预检完全一致。任何失败都**不回显 URL**（可能含口令）。
    """
    from console.db.dialect.postgres import min_server_version, required_extensions

    engine = _migration_engine(database_url)
    try:
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            conn.execute(text("SELECT 1")).scalar_one()
            version_num, version_text = conn.execute(
                text("SELECT current_setting('server_version_num')::int, version()")
            ).one()
            extensions = {
                str(row[0]) for row in conn.execute(text("SELECT extname FROM pg_extension"))
            }
    except Exception as exc:  # noqa: BLE001 - 任何连接层失败都 fail-closed，且不回显 URL
        return (
            "PostgreSQL 迁移预检失败：无法连通数据库"
            f"（{type(exc).__name__}）。请检查主机/端口/库名/账号/口令/sslmode 与网络可达性"
            "（URL 内容不回显）"
        )
    finally:
        engine.dispose()

    minimum = min_server_version()
    if int(version_num) < minimum * 10000:
        return (
            f"PostgreSQL 版本过低：server_version_num={version_num}，要求 >= {minimum}"
            f"（{str(version_text).split(' ')[0]}）。请升级服务端后重跑"
            "（判据可用 FA_PG_MIN_SERVER_VERSION 覆盖，不得低于设计基线）"
        )

    missing = [name for name in required_extensions() if name not in extensions]
    if missing:
        return (
            "缺少必需扩展：" + ", ".join(missing)
            + "。请在目标库执行 CREATE EXTENSION（compose 由 deploy/postgres/initdb 负责）"
        )
    return None


def lock_wait_timeout_seconds() -> int:
    """等锁上限（秒）：``FA_MIGRATION_LOCK_TIMEOUT_SECONDS`` 覆盖，非法值 fail-closed。"""
    raw = (os.environ.get("FA_MIGRATION_LOCK_TIMEOUT_SECONDS") or "").strip()
    if not raw:
        return LOCK_WAIT_TIMEOUT_SECONDS_DEFAULT
    try:
        value = int(raw)
    except ValueError:
        raise MigrationLockError(
            "FA_MIGRATION_LOCK_TIMEOUT_SECONDS 必须是正整数（秒）；"
            "当前值非法，拒绝启动（不猜测等待策略）"
        ) from None
    if value <= 0:
        raise MigrationLockError(
            "FA_MIGRATION_LOCK_TIMEOUT_SECONDS 必须大于 0（秒）；"
            "如需无限等待请显式设置一个足够大的值"
        )
    return value


def _sqlstate(exc: BaseException) -> str | None:
    """取 PG SQLSTATE：SQLAlchemy 把它放在 ``exc.orig.sqlstate``（psycopg 原生在 ``exc.sqlstate``）。"""
    state = getattr(exc, "sqlstate", None)
    if state is None:
        state = getattr(getattr(exc, "orig", None), "sqlstate", None)
    return state if isinstance(state, str) else None


def _advisory_lock_holder_pid(connection: Connection) -> int | None:
    """``pg_locks`` 里当前**已持有**同一把 advisory lock 的会话 pid（排障用，非机密）。

    bigint advisory lock 在 ``pg_locks`` 里拆成 ``classid``/``objid`` 两个 int4，
    按 ``(classid << 32) | objid`` 还原后与固定 key 精确比较；查不到返回 ``None``
    （例如持有者恰在此刻退出）。
    """
    try:
        row = connection.execute(
            text(
                "SELECT l.pid FROM pg_locks AS l "
                "WHERE l.locktype = 'advisory' AND l.granted "
                "AND ((l.classid::bigint << 32) | l.objid::bigint) = :key "
                "LIMIT 1"
            ),
            {"key": MIGRATION_LOCK_KEY},
        ).scalar()
    except Exception:  # noqa: BLE001 - 纯诊断信息，查不到不影响 fail-closed
        return None
    return int(row) if row is not None else None


@contextmanager
def migration_lock(database_url: str) -> Iterator[Connection]:
    """会话级 ``pg_advisory_lock`` 上下文（覆盖 upgrade + bootstrap 全程）。

    持锁连接是**独立连接**：``AUTOCOMMIT`` + ``NullPool``，不与 alembic 的
    ``engine_from_config`` 连接、也不与 bootstrap 的业务引擎共用（裁决选项 1 第 1 条）。
    会话级锁挂在连接上，因此 ① 不能复用业务连接池（checkout/checkin 会换连接）；
    ② ``finally`` 中显式 ``pg_advisory_unlock`` + 关闭连接（连接断开也会自动释放，双保险）；
    ③ 走 autocommit，避免锁被包在未提交事务里被回滚掉。

    W4-3c（R1 A-1/A-2）：
    * 取锁前打印一行「开始获取迁移锁（最长等待 N s）」——持锁者卡死时不再静默 hang；
      同时 ``SET lock_timeout``，超时映射为 ``MigrationLockError``（exit 2，附持有者 pid）；
    * 只有**确实取到锁**（``acquired``）才在 ``finally`` 里解锁/打印「已释放」；
      ``pg_advisory_unlock`` 的布尔返回值一并校验，``false`` 时改打 WARNING
      （会话级锁可能已被服务端断开/回收），不再谎报「已释放」。
    """
    timeout_seconds = lock_wait_timeout_seconds()
    engine = _migration_engine(database_url)
    connection: Connection | None = None
    acquired = False
    try:
        try:
            connection = engine.connect().execution_options(isolation_level="AUTOCOMMIT")
            print(
                f"[migrate] 开始获取迁移锁 pg_advisory_lock({MIGRATION_LOCK_KEY})"
                f"（会话级、独立连接；最长等待 {timeout_seconds}s）",
                flush=True,
            )
            # ``SET lock_timeout`` 不接受绑定参数，用 ``set_config`` 参数化写入。
            connection.execute(
                text("SELECT set_config('lock_timeout', :value, false)"),
                {"value": f"{timeout_seconds}s"},
            )
            connection.execute(
                text("SELECT pg_advisory_lock(CAST(:key AS bigint))"),
                {"key": MIGRATION_LOCK_KEY},
            )
        except Exception as exc:  # noqa: BLE001 - 取锁失败 fail-closed，不回显 URL
            if _sqlstate(exc) == LOCK_NOT_AVAILABLE_SQLSTATE:
                holder = _advisory_lock_holder_pid(connection) if connection is not None else None
                holder_hint = (
                    f"当前持有者 pid={holder}（可用 pg_stat_activity 排查）"
                    if holder is not None
                    else "未能定位持锁会话（可能刚退出）"
                )
                raise MigrationLockError(
                    f"等待迁移锁超时（{timeout_seconds}s，{holder_hint}）："
                    "持有者可能卡死或长事务未结束；可用 FA_MIGRATION_LOCK_TIMEOUT_SECONDS "
                    "调整上限（URL 内容不回显）"
                ) from exc
            raise MigrationLockError(
                f"无法取得迁移 advisory lock（{type(exc).__name__}）："
                "请确认数据库可达、账号有连接权限（URL 内容不回显）"
            ) from exc
        acquired = True
        print(f"[migrate] 已取得迁移锁 pg_advisory_lock({MIGRATION_LOCK_KEY})（会话级，独立连接）")
        yield connection
    finally:
        if connection is not None:
            # A-1：只有真的取到锁才解锁/声明释放 —— 取锁失败（权限/超时/连接断开）时
            # 打印「已释放」是与事实不符的日志，排障会误以为曾持锁。
            if acquired:
                try:
                    released = connection.execute(
                        text("SELECT pg_advisory_unlock(CAST(:key AS bigint))"),
                        {"key": MIGRATION_LOCK_KEY},
                    ).scalar()
                    if released:
                        print(f"[migrate] 已释放迁移锁 pg_advisory_unlock({MIGRATION_LOCK_KEY})")
                    else:
                        print(
                            f"[migrate] WARNING pg_advisory_unlock({MIGRATION_LOCK_KEY}) 返回 false："
                            "当前会话并未持有该锁（可能已被服务端断开/回收，如 "
                            "idle_session_timeout / pg_terminate_backend）",
                            file=sys.stderr,
                        )
                except Exception as exc:  # noqa: BLE001 - 解锁失败不掩盖主异常；关连接即释放
                    print(
                        f"[migrate] WARNING 释放迁移锁失败（{type(exc).__name__}）："
                        "关闭连接会由服务端自动释放会话级锁",
                        file=sys.stderr,
                    )
            connection.close()
        engine.dispose()


def revision_state(
    cfg: Config, connection: Connection, revision: str
) -> tuple[str | None, str | None]:
    """读 ``(当前库 revision, 目标 revision)``（用持锁连接做 autocommit 快照读数）。"""
    from alembic.runtime.migration import MigrationContext
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(cfg)
    target: str | None = script.get_current_head() if revision in {"head", "heads"} else None
    if target is None:
        resolved = script.get_revision(revision)
        target = resolved.revision if resolved is not None else None
    current = MigrationContext.configure(connection).get_current_revision()
    return current, target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="执行 Alembic 迁移并初始化角色/管理员")
    parser.add_argument(
        "--database-url",
        default=os.environ.get("FA_DATABASE_URL", ""),
    )
    parser.add_argument("--admin-username", default=os.environ.get("FA_BOOTSTRAP_ADMIN_USERNAME"))
    parser.add_argument("--admin-password", default=os.environ.get("FA_BOOTSTRAP_ADMIN_PASSWORD"))
    parser.add_argument("--revision", default="head")
    args = parser.parse_args(argv)

    # v1.1 W3-7（R3 m-6）：先校验 URL 方言/格式，再谈存储守卫。
    # 空串 / 非法 scheme 一律 exit 2 + 中文文案（不再落到 SQLAlchemy traceback）。
    url_error = validate_database_url(args.database_url)
    if url_error is not None:
        print(f"[db-url] ERROR {url_error}", file=sys.stderr)
        return 2

    # v1.1 W4-6：SQLite 退役后本脚本只迁移 PostgreSQL；本地盘守卫（fsguard）随
    # SQLite 热库语义收敛为历史导入工具的独立 CLI（``python -m console.db.fsguard``）。
    # v1.1 W4-3b：PG 连通性/版本/必需扩展的预检**提前到迁移之前**（取锁之前）
    # fail-closed；alembic head / 从库 / synchronous_commit / TLS 仍由启动期
    # ``profile.verify_startup`` 复核（迁移后应用启动的硬门禁不变）。
    preflight_error = preflight_postgres(args.database_url)
    if preflight_error is not None:
        print(f"[db-preflight] ERROR {preflight_error}", file=sys.stderr)
        return 2

    if not args.admin_password:
        print("警告：未提供管理员口令，仅执行迁移与角色初始化", file=sys.stderr)

    cfg = alembic_config(args.database_url)

    # 取锁 → upgrade → bootstrap 全程互斥（会话级 advisory lock）。等待者取到锁后若发现
    # 已在目标 revision 就跳过 upgrade（并发启动时前一迁移者已完成），引导本身幂等，
    # 因此两个并发进程都 exit 0。
    try:
        with migration_lock(args.database_url) as lock_connection:
            current, target = revision_state(cfg, lock_connection, args.revision)
            if target is not None and current == target:
                print(
                    f"[migrate] alembic current={current} 已在目标 {target}："
                    "跳过 upgrade（幂等；并发启动时即等待者语义）"
                )
            else:
                print(f"[migrate] 执行 alembic upgrade {args.revision}（current={current}）")
                command.upgrade(cfg, args.revision)

            from console.db.base import create_db_engine, create_session_factory
            from console.db.bootstrap import bootstrap

            engine = create_db_engine(args.database_url)
            factory = create_session_factory(engine)
            with factory() as session:
                report = bootstrap(
                    session,
                    admin_username=args.admin_username,
                    admin_password=args.admin_password,
                )
                session.commit()
    except MigrationLockError as exc:
        print(f"[migrate-lock] ERROR {exc}", file=sys.stderr)
        return 2

    print(
        f"迁移完成：roles_created={report.roles_created} "
        f"admin_created={report.admin_created} admin={report.admin_username}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
