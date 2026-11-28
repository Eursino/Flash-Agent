"""v1.2 W4-R2-FIX-BE3：TOCTOU 原子收口 —— 注销 commit 与在途回执 commit 交错。

来源：``docs/code_review_report_v12_w4_r2_fix_be2_r1.md`` §7 **MINOR-1**：
BE2 的终态闸是 **check-then-write**，探针 ``test_probe_residual_gate_then_revoke_race``
确定性复现「闸读 online → 注销 commit → 回执 commit 覆盖为 degraded/online」。

本文件的证伪口径（**基线红 → 修复绿**）与 R1 探针同构，但用**真实两事务交错**而不是
在同一事务里手动穿插：

1. 线程 A：开事务执行回执（``mark_applied`` / ``mark_failed`` / ``record_heartbeat``），
   在「闸之后、flush 之前」的 ``ensure_assignment`` 处停住（monkeypatch 钩子）；
2. 主线程：独立会话/连接提交注销（``status='revoked'``）——**这是 TOCTOU 的关键点**：
   基线（无行锁）注销立刻提交成功；修复后（``SELECT ... FOR UPDATE`` 持锁到 commit）
   注销的 ``UPDATE`` 被行锁挡住，必须等回执事务提交；
3. 放行 A，断言数据库终态保持 ``revoked``。

- 基线 ``bf2c2db``：注销在窗口内提交 → A 的 ``UPDATE`` 把终态写回 online/degraded →
  **红**（``blocked is False`` / ``status != 'revoked'``）；
- 修复（本卡）：注销被行锁挡住（``blocked is True``），A 提交后注销落地，终态
  ``revoked`` → **绿**。

另含条件 UPDATE 的 rowcount 语义用例：``revoked`` 行 ``rowcount=0`` → 本次写被忽略。
"""

from __future__ import annotations

import threading

import pytest

from console.db.models import Runtime
from console.services import config_service, runtime_service

import tests.test_v12_w4_r2_revoked_heartbeat as r2
import tests.test_v12_w4_r2b2_config_receipt_revoked as b2

#: 注销事务在回执持有行锁时是否会被挡住（修复后必须被挡住）。
BLOCK_WAIT_SECONDS = 1.5


def _status(app, runtime_id: str) -> str:
    with app.state.session_factory() as db:
        runtime = db.get(Runtime, runtime_id)
        assert runtime is not None
        return runtime.status


def _interleave_with_revoke(app, monkeypatch, call, runtime_id: str) -> tuple[bool, BaseException | None]:
    """在 ``call`` 的闸之后、flush 之前提交注销；返回 (注销是否被行锁挡住, 回执线程异常)。"""
    gate_reached = threading.Event()
    let_receipt_continue = threading.Event()
    revoke_committed = threading.Event()
    receipt_error: dict[str, BaseException] = {}

    original_ensure_assignment = config_service.ensure_assignment
    receipt_thread: threading.Thread  # 先声明，钩子里要用

    def worker() -> None:
        try:
            with app.state.session_factory() as db:
                call(db)
                db.commit()
        except BaseException as exc:  # noqa: BLE001 - 失败要带回断言
            receipt_error["exc"] = exc

    def hooked_ensure_assignment(db, rid, *args, **kwargs):  # noqa: ANN001
        result = original_ensure_assignment(db, rid, *args, **kwargs)
        if threading.current_thread() is receipt_thread:
            # 闸已过（基线：只读；修复：已持行锁），但在回执 flush/commit 之前。
            gate_reached.set()
            assert let_receipt_continue.wait(20), "回执线程未被放行"
        return result

    def revoker() -> None:
        with app.state.session_factory() as db:
            runtime = db.get(Runtime, runtime_id)
            if runtime is not None:
                runtime.status = "revoked"
                runtime.updated_at = r2.now()
                db.add(runtime)
                db.commit()
        revoke_committed.set()

    receipt_thread = threading.Thread(target=worker, daemon=True)
    monkeypatch.setattr(config_service, "ensure_assignment", hooked_ensure_assignment)
    receipt_thread.start()
    assert gate_reached.wait(20), "回执没有走到闸后钩子"

    revoke_thread = threading.Thread(target=revoker, daemon=True)
    revoke_thread.start()
    # 注销在锁窗口内能否提交：修复后必须被行锁挡住。
    blocked = not revoke_committed.wait(BLOCK_WAIT_SECONDS)

    let_receipt_continue.set()
    receipt_thread.join(20)
    revoke_thread.join(20)
    assert not receipt_thread.is_alive(), "回执线程未结束"
    assert not revoke_thread.is_alive(), "注销线程未结束"
    return blocked, receipt_error.get("exc")


