"""DEF-005 回归：写闸持有区间必须等于 SQLite 写事务生命周期。

缺陷（阶段三测试 R1 P0）：12 并发写出 503 ``DB_BUSY``×74、``database is locked``×111，
失败点 ``BEGIN IMMEDIATE``。根因是 SQLAlchemy ``Session.flush()`` 内部开**子事务**，
flush 结束时子事务 ``close()`` 触发 ``after_transaction_end``，旧实现据此立刻释放
进程内写闸 —— 而 SQLite 写事务要到 ``commit()`` 才结束。闸被提前放走后，其它线程
拿闸去做 ``BEGIN IMMEDIATE``，被仍持有写锁的连接挡住，驱动层忙等 250ms 后
``database is locked``。修复前复现见 ``docs/evidence/test_r1_r2/def005_before.json``
（12 并发 24 个请求里 22 个超时、日志有 locked）；修复后同一场景 1744 请求 0 失败
（``def005_after.json``）。
"""

from __future__ import annotations

import threading
import time
import uuid

import pytest

# v1.1 设计 §9.2：本文件断言 SQLite 专有语义（文件库/WAL/写闸/PRAGMA/DDL 基线），
# PG 全量矩阵用 -m "not sqlite_only" 排除；随 SQLite 路径退役（W4）整块删除。
pytestmark = pytest.mark.sqlite_only

# v1.1 W3-7：``_WRITE_GATE`` 是 SQLite 方言专属符号，已从 ``console.db.base``
# （方言中立门面）移出，测试直接引方言模块。
from console.db.dialect import sqlite as db_base
from console.db.models import Node


def _node(name: str) -> Node:
    return Node(
        id=str(uuid.uuid4()),
        name=name,
        status="online",
        created_at="2026-01-01T00:00:00Z",
        updated_at="2026-01-01T00:00:00Z",
    )


def test_flush_subtransaction_must_not_release_write_gate(app) -> None:
    """flush（含子事务结束）不得释放写闸——DEF-005 根因回归。"""
    factory = app.state.session_factory
    db = factory()
    try:
        db_base.begin_immediate(db)
        assert db_base._WRITE_GATE.locked(), "begin_immediate 后必须持有写闸"

        db.add(_node("def005-flush"))
        db.flush()
        # 旧实现：flush 的子事务 close() → after_transaction_end → 闸被释放
        assert db_base._WRITE_GATE.locked(), "flush 之后写闸不得释放（SQLite 写事务仍在进行）"

        db.add(_node("def005-flush-2"))
        db.flush()
        assert db_base._WRITE_GATE.locked(), "第二次 flush 之后写闸仍不得释放"

        db.commit()
        assert not db_base._WRITE_GATE.locked(), "commit 之后写闸必须释放"
    finally:
        db.close()
    assert not db_base._WRITE_GATE.locked(), "close 之后写闸必须释放（异常路径不漏放）"


def test_savepoint_rollback_does_not_release_write_gate(app) -> None:
    """嵌套事务回滚（savepoint）同样不得释放写闸。"""
    factory = app.state.session_factory
    db = factory()
    try:
        db_base.begin_immediate(db)
        nested = db.begin_nested()
        db.add(_node("def005-nested"))
        db.flush()
        nested.rollback()
        assert db.in_transaction(), "根事务仍应存在"
        assert db_base._WRITE_GATE.locked(), "savepoint 回滚不得释放写闸"
        db.rollback()
        assert not db_base._WRITE_GATE.locked(), "根事务回滚后必须释放写闸"
    finally:
        db.close()


def test_gate_is_released_when_session_closed_without_commit(app) -> None:
    """异常路径（未 commit/rollback 直接 close）必须强制放闸，避免进程内写死锁。"""
    factory = app.state.session_factory
    db = factory()
    db_base.begin_immediate(db)
    db.add(_node("def005-close"))
    db.flush()
    assert db_base._WRITE_GATE.locked()
    db.close()
    assert not db_base._WRITE_GATE.locked()


