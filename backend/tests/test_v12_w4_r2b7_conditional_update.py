"""v1.2 W4-R2-FIX-BE7：条件 UPDATE 消环的**结构**取证（TOCTOU + 死锁环 + 锁强度）。

三条互相独立的证据链（缺一不可）：

A. **TOCTOU 零回退**（``test_receipt_after_revoke_*``）：注销**先**提交时，在途回执/心跳/
   HELLO 必须 403 ``RUNTIME_REVOKED`` 且**零写入**（对账账本/版本指针不变）；注销**后**提交
   时终态必须是 ``revoked``。BE3 用 ``SELECT ... FOR UPDATE`` 拿到这两条，BE7 用**条件
   UPDATE**（``rowcount`` 判定 + 锁持有到 commit）拿到同样的两条。

B. **锁强度证明**（``test_guard_lock_is_compatible_with_fk_key_share``）：这是「结构消环」
   的承重探针 —— BE3/BE6 的闸取的是 ``FOR UPDATE``，与子表外键检查隐式取的
   ``FOR KEY SHARE`` **冲突**，所以 ``add_members``（批量插子行）与任何写 R 的事务互为环；
   条件 UPDATE 取的是 ``FOR NO KEY UPDATE``，与 ``FOR KEY SHARE`` **兼容** ⇒ R↔R 行级等待边
   根本不存在。基线（``FOR UPDATE``）在本用例上红（子行插入被挡住），修复绿（不被挡）。

C. **历史死锁环全 0**（``test_no_deadlock_*``）：把 BE4 R1 P1–P11 / BE5 R1 Q1-Q2 / BE6 R1
   C1–C8 + F1 的**场景**（真实服务入口 + 两事务真实交错）固化成并发探针，断言
   ``deadlocks == []``。探针只用公开服务入口 + ``after_cursor_execute`` 停点，因此**同一文件
   可以在基线树上跑**（基线红 = 40P01，修复绿 = 0），用于 A/B 取证。

停点（park）两种，都不依赖本卡新增的函数名：
- ``hook=(module, attr, nth)``：目标线程第 ``nth`` 次调用该函数**返回后**停住；
- ``dml=(table, nth)``：目标线程第 ``nth`` 条命中该表的 DML **执行完成后**停住（此时锁已持有）。
"""

from __future__ import annotations

import threading
import time
import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import event

from console.api.errors import ApiError
from console.db.models import (
    CanaryRelease,
    ConfigAssignment,
    ConfigVersion,
    Runtime,
    RuntimeGroup,
    RuntimeGroupMember,
)
from console.services import canary_service, config_service, runtime_service
from shared.protocols.config_schema import default_runtime_config

PARK_WAIT = 20.0
SETTLE = 0.8
BLOCK_WAIT = 1.5


# --------------------------------------------------------------------------- 通用
def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _is_deadlock(exc: BaseException) -> bool:
    for cand in (exc, getattr(exc, "orig", None)):
        if getattr(cand, "sqlstate", None) == "40P01":
            return True
    text = str(exc)
    return "40P01" in text or "deadlock detected" in text


def _engine(app):
    return app.state.session_factory.kw["bind"]


def _seed_runtime(app, *, runtime_id: str, name: str, status: str = "online") -> str:
    with app.state.session_factory() as db:
        db.add(
            Runtime(
                id=runtime_id,
                node_id=None,
                name=name,
                status=status,
                runtime_version="1.2.0",
                protocol_version="1.0",
                capabilities_json="[]",
                created_at=_now(),
                updated_at=_now(),
            )
        )
        db.commit()
    return runtime_id


def _new_group(app, runtime_ids: list[str], tag: str = "") -> str:
    with app.state.session_factory() as db:
        group = canary_service.create_group(
            db, name=f"g-{tag}{uuid.uuid4().hex[:8]}", description="be7-probe"
        )
        canary_service.add_members(db, group, list(runtime_ids))
        db.commit()
        return group.id


def _global_template(app) -> str:
    with app.state.session_factory() as db:
        template = config_service.create_template(
            db,
            name=f"tpl-{uuid.uuid4().hex[:8]}",
            scope_type="global",
            scope_id="",
            body=default_runtime_config(),
            created_by=None,
        )
        db.commit()
        return template.id


def _new_version(app, template_id: str, summary: str) -> str:
    with app.state.session_factory() as db:
        version = config_service.create_version(
            db,
            template_id=template_id,
            body=default_runtime_config(),
            change_summary=summary,
            created_by=None,
        )
        assert config_service.validate_version(db, version.id).valid
        db.commit()
        return version.id


