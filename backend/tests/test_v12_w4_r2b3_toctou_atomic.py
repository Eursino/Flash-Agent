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

from console.api.errors import ApiError
from console.control import handlers
from console.db.models import ConfigVersion, Node, Runtime
from console.services import config_service, node_telemetry_service, runtime_service
from shared.protocols.config_schema import default_runtime_config
from shared.protocols.envelope import Envelope, EnvelopeType, make_envelope

import tests.test_v12_w4_r2_revoked_heartbeat as r2
import tests.test_v12_w4_r2b2_config_receipt_revoked as b2

#: 注销事务在回执持有行锁时是否会被挡住（修复后必须被挡住）。
BLOCK_WAIT_SECONDS = 1.5


def _status(app, runtime_id: str) -> str:
    with app.state.session_factory() as db:
        runtime = db.get(Runtime, runtime_id)
        assert runtime is not None
        return runtime.status


def _node_status(app, node_id: str) -> str:
    with app.state.session_factory() as db:
        node = db.get(Node, node_id)
        assert node is not None
        return node.status


def _revoke_runtime(app, device_id: str) -> None:
    with app.state.session_factory() as db:
        runtime = db.get(Runtime, device_id)
        if runtime is not None:
            runtime.status = "revoked"
            runtime.updated_at = r2.now()
            db.add(runtime)
            db.commit()


def _revoke_node(app, device_id: str) -> None:
    with app.state.session_factory() as db:
        node = db.get(Node, device_id)
        if node is not None:
            node.status = "revoked"
            node.updated_at = r2.now()
            db.add(node)
            db.commit()


def _interleave_with_revoke(
    app,
    monkeypatch,
    call,
    device_id: str,
    *,
    revoke=None,
    hook_module=None,
    hook_name: str = "ensure_assignment",
) -> tuple[bool, BaseException | None]:
    """在 ``call`` 的闸之后、flush 之前提交注销；返回 (注销是否被行锁挡住, 回执线程异常)。

    ``hook_module`` / ``hook_name`` 选择「闸后、flush 前」的停点：配置回执 / HELLO /
    Runtime 心跳用 ``config_service.ensure_assignment``；Node 心跳没有对账账本，用
    ``node_telemetry_service.store_docker_tls``（都在持锁之后、``db.flush()`` 之前）。
    """
    gate_reached = threading.Event()
    let_receipt_continue = threading.Event()
    revoke_committed = threading.Event()
    receipt_error: dict[str, BaseException] = {}

    hook_module = hook_module or config_service
    revoke = revoke or (lambda: _revoke_runtime(app, device_id))
    original_hook = getattr(hook_module, hook_name)
    receipt_thread: threading.Thread  # 先声明，钩子里要用

    def worker() -> None:
        try:
            with app.state.session_factory() as db:
                call(db)
                db.commit()
        except BaseException as exc:  # noqa: BLE001 - 失败要带回断言
            receipt_error["exc"] = exc

    def hooked(*args, **kwargs):  # noqa: ANN001
        result = original_hook(*args, **kwargs)
        if threading.current_thread() is receipt_thread:
            # 闸已过（基线：只读；修复：已持行锁），但在回执 flush/commit 之前。
            gate_reached.set()
            assert let_receipt_continue.wait(20), "回执线程未被放行"
        return result

    def revoker() -> None:
        revoke()
        revoke_committed.set()

    receipt_thread = threading.Thread(target=worker, daemon=True)
    monkeypatch.setattr(hook_module, hook_name, hooked)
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


# ---------------------------------------------------------------------------
# 证伪 4（BE4 MINOR-2）：Runtime HELLO 与并发注销交错
#
# 作者 4 条用例只覆盖 APPLIED / FAILED / HEARTBEAT：``_handle_hello`` 的两处接入被变异
# （m4：退回 ``db.get`` + 手写 revoked 判断）时**不会**转红。HELLO 是第三个写 ``status``
# 的入口，必须有产品侧断言。
# ---------------------------------------------------------------------------
def _hello_envelope(device_type: str, device_id: str) -> Envelope:
    return Envelope.parse(
        make_envelope(
            EnvelopeType.HELLO,
            payload={
                "device_id": device_id,
                "device_type": device_type,
                "version": "1.2.0",
                "protocol_version": "1.0",
                "capabilities": ["flash"],
            },
            runtime_id=device_id if device_type == "runtime" else None,
            node_id=device_id if device_type == "node" else None,
            sequence=1,
        ).wire()
    )


