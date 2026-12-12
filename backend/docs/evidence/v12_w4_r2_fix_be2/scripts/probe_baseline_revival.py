"""基线（b0ff65a）复活性探针：只打印回执后的 status，不做断言。

用于证伪证据：在未修复树上，CONFIG_APPLIED 回执把 revoked 写成 online，
CONFIG_FAILED 回执把 revoked 写成 degraded（MINOR-1 原症状）。
"""

from __future__ import annotations

from console.db.models import Runtime
from console.services import config_service

import tests.test_v12_w4_r2b2_config_receipt_revoked as t


async def test_probe_baseline_receipts_resurrect_revoked(app) -> None:
    runtime_id, version_id, _ = await t.prepare_online_runtime(app)

    t.r2.set_status(app, runtime_id, "revoked")
    with app.state.session_factory() as db:
        config_service.mark_applied(db, runtime_id, version_id)
        db.commit()
        print("AFTER_CONFIG_APPLIED_STATUS=", db.get(Runtime, runtime_id).status)

    t.r2.set_status(app, runtime_id, "revoked")
    with app.state.session_factory() as db:
        config_service.mark_failed(
            db, runtime_id, version_id, error_code="SCHEMA_INVALID"
        )
        db.commit()
        print("AFTER_CONFIG_FAILED_STATUS=", db.get(Runtime, runtime_id).status)

    t.r2.set_status(app, runtime_id, "revoked")
    with app.state.session_factory() as db:
        config_service.mark_applying(db, runtime_id, version_id)
        db.commit()
        assignment = config_service.ensure_assignment(db, runtime_id)
        db.commit()
        print("AFTER_CONFIG_PREPARED_RECONCILE=", assignment.reconcile_status)