def _publish(app, version_id: str) -> None:
    with app.state.session_factory() as db:
        config_service.publish_version(
            db, version_id=version_id, publisher_id="probe", enforce_canary_guard=False
        )
        db.commit()


def _prep(app, *, n: int = 3, batch_size: int = 1) -> dict:
    """id 升序 [s,m,l]；name 依次 c-zzz/b-mmm/a-aaa ⇒ name 升序 = [l,m,s]（与 id 相反）。"""
    ids = sorted(str(uuid.uuid4()) for _ in range(n))
    names = ["c-zzz", "b-mmm", "a-aaa", "a-000"][:n]
    for rid, name in zip(ids, names):
        _seed_runtime(app, runtime_id=rid, name=name)
    group_id = _new_group(app, ids, tag="p")
    template_id = _global_template(app)
    v1 = _new_version(app, template_id, "probe-v1")
    _publish(app, v1)
    v2 = _new_version(app, template_id, "probe-v2")
    _publish(app, v2)  # v2 = 已发布（灰度/批量发布只能用它）
    v3 = _new_version(app, template_id, "probe-v3-validated")  # 并发发布用（validated）
    with app.state.session_factory() as db:
        from console.services import readiness_service

        for rid in ids:
            report = readiness_service.evaluate(db, rid)
            assert report["ready"], (rid, report["blockers"])
    return {
        "ids": ids,
        "by_name": list(reversed(ids)),
        "group_id": group_id,
        "template_id": template_id,
        "v1": v1,
        "v2": v2,
        "pending": v3,
        "batch_size": batch_size,
        "names": names,
    }


# ---------------------------------------------------------------- 交错执行器
class _Parker:
    """线程限定的停点：``target`` 线程命停点后 set(gate) 并等 release。

    - ``hook=(module, attr, nth)``：包住该函数，目标线程第 ``nth`` 次调用**返回后**停住；
    - ``dml=(engine, table, nth)``：``after_cursor_execute``，目标线程第 ``nth`` 条命中该表的
      DML **执行完成后**停住（此时锁已持有）。
    """

    def __init__(self, app, *, target: str, hook=None, dml=None):
        self.target = target
        self.hook = hook
        self.dml = dml
        self.gate = threading.Event()
        self.release = threading.Event()
        self.reached = False
        self._count = 0
        self._listener = None
        self._orig = None
        self._module = None
        self._attr = None

    def __enter__(self):
        if self.dml is not None:
            engine, table, nth = self.dml[:3]
            mode = self.dml[3] if len(self.dml) > 3 else "dml"
            target = self.target
            parker = self

            def _after(conn, cursor, statement, params, context, executemany):
                if threading.current_thread().name != target:
                    return
                head = statement.lstrip().split(None, 1)[0].upper() if statement.strip() else ""
                if table not in statement:
                    return
                if mode == "lock":
                    # 「取到锁的语句」：DML 或 ``SELECT ... FOR UPDATE``（基线用后者取锁）。
                    if head not in {"INSERT", "UPDATE", "DELETE"} and "FOR UPDATE" not in statement.upper():
                        return
                elif head not in {"INSERT", "UPDATE", "DELETE"}:
                    return
                parker._count += 1
                if parker._count == nth and not parker.reached:
                    parker.reached = True
                    print(f"PARK after: {' '.join(statement.split())[:150]}")
                    parker.gate.set()
                    parker.release.wait(PARK_WAIT)

            self._listener = event.listen(engine, "after_cursor_execute", _after)
            return self

        module, attr, nth = self.hook
        self._module, self._attr = module, attr
        self._orig = getattr(module, attr)
        target = self.target
        parker = self

        def _wrapped(*args, **kwargs):
            result = parker._orig(*args, **kwargs)
            if threading.current_thread().name == target:
                parker._count += 1
                if parker._count == nth and not parker.reached:
                    parker.reached = True
                    parker.gate.set()
                    parker.release.wait(PARK_WAIT)
            return result

        setattr(module, attr, _wrapped)
        return self

    def __exit__(self, *exc):
        self.release.set()
        if self._listener is not None:
            event.remove(self.dml[0], "after_cursor_execute", self._listener)
        if self._orig is not None:
            setattr(self._module, self._attr, self._orig)
        return False


