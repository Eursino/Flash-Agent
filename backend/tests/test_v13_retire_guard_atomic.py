"""v1.3 BE-RETIRE-DELETE-FIX：退役守卫 × 并发下发的**原子性**（审查 R1 MINOR-3）。

审查报告 `docs/code_review_report_v13_retire_delete_be_r1.md` §6 MINOR-3 的确定性复现：
``retire_version`` 先读引用、再写状态，中间是可插队的窗口。并发 ``set_desired``
（发布/分组发布/灰度推进的真实写入口）落在窗口内时，两端都提交成功，终态出现
「``status='retired'`` **且** ``runtime.desired_version_id == 该版本``」——违反
「无 Runtime 引用才可退役」的不变式（零数据丢失、可恢复，但设备仍可能继续收到该版本）。

修复（本卡）：守卫与写入在**同一条版本行写锁**上原子化 ——

- 退役侧：``_lock_config_version``（条件 UPDATE ⇒ ``FOR NO KEY UPDATE``，与子表外键的
  ``FOR KEY SHARE`` 兼容，不新增锁序环）先取锁，**锁下重读**引用/活跃灰度，再写状态；
- 下发侧：``set_desired`` 的 ``_gate_desired_version`` 在同一行锁上串行（``rowcount=0``
  ⇒ 409 ``VERSION_NOT_PUBLISHED``，零写入）。

两条证伪（同一份文件在两棵树上可跑，基线红 → 修复绿）：

- ``test_concurrent_desired_after_guard_read_cannot_reference_retired``：退役线程停在
  「守卫读完引用」之后，下发线程提交 desired → 终态不得同时出现「已退役 + 被引用」；
- ``test_concurrent_desired_before_commit_blocks_retire``：下发线程写到 half-way（desired
  已落库未提交）时退役开始 → 退役必须看见该引用并 409。

另含锁序回归（``test_no_deadlock_retire_vs_*``）：退役只持版本行锁、守卫只读，不得引入
新的死锁环（40P01）。
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

import pytest

from console.api.errors import ApiError
from console.db.models import ConfigVersion, Runtime
from console.services import canary_service, config_service
from shared.protocols.config_schema import default_runtime_config
from tests.test_v12_w4_r2b7_conditional_update import _run_pair


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _seed_runtime(app, name: str) -> str:
    runtime_id = str(uuid.uuid4())
    with app.state.session_factory() as db:
        db.add(
            Runtime(
                id=runtime_id,
                node_id=None,
                name=name,
                status="online",
                runtime_version="1.3.0",
                protocol_version="1.0",
                capabilities_json="[]",
                created_at=_now(),
                updated_at=_now(),
            )
        )
        db.commit()
    return runtime_id


def _empty_group(app) -> str:
    with app.state.session_factory() as db:
        group = canary_service.create_group(
            db, name=f"g-retire-{uuid.uuid4().hex[:8]}", description="m3-probe"
        )
        db.commit()
        return group.id


def _published_unreferenced_version(app) -> str:
    """发布一个**没有任何 Runtime 被覆盖**的版本（模板 scope = 空分组）。

    这样版本处于可退役态（``published``）而引用集合为空 —— 正是竞态的起跑线。
    """
    group_id = _empty_group(app)
    with app.state.session_factory() as db:
        template = config_service.create_template(
            db,
            name=f"tpl-retire-{uuid.uuid4().hex[:8]}",
            scope_type="runtime_group",
            scope_id=group_id,
            body=default_runtime_config(),
            created_by=None,
        )
        version = config_service.create_version(
            db,
            template_id=template.id,
            body=default_runtime_config(),
            change_summary="m3-probe",
            created_by=None,
        )
        assert config_service.validate_version(db, version.id).valid
        db.commit()
        version_id = version.id
    with app.state.session_factory() as db:
        config_service.publish_version(
            db, version_id=version_id, publisher_id="probe", enforce_canary_guard=False
        )
        db.commit()
    return version_id


def _state(app, version_id: str, runtime_id: str) -> dict:
    with app.state.session_factory() as db:
        version = db.get(ConfigVersion, version_id)
        runtime = db.get(Runtime, runtime_id)
        return {
            "version_status": version.status if version else None,
            "runtime_desired": runtime.desired_version_id if runtime else None,
        }


def _error_texts(res: dict) -> dict[str, str]:
    """``_run_pair`` 已把异常格式化为 ``"Type: message"`` 字符串。"""
    return dict(res["errors"])


def _assert_no_retired_reference(res: dict, state: dict, version_id: str) -> None:
    """不变式：退役成功 ⇔ 没有任何 Runtime 的 desired 还指向它。"""
    print("PROBE M3", res, state)
    assert res["reached"], f"停点没命中：{res}"
    assert res["deadlocks"] == [], f"退役行锁引入新的死锁环：{res}"
    assert not (
        state["version_status"] == "retired" and state["runtime_desired"] == version_id
    ), (
        "终态出现「已退役的版本仍被 desired 引用」——退役守卫是 check-then-act"
        f"（{state}，errors={_error_texts(res)}）"
    )


def test_concurrent_desired_after_guard_read_cannot_reference_retired(app) -> None:
    """退役停在「守卫读完引用」之后 → 并发下发提交 → 不得出现「已退役 + 被引用」。

    基线：两端都提交成功（红）。修复：下发被版本闸 409 ``VERSION_NOT_PUBLISHED``
    （退役持有版本行锁直到提交），终态干净。
    """
    version_id = _published_unreferenced_version(app)
    runtime_id = _seed_runtime(app, f"m3a-{uuid.uuid4().hex[:6]}")

    res = _run_pair(
        app,
        lambda db: config_service.retire_version(db, version_id),
        lambda db: config_service.set_desired(db, runtime_id, version_id),
        park=("hook", (config_service, "_version_runtime_reference_blocker", 1)),
    )
    _assert_no_retired_reference(res, _state(app, version_id, runtime_id), version_id)
    # 修复后的正向口径：退役成功、下发被版本闸拒绝（基线此处下发也成功 ⇒ 上面的不变式先红）。
    assert res["committed"].get("first") is True, res
    assert res["committed"].get("second") is False, res
    assert "只能下发已发布版本" in res["errors"].get("second", ""), res["errors"]


def test_concurrent_desired_before_commit_blocks_retire(app) -> None:
    """下发已写 desired（未提交）时退役开始 → 退役必须 409 ``VERSION_RETIRE_PROTECTED``。

    基线：退役看不见未提交的引用，照常提交（红）。修复：退役等下发提交后**锁下重读**
    看见引用 → 409，零写入。
    """
    version_id = _published_unreferenced_version(app)
    runtime_id = _seed_runtime(app, f"m3b-{uuid.uuid4().hex[:6]}")

    res = _run_pair(
        app,
        lambda db: config_service.set_desired(db, runtime_id, version_id),
        lambda db: config_service.retire_version(db, version_id),
        park=("dml", ("fa_runtimes", 2)),
    )
    _assert_no_retired_reference(res, _state(app, version_id, runtime_id), version_id)
    assert res["committed"].get("first") is True, res
    assert res["committed"].get("second") is False, res
    assert "不能退役" in res["errors"].get("second", ""), res["errors"]
    assert "仍被 Runtime" in res["errors"].get("second", ""), res["errors"]


# ---------------------------------------------------------------------------
# 锁序回归：退役（版本行锁，守卫只读）× 发布 / 分组发布 / 回执 —— 不得成环
# ---------------------------------------------------------------------------
def test_no_deadlock_retire_vs_set_desired(app) -> None:
    version_id = _published_unreferenced_version(app)
    runtime_id = _seed_runtime(app, f"m3c-{uuid.uuid4().hex[:6]}")
    res = _run_pair(
        app,
        lambda db: config_service.retire_version(db, version_id),
        lambda db: config_service.set_desired(db, runtime_id, version_id),
        park=("hook", (config_service, "_version_runtime_reference_blocker", 1)),
    )
    print("PROBE M3-lock", res)
    assert res["reached"], res
    assert res["deadlocks"] == [], f"退役 × 下发成环：{res}"


# ---------------------------------------------------------------------------
# MINOR-5（v1.3 R2）：闸记忆键 = **事务**生命周期，不是 Session 生命周期
# ---------------------------------------------------------------------------
def test_same_session_cross_transaction_regates_after_retire(app) -> None:
    """同 Session 跨事务 + 持有版本对象 ⇒ 必须**重新取锁**，不得凭陈旧记忆放行。

    基线（``Session.info`` 上一把平铺 set）：第二次 ``set_desired`` 命中记忆 ⇒ 跳过
    版本行锁，``db.get`` 返回身份映射里陈旧的 ``status='published'`` ⇒ 下发成功指向
    已退役版本（红）。修复（按最内层事务实例记忆）：commit 后事务对象换代 ⇒ 记忆作废
    ⇒ 重新条件 UPDATE，``rowcount=0`` ⇒ 409 ``VERSION_NOT_PUBLISHED``（绿）。
    """
    version_id = _published_unreferenced_version(app)
    runtime_id = _seed_runtime(app, f"m5-{uuid.uuid4().hex[:6]}")

    db = app.state.session_factory()
    try:
        # 事务 1：下发成功，并把 version 对象留在身份映射里（expire_on_commit=False）。
        _, held, _ = config_service.set_desired(db, runtime_id, version_id)
        assert held.status == "published"
        db.commit()

        # 另两个独立事务：清引用 → 退役。
        with app.state.session_factory() as other:
            config_service.hold_desired(other, runtime_id)
            other.commit()
        with app.state.session_factory() as other:
            config_service.retire_version(other, version_id)
            other.commit()

        # 前提：手上的对象仍是陈旧的 published（身份映射不刷新）。
        assert db.get(ConfigVersion, version_id) is held
        assert held.status == "published", "身份映射里的版本对象已被刷新，用例前提不成立"

        # 事务 2（同 Session）：跨事务不得复用闸记忆 ⇒ 重新取锁 ⇒ 409。
        with pytest.raises(ApiError) as excinfo:
            config_service.set_desired(db, runtime_id, version_id)
        assert excinfo.value.code == "VERSION_NOT_PUBLISHED", excinfo.value.code
        db.rollback()
    finally:
        db.close()

    state = _state(app, version_id, runtime_id)
    print("PROBE MINOR-5", state)
    assert state["version_status"] == "retired"
    assert state["runtime_desired"] != version_id, f"下发指向了已退役版本：{state}"


def test_same_transaction_fanout_takes_version_lock_once(app) -> None:
    """现网单事务口径不回归：同一事务内 N 台下发只发**一条**版本行取锁 UPDATE。"""
    from sqlalchemy import event

    version_id = _published_unreferenced_version(app)
    first = _seed_runtime(app, f"m5f1-{uuid.uuid4().hex[:6]}")
    second = _seed_runtime(app, f"m5f2-{uuid.uuid4().hex[:6]}")

    statements: list[str] = []

    def _record(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001
        if "UPDATE fa_config_versions" in statement:
            statements.append(statement)

    event.listen(app.state.engine, "before_cursor_execute", _record)
    try:
        with app.state.session_factory() as db:
            config_service.set_desired(db, first, version_id)
            config_service.set_desired(db, second, version_id)
            db.commit()
    finally:
        event.remove(app.state.engine, "before_cursor_execute", _record)

    print("PROBE MINOR-5 fan-out", statements)
    assert len(statements) == 1, f"同一事务内取锁次数应为 1（记忆复用）：{statements}"
    state_first = _state(app, version_id, first)
    state_second = _state(app, version_id, second)
    assert state_first["runtime_desired"] == version_id, state_first
    assert state_second["runtime_desired"] == version_id, state_second


def test_rollback_invalidates_gate_memo(app) -> None:
    """**回滚**同样作废记忆：回滚后的事务必须重新取锁（两条取锁 UPDATE）。"""
    from sqlalchemy import event

    version_id = _published_unreferenced_version(app)
    runtime_id = _seed_runtime(app, f"m5r-{uuid.uuid4().hex[:6]}")

    statements: list[str] = []

    def _record(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001
        if "UPDATE fa_config_versions" in statement:
            statements.append(statement)

    event.listen(app.state.engine, "before_cursor_execute", _record)
    try:
        with app.state.session_factory() as db:
            config_service.set_desired(db, runtime_id, version_id)
            db.rollback()  # 事务 1 结束 ⇒ 记忆作废
            config_service.set_desired(db, runtime_id, version_id)  # 事务 2
            db.commit()
    finally:
        event.remove(app.state.engine, "before_cursor_execute", _record)

    print("PROBE MINOR-5 rollback", statements)
    assert len(statements) == 2, f"回滚后必须重新取锁（应为 2 条）：{statements}"
    state = _state(app, version_id, runtime_id)
    assert state["runtime_desired"] == version_id, state
    assert state["version_status"] == "published", state


def test_retire_guard_rejects_committed_reference(app) -> None:
    """守卫基线口径不回归：已提交引用 → 409 + blocker 明细，版本一行未动。"""
    version_id = _published_unreferenced_version(app)
    runtime_id = _seed_runtime(app, f"m3d-{uuid.uuid4().hex[:6]}")
    with app.state.session_factory() as db:
        config_service.set_desired(db, runtime_id, version_id)
        db.commit()
    with app.state.session_factory() as db:
        with pytest.raises(ApiError) as excinfo:
            config_service.retire_version(db, version_id)
        db.rollback()
    assert excinfo.value.code == "VERSION_RETIRE_PROTECTED", excinfo.value.code
    details = excinfo.value.details or {}
    assert [b["code"] for b in details.get("blockers", [])] == ["RUNTIME_REFERENCED"]
    assert _state(app, version_id, runtime_id)["version_status"] == "published"
