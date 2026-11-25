"""PostgreSQL 方言 profile（骨架：W3-2 填充实现，W3-1 只固定契约与注册）。

D1=A：PostgreSQL ≥ 15 是 Console 唯一目标后端，URL 必须为
``postgresql+psycopg://...``（同步 SQLAlchemy 栈，不引入 asyncpg）。本模块在 W3-1
只提供：

- 方言能力位（无进程内写闸 / 无 ``BEGIN IMMEDIATE`` / 无 ``user_version`` /
  无文件级备份 / 无 fsguard，改用 advisory lock 串行化迁移）；
- 与 SQLite profile 完全相同的契约方法签名（业务层无需感知差异）；
- 错误映射与可重试判定（PG SQLSTATE 只依赖驱动异常对象上的 ``sqlstate``/``pgcode``，
  可在无 PG 连接的单测里用伪造异常验证）。

未实现的引擎/预检/备份/容量/健康方法显式抛 ``NotImplementedError``，由 W3-2 落地，
避免出现「看起来能用、实际静默降级」的假实现。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sqlalchemy import Engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session
from sqlalchemy.sql import Insert
from sqlalchemy.sql.type_api import TypeEngine

from console.db.dialect.contracts import (
    DbErrorKind,
    DialectCapabilities,
    StorageProfile,
)

#: 可**有界重试**的 SQLSTATE（仅幂等语句；指数退避，上限 3 次）。
RETRYABLE_SQLSTATES = frozenset({"40001", "40P01"})
#: 磁盘/内存耗尽（映射 507，本次操作未生效）。
DISK_FULL_SQLSTATES = frozenset({"53100", "53200"})
#: 连接数耗尽 / 暂不可用（映射 503 DB_BUSY / DB_UNAVAILABLE）。
BUSY_SQLSTATES = frozenset({"53300"})
UNAVAILABLE_SQLSTATES = frozenset({"57P03", "08006", "08001", "08003"})


def _sqlstate(exc: BaseException) -> str | None:
    """从驱动异常解包 SQLSTATE（SQLAlchemy 包装时在 ``exc.orig`` 上）。"""
    for candidate in (getattr(exc, "orig", None), exc):
        if candidate is None:
            continue
        value = getattr(candidate, "sqlstate", None) or getattr(candidate, "pgcode", None)
        if value:
            return str(value)
    return None


class PostgresProfile(StorageProfile):
    """PostgreSQL 契约实现（W3-2 填充；本卡为零行为变化的适配层骨架）。"""

    name = "postgresql"
    capabilities = DialectCapabilities(
        supports_write_gate=False,
        supports_begin_immediate=False,
        supports_user_version=False,
        supports_file_backup=False,
        supports_fs_guard=False,
        supports_advisory_locks=True,
    )

    def create_engine(self, database_url: str, **kwargs: object) -> Engine:
        try:
            url = make_url(database_url)
        except Exception as exc:  # noqa: BLE001 - 统一成可读的 fail-closed
            raise ValueError("无法解析 PostgreSQL 数据库 URL") from exc
        if url.drivername != "postgresql+psycopg":
            raise ValueError(
                "PostgreSQL URL 必须显式使用 postgresql+psycopg:// 驱动（当前 "
                f"drivername={url.drivername!r}）"
            )
        raise NotImplementedError(
            "PostgreSQL profile 的引擎/预检/备份实现由 W3-2 落地（本卡只建契约骨架）"
        )

    def initialize_connection(self, engine: Engine) -> None:
        raise NotImplementedError("W3-2：SET statement_timeout / lock_timeout 等连接初始化")

    def verify_startup(
        self,
        engine: Engine,
        *,
        database_url: str | None = None,
        fs_guard_enabled: bool | None = None,
    ) -> dict[str, object]:
        raise NotImplementedError("W3-2：PG 连通性/版本≥15/vector 扩展/alembic head 预检")

    def session_class(self) -> type[Session]:
        """PG 不启用进程内写闸：多写者由 MVCC + 行锁保证。"""
        return Session

    def begin_immediate(self, session: Session) -> bool:
        """PG 无 ``BEGIN IMMEDIATE`` 语义：保持接口但为 no-op（40+ 调用点无需改动）。"""
        return False

    def try_begin_immediate(self, session: Session, *, timeout: float = 0.25) -> bool:
        """PG 无写闸可抢：尽力而为语义下直接视为「可直接写」。"""
        return False

    def holds_write_gate(self, session: Session) -> bool:
        return False

    @property
    def json_type(self) -> TypeEngine[Any]:
        return JSONB()

    def insert_statement(self, model: type[object]) -> Insert:
        return postgresql_insert(model)

    def export_backup(self, engine: Engine, backup_dir: str | Path, *, label: str = "") -> Any:
        raise NotImplementedError("W3-2/W3-4：pg_dump --format=custom")

    def verify_backup(
        self, path: str | Path, *, expected_tables: int | None = None
    ) -> dict[str, object]:
        raise NotImplementedError("W3-4：pg_restore --list 校验")

    def restore_backup(
        self, source: str | Path, target: str | Path, *, safety_copy: bool = True
    ) -> Any:
        raise NotImplementedError("W3-4：pg_restore 到临时库 + 校验清单")

    def capacity(
        self, engine: Engine, *, min_free: int | None = None
    ) -> dict[str, object] | None:
        raise NotImplementedError("W3-4：pg_database_size / 表空间余量")

    def local_file_path(self, engine: Engine) -> Path | None:
        """PG 没有「库文件」概念：容量/备份走数据库大小与 pg_dump。"""
        return None

    def assert_capacity(
        self, engine: Engine, *, extra_bytes: int = 0, min_free: int | None = None
    ) -> dict[str, object]:
        raise NotImplementedError("W3-4：PG 容量预检（空间不足由 53100 映射 507）")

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
        return DbErrorKind.UNKNOWN

    def schema_version(self, engine: Engine) -> dict[str, object]:
        raise NotImplementedError("W3-2：alembic_version 为唯一版本事实源")

    def health(self, engine: Engine) -> dict[str, object]:
        raise NotImplementedError("W3-2/W3-4：server_version/synchronous_commit/in_recovery")


#: registry 使用的单例（profile 无实例状态）。
POSTGRES_PROFILE = PostgresProfile()
