"""BE3 交错探针：打印「注销与在途回执 commit 交错」后的**终态**（不改断言）。

用途：给出比用例失败信息更直接的基线红证据 —— 基线 ``bf2c2db`` 上应看到
``status='online'|'degraded'``（revoked 被覆盖）、``revoke_blocked=False``；
修复树上应是 ``status='revoked'`` / ``revoke_blocked=True``。

跑法（拷进任意 worktree 的 tests/ 后）：
    pytest -o addopts="" -q -s tests/test_zzz_be3_status_probe.py
"""

from __future__ import annotations

from console.services import config_service, runtime_service

import tests.test_v12_w4_r2_revoked_heartbeat as r2
import tests.test_v12_w4_r2b2_config_receipt_revoked as b2
import tests.test_v12_w4_r2b3_toctou_atomic as t


async def test_probe_interleaved_states(app, monkeypatch) -> None:
    applied_id, applied_version, sha = await b2.prepare_online_runtime(app)
    # 真实 status 变更（offline → online），否则基线根本不写 status 列。
    r2.set_status(app, applied_id, "offline")
    blocked, err = t._interleave_with_revoke(
        app,
        monkeypatch,
        lambda db: config_service.mark_applied(db, applied_id, applied_version, sha256=sha),
        applied_id,
    )
    print(
        f"AFTER_INTERLEAVED_CONFIG_APPLIED status={t._status(app, applied_id)!r} "
        f"revoke_blocked={blocked} receipt_error={err!r}"
    )

    failed_id, failed_version, _ = await b2.prepare_online_runtime(app)
    blocked, err = t._interleave_with_revoke(
        app,
        monkeypatch,
        lambda db: config_service.mark_failed(
            db, failed_id, failed_version, error_code="SCHEMA_INVALID"
        ),
        failed_id,
    )
    print(
        f"AFTER_INTERLEAVED_CONFIG_FAILED status={t._status(app, failed_id)!r} "
        f"revoke_blocked={blocked} receipt_error={err!r}"
    )

    hb_id = r2.seed_runtime(app, status="online")
    with app.state.session_factory() as db:
        config_service.ensure_assignment(db, hb_id)
        db.commit()
    blocked, err = t._interleave_with_revoke(
        app,
        monkeypatch,
        lambda db: runtime_service.record_heartbeat(
            db, device_type="runtime", device_id=hb_id, payload={"status": "degraded"}
        ),
        hb_id,
    )
    print(
        f"AFTER_INTERLEAVED_HEARTBEAT status={t._status(app, hb_id)!r} "
        f"revoke_blocked={blocked} receipt_error={err!r}"
    )
