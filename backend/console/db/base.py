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
    begin_immediate,
    create_session_factory,
    holds_write_gate,
    local_database_path,
    logger,
    read_pragmas,
    session_scope,
    sqlite_busy_timeout_ms,
    sqlite_url,
    try_begin_immediate,
    write_gate_timeout_ms,
    write_gate_timeout_seconds,
)


class Base(DeclarativeBase):
    """所有 fa_ 表的声明式基类。"""