async def test_runtime_hello_vs_concurrent_revoke_keeps_terminal(app, monkeypatch) -> None:
    runtime_id = r2.seed_runtime(app, status="offline")
    # 预建对账账本：否则 ``ensure_assignment`` 的首次 INSERT 会 ``flush()``，把 HELLO 的
    # status 写提前落库（量到的就不是「闸后、flush 前」的窗口）。
    with app.state.session_factory() as db:
        config_service.ensure_assignment(db, runtime_id)
        db.commit()
    blocked, receipt_error = _interleave_with_revoke(
        app,
        monkeypatch,
        lambda db: handlers._handle_hello(
            db,
            device_type="runtime",
            device_id=runtime_id,
            envelope=_hello_envelope("runtime", runtime_id),
            settings=app.state.settings,
        ),
        runtime_id,
    )
    assert receipt_error is None, f"HELLO 线程异常：{receipt_error!r}"
    assert blocked is True, "注销在 HELLO 持锁期间提交成功 → HELLO 的终态闸不是原子的"
    assert _status(app, runtime_id) == "revoked", "在途 HELLO 把 revoked Runtime 写回 online"


async def test_node_hello_vs_concurrent_revoke_keeps_terminal(app, monkeypatch) -> None:
    node_id = r2.seed_node(app, status="offline")
    blocked, receipt_error = _interleave_with_revoke(
        app,
        monkeypatch,
        lambda db: handlers._handle_hello(
            db,
            device_type="node",
            device_id=node_id,
            envelope=_hello_envelope("node", node_id),
            settings=app.state.settings,
        ),
        node_id,
        revoke=lambda: _revoke_node(app, node_id),
        # Node HELLO 没有对账账本：停点取 ``store_docker_tls``（锁后、flush 前）。
        hook_module=node_telemetry_service,
        hook_name="store_docker_tls",
    )
    assert receipt_error is None, f"Node HELLO 线程异常：{receipt_error!r}"
    assert blocked is True, "注销在 Node HELLO 持锁期间提交成功 → Node HELLO 终态闸不是原子的"
    assert _node_status(app, node_id) == "revoked", "在途 Node HELLO 把 revoked Node 写回 online"


# ---------------------------------------------------------------------------
# 证伪 5（BE4 MINOR-2）：Node 心跳与并发注销交错（六入口里唯一没被作者覆盖的写入点）
# ---------------------------------------------------------------------------
async def test_node_heartbeat_vs_concurrent_revoke_keeps_terminal(app, monkeypatch) -> None:
    node_id = r2.seed_node(app, status="online")
    blocked, receipt_error = _interleave_with_revoke(
        app,
        monkeypatch,
        lambda db: runtime_service.record_heartbeat(
            db,
            device_type="node",
            device_id=node_id,
            payload={"status": "degraded", "components": {"provider": "ok"}},
        ),
        node_id,
        revoke=lambda: _revoke_node(app, node_id),
        hook_module=node_telemetry_service,
        hook_name="store_docker_tls",
    )
    assert receipt_error is None, f"Node 心跳线程异常：{receipt_error!r}"
    assert blocked is True, "注销在 Node 心跳持锁期间提交成功 → Node 心跳 TOCTOU 未关闭"
    assert _node_status(app, node_id) == "revoked", "在途 Node 心跳复活了 revoked Node"


# ---------------------------------------------------------------------------
# 证伪 6（BE4 MINOR-2）：``populate_existing`` —— 锁下必须重读，不能复用身份映射
#
# 变异 m2（去掉 ``execution_options(populate_existing=True)``）此前只有审查侧探针能红：
# 会话先 ``db.get()`` 缓存 ``online``，注销在另一会话提交后，``SELECT ... FOR UPDATE``
# 若不复用旧对象就会把陈旧的 ``online`` 当成事实 → 闸放行 → 终态仍可被覆盖。
# ---------------------------------------------------------------------------
def test_guard_rereads_status_under_lock(app) -> None:
    runtime_id = r2.seed_runtime(app, status="online")
    with app.state.session_factory() as db:
        cached = db.get(Runtime, runtime_id)
        assert cached is not None and cached.status == "online"
        # 另一会话提交注销：本会话身份映射里仍是 online。
        r2.set_status(app, runtime_id, "revoked")
        with pytest.raises(ApiError) as excinfo:
            config_service.require_config_receipt_runtime(db, runtime_id)
        assert excinfo.value.code == "RUNTIME_REVOKED"
        # 锁下重读必须把会话内对象刷新为锁下当前行（而不是返回缓存的 online）。
        assert cached.status == "revoked", "行锁未做锁下重读（身份映射陈旧读 → 闸放行）"


# ---------------------------------------------------------------------------
# BE4 MINOR-1：统一锁序 —— 回执（R→V）× 回滚（V→R）不得成环
#
# BE3 的行锁把回执改成 R→V，``rollback_runtime`` 仍是 V→R（``mark_rolled_back`` 先写
# 版本、``set_desired`` 后写 Runtime）→ 40P01 死锁。本用例是审查探针 A/B 的产品侧固化：
# 回执停在闸后 flush 前（已持 R），回滚并发；断言**零 40P01** 且两者都提交。
# ---------------------------------------------------------------------------
def _is_deadlock(exc: BaseException) -> bool:
    """40P01 判定：psycopg 把 SQLSTATE 放在 ``.sqlstate``，SQLAlchemy 包一层 ``.orig``。"""
    for candidate in (exc, getattr(exc, "orig", None)):
        if getattr(candidate, "sqlstate", None) == "40P01":
            return True
    text = str(exc)
    return "40P01" in text or "deadlock detected" in text