# ---------------------------------------------------------------------------
# 证伪 1：CONFIG_APPLIED 与并发注销交错
# ---------------------------------------------------------------------------
async def test_config_applied_vs_concurrent_revoke_keeps_terminal(app, monkeypatch) -> None:
    runtime_id, version_id, sha = await b2.prepare_online_runtime(app)
    # 让回执对 status 是**真实变更**（offline → online）：SQLAlchemy 只 UPDATE 变更列，
    # 若回执前后都是 online，基线也不会把 status 写进 UPDATE，量不到覆盖。
    r2.set_status(app, runtime_id, "offline")
    blocked, receipt_error = _interleave_with_revoke(
        app,
        monkeypatch,
        lambda db: config_service.mark_applied(db, runtime_id, version_id, sha256=sha),
        runtime_id,
    )
    assert receipt_error is None, f"回执线程异常：{receipt_error!r}"
    assert blocked is True, "注销在回执持锁期间提交成功 → 终态闸不是原子的（TOCTOU 未关闭）"
    assert _status(app, runtime_id) == "revoked", "在途 CONFIG_APPLIED 覆盖了 revoked 终态"


# ---------------------------------------------------------------------------
# 证伪 2：CONFIG_FAILED 与并发注销交错（R1 探针的原始症状：revoked → degraded）
# ---------------------------------------------------------------------------
async def test_config_failed_vs_concurrent_revoke_keeps_terminal(app, monkeypatch) -> None:
    runtime_id, version_id, _ = await b2.prepare_online_runtime(app)
    blocked, receipt_error = _interleave_with_revoke(
        app,
        monkeypatch,
        lambda db: config_service.mark_failed(
            db, runtime_id, version_id, error_code="SCHEMA_INVALID", message="interleaved"
        ),
        runtime_id,
    )
    assert receipt_error is None, f"回执线程异常：{receipt_error!r}"
    assert blocked is True, "注销在回执持锁期间提交成功 → TOCTOU 未关闭"
    assert _status(app, runtime_id) == "revoked", "在途 CONFIG_FAILED 覆盖了 revoked 终态"


# ---------------------------------------------------------------------------
# 证伪 3：HEARTBEAT 与并发注销交错（P1-1 的 read-then-write 同类窗口）
# ---------------------------------------------------------------------------
async def test_heartbeat_vs_concurrent_revoke_keeps_terminal(app, monkeypatch) -> None:
    runtime_id = r2.seed_runtime(app, status="online")
    # 预建对账账本：``ensure_assignment`` 首次创建时会 ``flush()``（会把心跳的
    # status 写提前落库、抢走行锁），那样量到的就不是「闸后、flush 前」的窗口了。
    with app.state.session_factory() as db:
        config_service.ensure_assignment(db, runtime_id)
        db.commit()
    blocked, receipt_error = _interleave_with_revoke(
        app,
        monkeypatch,
        lambda db: runtime_service.record_heartbeat(
            db,
            device_type="runtime",
            device_id=runtime_id,
            # 心跳同样要制造**真实 status 变更**（online → degraded），否则基线不写
            # status 列，测到的只是「注销没被行锁挡住」而不是「终态被覆盖」。
            payload={"status": "degraded", "components": {"provider": "ok"}},
        ),
        runtime_id,
    )
    assert receipt_error is None, f"心跳线程异常：{receipt_error!r}"
    assert blocked is True, "注销在心跳持锁期间提交成功 → 心跳 TOCTOU 未关闭"
    assert _status(app, runtime_id) == "revoked", "在途心跳复活了 revoked Runtime"


# ---------------------------------------------------------------------------
# 条件 UPDATE 语义：revoked 行 rowcount=0 → 本次写被忽略（断连收尾用）
# ---------------------------------------------------------------------------
def test_conditional_status_update_rowcount_zero_on_revoked(app) -> None:
    from console.services import revocation_guard  # BE3 新增模块（基线无此文件）

    runtime_id = r2.seed_runtime(app, status="online")
    with app.state.session_factory() as db:
        wrote = revocation_guard.update_device_status_if_not_revoked(
            db, device_type="runtime", device_id=runtime_id, status="offline", now=r2.now()
        )
        db.commit()
    assert wrote is True
    assert _status(app, runtime_id) == "offline"

    r2.set_status(app, runtime_id, "revoked")
    with app.state.session_factory() as db:
        wrote = revocation_guard.update_device_status_if_not_revoked(
            db, device_type="runtime", device_id=runtime_id, status="offline", now=r2.now()
        )
        db.commit()
    assert wrote is False, "revoked 行不应被条件 UPDATE 写入（rowcount 必须为 0）"
    assert _status(app, runtime_id) == "revoked"
