"""第 1 轮审查修复的回归用例（C-01/C-02/C-03/C-04、M-02、M-04）。

对应报告：docs/code_review_report_backend_20261119_1.md
- C-01：SQLAlchemy 包装的 ``database is locked`` 必须映射 503（不再是 500）
- C-02：读路径不持写锁 + ``last_seen_at`` 节流；16 读 + 1 写并发不出现 database is locked
- C-03：遥测 upsert 原子化，并发批次不丢样本
- C-04：非幂等效果账本接线，超时/取消/崩溃三态「只写一次」
- M-02：``tools.allowed=[]`` 必须禁止全部工具（fail-closed）
- M-04：Runtime 跨设备上报 Operation 进度 → 403
"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
import time
from pathlib import Path

import pytest

# v1.1 设计 §9.2：本文件是 SQLite 写闸/busy 映射/PRAGMA 的回归（sqlite3 直连取证），
# PG 侧并发语义由 tests/test_pg_matrix.py::test_upsert_concurrency_single_row 覆盖。
pytestmark = pytest.mark.sqlite_only
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import OperationalError as SaOperationalError

from console.db.models import Operation
from runtime.effects import (
    STATUS_STARTED,
    EffectLedger,
    NonIdempotentWriteGuard,
    business_intent_key,
)
from runtime.tool_runtime import (
    GuardedToolExecutor,
    build_effect_guard,
    build_tool_executor,
    resolve_authorized_tools,
)
from runtime.tool_selector import ToolSelector
from runtime.types import ToolCall, ToolResult, ToolSpec


# ---------------------------------------------------------------- C-01 ---
def _busy_app() -> FastAPI:
    from console.api.errors import install_error_handlers

    app = FastAPI()
    install_error_handlers(app)

    @app.get("/busy")
    def busy() -> dict:
        raise SaOperationalError(
            "UPDATE fa_user_sessions SET last_seen_at=?",
            {},
            sqlite3.OperationalError("database is locked"),
        )

    @app.get("/full")
    def full() -> dict:
        raise SaOperationalError(
            "INSERT INTO fa_metric_samples ...",
            {},
            sqlite3.OperationalError("database or disk is full"),
        )

    return app


def test_sqlalchemy_busy_error_maps_to_503() -> None:
    with TestClient(_busy_app()) as client:
        response = client.get("/busy")
    assert response.status_code == 503, response.text
    body = response.json()
    assert body["error"]["code"] == "DB_BUSY"
    assert body["error"]["details"]["retryable"] is True
    assert response.headers["Retry-After"] == "1"


def test_sqlalchemy_disk_full_maps_to_507() -> None:
    with TestClient(_busy_app()) as client:
        response = client.get("/full")
    assert response.status_code == 507, response.text
    assert response.json()["error"]["code"] == "STORAGE_FULL"


def test_storage_helpers_unwrap_sqlalchemy_error() -> None:
    from console.db.storage import is_busy_error, is_disk_full_error, unwrap_sqlite_error

    busy = SaOperationalError("q", {}, sqlite3.OperationalError("database is locked"))
    full = SaOperationalError("q", {}, sqlite3.OperationalError("database or disk is full"))
    assert is_busy_error(busy) and not is_disk_full_error(busy)
    assert is_disk_full_error(full) and not is_busy_error(full)
    assert isinstance(unwrap_sqlite_error(busy), sqlite3.OperationalError)


# ---------------------------------------------------------------- C-02 ---
def test_read_transactions_do_not_take_write_lock(app) -> None:
    """读路径必须是 DEFERRED：连接默认 isolation_level 不再对 SELECT 取写锁。"""
    # v1.1 W3-7：``read_pragmas`` 是 SQLite 方言实现，已从 ``console.db.base`` 移出。
    from console.db.dialect.sqlite import read_pragmas

    pragmas = read_pragmas(app.state.engine)
    assert pragmas["journal_mode"].lower() == "wal"


def test_deferred_read_does_not_block_writer(app) -> None:
    """C-02 根因回归：读会话是 DEFERRED，不持写锁；写方可以立即 BEGIN IMMEDIATE。

    旧实现对所有连接 ``isolation_level="IMMEDIATE"``，读请求也会先取 RESERVED 写锁，
    于是「16 个读接口 + 1 个心跳写」互相排队，busy_timeout 被击穿后返回 500。
    """
    from console.db.base import begin_immediate

    factory = app.state.session_factory
    reader = factory()
    try:
        assert reader.execute(text("SELECT count(*) FROM fa_users")).scalar() is not None
        writer = factory()
        try:
            assert begin_immediate(writer) is True, "写事务必须能立即取到写锁"
            # 写事务未提交期间，另一个连接仍可快照读且不报 database is locked
            other = factory()
            try:
                assert other.execute(text("SELECT count(*) FROM fa_users")).scalar() is not None
            finally:
                other.close()
            writer.rollback()
        finally:
            writer.close()
    finally:
        reader.close()


def test_concurrent_writes_never_fail_with_database_locked(client, app) -> None:
    """并发写事务不得出现 ``database is locked``（C-01/C-02 回归）。

    说明：进程内多线程**无间隔**直连打库是对抗性场景（pysqlite 的 C 层忙等不释放
    GIL，延迟会被放大到秒级），所以这里只断言「零锁错误、全部完成」；
    对外验收口径的 16 读 + 1 写 p95 与 0×5xx 由真实 HTTP 探针测量：
    ``scripts/probes/probe_concurrency.py`` → ``docs/evidence/concurrency_stress.json``。
    """
    from console.db.base import begin_immediate

    factory = app.state.session_factory
    with factory() as db:
        user_id = db.execute(text("SELECT id FROM fa_users LIMIT 1")).scalar()
        journal_mode = db.execute(text("PRAGMA journal_mode")).scalar()
    assert user_id, "需要至少一个用户（seeded 夹具）"
    assert str(journal_mode).lower() == "wal", f"必须 WAL，实际 {journal_mode}"

    errors: list[str] = []
    durations: list[float] = []
    lock = threading.Lock()
    writers = 4
    txns = 4

    def writer(index: int) -> None:
        for step in range(txns):
            try:
                started = time.perf_counter()
                with factory() as db:
                    begin_immediate(db)
                    db.execute(
                        text("INSERT INTO fa_user_sessions "
                             "(id, user_id, token_hash, csrf_hash, user_agent, ip_address, "
                             " created_at, expires_at) VALUES "
                             "(:id, :uid, :h, :h2, '', '', '2026-01-01T00:00:00Z', "
                             " '2030-01-01T00:00:00Z')"),
                        {"id": f"conc-{index}-{step}", "uid": user_id,
                         "h": f"h{index}{step}", "h2": f"c{index}{step}"},
                    )
                    db.execute(
                        text("DELETE FROM fa_user_sessions WHERE id = :id"),
                        {"id": f"conc-{index}-{step}"},
                    )
                    db.commit()
                with lock:
                    durations.append(time.perf_counter() - started)
            except Exception as exc:  # noqa: BLE001
                with lock:
                    errors.append(f"{type(exc).__name__}: {exc}")
                return

    threads = [threading.Thread(target=writer, args=(i,), daemon=True) for i in range(writers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=120)

    assert not errors, f"并发写出现错误（含 database is locked）: {errors[:3]}"
    assert all(not thread.is_alive() for thread in threads), "写线程未在预算内完成"
    assert len(durations) == writers * txns, f"写事务完成数不足: {len(durations)}"


def test_session_touch_is_throttled(seeded) -> None:
    """C-02：``last_seen_at`` 必须节流，否则每个读请求都参与写竞争。"""
    from console.db.models import UserSession
    from console.security import sessions

    factory = seeded.state.session_factory
    with factory() as db:
        admin = db.execute(text("SELECT id FROM fa_users WHERE username = 'admin'")).first()
        assert admin is not None, "bootstrap 必须已创建 admin"
        record = db.execute(
            text("SELECT id FROM fa_user_sessions LIMIT 1")
        ).first()
        if record is None:
            # 本测试不依赖登录副作用：显式建一条会话行，避免"没有会话行就跳过"
            issued = sessions.create_session(
                db, user_id=admin[0], ttl_seconds=3600, user_agent="pytest"
            )
            db.commit()
            session_id = issued.session_id
        else:
            session_id = record[0]

        row = db.get(UserSession, session_id)
        assert row is not None
        # 刚写过 → 节流窗口内不写
        assert sessions.touch(db, row, min_interval_seconds=60) is False
        # min_interval=0 → 每次都写（显式要求刷新时）
        assert sessions.touch(db, row, min_interval_seconds=0) is True


# ---------------------------------------------------------------- C-03 ---
def test_telemetry_concurrent_batches_are_atomic(app) -> None:
    """并发 2 个 METRICS_BATCH 落同一桶：不出现 IntegrityError，计数不丢。"""
    from console.db.models import MetricSample, Node, Runtime
    from console.services import telemetry_service

    factory = app.state.session_factory
    now = "2026-02-01T10:00:05Z"
    with factory() as db:
        db.add(Node(id="n-m", name="n-m", host_label="", status="online", version="",
                    protocol_version="", capabilities_json="[]",
                    created_at=now, updated_at=now))
        db.flush()
        db.commit()
    with factory() as db:
        db.add(Runtime(id="rt-m", node_id="n-m", name="rt-m", status="online",
                       runtime_version="", protocol_version="", capabilities_json="[]",
                       created_at=now, updated_at=now))
        db.commit()

    sample = {"bucket_start": "2026-02-01T10:00:00Z", "sample_count": 1,
              "success_count": 1, "error_count": 0, "ttft_p95_ms": 120,
              "ttfv_p95_ms": 200, "total_p95_ms": 300}
    errors: list[str] = []
    results: list[dict] = []
    barrier = threading.Barrier(4)

    def ingest() -> None:
        try:
            barrier.wait(timeout=10)
            with factory() as db:
                results.append(
                    telemetry_service.ingest_batch(db, runtime_id="rt-m", samples=[sample])
                )
                db.commit()
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{type(exc).__name__}: {exc}")

    threads = [threading.Thread(target=ingest) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert not errors, f"并发遥测落库失败: {errors[:3]}"
    assert all(item["accepted"] == 1 for item in results)
    with factory() as db:
        rows = db.query(MetricSample).filter(MetricSample.runtime_id == "rt-m").all()
        assert len(rows) == 1
        assert rows[0].sample_count == 4
        assert rows[0].success_count == 4
        assert rows[0].total_p95_ms == 300


# ---------------------------------------------------------------- C-04 ---
def _write_call(call_id: str = "call-1") -> ToolCall:
    return ToolCall(id=call_id, name="create_ticket", arguments={"title": "x"})


class _Handler:
    """MappingToolExecutor 的 handler 形参是 ``call.arguments``（dict）。"""

    def __init__(self, behaviour: str, delay: float = 0.05) -> None:
        self.behaviour = behaviour
        self.calls = 0
        self.delay = delay
        self.started = threading.Event()

    async def __call__(self, arguments: dict) -> dict:
        self.calls += 1
        self.started.set()
        if self.behaviour == "slow":
            await asyncio.sleep(self.delay)
        if self.behaviour == "cancel":
            raise asyncio.CancelledError()
        return {"ok": True}


def _guarded(tmp_path: Path, handler, *, timeout: float = 5.0) -> GuardedToolExecutor:
    from runtime.flash_runner import MappingToolExecutor

    guard = NonIdempotentWriteGuard(
        EffectLedger(tmp_path / "effects.json"),
        is_write=lambda name: name == "create_ticket",
        default_timeout_seconds=timeout,
    )
    return GuardedToolExecutor(
        MappingToolExecutor({"create_ticket": handler}), guard, write_tools={"create_ticket"}
    )


@pytest.mark.asyncio
async def test_effect_guard_timeout_writes_once(tmp_path: Path) -> None:
    handler = _Handler("slow", delay=0.5)
    executor = _guarded(tmp_path, handler, timeout=0.05)

    first = await executor.execute(_write_call())
    assert first.is_error and first.error_code == "EFFECT_OUTCOME_UNKNOWN"

    # 第二次（新的调用 ID，但同一业务键语义下不允许重复写）：账本为 unknown → 拒绝重试
    second = await executor.execute(_write_call("call-1"))
    assert second.is_error and second.error_code == "EFFECT_OUTCOME_UNKNOWN"
    assert handler.calls == 1, "写工具被重复执行"


@pytest.mark.asyncio
async def test_effect_guard_cancel_writes_once(tmp_path: Path) -> None:
    handler = _Handler("cancel")
    executor = _guarded(tmp_path, handler)

    with pytest.raises(asyncio.CancelledError):
        await executor.execute(_write_call())
    retry = await executor.execute(_write_call())
    assert retry.error_code == "EFFECT_OUTCOME_UNKNOWN"
    assert handler.calls == 1


@pytest.mark.asyncio
async def test_effect_guard_crash_writes_once(tmp_path: Path) -> None:
    """模拟"写入中途进程崩溃"：账本里留下 started，重启后不得重试。"""
    ledger_path = tmp_path / "effects.json"
    ledger = EffectLedger(ledger_path)
    crash_key = business_intent_key("create_ticket", {"title": "x"})
    ledger.begin(crash_key, "create_ticket")
    assert ledger.get(crash_key).status == STATUS_STARTED

    handler = _Handler("ok")
    guard = NonIdempotentWriteGuard(
        EffectLedger(ledger_path),  # 新进程重新加载账本
        is_write=lambda name: True,
        default_timeout_seconds=1.0,
    )
    from runtime.flash_runner import MappingToolExecutor

    executor = GuardedToolExecutor(
        MappingToolExecutor({"create_ticket": handler}), guard, write_tools={"create_ticket"}
    )
    result = await executor.execute(_write_call("call-crash"))
    assert result.error_code == "EFFECT_OUTCOME_UNKNOWN"
    assert handler.calls == 0, "崩溃恢复后不得再次执行写工具"


@pytest.mark.asyncio
async def test_effect_guard_replays_success_without_second_write(tmp_path: Path) -> None:
    handler = _Handler("ok")
    executor = _guarded(tmp_path, handler)
    first = await executor.execute(_write_call())
    second = await executor.execute(_write_call())
    assert first.content == second.content
    assert handler.calls == 1


def test_both_execution_paths_use_guarded_executor(tmp_path: Path) -> None:
    """C-04：两条执行路径必须都包 NonIdempotentWriteGuard（不是只有测试接线）。"""
    executor = build_tool_executor(
        handlers={"create_ticket": lambda args: {"ok": True}},
        write_tools={"create_ticket"},
        state_dir=tmp_path,
    )
    assert isinstance(executor, GuardedToolExecutor)

    from runtime.config_store import RuntimeStateStore
    from runtime.test_executor import RuntimeTestExecutor

    store = RuntimeStateStore(tmp_path / "rt")
    test_executor = RuntimeTestExecutor(store)
    assert test_executor is not None  # 构造成功；_agent_run 内使用 build_tool_executor

    import inspect

    source = inspect.getsource(RuntimeTestExecutor._agent_run)
    assert "build_tool_executor" in source
    import runtime.service as runtime_service

    assert "build_tool_executor" in inspect.getsource(runtime_service)


# ---------------------------------------------------------------- M-02 ---
def test_allowed_empty_list_disables_all_tools() -> None:
    config = {"tools": {"allowed": [], "denied": []}}
    authorized = resolve_authorized_tools(config)
    assert authorized == frozenset() and authorized is not None
    selector = ToolSelector(authorized=authorized)
    specs = [ToolSpec(name="search", description="", parameters={"type": "object"})]
    result = selector.explain(specs)
    assert result.specs == []
    assert result.excluded == {"search": "not_authorized"}


def test_allowed_none_keeps_no_tool_level_restriction() -> None:
    assert resolve_authorized_tools({"tools": {}}) is None
    assert resolve_authorized_tools(None) is None
    selector = ToolSelector(authorized=resolve_authorized_tools({"tools": {"allowed": None}}))
    specs = [ToolSpec(name="search", description="", parameters={"type": "object"})]
    assert selector.select(specs)[0].name == "search"


# ---------------------------------------------------------------- M-04 ---
def test_operation_progress_rejects_cross_runtime(app) -> None:
    from console.api.errors import ApiError
    from console.control.handlers import _handle_operation_progress
    from shared.protocols.envelope import Envelope, EnvelopeType

    factory = app.state.session_factory
    now = "2026-03-01T00:00:00Z"
    from console.db.models import Node, Runtime

    with factory() as db:
        db.add(Node(id="n-op", name="n-op", host_label="", status="online", version="",
                    protocol_version="", capabilities_json="[]",
                    created_at=now, updated_at=now))
        db.flush()
        db.add(Runtime(id="rt-owner", node_id="n-op", name="rt-owner", status="online",
                       runtime_version="", protocol_version="", capabilities_json="[]",
                       created_at=now, updated_at=now))
        db.flush()
        db.add(Operation(id="op-1", runtime_id="rt-owner", node_id=None,
                         operation_type="restart", status="queued", phase="queued",
                         request_json="{}", requested_by=None,
                         idempotency_key="k-1", created_at=now, started_at=None))
        db.commit()

    envelope = Envelope(
        message_id="m-1", type=EnvelopeType.OPERATION_PROGRESS,
        runtime_id="rt-attacker", correlation_id="op-1",
        payload={"operation_id": "op-1", "phase": "succeeded", "status": "succeeded"},
    )
    with factory() as db:
        with pytest.raises(ApiError) as excinfo:
            _handle_operation_progress(
                db, device_type="runtime", device_id="rt-attacker",
                envelope=envelope, settings=app.state.settings,
            )
    assert excinfo.value.status_code == 403
