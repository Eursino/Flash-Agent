"""一次性探针（不入库）：MINOR-5 同 Session 跨事务的**终态**取证。

同一份文件分别拷进基线与修复两棵树，跑同一条时序：

1. Session A 事务 1：``set_desired``（成功）→ commit，持有 ``ConfigVersion`` 对象；
2. Session B：``hold_desired`` 清引用 → commit；
3. Session C：``retire_version`` → commit（版本转 ``retired``）；
4. Session A 事务 2：再次 ``set_desired``（基线：凭陈旧记忆放行；修复：重新取锁 409）。

打印「持有对象状态 / 第二次下发结果 / 终态」。不做断言 —— 断言在正式用例里。
"""

from __future__ import annotations

import uuid

from console.api.errors import ApiError
from console.services import config_service
from tests.test_v13_retire_guard_atomic import (
    _published_unreferenced_version,
    _seed_runtime,
    _state,
)


def test_probe_minor5_cross_transaction_state(app) -> None:
    version_id = _published_unreferenced_version(app)
    runtime_id = _seed_runtime(app, f"probe-{uuid.uuid4().hex[:6]}")

    db = app.state.session_factory()
    try:
        _, held, _ = config_service.set_desired(db, runtime_id, version_id)
        db.commit()

        with app.state.session_factory() as other:
            config_service.hold_desired(other, runtime_id)
            other.commit()
        with app.state.session_factory() as other:
            config_service.retire_version(other, version_id)
            other.commit()

        held_status = held.status
        outcome = "PASSED（未抛异常：下发成功）"
        try:
            config_service.set_desired(db, runtime_id, version_id)
            db.commit()
        except ApiError as exc:
            outcome = f"REJECTED {exc.code}: {exc.message}"
            db.rollback()
        print(
            "PROBE MINOR-5 cross-txn",
            {
                "held_object_status": held_status,
                "second_txn": outcome,
                **_state(app, version_id, runtime_id),
            },
        )
    finally:
        db.close()