def _run_pair(app, first, second, *, park, settle: float = SETTLE) -> dict:
    """``first`` 跑到停点（已持锁）→ 起 ``second`` → 放行 → 收集 40P01。

    ``park`` 为 ``("hook", (module, attr, nth))`` 或 ``("dml", (table, nth))``。
    """
    engine = app.state.session_factory.kw["bind"]
    kind, payload = park
    errors: dict[str, BaseException] = {}
    committed: dict[str, bool] = {}

    def run(name, fn):
        try:
            with app.state.session_factory() as db:
                fn(db)
                db.commit()
            committed[name] = True
        except BaseException as exc:  # noqa: BLE001
            errors[name] = exc
            committed[name] = False

    if kind == "hook":
        kwargs = {"hook": payload}
    elif kind == "lock":
        kwargs = {"dml": (engine,) + tuple(payload) + ("lock",)}
    else:
        kwargs = {"dml": (engine,) + tuple(payload)}
    parker = _Parker(app, target="first", **kwargs)

    first_thread = threading.Thread(target=run, name="first", args=("first", first), daemon=True)
    with parker:
        first_thread.start()
        reached = parker.gate.wait(PARK_WAIT)
        time.sleep(settle)
        second_thread = threading.Thread(
            target=run, name="second", args=("second", second), daemon=True
        )
        second_thread.start()
        time.sleep(settle)
        parker.release.set()
        first_thread.join(30)
        second_thread.join(30)
    assert not first_thread.is_alive(), "first 线程未结束"
    assert not second_thread.is_alive(), "second 线程未结束"
    return {
        "reached": reached,
        "deadlocks": sorted(name for name, exc in errors.items() if _is_deadlock(exc)),
        "errors": {
            name: f"{type(exc).__name__}: {str(exc)[:300]}" for name, exc in errors.items()
        },
        "committed": committed,
    }


# ===========================================================================
# A. TOCTOU 零回退
# ===========================================================================
def _revoke(app, runtime_id: str) -> None:
    with app.state.session_factory() as db:
        runtime = db.get(Runtime, runtime_id)
        runtime.status = "revoked"
        runtime.updated_at = _now()
        db.add(runtime)
        db.commit()


def _assignment_snapshot(app, runtime_id: str) -> tuple:
    with app.state.session_factory() as db:
        row = db.query(ConfigAssignment).filter_by(runtime_id=runtime_id).one_or_none()
        if row is None:
            return ("absent",)
        return (
            row.desired_version_id,
            row.applied_version_id,
            row.reconcile_status,
            row.apply_attempts,
        )


def _prepare_receipt(app):
    """占位（历史入口，保留给 A/B 脚本引用）。"""
    return app


async def test_receipt_after_revoke_commits_is_rejected_with_zero_writes(app) -> None:
    """注销**先**提交 → 在途回执 403 ``RUNTIME_REVOKED`` 且对账账本零写入。

    BE7 的承重点：条件 UPDATE 的 ``rowcount == 0`` 是唯一判据（不是先读后写）。
    """
    from tests.test_v12_w4_r2b2_config_receipt_revoked import prepare_online_runtime

    runtime_id, version_id, sha = await prepare_online_runtime(app)
    before = _assignment_snapshot(app, runtime_id)
    with app.state.session_factory() as db:
        applied_at_before = db.get(ConfigVersion, version_id).applied_at
    _revoke(app, runtime_id)

    with app.state.session_factory() as db:
        with pytest.raises(ApiError) as excinfo:
            config_service.mark_applied(db, runtime_id, version_id, sha256=sha)
        db.rollback()
    assert excinfo.value.code == "RUNTIME_REVOKED", excinfo.value.code
    assert excinfo.value.status_code == 403, excinfo.value.status_code
    assert _assignment_snapshot(app, runtime_id) == before, "回执改写了已注销 Runtime 的对账账本"
    with app.state.session_factory() as db:
        assert db.get(ConfigVersion, version_id).applied_at == applied_at_before


