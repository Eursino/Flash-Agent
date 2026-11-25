"""MINOR-04：last_good 主动探测不得在写闸/写事务内做网络 I/O。

心跳与 HELLO 都在 ``BEGIN IMMEDIATE`` 之后才进入处理器；若在处理器里同步探测
Provider（默认 1500ms、可到 10s），探测期间会一直持有写闸，把 Console 的所有写
请求一起阻塞。修复方式：Hub 在取写闸**之前**用只读会话算好预检结果
（``config_service.prepare_last_good_probe``），处理器只消费结果，不再发起网络 I/O。
"""

from __future__ import annotations

import pytest

from console.control.hub import ControlHub, DeviceConnection
# v1.1 W3-7：``_WRITE_GATE`` 是 SQLite 方言专属符号，已从 ``console.db.base``
# （方言中立门面）移出，测试直接引方言模块。
from console.db.dialect import sqlite as db_base
from console.db.models import Runtime
from console.services import config_service, provider_health
from shared.protocols.config_schema import default_runtime_config
from shared.protocols.envelope import EnvelopeType, make_envelope

from tests.test_def003_last_good_probe import (
    body_with_provider,
    last_good_of,
    make_runtime,
    publish_next,
    publish_runtime_version,
    seed_last_good,
)


@pytest.fixture()
def live_probe(monkeypatch):
    """启用主动探测（conftest 默认关闭；本模块需要真实探测链路）。"""
    monkeypatch.setenv("FA_LAST_GOOD_PROBE", "1")
    provider_health.clear_cache()
    yield
    provider_health.clear_cache()


def _applied_version(app, runtime_id: str, version_id: str) -> None:
    with app.state.session_factory() as db:
        config_service.mark_applied(db, runtime_id, version_id)
        db.commit()


def test_preflight_probe_runs_before_write_gate(app, live_probe, monkeypatch) -> None:
    """心跳热路径：探测发生在写闸之外，且整条链路只探测一次。"""
    runtime_id = make_runtime(app, "rt-minor04-heartbeat")
    template_id, v1 = publish_runtime_version(
        app, runtime_id, body_with_provider("http://127.0.0.1:9/v1"), "v1"
    )
    _applied_version(app, runtime_id, v1)
    seed_last_good(app, runtime_id, v1)

    bad_url = body_with_provider("http://127.0.0.1:9/v1", "no-such-model")
    v2 = publish_next(app, template_id, bad_url, "v2-unreachable")
    _applied_version(app, runtime_id, v2)

    seen: list[bool] = []
    prepare_calls: list[bool] = []

    real_prepare = config_service.prepare_last_good_probe

    def wrapping_prepare(db, runtime_id_, version_id_=None, **kwargs):
        prepare_calls.append(db_base._WRITE_GATE.locked())
        return real_prepare(db, runtime_id_, version_id_, **kwargs)

    monkeypatch.setattr(config_service, "prepare_last_good_probe", wrapping_prepare)

    def recording_probe(provider, **_kwargs):
        # 记录探测发生瞬间写闸是否被持有：必须为 False（在写事务之外）。
        seen.append(db_base._WRITE_GATE.locked())
        return provider_health.ProbeResult(False, "预检探测失败（测试替身）")

    monkeypatch.setattr(provider_health, "probe_provider", recording_probe)
    assert db_base._WRITE_GATE.locked() is False, "用例开始时写闸不应被持有"

    hub = ControlHub(app.state.session_factory, app.state.settings)
    connection = DeviceConnection(
        device_type="runtime", device_id=runtime_id, websocket=None,
    )
    envelope = make_envelope(
        EnvelopeType.HEARTBEAT,
        payload={
            "status": "online",
            "applied_version_id": v2,
            "last_good_version_id": v2,
        },
        runtime_id=runtime_id,
        sequence=2,
    )
    hub._dispatch(connection, envelope)

    assert prepare_calls == [False], f"预检必须在写闸之外执行，states={prepare_calls}"
    assert seen == [False], f"探测必须在写闸之外且只执行一次，seen={seen}"
    last_good, error_code = last_good_of(app, runtime_id)
    assert last_good == v1, "探测失败必须保持上一 last_good"
    assert error_code == "LAST_GOOD_PROBE_FAILED"


def test_promote_consumes_preflight_result_without_network_io(
    app, live_probe, monkeypatch,
) -> None:
    """传入预检结果后，promote_last_good 在写事务内不得再调用探测函数。"""
    runtime_id = make_runtime(app, "rt-minor04-promote")
    template_id, v1 = publish_runtime_version(
        app, runtime_id, body_with_provider("http://127.0.0.1:9/v1"), "v1"
    )
    _applied_version(app, runtime_id, v1)
    seed_last_good(app, runtime_id, v1)
    good_url = body_with_provider("http://127.0.0.1:9/v1", "model-v2")
    v2 = publish_next(app, template_id, good_url, "v2")
    _applied_version(app, runtime_id, v2)

    calls: list[str] = []

    def preflight_ok(provider, **_kwargs):
        calls.append("preflight")
        return provider_health.ProbeResult(True, "可达（测试替身）")

    monkeypatch.setattr(provider_health, "probe_provider", preflight_ok)
    with app.state.session_factory() as db:
        prepared = config_service.prepare_last_good_probe(
            db, runtime_id, v2, reported_by_device=True,
        )
    assert prepared is not None and prepared.ok is True

    def in_transaction_probe(_provider, **_kwargs):  # pragma: no cover - 被调用即失败
        calls.append("in-transaction")
        raise AssertionError("写事务内不得再做 Provider 探测（MINOR-04）")

    monkeypatch.setattr(provider_health, "probe_provider", in_transaction_probe)
    with app.state.session_factory() as db:
        promoted = config_service.promote_last_good(
            db, runtime_id, v2, reported_by_device=True, probe=prepared,
        )
        db.commit()

    assert promoted == v2
    assert calls == ["preflight"], calls
    assert db_base._WRITE_GATE.locked() is False
    with app.state.session_factory() as db:
        assert db.get(Runtime, runtime_id).last_good_version_id == v2
