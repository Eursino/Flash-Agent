"""SQLite 方言 profile：引擎、PRAGMA 基线、进程内写闸与事务开启（过渡期回归方言）。

v1.1 D1=A：PostgreSQL 是唯一目标后端，SQLite 仅服务既有回归套件（W3-7 统一移除）。
本模块是**全部** SQLite 专有逻辑的唯一归属地：PRAGMA 基线 / WAL / 进程内写闸 /
``BEGIN IMMEDIATE`` / busy_timeout / fsguard 调用 / ``PRAGMA user_version`` / 文件级
在线备份。业务层（``console/api``、``console/services``、``console/control``、
``runtime``）不得判断方言，只能通过 ``console.db.dialect`` 暴露的 ``StorageProfile``
契约使用；``console/db/base.py`` 保留同名 re-export 以兼容 v1.0 调用点，**行为零变化**。

Constraint：
- Console 数据库只允许单一写入者（本地持久卷，禁止网络共享盘）；
- 每个连接都必须设置 WAL / synchronous=FULL / foreign_keys=ON / busy_timeout（写闸后备，
  默认 500ms、上限 500ms、下限 250ms，见 ``sqlite_busy_timeout_ms()``）；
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

import logging
import math
import os
import sqlite3
import threading
import time
import traceback
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import Engine, JSON, create_engine, event, func, text
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.sql import Insert
from sqlalchemy.sql.type_api import TypeEngine

from console.db import fsguard, storage
from console.db.dialect.contracts import (
    DbErrorKind,
    DialectCapabilities,
    StorageProfile,
    WRITE_SEEN_KEY,
)

BUSY_TIMEOUT_MS = 5000
POOL_SIZE = 16
MAX_OVERFLOW = 24
POOL_TIMEOUT_SECONDS = 30

#: 驱动层忙等上限（毫秒）。pysqlite 的 busy handler 在 C 层忙等**不释放 GIL**，
#: 16 个读线程 + 1 个写线程时会把整个进程卡住数秒（实测 p90 10s = 2×5s）。
#: 因此驱动层只留很短的忙等，真正的排队交给写闸与下面的 Python 重试（time.sleep 释放 GIL）。
#:
#: **与写闸预算的关系（DEF-005）**：写闸正确串行化之后，进程内同一时刻只应有一个写者，
#: 驱动层忙等只剩「跨进程竞争」这一种用途，因此它是**后备**而不是主防线：
#: 默认取 ``min(FA_WRITE_GATE_TIMEOUT_MS, 500)``（下限 250，见
#: :func:`sqlite_busy_timeout_ms`)——够跨进程短提交错开，又把单次
#: GIL 阻塞上界钉在 500ms；超出的等待由 :func:`begin_immediate` 的 Python 重试
#: （sleep 释放 GIL）在写闸预算内完成。可用 ``FA_SQLITE_BUSY_TIMEOUT_MS`` 显式覆盖。
DRIVER_BUSY_TIMEOUT_MS = 250
DRIVER_BUSY_TIMEOUT_MAX_MS = 500
#: Python 侧锁重试总预算（秒）：跨进程竞争时按此预算重试，超时再返回 503。
LOCK_RETRY_TOTAL_SECONDS = 5.0

#: 写闸等待预算（毫秒，环境变量 ``FA_WRITE_GATE_TIMEOUT_MS``，默认 6000）。
#: 默认值 = 历史上的「LOCK_RETRY_TOTAL_SECONDS + 1s」= 6s，行为不变。
#: **只用于慢速本地盘调优，不构成对 NFS / SMB / FUSE 等网络文件系统的支持**：
#: 网络盘写延迟（实测 NFS 约 2.8s vs 本地 0.3s）是量级问题，调大预算只会把故障
#: 从「写闸超时」变成「请求长时间挂起」，正确的解是把热库放本地盘
#: （启动期由 ``console/db/fsguard.py`` 强制拦截）。
DEFAULT_WRITE_GATE_TIMEOUT_MS = 6000
#: 写闸预算下限与驱动忙等下限（250ms）对齐：预算若可配到 250 以下，单次驱动忙等
#: （下限 250ms、且不释放 GIL）就会超出预算（复审 MINOR-08）。
MIN_WRITE_GATE_TIMEOUT_MS = 250
MAX_WRITE_GATE_TIMEOUT_MS = 600_000
_WRITE_GATE_WARNED: set[str] = set()

#: 进程内写闸（C-02）：同一进程只允许一个写事务在 SQLite 层排队，
#: 避免 pysqlite 忙等回调（不释放 GIL）把持锁线程卡死数秒。
#: 用普通 Lock（非 RLock）：允许不同线程释放，FastAPI 线程池里 begin/commit
#: 可能落在不同线程上。
_WRITE_GATE = threading.Lock()
_WRITE_GATE_KEY = "fa_write_gate"
_WRITE_GATE_AT_KEY = "fa_write_gate_at"
#: 内部原子操作（如 BEGIN IMMEDIATE 重试里的 rollback）抑制写闸释放：
#: 这类回滚只结束 SQLAlchemy 的空会话事务，不代表 SQLite 写事务结束（DEF-005）。
_GATE_RELEASE_SUPPRESS_KEY = "fa_write_gate_suppress_release"
#: 写闸当前持有者（诊断用：超时报错里带上「谁持有、持有多久」）。
_GATE_HOLDER: dict[str, object] = {}
#: 会话是否执行过写操作（C-02 诊断：只读请求不得写库，见 get_db 的告警）。
#: 键名本身定义在契约层（``console.db.dialect.contracts.WRITE_SEEN_KEY``，W3-7），
#: 业务层不 import 本模块。
#: 写闸持有超过该秒数时打 WARN（定位长事务；0 表示关闭）。
GATE_SLOW_HOLD_WARN_SECONDS = float(os.environ.get("FA_GATE_SLOW_WARN", "2.0") or 0)
#: 需要写闸的语句前缀（读语句一律不取写闸）。
_WRITE_STATEMENT_PREFIXES = ("INSERT", "UPDATE", "DELETE", "REPLACE", "CREATE", "DROP", "ALTER",
                             "VACUUM", "REINDEX")

#: 事务追踪（FLASH_AGENT_DB_TRACE=1）：打印持有超过阈值的连接事务，定位锁竞争。
_TRACE_ENABLED = os.environ.get("FLASH_AGENT_DB_TRACE") == "1"
_TRACE_THRESHOLD_SECONDS = 1.0
_trace_open: dict[int, tuple[float, str, str]] = {}
_trace_guard = threading.Lock()
_trace_started = False

logger = logging.getLogger("flashagent.console.db.gate")
_GATE_DEBUG = os.environ.get("FA_DB_GATE_DEBUG") == "1"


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


def _install_pragmas(engine: Engine) -> None:
    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_connection, _record) -> None:  # noqa: ANN001
        # C-02：读路径必须是 DEFERRED —— 读请求不得在事务开始即取写锁。
        # 写路径由 begin_immediate() 在业务写入前显式 BEGIN IMMEDIATE（见模块 docstring）。
        dbapi_connection.isolation_level = "DEFERRED"
        _dbg("pool_connect", conn=id(dbapi_connection))
        _register_conn(dbapi_connection)
        cursor = dbapi_connection.cursor()
        try:
            # 注意：**不要**在这里执行 ``PRAGMA journal_mode=WAL``。
            # journal_mode 是库级持久属性（引擎创建前由 ``_ensure_wal`` 设置一次），
            # 而 ``PRAGMA journal_mode=WAL`` 在切换模式时需要写锁。连接池增长（启动/高并发
            # 时新建连接）会并发执行本钩子，等于在写闸之外凭空插入无闸写入者：
            # E2E 实测它会把正在提交的写事务挤成 ``database is locked``（每次新建连接必有）。
            cursor.execute("PRAGMA synchronous=FULL")
            cursor.execute("PRAGMA foreign_keys=ON")
            # 驱动层忙等是**后备**（跨进程竞争），预算与写闸协调，见 sqlite_busy_timeout_ms()。
            cursor.execute(f"PRAGMA busy_timeout={sqlite_busy_timeout_ms()}")
        finally:
            cursor.close()

    @event.listens_for(engine, "begin")
    def _on_begin(connection) -> None:  # noqa: ANN001
        _trace_begin(connection)
        if _GATE_DEBUG:
            # 刷新连接登记的持有线程（池连接会换线程使用，pool_connect 时登记的信息会过期）
            _register_conn(connection)
        _dbg("conn_begin", conn=id(connection))

    @event.listens_for(engine, "before_cursor_execute")
    def _on_statement(connection, cursor, statement, parameters, context, executemany):  # noqa: ANN001
        _trace_statement(connection, cursor, statement, parameters, context, executemany)
        if _GATE_DEBUG:
            dbapi = getattr(cursor, "connection", None)
            info = _CONN_REGISTRY.get(id(dbapi)) if dbapi is not None else None
            if info is not None:
                info["sql"] = " ".join(str(statement).split())[:80]
        if _GATE_DEBUG and _is_write_statement(statement):
            head = " ".join(str(statement).split())[:50]
            _dbg("write_sql", conn=id(connection), sql=head)

    def _release_connection_gate(connection, *_args: object) -> None:  # noqa: ANN001
        _trace_end(connection)
        _dbg("conn_end", conn=id(connection))

    event.listen(engine, "commit", _release_connection_gate)
    event.listen(engine, "rollback", _release_connection_gate)
    event.listen(engine, "close", _release_connection_gate)
    event.listen(engine, "close_detached", _release_connection_gate)


def _ensure_wal(database_url: str) -> None:
    """在引擎创建前把库切换为 WAL（幂等；失败不阻断，连接事件会再尝试）。

    路径解析统一走 :func:`console.db.fsguard.database_path`：``file:`` URI 形式
    （``sqlite:///file:/data/x.db?uri=true``）此前被 ``split("sqlite:///")`` 取成
    ``file:/data/x.db``，会被当成**相对文件名**在 CWD 里凭空建一个空库
    （与复审 MAJOR-02 同源：守卫与写路径都读错了真实 DB 位置）。
    """
    path = fsguard.database_path(database_url)
    if path is None:  # 内存库（:memory: / mode=memory）
        return
    try:
        connection = sqlite3.connect(str(path), timeout=BUSY_TIMEOUT_MS / 1000)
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


def create_engine_for_url(database_url: str) -> Engine:
    """创建带 PRAGMA 基线的 SQLite 引擎（registry 只会在 scheme=sqlite 时调用）。

    保留 v1.0 的全部建引擎行为：先 ``_ensure_wal``，再按同一组连接参数建池，
    最后挂连接/事务事件（PRAGMA 基线、事务追踪、写闸诊断）。
    """
    _ensure_wal(database_url)
    engine = create_engine(
        database_url,
        future=True,
        connect_args={
            "check_same_thread": False,
            # 3.12+ 的 sqlite3.connect(timeout=) 等价于 busy_timeout；连接事件里会按
            # sqlite_busy_timeout_ms() 再显式设置一次（两者保持一致）。
            "timeout": max(BUSY_TIMEOUT_MS, sqlite_busy_timeout_ms()) / 1000,
        },
        pool_pre_ping=True,
        pool_size=POOL_SIZE,
        max_overflow=MAX_OVERFLOW,
        pool_timeout=POOL_TIMEOUT_SECONDS,
    )
    _install_pragmas(engine)
    return engine


def create_db_engine(database_url: str) -> Engine:
    """v1.0 兼容入口：等价于 ``get_profile(database_url).create_engine(...)``。"""
    from console.db.dialect import create_db_engine as _registry_create

    return _registry_create(database_url)


def local_database_path(database_url: str) -> Path | None:
    """从 SQLite URL 解析数据库文件路径；非 SQLite URL 返回 ``None``。

    与非 DB 业务代码（如快照目录推导）共用，避免业务层自己 ``startswith("sqlite:")``。
    解析口径与历史上 ``skill_backfill_service.default_snapshot_dir`` 逐字一致。
    """
    if not database_url.startswith("sqlite:"):
        return None
    raw = database_url.split("://", 1)[1].lstrip("/")
    return Path("/" + raw) if database_url.startswith("sqlite:////") else Path(raw)


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(
        bind=engine, expire_on_commit=False, autoflush=False, future=True, class_=GatedSession
    )


def _dbg(kind: str, **fields: object) -> None:
    """FA_DB_GATE_DEBUG=1 时打印事务/写闸事件（定位锁竞争；默认关闭）。"""
    if not _GATE_DEBUG:
        return
    detail = " ".join(f"{key}={value}" for key, value in fields.items())
    print(f"[dbg] {kind} t={time.monotonic():.3f} thread={threading.current_thread().name} {detail}",
          flush=True)


def _stack_hint(limit: int = 8) -> str:
    """当前调用栈摘要（仅文件名:行号，供长事务诊断）。"""
    frames = traceback.extract_stack(limit=limit + 1)[:-1]
    return "<-".join(f"{Path(frame.filename).name}:{frame.lineno}" for frame in reversed(frames))


#: FA_DB_GATE_DEBUG=1 时登记每条池连接的创建者，用于定位「谁占着写锁」。
_CONN_REGISTRY: dict[int, dict[str, object]] = {}


def _register_conn(connection: object) -> None:
    """登记连接（始终以 **DBAPI 连接** 为键，``connection.in_transaction`` 才等价于 SQLite 实况）。

    SQLAlchemy ``Connection.in_transaction`` 对**只读**自动事务也为 True，用它判断
    「谁持有 SQLite 写锁」会得到一堆假阳性（本轮排查实测）。
    """
    if not _GATE_DEBUG:
        return
    dbapi = getattr(connection, "connection", None)
    dbapi = getattr(dbapi, "dbapi_connection", dbapi)
    if dbapi is None:
        return
    previous = _CONN_REGISTRY.get(id(dbapi)) or {}
    _CONN_REGISTRY[id(dbapi)] = {
        "conn": dbapi,
        "thread": threading.current_thread().name,
        "at": time.monotonic(),
        "hint": _stack_hint(12),
        "sql": previous.get("sql", ""),
    }


def _open_write_transactions() -> list[str]:
    """列出当前仍处于写事务（``in_transaction``）的连接（仅调试模式）。"""
    items: list[str] = []
    for conn_id, info in list(_CONN_REGISTRY.items()):
        connection = info.get("conn")
        try:
            in_tx = bool(getattr(connection, "in_transaction", False))
        except Exception:  # pragma: no cover - 连接已失效
            in_tx = False
        if in_tx:
            age = time.monotonic() - float(info.get("at") or 0)
            items.append(
                f"conn={conn_id} age={age:.2f}s thread={info.get('thread')} hint={info.get('hint')}"
            )
    return items


def _registry_snapshot() -> str:
    """写闸诊断：连接池内所有已知连接的 ``in_transaction`` 状态摘要。"""
    parts: list[str] = []
    for conn_id, info in list(_CONN_REGISTRY.items()):
        connection = info.get("conn")
        try:
            in_tx = bool(getattr(connection, "in_transaction", False))
        except Exception:  # pragma: no cover - 连接已失效
            in_tx = False
        age = time.monotonic() - float(info.get("at") or 0)
        parts.append(
            f"{conn_id}:in_tx={int(in_tx)}:age={age:.2f}:thread={info.get('thread')}"
            f":sql={str(info.get('sql') or '')[:40]}"
        )
    return " | ".join(parts) or "<empty>"


def _describe_holder() -> str:
    """写闸持有者描述（用于诊断闸超时；不含敏感信息）。"""
    holder = dict(_GATE_HOLDER)
    if not holder:
        return "<none>"
    started = holder.get("at")
    held = time.monotonic() - started if isinstance(started, float) else 0.0
    return (
        f"thread={holder.get('thread')} held={held:.2f}s "
        f"since_hint={holder.get('hint', '')}"
    )


def _warn_once(key: str, message: str, *args: object) -> None:
    """同一条写闸配置告警每进程只打一次（避免每请求刷日志）。"""
    if key in _WRITE_GATE_WARNED:
        return
    _WRITE_GATE_WARNED.add(key)
    logger.warning(message, *args)


def write_gate_timeout_ms() -> int:
    """写闸等待预算（毫秒）；非法值回落默认并告警，超范围按边界裁剪。

    每次读取环境变量（不缓存），便于测试与运维现场调整后重启生效。

    ``inf``/``-inf``/``1e999``/``nan`` 这类**非有限值**必须显式拒绝：``int(float('inf'))``
    抛 ``OverflowError``，只捕 ``ValueError`` 会让每个写请求 500（复审 MINOR-01）。
    """
    raw = os.environ.get("FA_WRITE_GATE_TIMEOUT_MS")
    if raw is None or not raw.strip():
        return DEFAULT_WRITE_GATE_TIMEOUT_MS
    try:
        parsed = float(raw.strip())
    except ValueError:
        _warn_once(
            "invalid",
            "FA_WRITE_GATE_TIMEOUT_MS=%r 不是数字，回落默认 %d ms",
            raw,
            DEFAULT_WRITE_GATE_TIMEOUT_MS,
        )
        return DEFAULT_WRITE_GATE_TIMEOUT_MS
    if not math.isfinite(parsed):
        _warn_once(
            "not-finite",
            "FA_WRITE_GATE_TIMEOUT_MS=%r 不是有限数值，回落默认 %d ms",
            raw,
            DEFAULT_WRITE_GATE_TIMEOUT_MS,
        )
        return DEFAULT_WRITE_GATE_TIMEOUT_MS
    value = int(parsed)
    if value < MIN_WRITE_GATE_TIMEOUT_MS:
        _warn_once(
            "min",
            "FA_WRITE_GATE_TIMEOUT_MS=%d 低于下限，按 %d ms 执行",
            value,
            MIN_WRITE_GATE_TIMEOUT_MS,
        )
        return MIN_WRITE_GATE_TIMEOUT_MS
    if value > MAX_WRITE_GATE_TIMEOUT_MS:
        _warn_once(
            "max",
            "FA_WRITE_GATE_TIMEOUT_MS=%d 超过上限，按 %d ms 执行",
            value,
            MAX_WRITE_GATE_TIMEOUT_MS,
        )
        return MAX_WRITE_GATE_TIMEOUT_MS
    return value


def write_gate_timeout_seconds() -> float:
    return write_gate_timeout_ms() / 1000.0


def sqlite_busy_timeout_ms() -> int:
    """驱动层 ``busy_timeout``（毫秒）：写闸预算的**后备**，不是主防线。

    默认 ``min(写闸预算, 500ms)``、下限 ``DRIVER_BUSY_TIMEOUT_MS``（250ms）：
    - 进程内并发由写闸串行化，不需要驱动层长时间忙等；
    - 跨进程竞争时单次驱动忙等最多 500ms（pysqlite 忙等不释放 GIL，长忙等会
      拖住整个进程），剩余预算交给 :func:`begin_immediate` 的 Python 重试；
    - ``FA_SQLITE_BUSY_TIMEOUT_MS`` 可显式覆盖（上下限 50～60000）。
    """
    raw = os.environ.get("FA_SQLITE_BUSY_TIMEOUT_MS")
    if raw is not None and raw.strip():
        try:
            parsed = float(raw.strip())
        except ValueError:
            parsed = float("nan")
        if math.isfinite(parsed):
            return max(50, min(int(parsed), 60_000))
        _warn_once(
            "busy-invalid",
            "FA_SQLITE_BUSY_TIMEOUT_MS=%r 不是有限数值，回落默认 %d ms",
            raw,
            DRIVER_BUSY_TIMEOUT_MS,
        )
    return max(DRIVER_BUSY_TIMEOUT_MS,
               min(write_gate_timeout_ms(), DRIVER_BUSY_TIMEOUT_MAX_MS))


def _acquire_write_gate(session: Session, *, timeout: float | None = None) -> bool:
    """取进程内写闸；超时则按「数据库繁忙」抛错（由 API 层映射 503）。

    ``timeout`` 给定时改为**尽力而为**语义：取不到返回 ``False``（调用方自行跳过），
    用于可丢弃的审计写（会话活跃时间），避免这类写把请求线程长期堵在闸上。
    未给定时使用 ``FA_WRITE_GATE_TIMEOUT_MS``（默认 6000ms）。
    """
    if session.info.get(_WRITE_GATE_KEY):
        return True
    if timeout is None:
        wait = write_gate_timeout_seconds()
    else:
        # 尽力而为路径（可丢弃的审计写）：完全不读 FA_WRITE_GATE_TIMEOUT_MS，
        # 因此该配置的非法值也不可能在这条路径上抛错（复审 MINOR-01）。
        wait = max(0.0, float(timeout))
    started = time.monotonic()
    if not _WRITE_GATE.acquire(timeout=wait):
        if timeout is not None:
            _dbg("gate_skip", session=id(session), waited=f"{time.monotonic() - started:.3f}",
                 holder=_describe_holder())
            return False
        _dbg("gate_timeout", session=id(session), holder=_describe_holder(),
             waited=f"{time.monotonic() - started:.2f}")
        raise OperationalError(
            "BEGIN IMMEDIATE",
            {},
            sqlite3.OperationalError(
                f"database is locked (write gate timeout after {wait:.2f}s; "
                f"FA_WRITE_GATE_TIMEOUT_MS; holder: {_describe_holder()})"
            ),
        )
    waited = time.monotonic() - started
    if waited > 0.05:
        _dbg("gate_wait", session=id(session), waited=f"{waited:.3f}")
    session.info[_WRITE_GATE_KEY] = True
    session.info[_WRITE_GATE_AT_KEY] = time.monotonic()
    _GATE_HOLDER.update(
        thread=threading.current_thread().name,
        at=time.monotonic(),
        hint=_stack_hint(),
    )
    return True


def _is_busy_error(exc: BaseException) -> bool:
    original = getattr(exc, "orig", exc)
    message = str(original).lower()
    return "database is locked" in message or "database is busy" in message


def _release_write_gate(session: Session, *, force: bool = False) -> None:
    """释放写闸——**只有 SQLite 写事务真正结束时**才释放。

    DEF-005 根因（本轮实测）：SQLAlchemy ``Session.flush()`` 内部会开一个**子事务**
    （``SessionTransaction``），flush 结束时它 ``close()`` 触发
    ``after_transaction_end``。旧实现一看到该事件就释放写闸 → 请求在第一次
    INSERT/UPDATE（flush）之后就把闸放掉，而 SQLite 的写事务仍在进行（要到
    ``commit()`` 才结束）。于是其它线程拿到闸去做 ``BEGIN IMMEDIATE``，被仍持有
    写锁的连接挡住，驱动层只有 250ms 忙等 → ``database is locked`` → 503 DB_BUSY。
    12 并发写实测：每次 flush 放闸一次，503×74、locked×111。

    现在的判定：``session.in_transaction()`` 仍为 True（根事务还在）时**不释放**，
    只打一条 ``gate_release_deferred`` 诊断；``force=True`` 只用于会话销毁
    （``close()``，连接会回池并 rollback，写锁必然释放）。
    """
    if not session.info.get(_WRITE_GATE_KEY):
        return
    if not force:
        if session.info.get(_GATE_RELEASE_SUPPRESS_KEY):
            _dbg("gate_release_suppressed", session=id(session))
            return
        try:
            if session.in_transaction():
                # flush 的子事务结束 / savepoint 回滚：SQLite 写事务仍在进行，不得放闸。
                _dbg("gate_release_deferred", session=id(session))
                return
        except Exception:  # pragma: no cover - 会话已失效按可释放处理
            pass
    session.info.pop(_WRITE_GATE_KEY, None)
    held = 0.0
    started = session.info.pop(_WRITE_GATE_AT_KEY, None)
    if isinstance(started, float):
        held = time.monotonic() - started
    _GATE_HOLDER.pop("at", None)
    if _GATE_DEBUG:
        _dbg("gate_release", session=id(session), held=f"{held:.2f}", force=force,
             hint=_stack_hint(6))
    try:
        _WRITE_GATE.release()
    except RuntimeError:  # pragma: no cover - 防御性：不重复释放
        pass
    if GATE_SLOW_HOLD_WARN_SECONDS and held > GATE_SLOW_HOLD_WARN_SECONDS:
        logger.warning(
            "write gate held %.2fs thread=%s session=%s hint=%s",
            held,
            threading.current_thread().name,
            id(session),
            _GATE_HOLDER.get("hint", ""),
        )
        _dbg("gate_slow", session=id(session), held=f"{held:.2f}")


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
            self.info[WRITE_SEEN_KEY] = True
            _dbg("gate_write", session=id(self), sql=" ".join(str(statement).split())[:40])
        return super().execute(statement, *args, **kwargs)

    def flush(self, *args, **kwargs):  # noqa: ANN002, ANN003, ANN201
        explicit = args[0] if args else None
        pending = bool(explicit) or bool(self.new or self.dirty or self.deleted)
        if pending:
            _acquire_write_gate(self)
            self.info[WRITE_SEEN_KEY] = True
        _dbg("gate_flush", session=id(self))
        return super().flush(*args, **kwargs)

    def commit(self):  # noqa: ANN201
        try:
            return super().commit()
        finally:
            # 根事务结束后才真正放闸（release 内部会再确认 in_transaction()）
            _release_write_gate(self)
            _dbg("gate_commit_done", session=id(self))

    def rollback(self):  # noqa: ANN201
        try:
            return super().rollback()
        finally:
            _release_write_gate(self)
            _dbg("gate_rollback_done", session=id(self))

    def close(self):  # noqa: ANN201
        try:
            return super().close()
        finally:
            # 会话销毁：连接回池必然 rollback，写锁会被释放，因此强制放闸，
            # 避免「异常路径未 commit/rollback 就 close」把闸漏持有（进程内写死锁）。
            _release_write_gate(self, force=True)
            _dbg("gate_close_done", session=id(self))


def begin_immediate(session: Session) -> bool:
    """在写事务开始前显式 ``BEGIN IMMEDIATE``，取得 RESERVED 写锁（C-02）。

    必须在**任何写入之前**调用：此时连接尚未开启写事务，SQLite 会按 busy_timeout
    排队等待而不是在事务中途升级快照（那会直接 ``database is locked``）。
    返回是否真正开启了事务；若会话已在事务中则返回 False（幂等）。

    进程内先过写闸（见 :class:`GatedSession`）：pysqlite 的忙等回调不释放 GIL，
    若让两个线程直接在 SQLite 层抢锁，持锁线程会被忙等线程卡住数秒。

    **写闸持有区间 = SQLite 写事务生命周期**（DEF-005）：取到闸后直到本会话
    commit/rollback 才放闸；重试 ``BEGIN IMMEDIATE`` 时只 sleep，不放闸、也不再
    重新排队（放闸会让其它线程插入，形成级联 busy）。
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
                # 会话已在 SQLAlchemy 事务里（例如调用方先做了读）：让调用方按既有
                # 事务继续，闸保留到事务结束。
                _dbg("begin_immediate_already_in_tx", session=id(session))
                return False
            if _GATE_DEBUG:
                _dbg("begin_immediate_busy", session=id(session), err=str(exc)[:120],
                     gate_locked=_WRITE_GATE.locked(),
                     open_txs=_open_write_transactions(),
                     registry=_registry_snapshot())
            if not _is_busy_error(exc) or time.monotonic() >= deadline:
                _release_write_gate(session, force=True)
                raise
            # 跨进程竞争：驱动层忙等只有 sqlite_busy_timeout_ms()，这里用
            # time.sleep 重试（释放 GIL，避免把同进程其它线程一起卡住）。
            # rollback 只清理 SQLAlchemy 的空会话事务；抑制它放闸——本线程仍然
            # 是「排队中」的写者，闸必须一直握着，否则会重新引入 DEF-005 级联。
            session.info[_GATE_RELEASE_SUPPRESS_KEY] = True
            try:
                session.rollback()
            except Exception:  # noqa: BLE001 - 连接已失效时交给上层
                pass
            finally:
                session.info.pop(_GATE_RELEASE_SUPPRESS_KEY, None)
            time.sleep(0.01 + (time.monotonic() % 0.01))


