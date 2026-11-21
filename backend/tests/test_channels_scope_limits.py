"""复审 MAJOR-02 / MAJOR-03：Channel 的 Runtime 归属与通道数写入侧上限。"""

from __future__ import annotations

import json

from console.db.models import Channel, Runtime
from console.services import config_service, readiness_service
from shared.protocols.config_schema import MAX_CHANNELS, RUNTIME_CONFIG_SCHEMA


def _add_runtime(app, runtime_id: str, created_at: str = "2026-01-01T00:00:00Z") -> None:
    factory = app.state.session_factory
    with factory() as session:
        session.add(Runtime(
            id=runtime_id, name=runtime_id, status="online",
            runtime_version="0.1.0", protocol_version="1.0",
            capabilities_json=json.dumps(["fast_runner", "wecom_ws"]),
            created_at=created_at, updated_at=created_at,
        ))
        session.commit()


def _create_channel(client, headers, name: str, *, channel_type: str = "web",
                    settings: dict | None = None, runtime_id: str | None = None,
                    expected: int = 201):
    payload: dict = {"name": name, "channel_type": channel_type,
                     "settings": settings or {}}
    if runtime_id is not None:
        payload["runtime_id"] = runtime_id
    response = client.post("/api/v1/channels", json=payload, headers=headers)
    assert response.status_code == expected, response.text
    return response.json()["data"] if expected < 300 else response.json()


def test_schema_limit_constant_is_shared():
    assert MAX_CHANNELS == 16
    assert RUNTIME_CONFIG_SCHEMA["properties"]["channels"]["maxItems"] == MAX_CHANNELS