def test_heartbeat_and_hello_after_revoke_are_rejected(app) -> None:
    """心跳 / HELLO 在注销提交后同样 403（条件 UPDATE 的 rowcount=0）。"""
    from console.control import handlers
    from shared.protocols.envelope import Envelope, EnvelopeType, make_envelope

    runtime_id = _seed_runtime(app, runtime_id=str(uuid.uuid4()), name=f"hb-{uuid.uuid4().hex[:6]}")
    _revoke(app, runtime_id)

    with app.state.session_factory() as db:
        with pytest.raises(ApiError) as excinfo:
            runtime_service.record_heartbeat(
                db, device_type="runtime", device_id=runtime_id, payload={"status": "online"}
            )
        db.rollback()
    assert excinfo.value.code == "RUNTIME_REVOKED"

    envelope = Envelope.parse(
        make_envelope(
            EnvelopeType.HELLO,
            payload={
                "device_id": runtime_id,
                "device_type": "runtime",
                "version": "1.2.0",
                "protocol_version": "1.0",
                "capabilities": ["flash"],
            },
            runtime_id=runtime_id,
            sequence=1,
        ).wire()
    )
    with app.state.session_factory() as db:
        with pytest.raises(ApiError) as excinfo:
            handlers._handle_hello(
                db,
                device_type="runtime",
                device_id=runtime_id,
                envelope=envelope,
                settings=app.state.settings,
            )
        db.rollback()
    assert excinfo.value.code == "RUNTIME_REVOKED"
    with app.state.session_factory() as db:
        assert db.get(Runtime, runtime_id).status == "revoked"


# ===========================================================================
# B. 锁强度：条件 UPDATE 的锁与子表外键 FOR KEY SHARE 兼容（结构消环的根）
# ===========================================================================
def _guard_runtime_write(db, runtime_id: str):
    """兼容基线：基线用 ``lock_runtime_for_write``（SELECT ... FOR UPDATE）。"""
    from console.services import revocation_guard

    fn = getattr(revocation_guard, "guard_runtime_write", None)
    if fn is None:  # 基线（BE3–BE6）：FOR UPDATE 行锁
        fn = getattr(revocation_guard, "lock_runtime_for_write")
    return fn(db, runtime_id)


def test_guard_lock_is_compatible_with_fk_key_share(app) -> None:
    """闸持有的行锁**不得**阻塞子表插入的隐式 ``FOR KEY SHARE``。

    基线（``SELECT ... FOR UPDATE``）：``FOR UPDATE`` 与 ``FOR KEY SHARE`` 冲突 ⇒ 子行插入
    被挡住（``blocked is True``）⇒ 批量插子行（``add_members``）与任何写 R 的事务互为环；
    修复（条件 UPDATE ⇒ ``FOR NO KEY UPDATE``）：两者兼容 ⇒ 子行插入不被挡（``False``）。
    """
    runtime_id = _seed_runtime(app, runtime_id=str(uuid.uuid4()), name=f"lck-{uuid.uuid4().hex[:6]}")
    other_id = _seed_runtime(app, runtime_id=str(uuid.uuid4()), name=f"oth-{uuid.uuid4().hex[:6]}")
    # 分组里先放**别的** Runtime：本用例要测「往这个分组里插本 Runtime 的子行」。
    group_id = _new_group(app, [other_id], tag="l")

    holder = app.state.session_factory()
    try:
        _guard_runtime_write(holder, runtime_id)  # 持锁不提交
        done = threading.Event()
        errors: dict[str, BaseException] = {}

        def insert_child() -> None:
            try:
                with app.state.session_factory() as db:
                    db.execute(
                        RuntimeGroupMember.__table__.insert().values(
                            group_id=group_id, runtime_id=runtime_id
                        )
                    )
                    db.commit()
            except BaseException as exc:  # noqa: BLE001
                errors["child"] = exc
            finally:
                done.set()

        thread = threading.Thread(target=insert_child, daemon=True)
        thread.start()
        blocked = not done.wait(BLOCK_WAIT)
        assert not errors, f"子行插入异常：{errors}"
        print(f"PROBE L1 fk_key_share_blocked={blocked}")
        assert blocked is False, (
            "闸持有的行锁与子表外键的 FOR KEY SHARE 冲突 —— 仍会与批量插子行成死锁环"
        )
    finally:
        holder.rollback()
        holder.close()


def test_no_select_for_update_in_console(app) -> None:
    """结构门禁：``console/`` 里不得再出现 ``SELECT ... FOR UPDATE``。"""
    from pathlib import Path

    root = Path(__file__).resolve().parents[1] / "console"
    hits = [
        str(path.relative_to(root))
        for path in root.rglob("*.py")
        if "with_for_update" in path.read_text(encoding="utf-8")
    ]
    print(f"PROBE S1 with_for_update_hits={hits}")
    assert hits == [], f"仍有显式 FOR UPDATE 行锁：{hits}"