def test_concurrent_writers_serialized_by_gate(app) -> None:
    """12 线程并发写：写闸互斥且零 ``database is locked``。

    「互斥」不是靠耗时统计推断，而是直接计数：进入临界区（begin_immediate 成功）
    的线程数任何时刻都必须为 1。
    """
    factory = app.state.session_factory
    writers = 12
    txns = 4
    errors: list[str] = []
    overlap: list[int] = []
    counter = {"now": 0, "max": 0}
    guard = threading.Lock()

    def writer(index: int) -> None:
        for step in range(txns):
            try:
                db = factory()
                try:
                    db_base.begin_immediate(db)
                    with guard:
                        counter["now"] += 1
                        counter["max"] = max(counter["max"], counter["now"])
                    # 在事务中途做一次 flush + 短暂停顿：旧实现会在 flush 后放闸，
                    # 让别的线程挤进来（counter["max"] 变成 2+）。
                    db.add(_node(f"conc-{index}-{step}"))
                    db.flush()
                    time.sleep(0.01)
                    db.commit()
                finally:
                    with guard:
                        counter["now"] -= 1
                    db.close()
            except Exception as exc:  # noqa: BLE001
                with guard:
                    errors.append(f"{type(exc).__name__}: {exc}")
                if counter["now"] > 0:
                    with guard:
                        counter["now"] -= 1
                return

    threads = [threading.Thread(target=writer, args=(i,), daemon=True) for i in range(writers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=120)

    assert not errors, f"并发写出现错误（含 database is locked）: {errors[:3]}"
    assert all(not thread.is_alive() for thread in threads), "写线程未在预算内完成"
    assert counter["max"] == 1, f"写闸互斥被破坏：同时在临界区的写者数最大 {counter['max']}"
    assert not db_base._WRITE_GATE.locked(), "全部事务结束后写闸必须释放"
    with factory() as db:
        rows = db.query(Node).filter(Node.name.like("conc-%")).count()
    assert rows == writers * txns, f"落库行数不足: {rows} != {writers * txns}"


def test_busy_timeout_is_backstop_of_write_gate_budget(monkeypatch) -> None:
    """驱动层 busy_timeout 与写闸预算协调：是后备（≤500ms），不是主防线。"""
    monkeypatch.delenv("FA_SQLITE_BUSY_TIMEOUT_MS", raising=False)
    monkeypatch.setenv("FA_WRITE_GATE_TIMEOUT_MS", "6000")
    busy = db_base.sqlite_busy_timeout_ms()
    assert busy == 500, busy
    assert busy < db_base.write_gate_timeout_ms(), "驱动忙等必须小于写闸预算（否则单次忙等拖住进程）"

    monkeypatch.setenv("FA_WRITE_GATE_TIMEOUT_MS", "200")
    assert db_base.sqlite_busy_timeout_ms() == db_base.DRIVER_BUSY_TIMEOUT_MS

    monkeypatch.setenv("FA_SQLITE_BUSY_TIMEOUT_MS", "1500")
    assert db_base.sqlite_busy_timeout_ms() == 1500
    monkeypatch.setenv("FA_SQLITE_BUSY_TIMEOUT_MS", "nan")
    assert db_base.sqlite_busy_timeout_ms() == db_base.DRIVER_BUSY_TIMEOUT_MS
    monkeypatch.setenv("FA_SQLITE_BUSY_TIMEOUT_MS", "0")
    assert db_base.sqlite_busy_timeout_ms() == 50


def test_ready_exposes_gate_budget_and_busy_timeout_role(client) -> None:
    """``/ready`` 必须同时暴露驱动忙等（后备）与写闸预算，避免「busy_timeout=250」误读。"""
    response = client.get("/ready")
    assert response.status_code == 200, response.text
    database = response.json()["database"]
    assert database["busy_timeout_role"] == "backstop"
    assert database["write_gate_timeout_ms"] == db_base.write_gate_timeout_ms()
    assert database["busy_timeout"] == db_base.sqlite_busy_timeout_ms()
    assert database["busy_timeout"] <= database["write_gate_timeout_ms"]