def try_begin_immediate(session: Session, *, timeout: float = 0.25) -> bool:
    """尽力取写闸并 ``BEGIN IMMEDIATE``；取不到不排队，直接返回 ``False``。

    N-01：会话活跃时间这类**可丢弃**的审计写不能为了写一行而排队数秒，
    否则会把调用线程与请求链拖慢。业务写仍然使用 :func:`begin_immediate`（必须成功）。
    """
    if session.info.get(_WRITE_GATE_KEY):
        return False
    if not _acquire_write_gate(session, timeout=timeout):
        return False
    try:
        session.execute(text("BEGIN IMMEDIATE"))
        return True
    except OperationalError:
        # 跨进程写锁被占：本次放弃（下一次请求还会尝试）。
        _release_write_gate(session, force=True)
        return False


@event.listens_for(Session, "after_transaction_end")
@event.listens_for(Session, "after_soft_rollback")
def _on_session_transaction_end(session: Session, *_args: object) -> None:
    # 事务结束事件（含 flush 的**子事务**结束、savepoint 回滚）都会走到这里。
    # 是否真正结束 SQLite 写事务由 _release_write_gate 自己判定（in_transaction），
    # 子事务结束不会放闸——这正是 DEF-005 的根因。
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


def holds_write_gate(session: Session) -> bool:
    """本会话是否已持有进程内写闸（= 已在受写闸保护的写事务里）。

    只读请求（GET）默认 ``BEGIN DEFERRED``、不持写闸；写请求由 :func:`begin_immediate`
    在业务逻辑之前取闸。懒初始化这类「读路径顺带写库」的幂等逻辑必须先问一句：
    已在写事务里就地写（本进程唯一写者），否则另开**短写事务**串行化（DEF-017 B-1）。
    """
    return bool(session.info.get(_WRITE_GATE_KEY))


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


