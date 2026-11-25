"""驱动异常分类：SQLite / PostgreSQL 共用一份 ``DbErrorKind`` 口径（API 层唯一入口）。

为什么需要这一层（W3-6 R1 **M-1**）
----------------------------------
``console/db/dialect/*`` 的 ``StorageProfile.map_db_error`` 已经能按 SQLSTATE 分类，
但 API 层的异常处理器里**拿不到** engine/session（也就拿不到 dialect profile），
v1.0 的处理器只认 ``sqlite3.Error`` → PG 的 ``53100/53300/57P03/57014`` 全部落到
末尾的 ``500 INTERNAL_ERROR``，``map_db_error`` 成了死代码。

本模块的口径：
- **按异常自身判驱动族**（SQLAlchemy 包装时看 ``exc.orig``），再交给对应方言 profile
  的 ``map_db_error`` —— 不复制 SQLSTATE 表，两条矩阵共用同一份映射；
- 无法判驱动类型但带 SQLSTATE 的异常按 PG 口径处理（fail-safe 方向：宁可给 503
  「稍后重试」，也不要用 500 把「数据库暂不可用」掩盖成内部错误）；
- 其余一律 ``UNKNOWN``（→ 500）。

调用点：``console/api/errors.py::_database_error_response``（507/503 映射）与
``console/db/retry.py::run_with_retry`` 的调用方（``console/services/telemetry_service.py``）。
"""

from __future__ import annotations

import sqlite3
from typing import Any

from console.db.dialect import DbErrorKind
from console.db.dialect.postgres import POSTGRES_PROFILE
from console.db.dialect.sqlite import SQLITE_PROFILE

__all__ = ["DbErrorKind", "classify", "driver_exception", "is_retryable"]


def driver_exception(exc: BaseException) -> BaseException:
    """取出驱动原始异常（SQLAlchemy 包装时 ``exc.orig`` 才是 sqlite3/psycopg 异常）。"""
    original = getattr(exc, "orig", None)
    return original if isinstance(original, BaseException) else exc


def _psycopg_error_type() -> type[Exception] | None:
    """psycopg 的异常基类；驱动未安装时返回 ``None``（SQLite 过渡期回归不需要它）。"""
    try:  # 延迟导入：没装驱动也要能做 SQLITE 侧分类
        import psycopg
    except Exception:  # noqa: BLE001 - 缺驱动不等于分类失败
        return None
    return psycopg.Error


def _sqlstate(exc: Any) -> str | None:
    value = getattr(exc, "sqlstate", None) or getattr(exc, "pgcode", None)
    return str(value) if value else None


def classify(exc: BaseException) -> DbErrorKind:
    """驱动异常 → :class:`DbErrorKind`（API 层据此 507 / 503 / 500）。"""
    candidate = driver_exception(exc)
    if isinstance(candidate, sqlite3.Error):
        return SQLITE_PROFILE.map_db_error(exc)
    psycopg_error = _psycopg_error_type()
    if psycopg_error is not None and isinstance(candidate, psycopg_error):
        return POSTGRES_PROFILE.map_db_error(exc)
    if _sqlstate(candidate):
        # 驱动类型不可判（例如只装了 SQLAlchemy 包装层/测试注入）：有 SQLSTATE 即按 PG 口径。
        return POSTGRES_PROFILE.map_db_error(exc)
    return DbErrorKind.UNKNOWN


def driver_error_types() -> tuple[type[Exception], ...]:
    """可直接注册到 API 异常处理器的**裸驱动异常基类**（按驱动族）。

    SQLAlchemy 通常会把驱动异常包成 ``DBAPIError``（已由 SQLAlchemy 的
    ``OperationalError``/``DBAPIError`` handler 覆盖），但仍存在裸驱动异常逃逸到
    ASGI 层的路径（测试注入、驱动在连接建立阶段直接抛出）。

    v1.1 W3-7：这个集合由 ``console/db`` 提供，``console/api`` 不再 ``import sqlite3``
    —— 业务层对 SQLite 零直接依赖（静态门禁 ``tests/test_pg_only_runtime.py``）。
    注册在 ``Exception`` 之前；Starlette 按异常 MRO 查找 handler，所以基类即可覆盖子类。
    """
    types: list[type[Exception]] = [sqlite3.Error]
    psycopg_error = _psycopg_error_type()
    if psycopg_error is not None:
        types.append(psycopg_error)
    return tuple(types)


def is_retryable(exc: BaseException) -> bool:
    """是否属于「瞬时并发冲突」（``40001``/``40P01``/SQLite busy）——重试判定与分类同源。"""
    candidate = driver_exception(exc)
    psycopg_error = _psycopg_error_type()
    if psycopg_error is not None and isinstance(candidate, psycopg_error):
        return POSTGRES_PROFILE.is_retryable(exc)
    if isinstance(candidate, sqlite3.Error):
        return SQLITE_PROFILE.is_retryable(exc)
    if _sqlstate(candidate):
        return POSTGRES_PROFILE.is_retryable(exc)
    return False
