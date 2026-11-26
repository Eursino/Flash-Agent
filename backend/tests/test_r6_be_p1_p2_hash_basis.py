"""R6-BE 证伪用例：灰度健康观察 / DryRun 的哈希口径统一（R6-P1-1 + R6-P2-2）。

**缺陷（R6 终验报告 §5.1/§5.2，同根）**

- 设备上报与 ``config:reconcile`` 用的是 **manifest 哈希**（版本 body + 组织级
  ``channels`` 段 + 整体生效的 ``profile`` 段）；
- 灰度试点健康观察 ``canary_service._health_observation`` 却拿
  ``config_service.config_for_version()`` 的 **纯配置层**解析结果取 ``body_sha256``
  （不含 channels / profile），于是「已挂通道的 Runtime 上灰度必然 sha_mismatch →
  PILOT_UNHEALTHY 停车」；
- DryRun ``config_service.classify_preview`` 的 ``current`` 取 ``effective_config()``
  （含 channels），``target`` 只解析配置层（不含），于是「再应用已应用版本」在带通道
  机器上恒报 ``component_restart`` + ``changed_paths=["channels"]`` 伪差异。

本文件断言的是**副作用级结论**（不是函数内部字段）：

1. 带通道 Runtime 上，试点应用后推进灰度 → 健康通过并扩大（不是 PILOT_UNHEALTHY）；
2. 同一台机器上「再应用已应用版本」的 DryRun → ``hot_reload`` + ``changed_paths=[]``；
3. 无通道 Runtime 的既有行为不回归（对照组）。
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from console.control import handlers
from console.db.base import begin_immediate
from console.db.models import Runtime
from console.services import config_service
from shared.protocols.config_schema import default_runtime_config
from shared.protocols.envelope import Envelope, EnvelopeType


@pytest.fixture()
def app(settings):
    from console.main import create_app

    settings.control_enabled = False
    return create_app(settings)


@pytest.fixture()
def client(seeded):
    with TestClient(seeded, base_url="http://testserver") as test_client:
        yield test_client


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def make_runtime(app, name: str, *, status: str = "online") -> str:
    runtime_id = str(uuid.uuid4())
    with app.state.session_factory() as db:
        begin_immediate(db)
        db.add(Runtime(
            id=runtime_id, node_id=None, name=name, status=status,
            runtime_version="0.1.0", protocol_version="1.0",
            capabilities_json='["fast_runner", "wecom_ws"]',
            created_at=_now(), updated_at=_now(),
        ))
        db.commit()
    return runtime_id


def bind_channel(client, headers, runtime_id: str, name: str) -> dict:
    """给 Runtime 挂一个组织级通道（web 通道不需要 SecretRef）。"""
    response = client.post("/api/v1/channels", json={
        "name": name, "channel_type": "web", "settings": {}, "runtime_id": runtime_id,
    }, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()["data"]


def make_template(client, headers, name: str) -> tuple[str, dict]:
    body = default_runtime_config()
    response = client.post("/api/v1/config-templates", json={
        "name": name, "scope_type": "global", "scope_id": "", "body": body,
    }, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()["data"]["id"], body


def publish(client, headers, template_id: str, body: dict, *, summary: str) -> str:
    created = client.post("/api/v1/config-versions", json={
        "template_id": template_id, "body": body, "change_summary": summary,
    }, headers=headers)
    assert created.status_code == 201, created.text
    version_id = created.json()["data"]["id"]
    validated = client.post(f"/api/v1/config-versions/{version_id}/validate", headers=headers)
    assert validated.status_code == 200, validated.text
    assert validated.json()["data"]["valid"] is True, validated.text
    published = client.post(f"/api/v1/config-versions/{version_id}/publish", headers=headers)
    assert published.status_code == 200, published.text
    return version_id


def report_applied(app, runtime_id: str, version_id: str) -> None:
    """Runtime 上报 CONFIG_APPLIED —— 与 WSS 处理函数同一路径。

    上报的 ``sha256`` 取**生效配置**（含 channels 段）的哈希：这正是真实设备上报的
    manifest 口径（R6 现场 33c825d6… 与 ``desired_manifest.sha256`` 完全相同）。
    """
    with app.state.session_factory() as db:
        effective = config_service.effective_config(db, runtime_id)
        sha = config_service.body_sha256(effective)
        handlers._handle_config_applied(
            db,
            device_type="runtime",
            device_id=runtime_id,
            envelope=Envelope(
                type=EnvelopeType.CONFIG_APPLIED,
                payload={"version_id": version_id, "sha256": sha},
            ),
            settings=app.state.settings,
        )
        db.commit()


def make_group(client, headers, name: str, runtime_ids: list[str]) -> str:
    group = client.post("/api/v1/runtime-groups", json={"name": name},
                        headers=headers).json()["data"]
    added = client.post(f"/api/v1/runtime-groups/{group['id']}/members",
                        json={"runtime_ids": runtime_ids}, headers=headers)
    assert added.status_code == 200, added.text
    return group["id"]


# ---------------------------------------------------------------------------
# 1) R6-P1-1：已挂通道的 Runtime 上，灰度试点健康观察必须通过并继续扩大
# ---------------------------------------------------------------------------
def test_canary_pilot_healthy_on_channel_bound_runtime(client, admin_headers):
    app = client.app
    pilot = make_runtime(app, "r6-p1-pilot")
    peer = make_runtime(app, "r6-p1-peer")
    bind_channel(client, admin_headers, pilot, "r6-p1-channel")
    group_id = make_group(client, admin_headers, "r6-p1-group", [pilot, peer])
    template_id, body = make_template(client, admin_headers, "r6-p1-tpl")

    v1 = publish(client, admin_headers, template_id, body, summary="r6-p1-v1")
    for runtime_id in (pilot, peer):
        report_applied(app, runtime_id, v1)

    v2_body = {**body, "runner": {**body["runner"], "max_visible_tools": 8}}
    v2 = publish(client, admin_headers, template_id, v2_body, summary="r6-p1-v2")

    created = client.post(
        f"/api/v1/runtime-groups/{group_id}/canary",
        json={"config_version_id": v2, "pilot_runtime_id": pilot, "batch_size": 1},
        headers={**admin_headers, "Idempotency-Key": "r6-p1-create"},
    )
    assert created.status_code == 201, created.text
    canary_id = created.json()["data"]["id"]

    report_applied(app, pilot, v2)
    advanced = client.post(f"/api/v1/canary/{canary_id}/advance",
                           headers={**admin_headers, "Idempotency-Key": "r6-p1-a1"})
    assert advanced.status_code == 200, advanced.text
    data = advanced.json()["data"]
    assert data["status"] == "expanding", data
    assert data["stop_reason"] is None, data.get("stop_reason")
    # 试点记录已判 applied，健康检查的 effective_config_sha256 必须 ok
    pilot_entry = data["results"][pilot]
    assert pilot_entry["status"] == "applied", pilot_entry
    checks = {check["check"]: check for check in pilot_entry["health"]["checks"]}
    assert checks["effective_config_sha256"]["ok"] is True, checks["effective_config_sha256"]
    assert checks["effective_config_sha256"]["reason"] is None
    # 期望值 == 设备上报值 == desired_manifest 口径（不是纯配置层的 sha）
    with app.state.session_factory() as db:
        manifest = config_service.desired_manifest(db, pilot)
    assert manifest is not None
    assert checks["effective_config_sha256"]["expected"] == manifest["sha256"]
    assert checks["effective_config_sha256"]["value"] == manifest["sha256"]


def test_canary_pilot_healthy_on_channelless_runtime(client, admin_headers):
    """对照组：无通道 Runtime 的既有行为不回归。"""
    app = client.app
    pilot = make_runtime(app, "r6-p1-plain-pilot")
    group_id = make_group(client, admin_headers, "r6-p1-plain-group", [pilot])
    template_id, body = make_template(client, admin_headers, "r6-p1-plain-tpl")
    v1 = publish(client, admin_headers, template_id, body, summary="plain-v1")
    report_applied(app, pilot, v1)
    v2 = publish(
        client, admin_headers, template_id,
        {**body, "runner": {**body["runner"], "max_visible_tools": 8}}, summary="plain-v2",
    )
    created = client.post(
        f"/api/v1/runtime-groups/{group_id}/canary",
        json={"config_version_id": v2, "pilot_runtime_id": pilot, "batch_size": 1},
        headers={**admin_headers, "Idempotency-Key": "r6-p1-plain-create"},
    )
    assert created.status_code == 201, created.text
    canary_id = created.json()["data"]["id"]
    report_applied(app, pilot, v2)
    done = client.post(f"/api/v1/canary/{canary_id}/advance",
                       headers={**admin_headers, "Idempotency-Key": "r6-p1-plain-a1"})
    assert done.status_code == 200, done.text
    assert done.json()["data"]["status"] == "succeeded", done.json()["data"]


# ---------------------------------------------------------------------------
# 2) R6-P2-2：带通道机器「再应用已应用版本」的 DryRun 必须是无变化
# ---------------------------------------------------------------------------
def _dry_run(client, headers, runtime_id: str, version_id: str, key: str) -> dict:
    response = client.post(
        f"/api/v1/runtimes/{runtime_id}/config:apply",
        json={"config_version_id": version_id, "dry_run": True},
        headers={**headers, "Idempotency-Key": key},
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]


def test_dry_run_reapply_applied_version_on_channel_runtime_is_noop(client, admin_headers):
    app = client.app
    runtime_id = make_runtime(app, "r6-p2-dryrun")
    bind_channel(client, admin_headers, runtime_id, "r6-p2-channel")
    template_id, body = make_template(client, admin_headers, "r6-p2-tpl")
    v1 = publish(client, admin_headers, template_id, body, summary="r6-p2-v1")
    report_applied(app, runtime_id, v1)

    preview = _dry_run(client, admin_headers, runtime_id, v1, "r6-p2-dryrun-key")
    dry = preview["dry_run"]
    assert dry["change_class"] == "hot_reload", dry
    assert dry["changed_paths"] == [], dry
    assert dry["reasons"] == ["配置无变化"], dry

    # 两侧哈希同口径：再应用已应用版本时 current == target
    assert dry["current_sha256"] == dry["target_sha256"], dry
    # 且与设备/核对口径一致（desired_manifest.sha256 = 生效配置哈希）
    with app.state.session_factory() as db:
        manifest = config_service.desired_manifest(db, runtime_id)
    assert dry["target_sha256"] == manifest["sha256"]


def test_dry_run_reports_real_changes_not_channels(client, admin_headers):
    """真实差异仍要报出来：改 ``runner.max_visible_tools`` → 只报该路径，不掺 channels。"""
    app = client.app
    runtime_id = make_runtime(app, "r6-p2-real")
    bind_channel(client, admin_headers, runtime_id, "r6-p2-real-channel")
    template_id, body = make_template(client, admin_headers, "r6-p2-real-tpl")
    v1 = publish(client, admin_headers, template_id, body, summary="r6-p2-real-v1")
    report_applied(app, runtime_id, v1)
    v2 = publish(
        client, admin_headers, template_id,
        {**body, "runner": {**body["runner"], "max_visible_tools": 8}},
        summary="r6-p2-real-v2",
    )

    dry = _dry_run(client, admin_headers, runtime_id, v2, "r6-p2-real-key")["dry_run"]
    assert dry["change_class"] == "hot_reload", dry
    assert dry["changed_paths"] == ["runner.max_visible_tools"], dry
    assert "channels" not in {path.split(".")[0] for path in dry["changed_paths"]}
