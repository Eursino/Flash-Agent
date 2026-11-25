"""Alembic 运行环境。

URL 解析优先级：-x db_url=... > FA_DATABASE_URL 环境变量 > alembic.ini。
"""

from __future__ import annotations

import os
from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, event, pool

from console.db.base import Base
from console.db import models  # noqa: F401  确保所有模型被注册到 metadata

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def _database_url() -> str:
    overrides = context.get_x_argument(as_dictionary=True)
    if overrides.get("db_url"):
        return overrides["db_url"]
    return os.environ.get("FA_DATABASE_URL", config.get_main_option("sqlalchemy.url"))


def run_migrations_offline() -> None:
    context.configure(
        url=_database_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        render_as_batch=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    url = _database_url()
    section = config.get_section(config.config_ini_section) or {}
    section["sqlalchemy.url"] = url
    is_sqlite = url.startswith("sqlite")
    # 双方言（v1.1 W3-3）：SQLite 需要 check_same_thread / timeout 驱动参数，PG 不接受
    # 这些参数（会变成非法连接选项），PG 侧只给 connect_timeout。行为对 SQLite 零变化。
    connect_args: dict[str, object] = (
        {"check_same_thread": False, "timeout": 5}
        if is_sqlite
        else {"connect_timeout": 10}
    )
    connectable = engine_from_config(
        section,
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
        connect_args=connect_args,
    )

    if is_sqlite:
        # 在连接事件里设置 PRAGMA：SQLAlchemy 2.0 的 exec_driver_sql 会 autobegin，
        # 若在 env.py 里直接执行 PRAGMA 会把迁移事务留在未提交状态（版本表被回滚）。
        @event.listens_for(connectable, "connect")
        def _pragma_on_connect(dbapi_connection, _record) -> None:  # noqa: ANN001
            cursor = dbapi_connection.cursor()
            try:
                cursor.execute("PRAGMA journal_mode=WAL")
                cursor.execute("PRAGMA synchronous=FULL")
                cursor.execute("PRAGMA foreign_keys=ON")
                cursor.execute("PRAGMA busy_timeout=5000")
            finally:
                cursor.close()

    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            render_as_batch=True,
            compare_type=True,
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
