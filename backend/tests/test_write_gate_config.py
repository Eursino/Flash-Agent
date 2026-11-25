"""写闸预算可配：``FA_WRITE_GATE_TIMEOUT_MS``（默认 6000，历史行为不变）。

背景：2026-11-21 测试服务器事故中，NFS 写延迟（约 2.8s）叠加并发写把排队时间推过
硬编码的 6s 写闸预算 → ``write gate timeout`` → control plane tick 失败。
写闸预算因此改为环境变量可调，**但仅用于慢速本地盘调优，不构成对 NFS 的支持**；
网络盘由启动期 ``console/db/fsguard.py`` 直接拒绝。默认值保持 6000ms，本地盘行为不变。
"""

from __future__ import annotations

import time

import pytest

# v1.1 设计 §9.2：本文件断言 SQLite 专有语义（文件库/WAL/写闸/PRAGMA/DDL 基线），
# PG 全量矩阵用 -m "not sqlite_only" 排除；随 SQLite 路径退役（W4）整块删除。
pytestmark = pytest.mark.sqlite_only
from sqlalchemy.exc import OperationalError

# v1.1 W3-7：写闸/PRAGMA/busy_timeout 都是 SQLite 方言专属符号，已从
# ``console.db.base``（方言中立门面）移出，测试直接引方言模块。
from console.db.dialect import sqlite as base


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    monkeypatch.delenv("FA_WRITE_GATE_TIMEOUT_MS", raising=False)
    base._WRITE_GATE_WARNED.clear()
    # alembic 的 fileConfig(disable_existing_loggers=True)（migrations/env.py）会在
    # 同进程内把先创建的所有 logger 置 disabled；本文件要断言告警日志，显式恢复。
    base.logger.disabled = False
    yield
    base._WRITE_GATE_WARNED.clear()


def test_default_is_legacy_six_seconds() -> None:
    assert base.DEFAULT_WRITE_GATE_TIMEOUT_MS == 6000
    assert base.write_gate_timeout_ms() == 6000
    assert base.write_gate_timeout_seconds() == pytest.approx(6.0)


def test_env_override(monkeypatch) -> None:
    monkeypatch.setenv("FA_WRITE_GATE_TIMEOUT_MS", "12000")
    assert base.write_gate_timeout_ms() == 12000
    assert base.write_gate_timeout_seconds() == pytest.approx(12.0)


def test_env_read_per_call(monkeypatch) -> None:
    monkeypatch.setenv("FA_WRITE_GATE_TIMEOUT_MS", "3000")
    assert base.write_gate_timeout_ms() == 3000
    monkeypatch.setenv("FA_WRITE_GATE_TIMEOUT_MS", "4500")
    assert base.write_gate_timeout_ms() == 4500


@pytest.mark.parametrize("raw", ["", "   "])
def test_blank_env_uses_default(monkeypatch, raw: str) -> None:
    monkeypatch.setenv("FA_WRITE_GATE_TIMEOUT_MS", raw)
    assert base.write_gate_timeout_ms() == 6000


def test_invalid_value_falls_back_to_default(monkeypatch, caplog) -> None:
    monkeypatch.setenv("FA_WRITE_GATE_TIMEOUT_MS", "not-a-number")
    with caplog.at_level("WARNING", logger="flashagent.console.db.gate"):
        assert base.write_gate_timeout_ms() == 6000
    assert any("FA_WRITE_GATE_TIMEOUT_MS" in record.message for record in caplog.records)


@pytest.mark.parametrize("raw", ["inf", "-inf", "+inf", "1e999", "-1e999", "nan", "NaN"])
def test_non_finite_value_falls_back_to_default(monkeypatch, caplog, raw: str) -> None:
    """复审 MINOR-01：``int(float('inf'))`` 抛 OverflowError 会让每个写请求 500。"""
    monkeypatch.setenv("FA_WRITE_GATE_TIMEOUT_MS", raw)
    with caplog.at_level("WARNING", logger="flashagent.console.db.gate"):
        assert base.write_gate_timeout_ms() == base.DEFAULT_WRITE_GATE_TIMEOUT_MS
    assert any("不是有限数值" in record.message for record in caplog.records)


def test_non_finite_does_not_break_best_effort_path(app, monkeypatch) -> None:
    """尽力而为路径（显式 timeout）完全不读该配置，非法值也不能抛错。"""
    monkeypatch.setenv("FA_WRITE_GATE_TIMEOUT_MS", "inf")
    session = app.state.session_factory()
    assert base._WRITE_GATE.acquire(timeout=1.0)
    try:
        assert base.try_begin_immediate(session, timeout=0.05) is False
    finally:
        base._WRITE_GATE.release()
        session.close()


def test_non_finite_does_not_break_gated_write_path(app, monkeypatch) -> None:
    """写闸主路径：inf 配置下取闸必须正常（回落 6000ms），而不是 OverflowError。"""
    monkeypatch.setenv("FA_WRITE_GATE_TIMEOUT_MS", "inf")
    session = app.state.session_factory()
    try:
        assert base._acquire_write_gate(session) is True
    finally:
        base._release_write_gate(session)
        session.close()


