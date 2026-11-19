"""SQLite 引擎与 PRAGMA 基线（需求 §8.1）。

Constraint：
- Console 数据库只允许单一写入者（本地持久卷，禁止网络共享盘）；
- 每个连接都必须设置 WAL / synchronous=FULL / foreign_keys=ON / busy_timeout=5000；
- 写入序列化交给 SQLite 自身：所有事务以 ``BEGIN IMMEDIATE`` 开启。

为什么用 ``BEGIN IMMEDIATE``
---------------------------
WAL 模式下 ``BEGIN DEFERRED`` 的读快照在升级为写事务时，如果另一个连接已经写入，
SQLite 必须返回 ``SQLITE_BUSY``（不能等待，否则会破坏快照隔离），于是出现
``database is locked`` —— 这是控制面心跳/遥测高频写入时的经典故障。

``BEGIN IMMEDIATE`` 在事务开始就取写锁，冲突时可以安全地按 ``busy_timeout`` 排队等待，
由 SQLite 自己把并发写入串行化，不需要（也不能）在进程内用一把全局锁代替：
进程内锁无法感知连接/线程的交叉持有（FastAPI 线程池会让 begin 与 commit 落在不同线程），
自制的引用计数会让后来的线程绕过锁直接并发写入，反而制造 ``database is locked``。

事务均为毫秒级，管理面吞吐（每秒几十次）远未饱和；读请求在 WAL 下依旧走快照读。
"""

from __future__ import annotations

import os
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
POOL_TIMEOUT_SECONDS = 30

#: 事务追踪（FLASH_AGENT_DB_TRACE=1）：打印持有超过阈值的连接事务，定位锁竞争。
_TRACE_ENABLED = os.environ.get("FLASH_AGENT_DB_TRACE") == "1"
_TRACE_THRESHOLD_SECONDS = 1.0
_trace_open: dict[int, tuple[float, str, str]] = {}
_trace_guard = threading.Lock()
_trace_started = False


def _trace_start_watchdog() -> None:
    global _trace_started
    if _trace_started or not _TRACE_ENABLED:
        return
    _trace_started = True

    def loop() -> None:
        while True:
            time.sleep(1.0)
            now = time.time()
            with _trace_guard:
                items = [
                    (started, thread_name, sql)
                    for started, thread_name, sql in _trace_open.values()
                    if now - started > _TRACE_THRESHOLD_SECONDS
                ]
            for started, thread_name, sql in items:
                print(
                    f"[db-trace] 事务已持有 {now - started:.1f}s thread={thread_name} "
                    f"last_sql={sql[:160]}",
                    flush=True,
                )

    threading.Thread(target=loop, name="db-tx-trace", daemon=True).start()


def _trace_begin(connection) -> None:  # noqa: ANN001
    if not _TRACE_ENABLED:
        return
    with _trace_guard:
        _trace_open[id(connection)] = (time.time(), threading.current_thread().name, "")
    _trace_start_watchdog()


def _trace_statement(_conn, _cursor, statement, _params, _context, _executemany) -> None:  # noqa: ANN001
    if not _TRACE_ENABLED:
        return
    with _trace_guard:
        entry = _trace_open.get(id(_conn))
        if entry is not None:
            _trace_open[id(_conn)] = (entry[0], entry[1], statement)


def _trace_end(connection) -> None:  # noqa: ANN001
    if not _TRACE_ENABLED:
        return
    with _trace_guard:
        _trace_open.pop(id(connection), None)


class Base(DeclarativeBase):
    """所有 fa_ 表的声明式基类。"""


def _install_pragmas(engine: Engine) -> None:
    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_connection, _record) -> None:  # noqa: ANN001
        # 让驱动自己以 BEGIN IMMEDIATE 开启写事务：DML 前隐式取写锁，
        # 冲突时按 busy_timeout 排队，避免 DEFERRED 快照升级导致的 database is locked。
        dbapi_connection.isolation_level = "IMMEDIATE"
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

    event.listen(engine, "begin", _trace_begin)
    event.listen(engine, "after_cursor_execute", _trace_statement)
    event.listen(engine, "commit", _trace_end)
    event.listen(engine, "rollback", _trace_end)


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
