"""信封 / 序列窗口 / TTL / ACK 与配置继承分类的单元测试。"""

from __future__ import annotations

import json
from datetime import timedelta

import pytest

from shared.protocols import config_merge
from shared.protocols.config_schema import default_runtime_config
from shared.protocols.envelope import (
    Envelope,
    EnvelopeError,
    EnvelopeType,
    ErrorCode,
    MessageIdCache,
    SequenceWindow,
    build_ack,
    make_envelope,
    rfc3339,
    utc_now,
)


def test_envelope_roundtrip_and_protocol_version() -> None:
    envelope = make_envelope(
        EnvelopeType.HEARTBEAT,
        payload={"status": "online"},
        runtime_id="rt-1",
        correlation_id="op-1",
        ttl_seconds=30,
    )
    parsed = Envelope.parse(envelope.wire())
    assert parsed.type is EnvelopeType.HEARTBEAT
    assert parsed.runtime_id == "rt-1"
    assert parsed.correlation_id == "op-1"
    assert parsed.expires_at is not None


def test_unsupported_protocol_version_rejected() -> None:
    wire = json.dumps(
        {"protocol_version": "9.9", "type": "HELLO", "message_id": "m1", "sequence": 1}
    )
    with pytest.raises(EnvelopeError) as exc:
        Envelope.parse(wire)
    assert exc.value.code == ErrorCode.UNSUPPORTED_PROTOCOL.value


def test_bad_json_and_unknown_field_rejected() -> None:
    with pytest.raises(EnvelopeError):
        Envelope.parse("{not json")
    with pytest.raises(EnvelopeError):
        Envelope.parse({"type": "HELLO", "message_id": "m", "unexpected": 1})


def test_ttl_expiry_rejected() -> None:
    envelope = make_envelope(EnvelopeType.CONFIG_DESIRED, ttl_seconds=60)
    expired = envelope.model_copy(
        update={"expires_at": rfc3339(utc_now() - timedelta(seconds=1))}
    )
    with pytest.raises(EnvelopeError) as exc:
        Envelope.parse(expired.wire())
    assert exc.value.code == ErrorCode.EXPIRED.value


def test_require_ttl_for_commands() -> None:
    envelope = make_envelope(EnvelopeType.NODE_OPERATION, ttl_seconds=None)
    with pytest.raises(EnvelopeError) as exc:
        Envelope.parse(envelope.wire(), require_ttl=True)
    assert exc.value.code == ErrorCode.BAD_ENVELOPE.value


def test_sequence_window_rejects_replay_and_old_sequence() -> None:
    window = SequenceWindow(window=4)
    assert window.check(1) == (True, None)
    assert window.check(2) == (True, None)
    assert window.check(2) == (False, ErrorCode.SEQUENCE_REPLAY)
    assert window.check(10) == (True, None)
    # 窗口下界 = 10 - 4 + 1 = 7，2 已过期
    assert window.check(2) == (False, ErrorCode.SEQUENCE_REPLAY)
    assert window.check(8) == (True, None)


def test_message_id_cache_is_bounded() -> None:
    cache = MessageIdCache(capacity=3)
    for index in range(5):
        cache.remember(f"m{index}", f"r{index}")
    assert len(cache) == 3
    assert cache.get("m0") is None
    assert cache.get("m4") == "r4"


def test_ack_carries_acked_message_id_and_error_code() -> None:
    ack = build_ack(acked_message_id="cmd-1", ok=False, error_code=ErrorCode.EXPIRED,
                    message="过期")
    assert ack.type is EnvelopeType.NACK
    assert ack.payload["acked_message_id"] == "cmd-1"
    assert ack.payload["error_code"] == "EXPIRED"


# --- 三级继承 ---


def _layer(scope: str, body: dict, scope_id: str = "", version_id: str | None = None):
    return config_merge.ConfigLayer(
        scope_type=scope, scope_id=scope_id, body=body, version_id=version_id, version_no=1
    )


def test_three_level_inheritance_order_and_merge() -> None:
    company = _layer("global", {"schema_version": "1.0", "runner": {"mode": "fast_tool",
                                                                    "max_model_calls": 2,
                                                                    "max_tool_rounds": 1},
                                "provider": {"base_url": "http://mock-llm:8090/v1",
                                             "model": "mock-small"}})
    group = _layer("runtime_group", {"runner": {"max_tool_rounds": 2}}, scope_id="g1")
    runtime = _layer("runtime", {"runner": {"max_model_calls": 3}}, scope_id="r1")
    effective = config_merge.resolve_effective_config([runtime, company, group])
    assert effective["runner"]["mode"] == "fast_tool"
    assert effective["runner"]["max_model_calls"] == 3
    assert effective["runner"]["max_tool_rounds"] == 2
    assert effective["provider"]["model"] == "mock-small"


def test_merge_does_not_mutate_inputs() -> None:
    base = {"runner": {"max_model_calls": 2}}
    override = {"runner": {"max_model_calls": 3}}
    merged = config_merge.deep_merge(base, override)
    assert base == {"runner": {"max_model_calls": 2}}
    assert merged == {"runner": {"max_model_calls": 3}}


def test_change_classification_levels() -> None:
    base = default_runtime_config()
    hot = json.loads(json.dumps(base))
    hot["runner"]["max_model_calls"] = 3
    assert config_merge.classify_config_change(base, hot).change_class == (
        config_merge.CHANGE_HOT_RELOAD
    )

    provider = json.loads(json.dumps(base))
    provider["provider"]["base_url"] = "http://other:9090/v1"
    classification = config_merge.classify_config_change(base, provider)
    assert classification.change_class == config_merge.CHANGE_COMPONENT_RESTART
    assert "provider.base_url" in classification.changed_paths

    schema = json.loads(json.dumps(base))
    schema["schema_version"] = "2.0"
    assert config_merge.classify_config_change(base, schema).change_class == (
        config_merge.CHANGE_CONTAINER_RECREATE
    )


def test_first_config_is_container_recreate() -> None:
    result = config_merge.classify_config_change(None, default_runtime_config())
    assert result.change_class == config_merge.CHANGE_CONTAINER_RECREATE


def test_sha_is_stable_across_key_order() -> None:
    first = {"a": 1, "b": {"c": 2}}
    second = {"b": {"c": 2}, "a": 1}
    assert config_merge.body_sha256(first) == config_merge.body_sha256(second)
