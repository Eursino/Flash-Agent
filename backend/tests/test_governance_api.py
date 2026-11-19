"""B-07 / CFG-009 / CFG-010 / RT-008：指标保留、审计导出、Drift、Readiness、注销撤销凭证。"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

from console.db.models import DeviceCredential, MetricSample, Runtime
from console.services import config_service
from console.services.audit_service import record_audit
from shared.protocols.config_schema import default_runtime_config


def now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def make_runtime(app, name: str, *, capabilities: list[str] | None = None,
                 protocol: str = "1.0") -> str:
    runtime_id = str(uuid.uuid4())
    with app.state.session_factory() as db:
        db.add(Runtime(
            id=runtime_id, node_id=None, name=name, status="online",
            runtime_version="0.1.0", protocol_version=protocol,
            capabilities_json=json.dumps(capabilities or ["fast_runner"]),
            created_at=now(), updated_at=now(),
        ))
        db.commit()
    return runtime_id


def publish_version(app, name: str = "gov-v1") -> str:
    body = default_runtime_config()
    with app.state.session_factory() as db:
        template = config_service.create_template(
            db, name=name, scope_type="global", scope_id="", body=body, created_by=None
        )
        version = config_service.create_version(
            db, template_id=template.id, body=body, change_summary="test", created_by=None
        )
        config_service.validate_version(db, version.id)
        config_service.publish_version(db, version_id=version.id, publisher_id="system")
        db.commit()
        return version.id


# ---------------------------------------------------------------------------
# 指标保留
# ---------------------------------------------------------------------------
def test_metrics_purge_retention(client, admin_headers):
    app = client.app
    runtime_id = make_runtime(app, "metrics-rt")
    old_bucket = (datetime.now(timezone.utc) - timedelta(days=45)).isoformat().replace("+00:00", "Z")
    fresh_bucket = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat().replace("+00:00", "Z")
    with app.state.session_factory() as db:
        for bucket in (old_bucket, fresh_bucket):
            db.add(MetricSample(
                runtime_id=runtime_id, bucket_start=bucket, sample_count=1,
                success_count=1, error_count=0, created_at=now(),
            ))
        db.commit()

    stats = client.get("/api/v1/maintenance/metrics", headers=admin_headers)
    assert stats.status_code == 200
    assert stats.json()["data"]["samples"] == 2

    purged = client.post("/api/v1/maintenance/metrics:purge",
                         json={"retention_days": 30}, headers=admin_headers)
    assert purged.status_code == 200, purged.text
    assert purged.json()["data"]["deleted"] == 1

    listing = client.get(f"/api/v1/runtimes/{runtime_id}/metrics", headers=admin_headers)
    assert listing.json()["total"] == 1
    assert listing.json()["items"][0]["bucket_start"] == fresh_bucket


# ---------------------------------------------------------------------------
# 审计导出（脱敏 + 哈希链）
# ---------------------------------------------------------------------------
def test_audit_export_is_masked_and_chained(client, admin_headers):
    app = client.app
    with app.state.session_factory() as db:
        for index in range(3):
            record_audit(
                db, action=f"export.test.{index}", target_type="demo", target_id=str(index),
                outcome="success", actor_id=None,
                detail={"api_key": "sk-plaintext-should-not-leak",
                        "nested": {"password": "p@ss", "note": "ok"}},
            )
        db.commit()

    response = client.get("/api/v1/audit-events/export?action=export.test.0",
                          headers=admin_headers)
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["masked"] is True
    assert "sk-plaintext-should-not-leak" not in response.text
    assert "p@ss" not in response.text
    item = data["items"][0]
    assert item["detail"]["api_key"] == "***REDACTED***"
    assert item["detail"]["nested"]["password"] == "***REDACTED***"
    assert item["detail"]["nested"]["note"] == "ok"
    assert len(item["chain_hash"]) == 64

    csv_response = client.get("/api/v1/audit-events/export?format=csv", headers=admin_headers)
    assert csv_response.status_code == 200
    assert csv_response.headers["content-type"].startswith("text/csv")
    assert "sk-plaintext-should-not-leak" not in csv_response.text


def test_audit_has_no_delete_route(client, admin_headers):
    response = client.delete("/api/v1/audit-events", headers=admin_headers)
    assert response.status_code in {404, 405}


# ---------------------------------------------------------------------------
# Drift 检测与校正
# ---------------------------------------------------------------------------
def test_drift_detection_and_correction(client, admin_headers):
    app = client.app
    runtime_id = make_runtime(app, "drift-rt")
    version_id = publish_version(app, name="drift-v1")
    with app.state.session_factory() as db:
        config_service.set_desired(db, runtime_id, version_id)
        db.commit()

    drift = client.get("/api/v1/config-drift", headers=admin_headers)
    assert drift.status_code == 200
    entry = next(i for i in drift.json()["data"]["items"] if i["runtime_id"] == runtime_id)
    assert entry["has_drift"] is True
    assert "desired_not_applied" in entry["reasons"]

    # 人工校正：确认以实际 applied 为准（先模拟设备应用）
    with app.state.session_factory() as db:
        runtime = db.get(Runtime, runtime_id)
        runtime.applied_version_id = version_id
        runtime.last_good_version_id = version_id
        db.add(runtime)
        db.commit()
    corrected = client.post(
        f"/api/v1/runtimes/{runtime_id}/config:correct",
        json={"action": "accept_applied"}, headers=admin_headers,
    )
    assert corrected.status_code == 200, corrected.text
    assert corrected.json()["data"]["after"]["has_drift"] is False

    # reapply：desired 重新置 pending
    with app.state.session_factory() as db:
        config_service.set_desired(db, runtime_id, version_id)
        runtime = db.get(Runtime, runtime_id)
        runtime.applied_version_id = None
        db.add(runtime)
        db.commit()
    reapplied = client.post(
        f"/api/v1/runtimes/{runtime_id}/config:correct",
        json={"action": "reapply"}, headers=admin_headers,
    )
    assert reapplied.status_code == 200
    assert reapplied.json()["data"]["after"]["reconcile_status"] == "pending"


# ---------------------------------------------------------------------------
# Upgrade Readiness (RT-008)
# ---------------------------------------------------------------------------
def test_readiness_blocks_missing_capability_and_old_protocol(client, admin_headers):
    app = client.app
    client.post("/api/v1/mcp-servers", json={
        "name": "ready-mcp", "transport": "http", "endpoint": "http://mock-mcp:8091",
    }, headers=admin_headers)
    runtime_id = make_runtime(app, "readiness-rt", capabilities=["fast_runner"])
    report = client.get(f"/api/v1/runtimes/{runtime_id}/upgrade-readiness",
                        headers=admin_headers)
    assert report.status_code == 200
    data = report.json()["data"]
    assert data["ready"] is False
    assert any(b["code"] == "CAPABILITY_MCP_MISSING" for b in data["blockers"])

    capable = make_runtime(app, "readiness-rt2",
                           capabilities=["fast_runner", "mcp", "wecom_ws"])
    ok = client.get(f"/api/v1/runtimes/{capable}/upgrade-readiness", headers=admin_headers)
    assert ok.json()["data"]["ready"] is True

    old = make_runtime(app, "old-protocol", capabilities=["fast_runner", "mcp"],
                       protocol="0.9")
    old_report = client.get(f"/api/v1/runtimes/{old}/upgrade-readiness",
                            headers=admin_headers).json()["data"]
    assert old_report["ready"] is False
    assert any(b["code"] == "PROTOCOL_TOO_OLD" for b in old_report["blockers"])


# ---------------------------------------------------------------------------
# CM-007 注销撤销凭证
# ---------------------------------------------------------------------------
def test_revoke_runtime_revokes_credentials_and_blocks_reenrollment(client, admin_headers):
    app = client.app
    runtime_id = make_runtime(app, "revoke-rt")
    with app.state.session_factory() as db:
        db.add(DeviceCredential(
            id=str(uuid.uuid4()), device_type="runtime", device_id=runtime_id,
            credential_hash="h" * 64, status="active", issued_at=now(),
            expires_at=(datetime.now(timezone.utc) + timedelta(days=1)).isoformat().replace(
                "+00:00", "Z"),
        ))
        db.commit()

    issued = client.post(f"/api/v1/runtimes/{runtime_id}/enrollment?ttl_seconds=600",
                         headers=admin_headers)
    assert issued.status_code == 201
    token_id = issued.json()["data"]["token_id"]

    revoked = client.delete(f"/api/v1/runtimes/{runtime_id}", headers=admin_headers)
    assert revoked.status_code == 200
    assert revoked.json()["data"]["status"] == "revoked"

    with app.state.session_factory() as db:
        from console.db.models import EnrollmentToken

        credential = db.query(DeviceCredential).filter_by(device_id=runtime_id).one()
        assert credential.status == "revoked"
        assert credential.revoked_at
        token = db.get(EnrollmentToken, token_id)
        assert token.revoked_at

    again = client.post(f"/api/v1/runtimes/{runtime_id}/enrollment?ttl_seconds=600",
                        headers=admin_headers)
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "RUNTIME_REVOKED"


# ---------------------------------------------------------------------------
# CFG-009 导出脱敏 / 导入
# ---------------------------------------------------------------------------
def test_config_export_masks_secrets_and_import_roundtrip(client, admin_headers, monkeypatch):
    from console.security import secretbox

    monkeypatch.setenv("FA_MASTER_KEY", "unit-test-master-key-with-32-characters!!")
    secretbox.reset_key_cache()
    secret = client.post("/api/v1/secrets", json={
        "name": "export.key", "value": "sk-export-plaintext-12345",
    }, headers=admin_headers).json()["data"]
    preset = client.post("/api/v1/provider-presets", json={
        "name": "export-provider", "base_url": "http://llama.local/v1", "model_id": "m",
        "options": {"vendor": "llama_cpp"}, "secret_ref_id": secret["id"],
    }, headers=admin_headers)
    assert preset.status_code == 201, preset.text

    exported = client.get("/api/v1/config-export", headers=admin_headers)
    assert exported.status_code == 200, exported.text
    text = exported.text
    assert "sk-export-plaintext-12345" not in text
    bundle = exported.json()["data"]
    entry = next(p for p in bundle["provider_presets"] if p["name"] == "export-provider")
    assert entry["secret_ref"] == "export.key"
    assert "secret_ref_id" not in entry
    assert bundle["secrets"][0]["name"] == "export.key"

    # 去掉 provider 后导入，同名 provider 已存在 → 跳过；其余仍可导入
    other = dict(bundle)
    other["provider_presets"] = []
    other["profiles"] = [{
        "name": "导入助手", "slug": "imported-bot", "description": "",
        "artifacts": [{"kind": "SOUL", "path": "SOUL.md", "body": "# imported"}],
    }]
    imported = client.post("/api/v1/config-import", json={"bundle": other},
                           headers=admin_headers)
    assert imported.status_code == 200, imported.text
    assert "imported-bot" in imported.json()["data"]["created"]["profiles"]
    profiles = client.get("/api/v1/profiles", headers=admin_headers)
    assert any(p["slug"] == "imported-bot" for p in profiles.json()["items"])

    # 含明文密钥的导入包必须拒绝
    bad = dict(other)
    bad["provider_presets"] = [{
        "name": "bad-provider", "base_url": "http://x/v1", "model_id": "m",
        "api_key": "sk-should-not-be-here",
    }]
    rejected = client.post("/api/v1/config-import", json={"bundle": bad},
                           headers=admin_headers)
    assert rejected.status_code == 400
    assert rejected.json()["error"]["code"] == "IMPORT_CONTAINS_PLAINTEXT_SECRET"
