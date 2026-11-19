"""SQLite 引擎与 PRAGMA 基线（需求 §8.1）。

Constraint：
- Console 数据库只允许单一写入者（本地持久卷，禁止网络共享盘）；
- 每个连接都必须设置 WAL / synchronous=FULL / foreign_keys=ON / busy_timeout=5000。
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

BUSY_TIMEOUT_MS = 5000


class Base(DeclarativeBase):
    """所有 fa_ 表的声明式基类。"""


def _install_pragmas(engine: Engine) -> None:
    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_connection, _record) -> None:  # noqa: ANN001
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA synchronous=FULL")
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
        finally:
            cursor.close()


def sqlite_url(path: str | Path) -> str:
    resolved = Path(path).expanduser()
    resolved.parent.mkdir(parents=True, exist_ok=True)
    return f"sqlite:///{resolved}"


def create_db_engine(database_url: str) -> Engine:
    """创建带 PRAGMA 基线的 SQLite 引擎。

    只接受 sqlite URL —— Console 的存储基线是单写入者 SQLite。
    """
    if not database_url.startswith("sqlite:"):
        raise ValueError("Console 仅支持 SQLite 数据库（需求 §8.1）")
    engine = create_engine(
        database_url,
        future=True,
        connect_args={"check_same_thread": False, "timeout": BUSY_TIMEOUT_MS / 1000},
        pool_pre_ping=True,
    )
    _install_pragmas(engine)
    return engine


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, expire_on_commit=False, autoflush=False, future=True)


@contextmanager
def session_scope(factory: sessionmaker[Session]) -> Iterator[Session]:
    session = factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def read_pragmas(engine: Engine) -> dict[str, object]:
    """读取连接级 PRAGMA，供健康检查与测试断言使用。"""
    with engine.connect() as conn:
        return {
            "journal_mode": conn.exec_driver_sql("PRAGMA journal_mode").scalar(),
            "synchronous": conn.exec_driver_sql("PRAGMA synchronous").scalar(),
            "foreign_keys": conn.exec_driver_sql("PRAGMA foreign_keys").scalar(),
            "busy_timeout": conn.exec_driver_sql("PRAGMA busy_timeout").scalar(),
            "user_version": conn.exec_driver_sql("PRAGMA user_version").scalar(),
        }
