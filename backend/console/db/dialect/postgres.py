"""PostgreSQL 方言 profile（v1.1 D1=A：Console 唯一目标后端，SQLite 仅过渡期回归方言）。

实现范围（W3-2）
----------------
- **引擎**：``postgresql+psycopg://`` 强制（同步栈，不引入 asyncpg），连接池
  ``pool_size/max_overflow/pool_timeout`` 可配（``FA_DB_POOL_SIZE`` /
  ``FA_DB_MAX_OVERFLOW`` / ``FA_DB_POOL_TIMEOUT``），``pool_pre_ping=True``，
  ``application_name=flashagent-console``，``connect_timeout`` 可配；
- **连接初始化**：连接级 ``SET statement_timeout / idle_in_transaction_session_timeout
  / lock_timeout``（PG 没有 ``PRAGMA``，也**不设** ``foreign_keys``——外键恒开），
  默认 30s/60s/10s，可配；
- **事务**：MVCC，无进程内写闸、无 ``BEGIN IMMEDIATE``。``begin_immediate`` /
  ``try_begin_immediate`` 保持接口返回 **True**（语义 = 「现在可以直接写」），
  避免 40+ 个既有调用点因为「抢不到锁」而跳过写入（会话活跃时间等尽力而为路径）；
  需要「先读后写」的临界区由调用方改用 ``SELECT ... FOR UPDATE`` / ``ON CONFLICT``
  （见设计 §5.2）；
- **JSON 列**：``json_type`` 为 ``JSONB``；``json_text`` 用 ``->>`` 运算符链，
  ``json_type_check`` 生成 ``jsonb_typeof(col) = 'object'`` 形式的 CHECK；
- **Upsert**：``postgresql.insert``（``ON CONFLICT DO UPDATE``，与 SQLite 语义一致）；
  ``greatest`` 用 PG 原生 ``greatest()``（SQLite 侧是标量 ``max()``）；
- **错误映射**：SQLSTATE → :class:`DbErrorKind`（53100/53200 → 507、53300 →
  BUSY(503)、57P03/08xxx → UNAVAILABLE(503)、57014/55P03 → BUSY、40001/40P01 →
  CONFLICT_RETRY 且 ``is_retryable=True``，重试上限由 ``console.db.retry`` 保证）；
- **版本追踪**：``alembic_version`` 是唯一事实源（无 ``user_version``，健康检查里
  ``user_version=None`` 以保持字段形状）；
- **启动预检**：连通性、``server_version_num >= 15``、``vector`` 扩展、``alembic head``
  就绪、非只读从库（``pg_is_in_recovery()``）、``synchronous_commit=on``、非
  localhost 强制 ``sslmode``（``FA_ALLOW_INSECURE_PG=1`` 仅测试逃生阀）。任一硬性
  检查失败 → :class:`PostgresStartupError`（fail-closed，错误信息不含凭据）。

- **备份/容量**（W3-4）：``pg_dump --format=custom`` + ``pg_restore --list`` 校验 +
  ``pg_restore`` 到全新空库的恢复演练（实现在 ``console/db/backup.py``，本模块只做
  契约转发）；容量快照 = ``pg_database_size`` + 表空间余量（告警线）+ 表膨胀估算
  （``pg_stat_user_tables`` 死元组占比，``FA_PG_BLOAT_WARN_RATIO`` 默认 0.2）。
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, event, func, literal, text
from sqlalchemy import String
from sqlalchemy import create_engine as sa_create_engine
from sqlalchemy import true as sa_true
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session
from sqlalchemy.sql import Insert
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.sql.type_api import TypeEngine

from console.db.dialect.contracts import (
    DbErrorKind,
    DialectCapabilities,
    StorageProfile,
)
from shared.protocols.urls import redact_url

logger = logging.getLogger("flashagent.console.db.dialect.postgres")

#: 连接池基线（与 SQLite profile 的 16/24/30 一致，设计 §5.1）。
POOL_SIZE = 16
MAX_OVERFLOW = 24
POOL_TIMEOUT_SECONDS = 30
#: 连接池参数环境变量（设计 §8：``FA_DB_POOL_SIZE/MAX_OVERFLOW/POOL_TIMEOUT``）。
ENV_POOL_SIZE = "FA_DB_POOL_SIZE"
ENV_MAX_OVERFLOW = "FA_DB_MAX_OVERFLOW"
ENV_POOL_TIMEOUT = "FA_DB_POOL_TIMEOUT"

#: 连接标识（``pg_stat_activity.application_name``；设计 §5.1 验收项）。
APPLICATION_NAME = "flashagent-console"
CONNECT_TIMEOUT_SECONDS = 10
ENV_CONNECT_TIMEOUT = "FA_PG_CONNECT_TIMEOUT"

#: 连接级超时（毫秒）。超时后请求以 503 结束，而不是把线程挂死（设计 §5.1）。
STATEMENT_TIMEOUT_MS = 30_000
IDLE_TX_TIMEOUT_MS = 60_000
LOCK_TIMEOUT_MS = 10_000
ENV_STATEMENT_TIMEOUT = "FA_PG_STATEMENT_TIMEOUT_MS"
ENV_IDLE_TX_TIMEOUT = "FA_PG_IDLE_TX_TIMEOUT_MS"
ENV_LOCK_TIMEOUT = "FA_PG_LOCK_TIMEOUT_MS"

#: 启动预检：最低服务器版本（PG ≥ 15，设计 §1.1）与必需扩展。
MIN_SERVER_VERSION = 15
ENV_MIN_SERVER_VERSION = "FA_PG_MIN_SERVER_VERSION"
REQUIRED_EXTENSIONS: tuple[str, ...] = ("vector",)
ENV_REQUIRED_EXTENSIONS = "FA_PG_REQUIRED_EXTENSIONS"
#: 迁移未就绪时是否拒绝启动（PG 部署必须由 ``migrate_and_bootstrap`` 先迁移）；
#: 迁移工具/演练脚本可显式关掉。
ENV_ALLOW_PENDING_MIGRATIONS = "FA_PG_ALLOW_MIGRATIONS_PENDING"
#: 非 localhost 的明文连接逃生阀（**仅测试环境**，设计 §8）。
ENV_ALLOW_INSECURE = "FA_ALLOW_INSECURE_PG"
#: ``sslmode`` 的「已加密」取值（设计 §8：非 localhost 必须 TLS）。
SECURE_SSLMODES = frozenset({"require", "verify-ca", "verify-full"})
#: 视为本机的主机名（不受 TLS 强制约束）。
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "", None})

#: 可**有界重试**的 SQLSTATE（仅幂等语句；指数退避，上限见 ``console.db.retry``）。
RETRYABLE_SQLSTATES = frozenset({"40001", "40P01"})
#: 磁盘/内存耗尽（映射 507，本次操作未生效）。
DISK_FULL_SQLSTATES = frozenset({"53100", "53200"})
#: 连接数耗尽 / 锁等待超时 / 语句被取消（映射 503 DB_BUSY）。
BUSY_SQLSTATES = frozenset({"53300", "55P03", "57014"})
#: 数据库暂不可用（映射 503 DB_UNAVAILABLE）。
UNAVAILABLE_SQLSTATES = frozenset({"57P03", "08000", "08003", "08006", "08001", "08004"})


class PostgresStartupError(RuntimeError):
    """PG 启动预检失败（fail-closed；消息不含凭据）。"""

    def __init__(self, message: str, *, failures: list[str] | None = None) -> None:
        super().__init__(message)
        self.failures = failures or []


class AlembicHeadUnavailableError(RuntimeError):
    """迁移脚本链 head 不可解析（m-3：fail-closed，拒绝启动而不是跳过 head 比对）。

    「解析不了」与「head 不匹配」是两种事故：后者说明库没迁移，前者说明**预检本身**
    失去了判据（脚本目录缺失 / 迁移文件语法坏 / 打包漏文件）。旧实现返回 ``None`` 后
    预检直接跳过比对 → 一个已经坏掉的 alembic 脚本目录可以带着任意库启动。
    """


def _env_int(name: str, default: int, *, minimum: int = 0) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        logger.warning("invalid %s=%r, fallback to default %s", name, raw, default)
        return default
    return max(minimum, value) if minimum else value


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _string_setting(conn: Any, name: str) -> str:
    value = conn.exec_driver_sql(f"SELECT current_setting('{name}')").scalar()
    return str(value)


def pool_settings() -> dict[str, int]:
    """连接池参数（环境变量可配，默认与 SQLite profile 同口径）。"""
    return {
        "pool_size": _env_int(ENV_POOL_SIZE, POOL_SIZE, minimum=1),
        "max_overflow": _env_int(ENV_MAX_OVERFLOW, MAX_OVERFLOW),
        "pool_timeout": _env_int(ENV_POOL_TIMEOUT, POOL_TIMEOUT_SECONDS, minimum=1),
    }


def connect_timeout_seconds() -> int:
    return _env_int(ENV_CONNECT_TIMEOUT, CONNECT_TIMEOUT_SECONDS, minimum=1)


def session_statements() -> tuple[str, ...]:
    """连接初始化要执行的 ``SET``（无 ``PRAGMA``；值可配，单位毫秒）。

    ``application_name`` 不在这里设置：它由 ``connect_args`` 在**建立连接时**传入
    （调用方显式传值即可覆盖，见设计 §5.1），避免连接事件反过来覆盖调用方的取值。
    """
    return (
        f"SET statement_timeout = {_env_int(ENV_STATEMENT_TIMEOUT, STATEMENT_TIMEOUT_MS, minimum=1)}",
        "SET idle_in_transaction_session_timeout = "
        f"{_env_int(ENV_IDLE_TX_TIMEOUT, IDLE_TX_TIMEOUT_MS, minimum=1)}",
        f"SET lock_timeout = {_env_int(ENV_LOCK_TIMEOUT, LOCK_TIMEOUT_MS, minimum=1)}",
    )


def required_extensions() -> tuple[str, ...]:
    raw = os.environ.get(ENV_REQUIRED_EXTENSIONS)
    if raw is None:
        return REQUIRED_EXTENSIONS
    return tuple(item.strip() for item in raw.split(",") if item.strip())


def min_server_version() -> int:
    return _env_int(ENV_MIN_SERVER_VERSION, MIN_SERVER_VERSION, minimum=1)


def _sqlstate(exc: BaseException) -> str | None:
    """从驱动异常解包 SQLSTATE（SQLAlchemy 包装时在 ``exc.orig`` 上）。"""
    for candidate in (getattr(exc, "orig", None), exc):
        if candidate is None:
            continue
        value = getattr(candidate, "sqlstate", None) or getattr(candidate, "pgcode", None)
        if value:
            return str(value)
    return None


def _is_connection_failure(exc: BaseException) -> bool:
    """连接层故障（无 SQLSTATE 的 Operational/Interface 错误）→ 503 而不是 500。"""
    try:  # 延迟导入：无法安装驱动时 map_db_error 仍可用于 SQLSTATE 判定的单测
        import psycopg
    except Exception:  # noqa: BLE001 - 驱动缺失时退化为按 SQLAlchemy 类型判定
        from sqlalchemy.exc import InterfaceError, OperationalError

        candidates = (OperationalError, InterfaceError)
    else:
        candidates = (psycopg.OperationalError, psycopg.InterfaceError)
    for candidate in (getattr(exc, "orig", None), exc):
        if isinstance(candidate, candidates):
            return True
    return False


def _url_without_secret(url: Any) -> str:
    try:
        return redact_url(str(url))
    except Exception:  # noqa: BLE001 - 脱敏失败也只回退到 scheme/host
        return f"{getattr(url, 'drivername', 'postgresql')}://…"


class PostgresProfile(StorageProfile):
    """PostgreSQL 契约实现（W3-2：引擎/连接初始化/事务语义/JSON/upsert/预检/健康）。"""

    name = "postgresql"
    capabilities = DialectCapabilities(
        supports_write_gate=False,
        supports_begin_immediate=False,
        supports_user_version=False,
        supports_file_backup=False,
        supports_fs_guard=False,
        supports_advisory_locks=True,
    )

    # ------------------------------------------------------------------ 引擎
    def create_engine(self, database_url: str, **kwargs: object) -> Engine:
        """建 PG 引擎：强制 psycopg 驱动 + 连接池 + 连接级 SET（设计 §5.1）。"""
        try:
            url = make_url(database_url)
        except Exception as exc:  # noqa: BLE001 - 统一成可读的 fail-closed
            raise ValueError("无法解析 PostgreSQL 数据库 URL") from exc
        if url.drivername != "postgresql+psycopg":
            raise ValueError(
                "PostgreSQL URL 必须显式使用 postgresql+psycopg:// 驱动（当前 "
                f"drivername={url.drivername!r}）"
            )

        connect_args: dict[str, Any] = dict(
            kwargs.pop("connect_args", {}) or {}  # type: ignore[arg-type]
        )

        connect_args.setdefault("application_name", APPLICATION_NAME)
        connect_args.setdefault("connect_timeout", connect_timeout_seconds())

        options: dict[str, Any] = {
            "pool_pre_ping": True,
            **pool_settings(),
        }
        options.update(kwargs)
        engine = sa_create_engine(url, connect_args=connect_args, **options)
        self.initialize_connection(engine)
        logger.info(
            "postgres engine ready database=%s pool_size=%s max_overflow=%s "
            "pool_pre_ping=%s application_name=%s",
            _url_without_secret(url),
            getattr(engine.pool, "size", lambda: "n/a")(),
            getattr(engine.pool, "_max_overflow", "n/a"),
            engine.pool._pre_ping,  # noqa: SLF001 - 仅日志/断言用
            APPLICATION_NAME,
        )
        return engine

    def initialize_connection(self, engine: Engine) -> None:
        """连接级初始化：``SET statement_timeout/idle_in_transaction/lock_timeout``。

        PG 没有 ``PRAGMA``：外键恒开、``synchronous_commit`` 由服务器/启动预检保证。
        ``SET`` 是会话级设置，事务回滚不会撤销，因此单次连接只设一次即可。
        """
        statements = session_statements()

        @event.listens_for(engine, "connect")
        def _set_pg_session(dbapi_connection, _record) -> None:  # noqa: ANN001
            cursor = dbapi_connection.cursor()
            try:
                for statement in statements:
                    cursor.execute(statement)
            finally:
                cursor.close()
            # psycopg 的 ``SET`` 会开启隐式事务；提交掉，交给 SQLAlchemy 自己的事务边界。
            try:
                dbapi_connection.commit()
            except Exception:  # noqa: BLE001 - autocommit 连接无需提交
                pass

    # -------------------------------------------------------------- 启动预检
    def verify_startup(
        self,
        engine: Engine,
        *,
        database_url: str | None = None,
        fs_guard_enabled: bool | None = None,  # noqa: ARG002 - PG profile 不做 fsguard
    ) -> dict[str, object]:
        """启动预检（fail-closed）：连通性 / 版本 / 扩展 / 迁移 head / 从库 / TLS。"""
        url = make_url(database_url) if database_url else make_url(str(engine.url))
        failures: list[str] = []
        report: dict[str, object] = {
            "storage_profile": self.name,
            "write_gate": self.capabilities.supports_write_gate,
            "begin_immediate": self.capabilities.supports_begin_immediate,
            "fs_guard": {"enabled": False, "reason": "postgres profile 不适用"},
        }

        # 预检连接用 **autocommit**：SELECT version()/pg_extension/pg_tables 都只需要
        # 快照读数，不需要事务。W3-5b 类 1：默认隔离级别下 ``engine.connect()`` 会
        # autobegin 一个事务，预检的 AccessShareLock 与（复用时）前一个使用者的
        # RowExclusiveLock 会一起留在连接上（``idle in transaction``），预检结束前
        # 任何 DDL/并发写都会被它挡住。autocommit 下 ``pg_stat_activity.xact_start``
        # 恒为 NULL，预检毕不留事务。
        with engine.connect().execution_options(
            isolation_level="AUTOCOMMIT"
        ) as conn:
            row = conn.execute(
                text(
                    "SELECT version(), current_setting('server_version'), "
                    "current_setting('server_version_num')::int, "
                    "current_database(), current_user, pg_is_in_recovery(), "
                    "current_setting('ssl'), current_setting('synchronous_commit'), "
                    "current_setting('statement_timeout'), current_setting('lock_timeout'), "
                    "current_setting('idle_in_transaction_session_timeout')"
                )
            ).one()
            (
                version_text,
                server_version,
                version_num,
                database,
                current_user,
                in_recovery,
                ssl_setting,
                synchronous_commit,
                statement_timeout,
                lock_timeout,
                idle_tx_timeout,
            ) = row
            extensions = {
                str(name): str(ver)
                for name, ver in conn.execute(
                    text("SELECT extname, extversion FROM pg_extension ORDER BY extname")
                )
            }
            table_count = int(
                conn.execute(
                    text(
                        "SELECT count(*) FROM pg_tables WHERE schemaname = ANY "
                        "(current_schemas(false)) AND tablename <> 'alembic_version'"
                    )
                ).scalar_one()
            )

        minimum = min_server_version()
        if int(version_num) < minimum * 10000:
            failures.append(
                f"PostgreSQL 版本过低：server_version_num={version_num}，要求 >= "
                f"{minimum}（{version_text.split(' ')[0]}）"
            )

        missing_extensions = [name for name in required_extensions() if name not in extensions]
        if missing_extensions:
            failures.append(
                "缺少必需扩展：" + ", ".join(missing_extensions) + "（CREATE EXTENSION 由部署/迁移负责）"
            )

        if in_recovery:
            failures.append("数据库处于只读从库状态（pg_is_in_recovery()=true），拒绝接入")

        if str(synchronous_commit).lower() != "on":
            failures.append(
                f"synchronous_commit 必须为 on（当前 {synchronous_commit!r}）：PG 不允许关闭同步提交"
            )

        sslmode = (url.query.get("sslmode") if url.query else None) or None
        tls_policy = "required"
        if url.host in LOCAL_HOSTS:
            tls_policy = "local"
        elif sslmode not in SECURE_SSLMODES:
            if _env_flag(ENV_ALLOW_INSECURE):
                tls_policy = "insecure_allowed"
                logger.warning(
                    "PG 明文连接被逃生阀放行（%s=1）host=%s sslmode=%s：仅限测试环境",
                    ENV_ALLOW_INSECURE,
                    url.host,
                    sslmode,
                )
            else:
                failures.append(
                    f"非 localhost 的 PG 连接必须使用 sslmode=require/verify-ca/verify-full"
                    f"（host={url.host} sslmode={sslmode!r}；测试环境可设 {ENV_ALLOW_INSECURE}=1）"
                )

        schema_version = self.schema_version(engine)
        # m-3：head 解析失败 = 预检失去判据 → 直接计入 failures（fail-closed，拒绝启动）。
        head_error = schema_version.get("alembic_expected_head_error")
        if head_error:
            failures.append(str(head_error))
        expected_head = schema_version.get("alembic_expected_head")
        migrations_ready = bool(
            schema_version.get("alembic_version_table") and schema_version.get("alembic_head")
        )
        if migrations_ready and expected_head and schema_version.get("alembic_head") != expected_head:
            migrations_ready = False
        if head_error:
            # 判据缺失 ≠ 已就绪：/ready 与启动报告都不能说 migrations_ready=true。
            migrations_ready = False
        if not migrations_ready and not head_error:
            message = (
                "数据库迁移未就绪：alembic_version="
                f"{schema_version.get('alembic_head')!r} expected={expected_head!r}"
            )
            if _env_flag(ENV_ALLOW_PENDING_MIGRATIONS):
                logger.warning("%s（%s=1，放行）", message, ENV_ALLOW_PENDING_MIGRATIONS)
            else:
                failures.append(message + "；请先执行 alembic upgrade head")

        database_size = None
        try:
            with engine.connect().execution_options(
                isolation_level="AUTOCOMMIT"
            ) as conn:
                database_size = int(
                    conn.execute(text("SELECT pg_database_size(current_database())")).scalar_one()
                )
        except DBAPIError:  # pragma: no cover - 权限不足时仅少一个诊断字段
            database_size = None

        report.update(
            {
                "schema_version": schema_version,
                "server_version": str(server_version),
                "server_version_num": int(version_num),
                "version_text": str(version_text),
                "database": database,
                "user": current_user,
                "ssl": ssl_setting,
                "sslmode": sslmode,
                "tls_policy": tls_policy,
                "in_recovery": bool(in_recovery),
                "synchronous_commit": str(synchronous_commit),
                "statement_timeout": str(statement_timeout),
                "idle_in_transaction_session_timeout": str(idle_tx_timeout),
                "lock_timeout": str(lock_timeout),
                "extensions": extensions,
                "required_extensions": list(required_extensions()),
                "table_count": table_count,
                "database_size": database_size,
                "alembic_head": schema_version.get("alembic_head"),
                "alembic_expected_head": expected_head,
                "migrations_ready": migrations_ready,
                "failures": failures,
                "application_name": APPLICATION_NAME,
            }
        )

        if failures:
            logger.error(
                "postgres startup check failed database=%s failures=%s",
                _url_without_secret(url),
                failures,
            )
            raise PostgresStartupError(
                "PostgreSQL 启动预检失败（fail-closed）：" + "；".join(failures),
                failures=failures,
            )

        logger.info(
            "postgres startup check ok database=%s server=%s extensions=%s alembic_head=%s "
            "in_recovery=%s ssl=%s tls_policy=%s tables=%s；写闸关闭，多写者由数据库保证",
            database,
            report["server_version"],
            sorted(extensions),
            schema_version.get("alembic_head"),
            bool(in_recovery),
            ssl_setting,
            tls_policy,
            table_count,
        )
        return report

    # -------------------------------------------------------- 会话与事务语义
    def session_class(self) -> type[Session]:
        """PG 不启用进程内写闸：多写者由 MVCC + 行锁保证。"""
        return Session

    def begin_immediate(self, session: Session) -> bool:  # noqa: ARG002
        """PG 无 ``BEGIN IMMEDIATE``：no-op，返回 True（调用方「可以写了」）。"""
        return True

    def try_begin_immediate(self, session: Session, *, timeout: float = 0.25) -> bool:  # noqa: ARG002
        """PG 无写闸可抢：直接视为可以直接写，返回 True。

        返回 False 会让 ``_touch_last_seen`` 这类「尽力而为」路径**永远跳过写入**
        （v1.0 语义是「抢不到锁就跳过」，PG 没有锁可抢 → 不跳过）。
        """
        return True

    def holds_write_gate(self, session: Session) -> bool:  # noqa: ARG002
        return False

    def can_write_in_place(self, session: Session) -> bool:  # noqa: ARG002
        """PG 恒就地写：同一事务里写是 MVCC 下唯一正确形态。

        W3-5b 类 1 实测：调用方（写请求/控制通道 handler）已持 ``fa_runtimes`` /
        ``fa_config_assignments`` 行锁时，若再开第二个写连接去补写同一 Runtime 的
        配置链，会自锁到 ``lock_timeout``（``LockNotAvailable``）→ 500 / NACK。
        """
        return True

    def lock_critical_section(self, session: Session, *, key: str) -> bool:
        """事务级 advisory lock：跨进程守住 count-then-insert 的临界区。

        ``pg_advisory_xact_lock`` 在事务结束（提交/回滚）时自动释放，不依赖调用方
        显式解锁；键取 ``hashtext(key)``（32 位，进程/实例间一致）。
        """
        session.execute(text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": key})
        return True

    def text_order(self, column: ColumnElement[Any]) -> ColumnElement[Any]:
        """字节序排序：``COLLATE "C"``（与 SQLite ``BINARY`` 同序，locale 无关）。"""
        return column.collate("C")

    # --------------------------------------------------------------- 类型/语句
    @property
    def json_type(self) -> TypeEngine[Any]:
        return JSONB()

    def json_text(self, column: ColumnElement[Any], *path: str) -> ColumnElement[str]:
        """JSON 路径取值：``col -> 'a' ->> 'b'``（双方言等价，见 ``console.db.json``）。

        路径段用 ``String`` 类型的**字面绑定**（``-> %(p)s::VARCHAR``）。直接
        ``col.op("->")(segment)`` 会让 SQLAlchemy 按左操作数（``jsonb`` / JSONText
        列类型）推断绑定参数类型，PG 侧把路径段当 jsonb 送进 JSONText 的
        ``json.loads`` → ``JSONDecodeError``（W3-5b 类 2 实测）。
        """
        if not path:
            raise ValueError("json_text 需要至少一个路径段")
        expression: ColumnElement[Any] = column
        for index, segment in enumerate(path):
            operator = "->>" if index == len(path) - 1 else "->"
            expression = expression.op(operator)(literal(segment, type_=String()))
        return expression  # type: ignore[return-value]

    def json_valid(self, column: ColumnElement[Any]) -> ColumnElement[bool]:  # noqa: ARG002
        """PG 的 ``jsonb`` 列天然合法：恒真（与 SQLite ``json_valid(col)=1`` 同义）。

        保持 ``case((...), ...)`` 形状，让业务层语句在两个方言逐字同构。
        """
        return sa_true()

    def json_type_check(self, column: str, *, allow_array: bool = False) -> str:
        """JSON 列 CHECK 的 PG 渲染（迁移/DDL 用；SQLite 侧仍是 ``json_valid``）。"""
        if allow_array:
            return f"jsonb_typeof({column}) IN ('object','array')"
        return f"jsonb_typeof({column}) = 'object'"

    def greatest(self, *expressions: ColumnElement[Any]) -> ColumnElement[Any]:
        """逐行最大值（PG 原生 ``greatest()``；SQLite 侧是标量 ``max()``）。"""
        return func.greatest(*expressions)

    def insert_statement(self, model: type[object]) -> Insert:
        return postgresql_insert(model)

    # ----------------------------------------------------------- 备份/容量
    def export_backup(self, engine: Engine, backup_dir: str | Path, *, label: str = "") -> Any:
        """``pg_dump --format=custom`` 备份（设计 §5.6）。"""
        from console.db.backup import create_postgres_backup

        return create_postgres_backup(engine, backup_dir, label=label)

    def verify_backup(
        self, path: str | Path, *, expected_tables: int | None = None
    ) -> dict[str, object]:
        """``pg_restore --list`` 校验归档（不连库、不需要凭据）。"""
        from console.db.backup import verify_postgres_backup

        return verify_postgres_backup(path, expected_tables=expected_tables)

    def restore_backup(
        self, source: str | Path, target: str | Path, *, safety_copy: bool = True
    ) -> Any:
        """``pg_restore`` 到**全新空库**并核对表数/head。

        ``safety_copy`` 在 PG 侧无文件语义（没有可复制的库文件）：安全约束改为
        「目标库必须为空且不是源库」，见 :func:`console.db.backup.restore_postgres_backup`。
        """
        from console.db.backup import restore_postgres_backup

        return restore_postgres_backup(source, target, source_database=None)

    def capacity(
        self, engine: Engine, *, min_free: int | None = None
    ) -> dict[str, object] | None:
        """PG 容量快照：库大小 + 表空间可用字节 + 表膨胀估算。

        **PG 不做写前空间阻断**（设计 §8/§5.6）：空间不足由服务器 ``53100`` 映射 507。
        因此 ``writable`` 恒为 True，余量不足只体现为 ``low_space`` 告警；表膨胀
        （``n_dead_tup`` 占比）超阈值只体现为 ``bloat_warning`` 告警，不阻断写入。
        """
        with engine.connect() as conn:
            database_bytes = int(
                conn.execute(text("SELECT pg_database_size(current_database())")).scalar_one()
            )
            free_bytes: int | None
            try:
                free_bytes = conn.execute(
                    text("SELECT f_bavail * f_frsize FROM pg_statvfs()")
                ).scalar_one()
            except DBAPIError:
                conn.rollback()
                free_bytes = None
            database = conn.execute(text("SELECT current_database()")).scalar_one()
            bloat = _bloat_snapshot(conn)
        threshold = min_free if min_free is not None else min_free_probe_default()
        return {
            "path": f"postgresql:{database}",
            "free_bytes": free_bytes,
            "min_free_bytes": threshold,
            "writable": True,
            "database_bytes": database_bytes,
            "low_space": free_bytes is not None and free_bytes < threshold,
            "guard": "warning-only",
            **bloat,
        }

    def local_file_path(self, engine: Engine) -> Path | None:  # noqa: ARG002
        """PG 没有「库文件」概念：容量/备份走数据库大小与 pg_dump。"""
        return None

    def assert_capacity(
        self, engine: Engine, *, extra_bytes: int = 0, min_free: int | None = None
    ) -> dict[str, object]:
        """PG 写前预检：只告警不阻断（真实磁盘满由 ``53100`` → 507 兜底）。"""
        snapshot = self.capacity(engine, min_free=min_free)
        assert snapshot is not None  # PG 永远有容量快照
        snapshot["extra_bytes"] = max(0, extra_bytes)
        return snapshot

    # ------------------------------------------------------- 错误映射/版本/健康
    def is_retryable(self, exc: BaseException) -> bool:
        return _sqlstate(exc) in RETRYABLE_SQLSTATES

    def map_db_error(self, exc: BaseException) -> DbErrorKind:
        state = _sqlstate(exc)
        if state in DISK_FULL_SQLSTATES:
            return DbErrorKind.DISK_FULL
        if state in BUSY_SQLSTATES:
            return DbErrorKind.BUSY
        if state in UNAVAILABLE_SQLSTATES:
            return DbErrorKind.UNAVAILABLE
        if state in RETRYABLE_SQLSTATES:
            return DbErrorKind.CONFLICT_RETRY
        if state is None and _is_connection_failure(exc):
            # 连接被拒/网络中断没有 SQLSTATE：按「数据库暂不可用」映射 503，不落 500。
            return DbErrorKind.UNAVAILABLE
        return DbErrorKind.UNKNOWN

    def schema_version(self, engine: Engine) -> dict[str, object]:
        """版本事实源 = ``alembic_version``（PG 不写 ``user_version``）。

        m-3：脚本链 head 解析失败时 ``alembic_expected_head=None`` **且**带
        ``alembic_expected_head_error`` —— 启动预检据此 fail-closed（拒绝启动），
        ``/ready`` 仍能返回（版本未知不等于服务不可用，但会明示错误原因）。
        """
        head: str | None = None
        table_present = False
        expected_head: str | None = None
        expected_error: str | None = None
        with engine.connect() as conn:
            try:
                head = conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar()
                table_present = True
            except DBAPIError:
                conn.rollback()
        try:
            expected_head = _alembic_expected_head()
        except AlembicHeadUnavailableError as exc:
            expected_error = str(exc)
            logger.error("alembic head 不可解析（fail-closed）：%s", expected_error)
        return {
            "alembic_head": head,
            "alembic_version_table": table_present,
            "alembic_expected_head": expected_head,
            "alembic_expected_head_error": expected_error,
            "user_version": None,
            "version_source": "alembic_version",
        }

    def health(self, engine: Engine) -> dict[str, object]:
        """``/ready`` 的 ``database`` 块：PG 字段 + 既有字段形状（值置 None）。"""
        with engine.connect() as conn:
            server_version = str(
                conn.execute(text("SELECT current_setting('server_version')")).scalar_one()
            )
            version_text = str(conn.execute(text("SELECT version()")).scalar_one())
            synchronous_commit = _string_setting(conn, "synchronous_commit")
            in_recovery = bool(conn.execute(text("SELECT pg_is_in_recovery()")).scalar_one())
            database = conn.execute(text("SELECT current_database()")).scalar_one()
            database_bytes = int(
                conn.execute(text("SELECT pg_database_size(current_database())")).scalar_one()
            )
            table_count = int(
                conn.execute(
                    text(
                        "SELECT count(*) FROM pg_tables WHERE schemaname = ANY "
                        "(current_schemas(false)) AND tablename <> 'alembic_version'"
                    )
                ).scalar_one()
            )
            statement_timeout = _string_setting(conn, "statement_timeout")
        version = self.schema_version(engine)
        return {
            # --- v1.0 字段形状（前端/运维按字段存在性取值；PG 下无对应语义 → None）---
            "journal_mode": None,
            "synchronous": None,
            "foreign_keys": None,
            "busy_timeout": None,
            "busy_timeout_role": None,
            "busy_timeout_expected": None,
            "write_gate_timeout_ms": None,
            "user_version": None,  # 设计 §5.3：字段保留、语义标注（版本看 alembic_head）
            "table_count": table_count,
            # --- PG 字段 ---
            "storage_profile": self.name,
            "server_version": server_version,
            "version_text": version_text,
            "synchronous_commit": synchronous_commit,
            "statement_timeout": statement_timeout,
            "in_recovery": in_recovery,
            "database": database,
            "database_size": database_bytes,
            "alembic_head": version["alembic_head"],
            "version_source": version["version_source"],
        }


def min_free_probe_default() -> int:
    """与 v1.0 一致的默认阈值来源（``FA_MIN_FREE_DISK_MB``，PG 下仅作告警线）。"""
    from console.db.storage import min_free_bytes

    return min_free_bytes()


#: 表膨胀告警阈值（死元组占「活+死」元组的比例）；仅告警，不阻断写入。
BLOAT_WARN_RATIO_ENV = "FA_PG_BLOAT_WARN_RATIO"
DEFAULT_BLOAT_WARN_RATIO = 0.2


def bloat_warn_ratio() -> float:
    try:
        ratio = float(os.environ.get(BLOAT_WARN_RATIO_ENV, DEFAULT_BLOAT_WARN_RATIO))
    except ValueError:
        ratio = DEFAULT_BLOAT_WARN_RATIO
    return min(max(ratio, 0.0), 1.0)


def _bloat_snapshot(conn: Any) -> dict[str, object]:
    """表膨胀估算（``pg_stat_user_tables``）：死元组占比 + 可回收字节估算。

    这是**估算**，不是精确膨胀测量（精确值需要 ``pgstattuple`` 扩展且会全表扫描，
    不适合放在 ``/ready`` 热路径）：用 ``n_dead_tup`` 占「活+死」元组比例判断
    autovacuum 是否落后，用 ``relpages`` 按同一比例折算可回收字节量级。
    """
    try:
        block_size = int(conn.execute(text("SELECT current_setting('block_size')")).scalar_one())
        # 注意：pg_stat_user_tables **没有** relpages（在 pg_class 上）；早期版本写法会在
        # PG16 上直接 UndefinedColumn，把膨胀估算静默降级成 None（本卡实测踩到）。
        rows = conn.execute(
            text(
                "SELECT s.relname, coalesce(s.n_live_tup, 0), coalesce(s.n_dead_tup, 0), "
                "coalesce(c.relpages, 0) FROM pg_stat_user_tables AS s "
                "JOIN pg_class AS c ON c.oid = s.relid "
                "WHERE s.schemaname = ANY (current_schemas(false)) "
                "ORDER BY s.n_dead_tup DESC, s.relname"
            )
        ).fetchall()
    except DBAPIError as exc:  # pragma: no cover - 权限/统计视图缺失时降级为「无数据」
        conn.rollback()
        logger.warning("表膨胀估算不可用（降级为 null）：%s", str(exc)[:200])
        return {"bloat": None, "bloat_warning": False, "dead_tuple_ratio": None,
                "top_bloat_tables": []}

    live_total = sum(int(row[1]) for row in rows)
    dead_total = sum(int(row[2]) for row in rows)
    tuple_total = live_total + dead_total
    ratio = (dead_total / tuple_total) if tuple_total else 0.0
    reclaimable = 0
    top: list[dict[str, object]] = []
    for name, live, dead, pages in rows:
        live, dead, pages = int(live), int(dead), int(pages)
        table_total = live + dead
        if dead <= 0 or table_total <= 0:
            continue
        table_ratio = dead / table_total
        reclaimable += int(pages * block_size * table_ratio)
        if len(top) < 5:
            top.append({"table": name, "dead_tuples": dead, "live_tuples": live,
                        "dead_ratio": round(table_ratio, 4)})
    threshold = bloat_warn_ratio()
    return {
        "bloat": {
            "live_tuples": live_total,
            "dead_tuples": dead_total,
            "reclaimable_bytes_estimate": reclaimable,
            "warn_ratio": threshold,
        },
        "dead_tuple_ratio": round(ratio, 4),
        "bloat_warning": ratio >= threshold and tuple_total > 0,
        "top_bloat_tables": top,
    }


def _alembic_expected_head() -> str:
    """迁移脚本链的唯一 head（用于预检「alembic head 就绪」）。

    m-3（W3-6 R1）：解析失败 **fail-closed** —— 抛 :class:`AlembicHeadUnavailableError`，
    由 ``verify_startup`` 记入 failures 拒绝启动；不再返回 ``None`` 静默跳过比对。
    """
    try:
        from alembic.config import Config
        from alembic.script import ScriptDirectory

        config = Config()
        config.set_main_option(
            "script_location",
            str(Path(__file__).resolve().parents[2] / "migrations"),
        )
        head = ScriptDirectory.from_config(config).get_current_head()
    except Exception as exc:  # noqa: BLE001 - 统一成 fail-closed 的预检失败
        raise AlembicHeadUnavailableError(
            "无法解析 alembic 迁移脚本 head（fail-closed）："
            f"{type(exc).__name__}: {str(exc)[:200]}"
        ) from exc
    if not head:
        raise AlembicHeadUnavailableError(
            "alembic 迁移链没有 head（fail-closed）：检查 console/migrations/versions"
        )
    return head


#: registry 使用的单例（profile 无实例状态）。
POSTGRES_PROFILE = PostgresProfile()