# ===========================================================================
# C. 历史死锁环全 0（真实入口 + 真实两事务交错）
# ===========================================================================
def _create_canary(db, ctx, *, pilot=None, batch_size=1):
    canary_service.create_canary(
        db,
        group=db.get(RuntimeGroup, ctx["group_id"]),
        version_id=ctx["v2"],
        pilot_runtime_id=pilot,
        created_by=None,
        batch_size=batch_size,
    )


def _publish_pending(db, ctx):
    config_service.publish_version(
        db, version_id=ctx["pending"], publisher_id="probe", enforce_canary_guard=False
    )


def _receipt(db, runtime_id, version_id, sha):
    config_service.mark_applied(db, runtime_id, version_id, sha256=sha)


def _sha_for(app, runtime_id: str) -> str:
    with app.state.session_factory() as db:
        body = config_service.effective_config(db, runtime_id)
    from console.services.config_service import body_sha256

    return body_sha256(body)


def _canary_with_pilot(app, ctx) -> str:
    with app.state.session_factory() as db:
        canary, _ = canary_service.create_canary(
            db,
            group=db.get(RuntimeGroup, ctx["group_id"]),
            version_id=ctx["v2"],
            pilot_runtime_id=ctx["ids"][-1],
            created_by=None,
            batch_size=2,
        )
        db.commit()
        return canary.id


# --- D1/Q1：灰度/批量/扩容 × 发布（R↔R：name 序 vs id 序）------------------
def test_no_deadlock_create_canary_vs_publish(app) -> None:
    ctx = _prep(app)
    res = _run_pair(
        app,
        lambda db: _create_canary(db, ctx),
        lambda db: _publish_pending(db, ctx),
        park=("hook", (config_service, "ensure_assignment", 1)),
    )
    print("PROBE D1", res)
    assert res["reached"], res
    assert res["deadlocks"] == [], f"R↔R 环残留: {res}"


def test_no_deadlock_batch_publish_vs_publish(app) -> None:
    ctx = _prep(app)
    res = _run_pair(
        app,
        lambda db: canary_service.batch_publish(
            db, db.get(RuntimeGroup, ctx["group_id"]), db.get(ConfigVersion, ctx["v2"])
        ),
        lambda db: _publish_pending(db, ctx),
        park=("hook", (config_service, "ensure_assignment", 1)),
    )
    print("PROBE D2", res)
    assert res["deadlocks"] == [], f"R↔R 环残留: {res}"


def test_no_deadlock_expand_next_batch_vs_publish(app) -> None:
    ctx = _prep(app)
    canary_id = _canary_with_pilot(app, ctx)
    res = _run_pair(
        app,
        lambda db: canary_service._expand_next_batch(
            db, db.get(CanaryRelease, canary_id), db.get(ConfigVersion, ctx["v2"])
        ),
        lambda db: _publish_pending(db, ctx),
        park=("hook", (config_service, "ensure_assignment", 1)),
    )
    print("PROBE D3", res)
    assert res["deadlocks"] == [], f"R↔R 环残留: {res}"


def test_no_deadlock_publish_vs_publish(app) -> None:
    ctx = _prep(app)
    # 两个不同的 validated 版本、同一批目标
    second = _new_version(app, ctx["template_id"], "probe-v4-validated")
    res = _run_pair(
        app,
        lambda db: _publish_pending(db, ctx),
        lambda db: config_service.publish_version(
            db, version_id=second, publisher_id="probe", enforce_canary_guard=False
        ),
        park=("dml", ("fa_config_assignments", 1)),
    )
    print("PROBE D4 publish×publish", res)
    assert res["deadlocks"] == [], f"发布×发布成环: {res}"


# --- D5–D7：A/V ↔ R（P4/P9/P10/P11 的环）--------------------------------
def test_no_deadlock_receipt_vs_publish(app) -> None:
    """回执（R→A/V）× 发布（A→V→R）：P4/P9。"""
    ctx = _prep(app)
    rid = ctx["ids"][0]
    sha = _sha_for(app, rid)
    res = _run_pair(
        app,
        lambda db: _receipt(db, rid, ctx["pending"], sha),
        lambda db: _publish_pending(db, ctx),
        park=("hook", (config_service, "ensure_assignment", 1)),
    )
    print("PROBE D5", res)
    assert res["reached"], res
    assert res["deadlocks"] == [], f"V↔R / A↔R 环残留: {res}"