def publish_two_versions(app, runtime_id: str) -> tuple[str, str]:
    """同一模板下发布 V1、V2：desired→V2，V1 置为 last_good/applied。"""
    with app.state.session_factory() as db:
        template = config_service.create_template(
            db,
            name=f"tpl-{runtime_id[:8]}",
            scope_type="runtime",
            scope_id=runtime_id,
            body=default_runtime_config(),
            created_by=None,
        )
        version1 = config_service.create_version(
            db, template_id=template.id, body=default_runtime_config(),
            change_summary="be4-v1", created_by=None,
        )
        assert config_service.validate_version(db, version1.id).valid
        config_service.publish_version(db, version_id=version1.id, publisher_id="system")
        version2 = config_service.create_version(
            db, template_id=template.id, body=default_runtime_config(),
            change_summary="be4-v2", created_by=None,
        )
        assert config_service.validate_version(db, version2.id).valid
        config_service.publish_version(db, version_id=version2.id, publisher_id="system")
        db.commit()
        runtime = db.get(Runtime, runtime_id)
        runtime.applied_version_id = version1.id
        runtime.last_good_version_id = version1.id
        runtime.desired_version_id = version2.id
        runtime.status = "online"
        row1 = db.get(ConfigVersion, version1.id)
        row1.apply_status = "applied"
        row1.applied_at = r2.now()
        row2 = db.get(ConfigVersion, version2.id)
        row2.apply_status = "applying"
        row2.applied_at = None
        db.add_all([runtime, row1, row2])
        db.commit()
        return version1.id, version2.id


async def test_receipt_vs_rollback_keeps_unified_lock_order(app, monkeypatch) -> None:
    runtime_id = r2.seed_runtime(app, status="online")
    version1_id, version2_id = publish_two_versions(app, runtime_id)

    gate_reached = threading.Event()
    let_receipt_continue = threading.Event()
    outcome: dict[str, str] = {}
    errors: dict[str, BaseException] = {}
    original_ensure_assignment = config_service.ensure_assignment
    receipt_thread: threading.Thread

    def receipt_worker() -> None:
        try:
            with app.state.session_factory() as db:
                config_service.mark_applied(db, runtime_id, version2_id, sha256="0" * 64)
                db.commit()
            outcome["receipt"] = "committed"
        except BaseException as exc:  # noqa: BLE001
            errors["receipt"] = exc
            outcome["receipt"] = type(exc).__name__

    def hooked_ensure_assignment(db, rid, *args, **kwargs):  # noqa: ANN001
        result = original_ensure_assignment(db, rid, *args, **kwargs)
        if threading.current_thread() is receipt_thread:
            gate_reached.set()
            assert let_receipt_continue.wait(20), "回执线程未被放行"
        return result

    def rollback_worker() -> None:
        try:
            with app.state.session_factory() as db:
                config_service.rollback_runtime(db, runtime_id, None)
                db.commit()
            outcome["rollback"] = "committed"
        except BaseException as exc:  # noqa: BLE001
            errors["rollback"] = exc
            outcome["rollback"] = type(exc).__name__

    receipt_thread = threading.Thread(target=receipt_worker, daemon=True)
    monkeypatch.setattr(config_service, "ensure_assignment", hooked_ensure_assignment)
    receipt_thread.start()
    assert gate_reached.wait(20), "回执没有走到闸后钩子"

    rollback_thread = threading.Thread(target=rollback_worker, daemon=True)
    rollback_thread.start()
    # 让回滚先跑到「要么写 V（旧锁序，成环）要么等 R（新锁序）」的位置。
    rollback_thread.join(1.5)

    let_receipt_continue.set()
    receipt_thread.join(30)
    rollback_thread.join(30)
    assert not receipt_thread.is_alive(), "回执线程未结束"
    assert not rollback_thread.is_alive(), "回滚线程未结束"

    deadlocks = [name for name, exc in errors.items() if _is_deadlock(exc)]
    assert deadlocks == [], (
        f"回执 × 回滚成环（40P01 deadlock_detected）：{outcome} "
        "—— 所有写 R+V 的路径必须统一 R→V 锁序"
    )
    assert outcome == {"receipt": "committed", "rollback": "committed"}, outcome
    # 回执先锁 R 并提交、回滚随后落地：终态是「回执已应用 V2 + desired 回到 V1」。
    with app.state.session_factory() as db:
        final = db.get(Runtime, runtime_id)
        assert final is not None
        assert final.status == "online"
        assert final.applied_version_id == version2_id
        assert final.desired_version_id == version1_id
