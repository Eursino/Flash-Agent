"""存储方言 registry（v1.1 D1=A：PostgreSQL 唯一目标后端）。

唯一入口
--------
- :func:`get_profile`：``str`` URL / ``Engine`` / ``Connection`` / ``Session`` → 方言 profile；
- :func:`create_db_engine`：按 URL scheme 选择 profile 建引擎；
- :func:`dialect_name`：URL/连接 → scheme 名（未知 scheme **fail-closed**）。

业务代码（``console/api``、``console/services``、``console/control``、``runtime``）
只能通过这些函数拿能力，禁止自己判断方言：静态门禁见
``scripts/audit/audit_sqlite_coupling.py``（``--max-business-adapter 0``）。

v1.1 W4-6（SQLite 退役）：注册表**只含 PostgreSQL**。``sqlite://`` 等历史 URL 一律
``ValueError``（fail-closed），错误信息只带 scheme，**不带**含密码的完整 URL；
存量 SQLite 库的导入走 ``scripts/migrate_sqlite_to_pg.py``（只读源库，不经本 registry）。
"""

from __future__ import annotations

import logging

from sqlalchemy import Engine
from sqlalchemy.engine import Connection, make_url
from sqlalchemy.orm import Session

from console.db.dialect.contracts import (
    POSTGRESQL_SCHEME,
    SUPPORTED_SCHEMES,
    DbErrorKind,
    DialectCapabilities,
    StorageProfile,
)
from console.db.dialect.postgres import POSTGRES_PROFILE

logger = logging.getLogger("flashagent.console.db.dialect")

#: scheme → profile（顺序固定，便于启动日志与测试断言）。
PROFILES: dict[str, StorageProfile] = {
    POSTGRESQL_SCHEME: POSTGRES_PROFILE,
}

__all__ = [
    "PROFILES",
    "DbErrorKind",
    "DialectCapabilities",
    "StorageProfile",
    "create_db_engine",
    "dialect_name",
    "get_profile",
    "supported_schemes",
]


def supported_schemes() -> tuple[str, ...]:
    return SUPPORTED_SCHEMES


def dialect_name(target: str | Engine | Connection | Session) -> str:
    """解析目标对象的方言名；无法解析/未注册时 fail-closed。"""
    if isinstance(target, str):
        try:
            scheme = make_url(target).get_backend_name()
        except Exception as exc:  # noqa: BLE001 - make_url 对空串/畸形 URL 抛多类异常
            raise ValueError("无法解析数据库 URL（方言未知，拒绝启动）") from exc
    elif isinstance(target, Session):
        return dialect_name(target.get_bind())
    elif isinstance(target, (Engine, Connection)):
        scheme = target.dialect.name
    else:
        raise TypeError(
            "get_profile 只接受 URL 字符串 / Engine / Connection / Session，"
            f"收到 {type(target).__name__}"
        )
    if scheme not in PROFILES:
        raise ValueError(
            f"不支持的数据库方言 {scheme!r}（支持：{', '.join(supported_schemes())}）"
        )
    return scheme


def get_profile(target: str | Engine | Connection | Session) -> StorageProfile:
    """按 URL scheme / 连接方言返回 :class:`StorageProfile`（未知方言 fail-closed）。"""
    return PROFILES[dialect_name(target)]


def create_db_engine(database_url: str, **kwargs: object) -> Engine:
    """按 URL scheme 建引擎（v1.1 起只接受 PostgreSQL）。"""
    profile = get_profile(database_url)
    logger.debug("storage_profile=%s", profile.name)
    return profile.create_engine(database_url, **kwargs)