def test_no_deadlock_set_desired_vs_receipt(app) -> None:
    """``set_desired``（A→R）× 回执（R→A）：P11。"""
    ctx = _prep(app)
    rid = ctx["ids"][0]
    sha = _sha_for(app, rid)
    res = _run_pair(
        app,
        lambda db: config_service.set_desired(db, rid, ctx["v1"]),
        lambda db: _receipt(db, rid, ctx["v2"], sha),
        park=("hook", (config_service, "ensure_assignment", 1)),
    )
    print("PROBE D6", res)
    assert res["deadlocks"] == [], f"set_desired×回执成环: {res}"


def test_no_deadlock_receipt_vs_rollback(app) -> None:
    """回执 × 回滚（P1/P2，BE4 已消环，BE7 不得回退）。"""
    from tests.test_v12_w4_r2b3_toctou_atomic import publish_two_versions
    from tests.test_v12_w4_r2_revoked_heartbeat import seed_runtime

    rid = seed_runtime(app, status="online")
    v1, v2 = publish_two_versions(app, rid)
    sha = _sha_for(app, rid)
    res = _run_pair(
        app,
        lambda db: _receipt(db, rid, v2, sha),
        lambda db: config_service.rollback_runtime(db, rid, None),
        park=("hook", (config_service, "ensure_assignment", 1)),
    )
    print("PROBE D7", res)
    assert res["deadlocks"] == [], f"回执×回滚成环: {res}"


def test_no_deadlock_receipt_vs_publish_older_version(app) -> None:
    """P10：发布新版本 × 设备对**上一个已发布版本**的迟到回执。"""
    ctx = _prep(app)
    rid = ctx["ids"][0]
    sha = _sha_for(app, rid)
    res = _run_pair(
        app,
        lambda db: _receipt(db, rid, ctx["v1"], sha),
        lambda db: _publish_pending(db, ctx),
        park=("hook", (config_service, "ensure_assignment", 1)),
    )
    print("PROBE D5b", res)
    assert res["deadlocks"] == [], f"V↔R 环残留（P10）: {res}"


def test_no_deadlock_mark_failed_vs_rollback(app) -> None:
    """P2：``mark_failed`` × 回滚（BE4 已消环，BE7 不得回退）。"""
    from tests.test_v12_w4_r2b3_toctou_atomic import publish_two_versions
    from tests.test_v12_w4_r2_revoked_heartbeat import seed_runtime

    rid = seed_runtime(app, status="online")
    _v1, v2 = publish_two_versions(app, rid)
    res = _run_pair(
        app,
        lambda db: config_service.mark_failed(
            db, rid, v2, error_code="SCHEMA_INVALID", message="probe"
        ),
        lambda db: config_service.rollback_runtime(db, rid, None),
        park=("hook", (config_service, "ensure_assignment", 1)),
    )
    print("PROBE D7b", res)
    assert res["deadlocks"] == [], f"回执(FAILED)×回滚成环: {res}"


def test_no_deadlock_rollback_vs_rollback(app) -> None:
    """P3：回滚 × 回滚（同一台，不同目标）—— 不得自环。"""
    from tests.test_v12_w4_r2b3_toctou_atomic import publish_two_versions
    from tests.test_v12_w4_r2_revoked_heartbeat import seed_runtime

    rid = seed_runtime(app, status="online")
    v1, _v2 = publish_two_versions(app, rid)
    res = _run_pair(
        app,
        lambda db: config_service.rollback_runtime(db, rid, None),
        lambda db: config_service.rollback_runtime(db, rid, v1),
        park=("hook", (config_service, "ensure_assignment", 1)),
    )
    print("PROBE D7c", res)
    assert res["deadlocks"] == [], f"回滚×回滚成环: {res}"


def test_no_deadlock_receipt_vs_receipt(app) -> None:
    """同一 Runtime 的两个回执（同行走序化，不得自环）。"""
    ctx = _prep(app)
    rid = ctx["ids"][0]
    sha = _sha_for(app, rid)
    res = _run_pair(
        app,
        lambda db: _receipt(db, rid, ctx["v2"], sha),
        lambda db: _receipt(db, rid, ctx["v1"], sha),
        park=("hook", (config_service, "ensure_assignment", 1)),
    )
    print("PROBE D8", res)
    assert res["deadlocks"] == [], f"回执×回执成环: {res}"


def test_no_deadlock_publish_vs_heartbeat(app) -> None:
    """发布 × 心跳（心跳同样是 R 写路径）。"""
    ctx = _prep(app)
    rid = ctx["ids"][0]
    res = _run_pair(
        app,
        lambda db: _publish_pending(db, ctx),
        lambda db: runtime_service.record_heartbeat(
            db, device_type="runtime", device_id=rid, payload={"status": "degraded"}
        ),
        park=("dml", ("fa_config_assignments", 1)),
    )
    print("PROBE D9", res)
    assert res["deadlocks"] == [], f"发布×心跳成环: {res}"