class SQLiteProfile(StorageProfile):
    """SQLite 方言契约实现（过渡期回归方言；语义与 v1.0 完全一致）。

    所有方法都是**对既有模块级函数的委托或等价搬移**，没有新增行为：

    - 引擎：``create_engine_for_url``（``_ensure_wal`` + 同一组连接参数 + PRAGMA 事件）；
    - 连接初始化：``_install_pragmas``（DEFERRED + synchronous/foreign_keys/busy_timeout）；
    - 事务：``begin_immediate`` / ``try_begin_immediate``（进程内写闸 + ``BEGIN IMMEDIATE``）；
    - JSON 列：``JSON``（渲染为 TEXT，CHECK 由 ORM 声明，见 §5.4）；
    - Upsert：``sqlalchemy.dialects.sqlite.insert``（``ON CONFLICT DO UPDATE``）；
    - 备份：委托 ``console.db.backup`` 的 sqlite3 在线备份；
    - 错误映射：委托 ``console.db.storage`` 的 busy / disk-full 判定；
    - 版本追踪：``PRAGMA user_version``（PG 用 ``alembic_version``，见 W3-2）。
    """

    name = "sqlite"
    capabilities = DialectCapabilities(
        supports_write_gate=True,
        supports_begin_immediate=True,
        supports_user_version=True,
        supports_file_backup=True,
        supports_fs_guard=True,
        supports_advisory_locks=False,
    )

    def create_engine(self, database_url: str, **kwargs: object) -> Engine:  # noqa: ARG002
        """建引擎；额外 kwargs 保留给 W3-2 的 PG 池参数，SQLite 忽略。"""
        return create_engine_for_url(database_url)

    def initialize_connection(self, engine: Engine) -> None:
        _install_pragmas(engine)

    @property
    def json_type(self) -> TypeEngine[object]:
        return JSON()

    def json_text(self, column, *path: str):  # noqa: ANN001, ANN201
        """JSON 路径取值：``json_extract(col, '$.a.b')``（PG 侧是 ``->>``）。"""
        if not path:
            raise ValueError("json_text 需要至少一个路径段")
        return func.json_extract(column, "$." + ".".join(path))

    def json_valid(self, column):  # noqa: ANN001, ANN201
        """SQLite 的 JSON 文本有效性：``json_valid(col) = 1``（与 v1.0 SQL 同形）。"""
        return func.json_valid(column) == 1

    def json_type_check(self, column: str, *, allow_array: bool = False) -> str:  # noqa: ARG002
        """JSON 列 CHECK 的 SQLite 渲染：``json_valid(col)``（数组/对象不区分）。"""
        return f"json_valid({column})"

    def greatest(self, *expressions):  # noqa: ANN001, ANN201
        """逐行最大值：SQLite 的标量 ``max(a, b)``（PG 侧是 ``greatest``）。"""
        return func.max(*expressions)

    def can_write_in_place(self, session: Session) -> bool:
        """SQLite 只有**已持写闸**的会话才能就地写（只读会话补写会升级写锁）。"""
        return holds_write_gate(session)

    def lock_critical_section(self, session: Session, *, key: str) -> bool:  # noqa: ARG002
        """SQLite 临界区 = 进程内写闸 + ``BEGIN IMMEDIATE``（语义与 v1.0 一致）。"""
        return begin_immediate(session)

    def text_order(self, column):  # noqa: ANN001, ANN201
        """SQLite 默认 ``BINARY`` 即字节序：保持原表达式（逐字不变）。"""
        return column


    def insert_statement(self, model: type[object]) -> Insert:
        return sqlite_insert(model)

    def session_class(self) -> type[Session]:
        return GatedSession

    def begin_immediate(self, session: Session) -> bool:
        return begin_immediate(session)

    def try_begin_immediate(self, session: Session, *, timeout: float = 0.25) -> bool:
        return try_begin_immediate(session, timeout=timeout)

    def holds_write_gate(self, session: Session) -> bool:
        return holds_write_gate(session)

    def verify_startup(
        self,
        engine: Engine,
        *,
        database_url: str | None = None,
        fs_guard_enabled: bool | None = None,
    ) -> dict[str, object]:
        """启动预检：热库文件系统守卫（网络盘 fail-closed）+ 版本/写闸状态。

        ``fs_guard_enabled`` 为 ``None`` 时沿用 fsguard 的环境变量判定口径；
        main lifespan 传入 ``settings.db_fs_guard_enabled``，与 v1.0 完全一致。
        """
        url = database_url or str(engine.url)
        guard = fsguard.assert_database_storage_local(url, enabled=fs_guard_enabled)
        return {
            "storage_profile": self.name,
            "fs_guard": guard,
            "schema_version": self.schema_version(engine),
            "write_gate": self.capabilities.supports_write_gate,
            "begin_immediate": self.capabilities.supports_begin_immediate,
        }

    def schema_version(self, engine: Engine) -> dict[str, object]:
        with engine.connect() as conn:
            return {"user_version": conn.exec_driver_sql("PRAGMA user_version").scalar()}

    def health(self, engine: Engine) -> dict[str, object]:
        """``/ready`` 的 ``database`` 块：字段与 v1.0 逐字一致（前端/运维依赖）。"""
        pragmas = read_pragmas(engine)
        with engine.connect() as conn:
            tables = [
                row[0]
                for row in conn.exec_driver_sql(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name NOT LIKE 'sqlite_%' AND name != 'alembic_version'"
                )
            ]
        return {
            "journal_mode": pragmas["journal_mode"],
            "synchronous": pragmas["synchronous"],
            "foreign_keys": pragmas["foreign_keys"],
            "busy_timeout": pragmas["busy_timeout"],
            # DEF-005：驱动层 busy_timeout 只是**后备**（跨进程竞争 + 防丢唤醒），
            # 进程内排队由写闸串行化，预算见 write_gate_timeout_ms。
            "busy_timeout_role": "backstop",
            "busy_timeout_expected": sqlite_busy_timeout_ms(),
            "write_gate_timeout_ms": write_gate_timeout_ms(),
            "user_version": pragmas["user_version"],
            "table_count": len(tables),
        }

    def capacity(
        self, engine: Engine, *, min_free: int | None = None
    ) -> dict[str, object] | None:
        """数据库文件所在卷的空间状态；内存库返回 ``None``（无文件可查）。"""
        path = storage.database_file(engine)
        if path is None:
            return None
        return storage.storage_status(path, min_free=min_free)

    def local_file_path(self, engine: Engine) -> Path | None:
        return storage.database_file(engine)

    def assert_capacity(
        self, engine: Engine, *, extra_bytes: int = 0, min_free: int | None = None
    ) -> dict[str, object]:
        """写前空间预检；不足时抛 :class:`console.db.storage.StorageFullError`。

        文件库不存在时跳过（与 v1.0 ``backup_service`` 的判定一致：没有文件就没有
        「备份产物空间」问题，真正的写入失败仍由 SQLite 磁盘满错误兜底）。
        """
        path = storage.database_file(engine)
        if path is None or not path.exists():
            return {"skipped": True, "reason": "no database file"}
        return storage.assert_engine_storage(engine, extra_bytes=extra_bytes, min_free=min_free)

    def export_backup(self, engine: Engine, backup_dir: str | Path, *, label: str = ""):
        # W3-7：sqlite3 Online Backup API 实现已移出运行时模块 ``console.db.backup``
        # （那里只剩 pg_dump/pg_restore），收敛到过渡期方言专属模块。
        from console.db.dialect import sqlite_backup

        return sqlite_backup.create_backup(engine, backup_dir, label=label)

    def verify_backup(self, path: str | Path, *, expected_tables: int | None = None):
        from console.db.dialect import sqlite_backup

        return sqlite_backup.verify_backup(path, expected_tables=expected_tables)

    def restore_backup(
        self, source: str | Path, target: str | Path, *, safety_copy: bool = True
    ):
        from console.db.dialect import sqlite_backup

        return sqlite_backup.restore_backup(source, target, safety_copy=safety_copy)

    def is_retryable(self, exc: BaseException) -> bool:
        return _is_busy_error(exc)

    def map_db_error(self, exc: BaseException) -> DbErrorKind:
        if storage.is_disk_full_error(exc):
            return DbErrorKind.DISK_FULL
        if _is_busy_error(exc):
            return DbErrorKind.BUSY
        return DbErrorKind.UNKNOWN


#: registry 使用的单例（profile 无实例状态）。
SQLITE_PROFILE = SQLiteProfile()