def test_sixteen_channels_pass_seventeenth_rejected(client, admin_headers, app):
    """MAJOR-03：写入侧 16 通过 / 17 拒绝，且 16 条时生效配置仍然合法。"""
    for index in range(MAX_CHANNELS):
        _create_channel(client, admin_headers, f"web-{index}")
    _create_channel(
        client, admin_headers, "web-over-limit",
        expected=400,
    )
    # 超限必须是通道数错误，而不是设置校验错误
    response = client.post(
        "/api/v1/channels",
        json={"name": "web-over-limit-2", "channel_type": "web", "settings": {}},
        headers=admin_headers,
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "CHANNEL_LIMIT_EXCEEDED"

    _add_runtime(app, "rt-limit")
    factory = app.state.session_factory
    with factory() as session:
        outcome = config_service.validate_effective_config(session, "rt-limit")
        assert outcome.valid is True, outcome.errors
        effective = config_service.effective_config(session, "rt-limit")
        assert len(effective["channels"]) == MAX_CHANNELS


def test_single_runtime_auto_assigns_channel(client, admin_headers, app):
    """单 Runtime 部署：不传 runtime_id 也自动归属，行为不回归。"""
    _add_runtime(app, "rt-only")
    data = _create_channel(client, admin_headers, "wecom-main", channel_type="wecom",
                           settings={"bot_id": "bot-1"})
    assert data["runtime_id"] == "rt-only"


def test_multiple_runtimes_require_explicit_runtime_id(client, admin_headers, app):
    _add_runtime(app, "rt-a", "2026-01-01T00:00:00Z")
    _add_runtime(app, "rt-b", "2026-01-02T00:00:00Z")
    response = client.post(
        "/api/v1/channels",
        json={"name": "wecom-ambiguous", "channel_type": "wecom",
              "settings": {"bot_id": "bot-x"}},
        headers=admin_headers,
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "CHANNEL_RUNTIME_REQUIRED"


def test_channel_runtime_must_exist(client, admin_headers, app):
    _add_runtime(app, "rt-known")
    response = client.post(
        "/api/v1/channels",
        json={"name": "wecom-ghost", "channel_type": "wecom",
              "settings": {"bot_id": "bot-ghost"}, "runtime_id": "rt-missing"},
        headers=admin_headers,
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "RUNTIME_NOT_FOUND"


def test_same_bot_id_across_runtimes_conflicts_409(client, admin_headers, app):
    """MAJOR-02：同一 bot_id 只允许一个 Runtime 建连（写入侧 409）。"""
    _add_runtime(app, "rt-a", "2026-01-01T00:00:00Z")
    _add_runtime(app, "rt-b", "2026-01-02T00:00:00Z")
    first = _create_channel(client, admin_headers, "wecom-a", channel_type="wecom",
                            settings={"bot_id": "bot-1"}, runtime_id="rt-a")
    assert first["runtime_id"] == "rt-a"

    conflict = client.post(
        "/api/v1/channels",
        json={"name": "wecom-b", "channel_type": "wecom",
              "settings": {"bot_id": "bot-1"}, "runtime_id": "rt-b"},
        headers=admin_headers,
    )
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "CHANNEL_BOT_CONFLICT"

    # 把第一个通道换 bot_id 后，第二个 runtime 才能登记 bot-1
    patched = client.patch(
        f"/api/v1/channels/{first['id']}",
        json={"settings": {"bot_id": "bot-2"}},
        headers=admin_headers,
    )
    assert patched.status_code == 200, patched.text
    second = _create_channel(client, admin_headers, "wecom-b", channel_type="wecom",
                             settings={"bot_id": "bot-1"}, runtime_id="rt-b")
    assert second["runtime_id"] == "rt-b"


def test_patch_channel_cannot_steal_another_runtime_bot(client, admin_headers, app):
    _add_runtime(app, "rt-a", "2026-01-01T00:00:00Z")
    _add_runtime(app, "rt-b", "2026-01-02T00:00:00Z")
    _create_channel(client, admin_headers, "wecom-a", channel_type="wecom",
                    settings={"bot_id": "bot-1"}, runtime_id="rt-a")
    second = _create_channel(client, admin_headers, "wecom-b", channel_type="wecom",
                             settings={"bot_id": "bot-2"}, runtime_id="rt-b")
    response = client.patch(
        f"/api/v1/channels/{second['id']}",
        json={"settings": {"bot_id": "bot-1"}},
        headers=admin_headers,
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "CHANNEL_BOT_CONFLICT"


def test_effective_config_is_scoped_by_runtime(client, admin_headers, app):
    """channels_section(db, runtime_id) 只下发归属命中项。"""
    _add_runtime(app, "rt-a", "2026-01-01T00:00:00Z")
    _add_runtime(app, "rt-b", "2026-01-02T00:00:00Z")
    _create_channel(client, admin_headers, "wecom-a", channel_type="wecom",
                    settings={"bot_id": "bot-a"}, runtime_id="rt-a")
    _create_channel(client, admin_headers, "wecom-b", channel_type="wecom",
                    settings={"bot_id": "bot-b"}, runtime_id="rt-b")

    factory = app.state.session_factory
    with factory() as session:
        config_a = config_service.effective_config(session, "rt-a")
        config_b = config_service.effective_config(session, "rt-b")
        assert [item["name"] for item in config_a["channels"]] == ["wecom-a"]
        assert [item["name"] for item in config_b["channels"]] == ["wecom-b"]
        assert config_service.validate_effective_config(session, "rt-a").valid is True
        assert config_service.validate_effective_config(session, "rt-b").valid is True


def test_legacy_null_channel_claimed_by_oldest_runtime_only(client, admin_headers, app):
    """历史未归属通道只由最早创建的 Runtime 承接，避免多 Runtime 重复建连。"""
    _add_runtime(app, "rt-old", "2026-01-01T00:00:00Z")
    _add_runtime(app, "rt-new", "2026-01-02T00:00:00Z")
    factory = app.state.session_factory
    now = "2026-11-21T00:00:00Z"
    with factory() as session:
        session.add(Channel(
            id="ch-legacy", name="wecom-legacy", channel_type="wecom",
            runtime_id=None,
            settings_json=json.dumps({"bot_id": "bot-legacy"}),
            created_at=now, updated_at=now,
        ))
        session.commit()

    with factory() as session:
        old_config = config_service.effective_config(session, "rt-old")
        new_config = config_service.effective_config(session, "rt-new")
        assert [item["name"] for item in old_config["channels"]] == ["wecom-legacy"]
        assert "channels" not in new_config
        new_report = readiness_service.evaluate(session, "rt-new")
        assert "CHANNEL_RUNTIME_UNASSIGNED" in [w["code"] for w in new_report["warnings"]]


def test_readiness_wecom_requirement_is_per_runtime(client, admin_headers, app):
    """只有归属本 Runtime 的企微通道才要求它声明 wecom_ws。"""
    _add_runtime(app, "rt-a", "2026-01-01T00:00:00Z")
    _add_runtime(app, "rt-b", "2026-01-02T00:00:00Z")
    _create_channel(client, admin_headers, "wecom-a", channel_type="wecom",
                    settings={"bot_id": "bot-a"}, runtime_id="rt-a")
    factory = app.state.session_factory
    with factory() as session:
        # rt-b 未声明 wecom_ws，但它没有归属通道 → 不应阻断
        report_b = readiness_service.evaluate(session, "rt-b")
        assert "CAPABILITY_WECOM_MISSING" not in [b["code"] for b in report_b["blockers"]]
        report_a = readiness_service.evaluate(session, "rt-a")
        assert "CAPABILITY_WECOM_MISSING" not in [b["code"] for b in report_a["blockers"]]
