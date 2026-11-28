"""v1.2 W4-R2-FIX-BE2：MINOR-1 —— config 回执不得复活 ``revoked`` Runtime。

来源：``docs/code_review_report_v12_w4_r2_fix_be_r1.md`` §4 MINOR-1。

P1-1 已让心跳对 ``revoked`` 在写库前 403；但同类的配置回执仍可把终态写回：

- ``CONFIG_APPLIED`` → ``config_service.mark_applied`` 无条件 ``runtime.status = "online"``；
- ``CONFIG_FAILED`` → ``config_service.mark_failed`` 无条件 ``runtime.status = "degraded"``；
- ``CONFIG_PREPARED`` → ``mark_applying`` 至少会改写对账账本（``reconcile_status=applying``）。

修复口径：在 **服务层**（``mark_applying`` / ``mark_applied`` / ``mark_failed`` 入口）
加终态闸，``revoked`` 一律 403 ``RUNTIME_REVOKED``，且抛错早于任何赋值 / ``db.add`` /
``flush`` —— 与 HELLO / 心跳同码同语义。本文件是「基线红 → 修复绿」的证伪用例：
基线（``b0ff65a``）上配置回执被 ACK 并把 status 改成 online/degraded；修复后 NACK、
终态与所有相关列零变化。
"""

from __future__ import annotations

import pytest

from console.api.errors import ApiError
from console.db.models import Runtime
from console.services import config_service
from shared.protocols.config_schema import default_runtime_config
from shared.protocols.envelope import EnvelopeType, make_envelope

import tests.test_v12_w4_r2_revoked_heartbeat as r2

RUNTIME_FIELDS = (
    "status",
    "applied_version_id",
    "desired_version_id",
    "last_good_version_id",
    "effective_config_sha256",
    "last_seen_at",
    "updated_at",
    "health_components_json",
)
ASSIGNMENT_FIELDS = (
    "reconcile_status",
    "desired_version_id",
    "applied_version_id",
    "last_good_version_id",
    "last_error_code",
    "apply_attempts",
    "apply_attempts_version_id",
    "last_reconciled_at",
    "updated_at",
)


def publish_runtime_config(app, runtime_id: str) -> str:
    """为该 Runtime 发布一个真实配置版本（走完整 create→validate→publish）。"""
    with app.state.session_factory() as db:
        template = config_service.create_template(
            db,
            name=f"tpl-{runtime_id[:8]}",
            scope_type="runtime",
            scope_id=runtime_id,
            body=default_runtime_config(),
            created_by=None,
        )
        version = config_service.create_version(
            db, template_id=template.id, body=default_runtime_config(),
            change_summary="w4-r2-be2", created_by=None,
        )
        assert config_service.validate_version(db, version.id).valid
        config_service.publish_version(db, version_id=version.id, publisher_id="system")
        db.commit()
        return version.id


def effective_sha(app, runtime_id: str) -> str:
    with app.state.session_factory() as db:
        return config_service.body_sha256(config_service.effective_config(db, runtime_id))


async def prepare_online_runtime(app) -> tuple[str, str, str]:
    """HELLO 上线 + 发布配置，返回 (runtime_id, version_id, effective sha)。"""
    runtime_id = r2.seed_runtime(app, status="pending")
    ws = r2.FakeWebSocket()
    connection = await app.state.hub.register("runtime", runtime_id, ws)
    await app.state.hub.handle_raw(connection, r2.hello_wire(runtime_id))
    ws.last(EnvelopeType.WELCOME)
    with app.state.session_factory() as db:
        assert db.get(Runtime, runtime_id).status == "online"
    version_id = publish_runtime_config(app, runtime_id)
    return runtime_id, version_id, effective_sha(app, runtime_id)


def snapshot(app, runtime_id: str) -> tuple[dict, dict]:
    with app.state.session_factory() as db:
        runtime = db.get(Runtime, runtime_id)
        assert runtime is not None
        assignment = config_service.ensure_assignment(db, runtime_id)
        db.commit()
        runtime_row = {field: getattr(runtime, field) for field in RUNTIME_FIELDS}
        assignment_row = {field: getattr(assignment, field) for field in ASSIGNMENT_FIELDS}
    return runtime_row, assignment_row


def config_wire(
    envelope_type: EnvelopeType, runtime_id: str, *, version_id: str,
    sequence: int = 2, payload: dict | None = None,
) -> str:
    return make_envelope(
        envelope_type,
        payload={"version_id": version_id, **(payload or {})},
        runtime_id=runtime_id,
        sequence=sequence,
    ).wire()


def assert_revoked_untouched(app, runtime_id: str, before: tuple[dict, dict]) -> None:
    after = snapshot(app, runtime_id)
    assert after[0]["status"] == "revoked"
    assert after[0] == before[0], "revoked Runtime 的列被配置回执改写"
    assert after[1] == before[1], "revoked Runtime 的对账账本被配置回执改写"


