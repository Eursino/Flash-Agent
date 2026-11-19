"""SQLite 引擎与 PRAGMA 基线（需求 §8.1）。

Constraint：
- Console 数据库只允许单一写入者（本地持久卷，禁止网络共享盘）；
- 每个连接都必须设置 WAL / synchronous=FULL / foreign_keys=ON / busy_timeout=5000；
- 进程内用一把事务锁串行化 DBAPI 事务：SQLite 单写入者 + 控制面高频心跳/遥测，
  串行化可彻底消除 ``database is locked`` 与锁升级死锁；事务均为毫秒级，
  管理面吞吐（每秒几十次）远未饱和。
"""

from __future__ import annotations

import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

BUSY_TIMEOUT_MS = 5000
POOL_SIZE = 16
MAX_OVERFLOW = 24
POOL_TIMEOUT_SECONDS = 10

#: 串行化所有 DBAPI 事务（同一进程内）。
#: 使用非归属的 ``threading.Lock``：SQLAlchemy/FastAPI 可能在不同线程完成 commit/rollback，
#: RLock 的线程归属语义会导致锁无法释放（已实测死锁）。
_TRANSACTION_LOCK = threading.Lock()
_TX_STATE = threading.Lock()
_TX_DEPTH = 0
_TRANSACTION_OWNERS: dict[int, tuple[float, str]] = {}
_LOCK_TIMEOUT_SECONDS = 30
_WATCHDOG_STARTED = False


def _start_watchdog() -> None:
    global _WATCHDOG_STARTED
    if _WATCHDOG_STARTED:
        return
    _WATCHDOG_STARTED = True

    def loop() -> None:
        import sys
        import traceback

        while True:
            time.sleep(10)
            now = time.time()
            for tid, (started, _stack) in list(_TRANSACTION_OWNERS.items()):
                if now - started > 15:
                    frame = sys._current_frames().get(tid)
                    print(f"[db-watchdog] tx held {now-started:.0f}s by thread {tid}",
                          flush=True)
                    if frame is not None:
                        traceback.print_stack(frame, limit=16)

    threading.Thread(target=loop, name="db-lock-watchdog", daemon=True).start()


def _acquire_transaction_lock() -> None:
    import traceback

    global _TX_DEPTH
    with _TX_STATE:
        first = _TX_DEPTH == 0
        _TX_DEPTH += 1
        _TRANSACTION_OWNERS[threading.get_ident()] = (
            time.time(), "".join(traceback.format_stack(limit=8))
        )
    if first:
        if not _TRANSACTION_LOCK.acquire(timeout=_LOCK_TIMEOUT_SECONDS):
            import logging

            logging.getLogger("flashagent.console.db").error(
                "等待 SQLite 事务锁超时；当前持有者:\n%s",
                "\n".join(f"thread={tid} since={ts:.1f}" for tid, (ts, _s)
                          in _TRANSACTION_OWNERS.items()),
            )
            with _TX_STATE:
                _TX_DEPTH = max(0, _TX_DEPTH - 1)
            raise TimeoutError("SQLite 事务锁等待超时")
    _start_watchdog()


def _release_transaction_lock() -> None:
    global _TX_DEPTH
    with _TX_STATE:
        if _TX_DEPTH == 0:
            return
        _TX_DEPTH -= 1
        remaining = _TX_DEPTH
        if remaining == 0:
            _TRANSACTION_OWNERS.clear()
    if remaining == 0:
        try:
            _TRANSACTION_LOCK.release()
        except RuntimeError:  # pragma: no cover - 已释放
            pass


class Base(DeclarativeBase):
    """所有 fa_ 表的声明式基类。"""


def _install_pragmas(engine: Engine) -> None:
    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_connection, _record) -> None:  # noqa: ANN001
        cursor = dbapi_connection.cursor()
        try:
            # journal_mode 是库级持久属性；并发下重复设置可能返回 SQLITE_BUSY，
            # 失败不影响正确性（库已是 WAL），因此不把连接判为失败。
            try:
                cursor.execute("PRAGMA journal_mode=WAL")
            except sqlite3.OperationalError:
                pass
            cursor.execute("PRAGMA synchronous=FULL")
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
        finally:
            cursor.close()

    @event.listens_for(engine, "begin")
    def _acquire_lock(_connection) -> None:  # noqa: ANN001
        _acquire_transaction_lock()

    @event.listens_for(engine, "commit")
    def _release_lock_on_commit(_connection) -> None:  # noqa: ANN001
        _release_transaction_lock()

    @event.listens_for(engine, "rollback")
    def _release_lock_on_rollback(_connection) -> None:  # noqa: ANN001
        _release_transaction_lock()


def _ensure_wal(database_url: str) -> None:
    """在引擎创建前把库切换为 WAL（幂等；失败不阻断，连接事件会再尝试）。"""
    path = database_url.split("sqlite:///")[-1]
    if not path or path.startswith(":memory:"):
        return
    try:
        connection = sqlite3.connect(path, timeout=BUSY_TIMEOUT_MS / 1000)
    except sqlite3.Error:
        return
    try:
        connection.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
        connection.execute("PRAGMA journal_mode=WAL")
    except sqlite3.Error:
        pass
    finally:
        connection.close()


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
    _ensure_wal(database_url)
    engine = create_engine(
        database_url,
        future=True,
        connect_args={"check_same_thread": False, "timeout": BUSY_TIMEOUT_MS / 1000},
        pool_pre_ping=True,
        pool_size=POOL_SIZE,
        max_overflow=MAX_OVERFLOW,
        pool_timeout=POOL_TIMEOUT_SECONDS,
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