# --- D10–D12：隐式外键 FOR KEY SHARE（BE6 R1 MAJOR-1 / Q1）----------------
def test_no_deadlock_add_members_vs_publish(app) -> None:
    """``add_members``（批量插子行 ⇒ 隐式 ``FOR KEY SHARE``）× 发布（多 R 预锁）。

    BE6 R1 MAJOR-1 的确定性构造（与审查 F1a 同形）：发布先按 ``runtime_id`` 升序取到
    **第 1 把** R 锁（= 最小 id）后停住；随后 ``add_members([最大 id, 最小 id])`` 先给最大
    id 插子行（隐式 ``FOR KEY SHARE``），再给最小 id 插子行。

    - 预锁是 ``FOR UPDATE``（BE5/BE6）：``FOR KEY SHARE`` 与它冲突 ⇒ 插最小 id 的子行被挡，
      同时对端在等最大 id（被 KEY SHARE 持有）⇒ **40P01**；
    - 预锁是条件 UPDATE（``FOR NO KEY UPDATE``，BE7）：两种锁兼容 ⇒ **0 死锁**。
    """
    ctx = _prep(app)
    ids = ctx["ids"]
    big, small = ids[-1], ids[0]
    with app.state.session_factory() as db:
        group = canary_service.create_group(
            db, name=f"g-add-{uuid.uuid4().hex[:8]}", description="fk-probe"
        )
        db.commit()
        group_id = group.id

    res = _run_pair(
        app,
        lambda db: _publish_pending(db, ctx),
        lambda db: canary_service.add_members(
            db, db.get(RuntimeGroup, group_id), [big, small]
        ),
        park=("lock", ("fa_runtimes", 1)),
    )
    print("PROBE D10", res)
    assert res["reached"], res
    assert res["deadlocks"] == [], f"隐式 FK KEY SHARE 环残留: {res}"


def test_no_deadlock_add_members_vs_batch_publish(app) -> None:
    ctx = _prep(app)
    ids = ctx["ids"]
    with app.state.session_factory() as db:
        group = canary_service.create_group(
            db, name=f"g-add2-{uuid.uuid4().hex[:8]}", description="fk-probe"
        )
        db.commit()
        group_id = group.id

    res = _run_pair(
        app,
        lambda db: canary_service.batch_publish(
            db, db.get(RuntimeGroup, ctx["group_id"]), db.get(ConfigVersion, ctx["v2"])
        ),
        lambda db: canary_service.add_members(
            db, db.get(RuntimeGroup, group_id), [ids[-1], ids[0]]
        ),
        park=("lock", ("fa_runtimes", 1)),
    )
    print("PROBE D11", res)
    assert res["deadlocks"] == [], f"隐式 FK KEY SHARE 环残留: {res}"


def test_no_deadlock_add_members_vs_receipt(app) -> None:
    """``add_members`` × 回执（回执闸也要与隐式外键锁兼容）。"""
    ctx = _prep(app)
    ids = ctx["ids"]
    rid = ids[0]
    sha = _sha_for(app, rid)
    with app.state.session_factory() as db:
        group = canary_service.create_group(
            db, name=f"g-add3-{uuid.uuid4().hex[:8]}", description="fk-probe"
        )
        db.commit()
        group_id = group.id

    res = _run_pair(
        app,
        lambda db: canary_service.add_members(
            db, db.get(RuntimeGroup, group_id), [ids[-1], ids[0]]
        ),
        lambda db: _receipt(db, rid, ctx["v2"], sha),
        park=("dml", ("fa_runtime_group_members", 1)),
    )
    print("PROBE D12", res)
    assert res["deadlocks"] == [], f"隐式 FK KEY SHARE 环残留: {res}"


