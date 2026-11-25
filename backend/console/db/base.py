"""声明式 ``Base`` + v1.0 兼容门面。

v1.1 D1=A（PostgreSQL 唯一目标）：引擎、PRAGMA 基线、进程内写闸、``BEGIN IMMEDIATE``、
busy_timeout、fsguard 调用等 **全部 SQLite 专有逻辑已等价搬入**
``console/db/dialect/sqlite.py``（W3-7 随 SQLite 退役整块删除）。本模块只保留：

1. :class:`Base`：所有 ``fa_`` 表的声明式基类（方言无关）；
2. :func:`create_db_engine`：委托 ``console.db.dialect`` registry（按 URL scheme 选择
   方言，未知方言 fail-closed）；
3. 其余历史符号的 **同名 re-export**：v1.0 的 30+ 调用点与测试（``begin_immediate``、
   ``GatedSession``、``_WRITE_GATE``、``write_gate_timeout_ms`` 等）保持不变，
   行为零变化；新代码请直接用 ``console.db.dialect.get_profile(...)``。

业务代码（``console/api``、``console/services``、``console/control``、``runtime``）
不得再新增对本模块下划线符号的依赖。
"""

from __future__ import annotations

from sqlalchemy.orm import DeclarativeBase

from console.db.dialect import create_db_engine  # noqa: F401
from console.db.dialect.sqlite import (  # noqa: F401  (v1.0 兼容门面)
    BUSY_TIMEOUT_MS,
    DEFAULT_WRITE_GATE_TIMEOUT_MS,
    DRIVER_BUSY_TIMEOUT_MAX_MS,
    DRIVER_BUSY_TIMEOUT_MS,
    GATE_SLOW_HOLD_WARN_SECONDS,
    LOCK_RETRY_TOTAL_SECONDS,
    MAX_OVERFLOW,
    MAX_WRITE_GATE_TIMEOUT_MS,
    MIN_WRITE_GATE_TIMEOUT_MS,
    POOL_SIZE,
    POOL_TIMEOUT_SECONDS,
    WRITE_SEEN_KEY,
    GatedSession,
    _GATE_HOLDER,
    _GATE_RELEASE_SUPPRESS_KEY,
    _WRITE_GATE,
    _WRITE_GATE_AT_KEY,
    _WRITE_GATE_KEY,
    _WRITE_GATE_WARNED,
    _acquire_write_gate,
    _ensure_wal,
    _install_pragmas,
    _is_busy_error,
    _is_write_statement,
    _release_write_gate,
    begin_immediate as _sqlite_begin_immediate,
    create_session_factory as _sqlite_create_session_factory,
    holds_write_gate,
    local_database_path,
    logger,
    read_pragmas,
    session_scope,
    sqlite_busy_timeout_ms,
    sqlite_url,
    try_begin_immediate as _sqlite_try_begin_immediate,
    write_gate_timeout_ms,
    write_gate_timeout_seconds,
)

from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from console.db.dialect import get_profile

#: SQLite 会话工厂的原始实现（W3-7 随 SQLite 退役删除；测试仍可直接引用）。
_sqlite_create_session_factory.__doc__ = "SQLite 会话工厂（GatedSession 写闸）。"


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    """v1.0 兼容门面：按**引擎方言**返回会话工厂（业务调用点无需判断方言）。

    - SQLite（过渡期回归）：``GatedSession``，进程内写闸 + ``BEGIN IMMEDIATE``，
      与 v1.0 ``console.db.dialect.sqlite.create_session_factory`` 逐字等价；
    - PostgreSQL（发布基线）：普通 ``Session``，多写者由 MVCC/行锁保证，无写闸。

    W3-5 PG 全量矩阵暴露的真实缺口：应用装配与 ``console/api`` 全部经本模块拿会话
    工厂/写事务入口，若在这里硬绑 SQLite，PG 上第一次写就 ``BEGIN IMMEDIATE`` 语法
    错误。转发到 profile 后，业务层保持 0 方言判断（耦合审计 business_adapter 仍为 0）。
    """
    profile = get_profile(engine)
    return sessionmaker(
        bind=engine,
        expire_on_commit=False,
        autoflush=False,
        future=True,
        class_=profile.session_class(),
    )


def begin_immediate(session: Session) -> bool:
    """写事务入口（兼容门面）：委托会话所属方言 profile。

    SQLite → 取写闸 + ``BEGIN IMMEDIATE``（v1.0 行为不变）；
    PG → no-op 返回 ``True``（「现在可以直接写」）。
    """
    return get_profile(session).begin_immediate(session)


def try_begin_immediate(session: Session, *, timeout: float = 0.25) -> bool:
    """尽力而为的写事务入口（兼容门面）：SQLite 抢闸，PG 恒 ``True``。"""
    return get_profile(session).try_begin_immediate(session, timeout=timeout)


class Base(DeclarativeBase):
    """所有 fa_ 表的声明式基类。"""
