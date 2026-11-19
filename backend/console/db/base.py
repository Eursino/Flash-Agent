"""SQLite 引擎与 PRAGMA 基线（需求 §8.1）。

Constraint：
- Console 数据库只允许单一写入者（本地持久卷，禁止网络共享盘）；
- 每个连接都必须设置 WAL / synchronous=FULL / foreign_keys=ON / busy_timeout=5000；
- **读写事务分离**（C-01/C-02）：读路径用 SQLite 默认的 ``DEFERRED``（WAL 下快照读不取写锁），
  写路径在业务写入前显式 ``BEGIN IMMEDIATE`` 取写锁，由 SQLite 自己按 ``busy_timeout`` 排队。

为什么读路径必须是 ``DEFERRED``
-------------------------------
旧实现对所有连接设置 ``isolation_level="IMMEDIATE"``：任何连接在第一条 DML 前都会
``BEGIN IMMEDIATE``，再叠加「每个请求都 ``UPDATE fa_user_sessions.last_seen_at``」，
读接口与心跳/遥测写事务互相抢写锁，``busy_timeout=5000`` 被击穿 → ``database is locked``。
现在的做法：

1. 驱动层 ``isolation_level="DEFERRED"``（读请求不持写锁）；
2. 写请求在进入业务逻辑前由 :func:`begin_immediate` 显式 ``BEGIN IMMEDIATE``，
   冲突时按 ``busy_timeout`` 排队等待，而不是在事务中途升级快照导致 ``SQLITE_BUSY``；
3. 每个请求的 ``last_seen_at`` 改为节流写（默认 60s 一次）。

不能只在进程内加一把全局锁：进程内锁无法感知连接/线程的交叉持有（FastAPI 线程池会让
begin 与 commit 落在不同线程），自制的引用计数会让后来的线程绕过锁直接并发写入。

**进程内写闸（write gate）为什么必须加**
--------------------------------------
``busy_timeout`` 的等待发生在 pysqlite 的 C 层忙等回调里，**不释放 GIL**：两个线程同时写时，
持锁线程会被持 GIL 的忙等线程卡住，直到 ``busy_timeout``（5s）到点，实测同一进程内
2 个并发写事务 p50 高达 10～20s（2～4 倍 busy_timeout）。所以进程内必须先用一把
``threading.RLock`` 把写事务排队（``lock.acquire`` 会释放 GIL，不阻碍持锁线程提交），
``busy_timeout`` 只用于跨进程竞争。写闸在会话事务结束时（commit / rollback / close）
由 Session 事件自动释放，不会因异常路径漏放。
"""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import Engine, create_engine, event, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

BUSY_TIMEOUT_MS = 5000
POOL_SIZE = 16
MAX_OVERFLOW = 24
POOL_TIMEOUT_SECONDS = 30

#: 驱动层忙等上限（毫秒）。pysqlite 的 busy handler 在 C 层忙等**不释放 GIL**，
#: 16 个读线程 + 1 个写线程时会把整个进程卡住数秒（实测 p90 10s = 2×5s）。
#: 因此驱动层只留很短的忙等，真正的排队交给下面的 Python 重试（time.sleep 释放 GIL）。
DRIVER_BUSY_TIMEOUT_MS = 50
#: Python 侧锁重试总预算（秒）：跨进程竞争时按此预算重试，超时再返回 503。
LOCK_RETRY_TOTAL_SECONDS = 5.0

#: 进程内写闸（C-02）：同一进程只允许一个写事务在 SQLite 层排队，
#: 避免 pysqlite 忙等回调（不释放 GIL）把持锁线程卡死数秒。
#: 用普通 Lock（非 RLock）：允许不同线程释放，FastAPI 线程池里 begin/commit
#: 可能落在不同线程上。
_WRITE_GATE = threading.Lock()
_WRITE_GATE_KEY = "fa_write_gate"
#: 需要写闸的语句前缀（读语句一律不取写闸）。
_WRITE_STATEMENT_PREFIXES = ("INSERT", "UPDATE", "DELETE", "REPLACE", "CREATE", "DROP", "ALTER",
                             "VACUUM", "REINDEX")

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
        # C-02：读路径必须是 DEFERRED —— 读请求不得在事务开始即取写锁。
        # 写路径由 begin_immediate() 在业务写入前显式 BEGIN IMMEDIATE（见模块 docstring）。
        dbapi_connection.isolation_level = "DEFERRED"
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
            cursor.execute(f"PRAGMA busy_timeout={DRIVER_BUSY_TIMEOUT_MS}")
        finally:
            cursor.close()

    @event.listens_for(engine, "begin")
    def _on_begin(connection) -> None:  # noqa: ANN001
        _trace_begin(connection)

    @event.listens_for(engine, "before_cursor_execute")
    def _on_statement(connection, cursor, statement, parameters, context, executemany):  # noqa: ANN001
        _trace_statement(connection, cursor, statement, parameters, context, executemany)

    def _release_connection_gate(connection, *_args: object) -> None:  # noqa: ANN001
        _trace_end(connection)

    event.listen(engine, "commit", _release_connection_gate)
    event.listen(engine, "rollback", _release_connection_gate)
    event.listen(engine, "close", _release_connection_gate)
    event.listen(engine, "close_detached", _release_connection_gate)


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
    return sessionmaker(
        bind=engine, expire_on_commit=False, autoflush=False, future=True, class_=GatedSession
    )