# ---------------------------------------------------------------------------
# 证伪 1：CONFIG_APPLIED（基线：ACK + online；修复：NACK + 终态不变）
# ---------------------------------------------------------------------------
async def test_revoked_runtime_config_applied_rejected_not_resurrected(app) -> None:
    runtime_id, version_id, sha = await prepare_online_runtime(app)
    r2.set_status(app, runtime_id, "revoked")
    before = snapshot(app, runtime_id)

    ws = r2.FakeWebSocket()
    connection = await app.state.hub.register("runtime", runtime_id, ws)
    await app.state.hub.handle_raw(
        connection,
        config_wire(
            EnvelopeType.CONFIG_APPLIED, runtime_id, version_id=version_id,
            payload={"sha256": sha},
        ),
    )

    nack = ws.last(EnvelopeType.NACK)
    assert nack.payload["ok"] is False
    assert nack.payload["error_code"] == "RUNTIME_REVOKED"
    assert ws.find(EnvelopeType.ACK) == []
    assert ws.closed is True
    assert app.state.hub.is_online("runtime", runtime_id) is False
    assert_revoked_untouched(app, runtime_id, before)


# ---------------------------------------------------------------------------
# 证伪 2：CONFIG_FAILED（基线：ACK + degraded；修复：NACK + 终态不变）
# ---------------------------------------------------------------------------
async def test_revoked_runtime_config_failed_rejected_not_degraded(app) -> None:
    runtime_id, version_id, _ = await prepare_online_runtime(app)
    r2.set_status(app, runtime_id, "revoked")
    before = snapshot(app, runtime_id)

    ws = r2.FakeWebSocket()
    connection = await app.state.hub.register("runtime", runtime_id, ws)
    await app.state.hub.handle_raw(
        connection,
        config_wire(
            EnvelopeType.CONFIG_FAILED, runtime_id, version_id=version_id,
            payload={"error_code": "SCHEMA_INVALID", "message": "late receipt"},
        ),
    )

    nack = ws.last(EnvelopeType.NACK)
    assert nack.payload["error_code"] == "RUNTIME_REVOKED"
    assert ws.find(EnvelopeType.ACK) == []
    assert ws.closed is True
    assert_revoked_untouched(app, runtime_id, before)


# ---------------------------------------------------------------------------
# 证伪 3：CONFIG_PREPARED（基线：ACK + reconcile_status=applying；修复：NACK）
# ---------------------------------------------------------------------------
async def test_revoked_runtime_config_prepared_rejected_zero_write(app) -> None:
    runtime_id, version_id, _ = await prepare_online_runtime(app)
    r2.set_status(app, runtime_id, "revoked")
    before = snapshot(app, runtime_id)

    ws = r2.FakeWebSocket()
    connection = await app.state.hub.register("runtime", runtime_id, ws)
    await app.state.hub.handle_raw(
        connection,
        config_wire(EnvelopeType.CONFIG_PREPARED, runtime_id, version_id=version_id),
    )

    nack = ws.last(EnvelopeType.NACK)
    assert nack.payload["error_code"] == "RUNTIME_REVOKED"
    assert ws.find(EnvelopeType.ACK) == []
    assert_revoked_untouched(app, runtime_id, before)


# ---------------------------------------------------------------------------
# 服务层不变量：三个回执入口在写库前抛 403（含「闸先于版本存在性」）
# ---------------------------------------------------------------------------
async def test_service_receipts_raise_before_any_write(app) -> None:
    runtime_id, version_id, _ = await prepare_online_runtime(app)
    r2.set_status(app, runtime_id, "revoked")
    before = snapshot(app, runtime_id)

    for call in (
        lambda db: config_service.mark_applying(db, runtime_id, version_id),
        lambda db: config_service.mark_applied(db, runtime_id, version_id),
        lambda db: config_service.mark_failed(
            db, runtime_id, version_id, error_code="SCHEMA_INVALID"
        ),
    ):
        with app.state.session_factory() as db:
            with pytest.raises(ApiError) as excinfo:
                call(db)
            assert excinfo.value.status_code == 403
            assert excinfo.value.code == "RUNTIME_REVOKED"
            db.rollback()
        assert_revoked_untouched(app, runtime_id, before)

    # 终态闸优先于「版本不存在」：revoked 设备无论带什么版本号都不写库
    with app.state.session_factory() as db:
        with pytest.raises(ApiError) as excinfo:
            config_service.mark_failed(db, runtime_id, "no-such-version", error_code="X")
        assert excinfo.value.code == "RUNTIME_REVOKED"
        db.rollback()


# ---------------------------------------------------------------------------
# 反向守卫：非 revoked Runtime 的配置回执语义不变（online / degraded 照旧）
# ---------------------------------------------------------------------------
async def test_non_revoked_runtime_receipts_keep_existing_semantics(app) -> None:
    applied_id, applied_version, _ = await prepare_online_runtime(app)
    with app.state.session_factory() as db:
        config_service.mark_applied(db, applied_id, applied_version)
        db.commit()
        assert db.get(Runtime, applied_id).status == "online"

    failed_id, failed_version, _ = await prepare_online_runtime(app)
    with app.state.session_factory() as db:
        config_service.mark_failed(
            db, failed_id, failed_version, error_code="SCHEMA_INVALID"
        )
        db.commit()
        assert db.get(Runtime, failed_id).status == "degraded"