# --- D13：三路并发 --------------------------------------------------------
def test_no_deadlock_three_way(app) -> None:
    """create + publish + batch 三路并发（同批成员）。"""
    ctx = _prep(app)
    errors: dict[str, BaseException] = {}

    def run(name, fn):
        try:
            with app.state.session_factory() as db:
                fn(db)
                db.commit()
        except BaseException as exc:  # noqa: BLE001
            errors[name] = exc

    threads = [
        threading.Thread(target=run, args=("create", lambda db: _create_canary(db, ctx))),
        threading.Thread(target=run, args=("publish", lambda db: _publish_pending(db, ctx))),
        threading.Thread(
            target=run,
            args=(
                "batch",
                lambda db: canary_service.batch_publish(
                    db,
                    db.get(RuntimeGroup, ctx["group_id"]),
                    db.get(ConfigVersion, ctx["v2"]),
                ),
            ),
        ),
    ]
    for thread in threads:
        thread.start()
        time.sleep(0.15)
    for thread in threads:
        thread.join(40)
    deadlocks = sorted(name for name, exc in errors.items() if _is_deadlock(exc))
    print("PROBE D13", {"deadlocks": deadlocks, "errors": {k: str(v)[:200] for k, v in errors.items()}})
    assert deadlocks == [], f"三路并集成环: {deadlocks}"


# ===========================================================================
# D. 锁序取证：多 R 预锁必须 id 升序、且在第一笔 A/V 写之前
# ===========================================================================
def test_multi_runtime_prelock_is_ascending_before_first_av_write(app) -> None:
    """``publish_version`` 的第一批 DML 必须是 ``fa_runtimes`` 上的升序写锁。"""
    ctx = _prep(app)
    engine = _engine(app)
    statements: list[str] = []

    def _before(conn, cursor, statement, params, context, executemany):
        if threading.current_thread().name != "rec":
            return
        head = statement.lstrip().split(None, 1)[0].upper() if statement.strip() else ""
        if head in {"INSERT", "UPDATE", "DELETE", "SELECT"}:
            statements.append(" ".join(statement.split())[:160])

    event.listen(engine, "before_cursor_execute", _before)
    try:
        thread_ok: list[str] = []

        def run():
            with app.state.session_factory() as db:
                _publish_pending(db, ctx)
                db.commit()
            thread_ok.append("done")

        threading.Thread(target=run, name="rec", daemon=True).start()
        while not thread_ok:
            time.sleep(0.05)
    finally:
        event.remove(engine, "before_cursor_execute", _before)

    r_lock_index = next(
        i for i, s in enumerate(statements) if s.upper().startswith("UPDATE") and "fa_runtimes" in s
    )
    av_before = [
        s for s in statements[:r_lock_index]
        if ("fa_config_assignments" in s or "fa_config_versions" in s)
        and s.upper().startswith(("INSERT", "UPDATE", "DELETE"))
    ]
    print("PROBE S2 first_r_dml", statements[r_lock_index], "av_before", av_before)
    assert av_before == [], f"发布在第一笔 R 写之前就动了 A/V：{av_before}"


def test_runtime_status_write_is_conditional_update(app) -> None:
    """回执/心跳写 status 的语句必须是条件 UPDATE（带 ``status != 'revoked'`` 谓词）。"""
    ctx = _prep(app)
    rid = ctx["ids"][0]
    engine = _engine(app)
    statements: list[str] = []

    def _before(conn, cursor, statement, params, context, executemany):
        if threading.current_thread().name != "rec2":
            return
        if "fa_runtimes" in statement and statement.lstrip().upper().startswith("UPDATE"):
            statements.append(" ".join(statement.split()))

    event.listen(engine, "before_cursor_execute", _before)
    try:
        done: list[str] = []

        def run():
            with app.state.session_factory() as db:
                runtime_service.record_heartbeat(
                    db, device_type="runtime", device_id=rid, payload={"status": "degraded"}
                )
                db.commit()
            done.append("ok")

        threading.Thread(target=run, name="rec2", daemon=True).start()
        while not done:
            time.sleep(0.05)
    finally:
        event.remove(engine, "before_cursor_execute", _before)

    status_writes = [s for s in statements if "status" in s.split("SET", 1)[-1][:200]]
    print("PROBE S3 runtime_updates", statements)
    assert status_writes, f"心跳没有写 status 的 UPDATE：{statements}"
    # 条件 UPDATE 的判据是 WHERE 里带 status 的否定谓词（绑定参数，故按列名判定）：
    # ``AND fa_runtimes.status != %(status_1)s``。基线（BE3–BE6）这里是
    # ``WHERE fa_runtimes.id = ...``（无条件覆盖），本断言在基线上红。
    assert any("fa_runtimes.status !=" in s or "fa_runtimes.status <>" in s for s in status_writes), (
        f"写 status 的 UPDATE 没有 ``status <> 'revoked'`` 谓词（不是条件 UPDATE）：{status_writes}"
    )