def _acquire_write_gate(session: Session) -> None:
    """取进程内写闸；超时则按「数据库繁忙」抛错（由 API 层映射 503）。"""
    if session.info.get(_WRITE_GATE_KEY):
        return
    if not _WRITE_GATE.acquire(timeout=LOCK_RETRY_TOTAL_SECONDS + 1.0):
        raise OperationalError(
            "BEGIN IMMEDIATE", {}, sqlite3.OperationalError("database is locked")
        )
    session.info[_WRITE_GATE_KEY] = True


def _is_busy_error(exc: BaseException) -> bool:
    original = getattr(exc, "orig", exc)
    message = str(original).lower()
    return "database is locked" in message or "database is busy" in message


def _release_write_gate(session: Session) -> None:
    if session.info.pop(_WRITE_GATE_KEY, False):
        try:
            _WRITE_GATE.release()
        except RuntimeError:  # pragma: no cover - 防御性：不重复释放
            pass


def _is_write_statement(statement: object) -> bool:
    try:
        head = str(statement).lstrip()[:10].upper()
    except Exception:  # pragma: no cover - 非法语句交给 SQLAlchemy 报错
        return False
    return head.startswith(_WRITE_STATEMENT_PREFIXES)


class GatedSession(Session):
    """会话级写闸（C-02）：任何写操作前先排队，事务结束自动释放。

    为什么在会话层而不是在 SQLite 层排队：pysqlite 的 ``busy_timeout`` 忙等回调
    不释放 GIL，两个线程在 SQLite 层抢锁时会互相卡到 busy_timeout 到点（实测
    2 个并发写事务 p50 = 10s）。``threading.Lock.acquire`` 会释放 GIL，持锁线程
    可以正常跑完并在毫秒级释放。
    """

    def execute(self, statement, *args, **kwargs):  # noqa: ANN001, ANN201
        if _is_write_statement(statement):
            _acquire_write_gate(self)
        return super().execute(statement, *args, **kwargs)

    def flush(self, *args, **kwargs):  # noqa: ANN002, ANN003, ANN201
        _acquire_write_gate(self)
        return super().flush(*args, **kwargs)

    def commit(self):  # noqa: ANN201
        try:
            return super().commit()
        finally:
            _release_write_gate(self)

    def rollback(self):  # noqa: ANN201
        try:
            return super().rollback()
        finally:
            _release_write_gate(self)

    def close(self):  # noqa: ANN201
        try:
            return super().close()
        finally:
            _release_write_gate(self)


def begin_immediate(session: Session) -> bool:
    """在写事务开始前显式 ``BEGIN IMMEDIATE``，取得 RESERVED 写锁（C-02）。

    必须在**任何写入之前**调用：此时连接尚未开启写事务，SQLite 会按 busy_timeout
    排队等待而不是在事务中途升级快照（那会直接 ``database is locked``）。
    返回是否真正开启了事务；若会话已在事务中则返回 False（幂等）。

    进程内先过写闸（见 :class:`GatedSession`）：pysqlite 的忙等回调不释放 GIL，
    若让两个线程直接在 SQLite 层抢锁，持锁线程会被忙等线程卡住数秒。
    """
    if session.info.get(_WRITE_GATE_KEY):
        return False
    _acquire_write_gate(session)
    deadline = time.monotonic() + LOCK_RETRY_TOTAL_SECONDS
    while True:
        try:
            session.execute(text("BEGIN IMMEDIATE"))
            return True
        except OperationalError as exc:
            if "within a transaction" in str(exc).lower():
                _release_write_gate(session)
                return False
            if not _is_busy_error(exc) or time.monotonic() >= deadline:
                _release_write_gate(session)
                raise
            # 跨进程竞争：驱动层忙等只有 DRIVER_BUSY_TIMEOUT_MS，这里用
            # time.sleep 重试（释放 GIL，避免把同进程其它线程一起卡住）。
            try:
                session.rollback()
            except Exception:  # noqa: BLE001 - 连接已失效时交给上层
                pass
            # rollback 会触发 after_soft_rollback 释放写闸（那是为了异常路径不漏放）。
            # 但重试本身就是「还在排队」，必须把闸重新拿回来：否则本线程会在没有闸的
            # 情况下再次 BEGIN IMMEDIATE，与其它线程交替持锁，形成级联等待直到预算耗尽
            # （实测：4 线程 × 4 事务在满负载的测试进程里偶发 6s 闸超时）。
            _acquire_write_gate(session)
            time.sleep(0.01 + (time.monotonic() % 0.01))


@event.listens_for(Session, "after_transaction_end")
@event.listens_for(Session, "after_soft_rollback")
def _on_session_transaction_end(session: Session, *_args: object) -> None:
    # 事务结束（commit / rollback / close 触发的 rollback）一律释放写闸，
    # 确保异常与超时路径不会漏放导致进程内写死锁。
    _release_write_gate(session)


@contextmanager
def session_scope(factory: sessionmaker[Session], *, write: bool = False) -> Iterator[Session]:
    """会话上下文；``write=True`` 时先取写锁（后台控制面写事务使用）。"""
    session = factory()
    try:
        if write:
            begin_immediate(session)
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