def test_below_minimum_clamped(monkeypatch, caplog) -> None:
    monkeypatch.setenv("FA_WRITE_GATE_TIMEOUT_MS", "1")
    with caplog.at_level("WARNING", logger="flashagent.console.db.gate"):
        assert base.write_gate_timeout_ms() == base.MIN_WRITE_GATE_TIMEOUT_MS
    assert any("低于下限" in record.message for record in caplog.records)


def test_above_maximum_clamped(monkeypatch, caplog) -> None:
    monkeypatch.setenv("FA_WRITE_GATE_TIMEOUT_MS", "9999999")
    with caplog.at_level("WARNING", logger="flashagent.console.db.gate"):
        assert base.write_gate_timeout_ms() == base.MAX_WRITE_GATE_TIMEOUT_MS
    assert any("超过上限" in record.message for record in caplog.records)


def test_warning_printed_once(monkeypatch, caplog) -> None:
    monkeypatch.setenv("FA_WRITE_GATE_TIMEOUT_MS", "nope")
    with caplog.at_level("WARNING", logger="flashagent.console.db.gate"):
        for _ in range(5):
            base.write_gate_timeout_ms()
    hits = [r for r in caplog.records if "FA_WRITE_GATE_TIMEOUT_MS" in r.message]
    assert len(hits) == 1


def test_busy_timeout_never_exceeds_gate_budget(monkeypatch) -> None:
    """MINOR-08：单次驱动层忙等（不释放 GIL）不得长于写闸预算。

    驱动忙等有 250ms 下限，所以写闸预算的下限必须不低于它；否则预算配得再小，
    一次忙等仍会超出预算（复审实测最多超 150ms）。这里直接断言两个常量的不变式，
    并覆盖「配得比下限还小」的实际取值路径。
    """
    assert base.MIN_WRITE_GATE_TIMEOUT_MS >= base.DRIVER_BUSY_TIMEOUT_MS
    for raw in ("1", "100", "249", "250", "6000", "600000"):
        monkeypatch.setenv("FA_WRITE_GATE_TIMEOUT_MS", raw)
        budget = base.write_gate_timeout_ms()
        assert budget >= base.MIN_WRITE_GATE_TIMEOUT_MS
        monkeypatch.delenv("FA_SQLITE_BUSY_TIMEOUT_MS", raising=False)
        assert base.sqlite_busy_timeout_ms() <= budget, f"{raw}: 驱动忙等超过写闸预算"
    # 显式覆盖驱动忙等时仍受 50～60000 夹取，写闸侧不受影响
    monkeypatch.setenv("FA_WRITE_GATE_TIMEOUT_MS", "6000")
    monkeypatch.setenv("FA_SQLITE_BUSY_TIMEOUT_MS", "1")
    assert base.sqlite_busy_timeout_ms() == 50


def test_gate_timeout_uses_configured_budget(app, monkeypatch) -> None:
    """闸被占满时，等待时长应贴合配置（不是硬编码 6s，也不是立刻放弃）。"""
    monkeypatch.setenv("FA_WRITE_GATE_TIMEOUT_MS", "250")
    session = app.state.session_factory()
    assert base._WRITE_GATE.acquire(timeout=1.0)
    try:
        started = time.monotonic()
        with pytest.raises(OperationalError) as excinfo:
            base.begin_immediate(session)
        elapsed = time.monotonic() - started
    finally:
        base._WRITE_GATE.release()
        session.close()

    assert 0.2 <= elapsed < 2.0, f"write gate wait {elapsed:.3f}s 未贴合 250ms 预算"
    message = str(excinfo.value)
    assert "write gate timeout after 0.25s" in message
    assert "FA_WRITE_GATE_TIMEOUT_MS" in message


def test_default_budget_still_applies_when_env_unset(app) -> None:
    """未配置时行为与历史一致：被占满的闸会等满 6s 预算再报 503。"""
    session = app.state.session_factory()
    assert base._WRITE_GATE.acquire(timeout=1.0)
    try:
        started = time.monotonic()
        with pytest.raises(OperationalError):
            base.begin_immediate(session)
        elapsed = time.monotonic() - started
    finally:
        base._WRITE_GATE.release()
        session.close()

    # 6s 预算（容忍调度抖动，不把它写成精确值断言）
    assert 3.0 <= elapsed < 10.0


def test_touch_gate_override_path_unchanged(app, monkeypatch) -> None:
    """尽力而为语义（``timeout=`` 显式传入）不受 FA_WRITE_GATE_TIMEOUT_MS 影响。"""
    monkeypatch.setenv("FA_WRITE_GATE_TIMEOUT_MS", "60000")
    session = app.state.session_factory()
    assert base._WRITE_GATE.acquire(timeout=1.0)
    try:
        started = time.monotonic()
        assert base.try_begin_immediate(session, timeout=0.05) is False
        elapsed = time.monotonic() - started
    finally:
        base._WRITE_GATE.release()
        session.close()
    assert elapsed < 0.5, f"try_begin_immediate 不应排队到 60s 预算（实际 {elapsed:.3f}s）"
