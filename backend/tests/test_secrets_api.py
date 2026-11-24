"""B-07 SecretRef：AES-GCM、外部主密钥、脱敏、轮换、绑定、rekey、审计。"""

from __future__ import annotations

import pytest

from console.security import secretbox
from tests.confirm_helpers import confirmed

MASTER_KEY = "unit-test-master-key-with-32-characters!!"
NEXT_KEY = "rotated-master-key-with-32-characters-!!"


@pytest.fixture()
def master_key(monkeypatch):
    monkeypatch.setenv("FA_MASTER_KEY", MASTER_KEY)
    monkeypatch.delenv("FA_MASTER_KEY_PREVIOUS", raising=False)
    monkeypatch.delenv("FA_MASTER_KEY_VERSION", raising=False)
    secretbox.reset_key_cache()
    yield
    secretbox.reset_key_cache()


def _create(client, headers, name="provider.key", value="sk-test-1234567890"):
    response = client.post("/api/v1/secrets", json={"name": name, "value": value},
                           headers=headers)
    assert response.status_code == 201, response.text
    return response.json()["data"]


def test_secret_is_masked_in_list(client, admin_headers, master_key):
    created = _create(client, admin_headers)
    assert created["algorithm"] == "AES-256-GCM"
    assert created["key_version"] == 1
    assert "sk-test-1234567890" not in str(created)

    listing = client.get("/api/v1/secrets", headers=admin_headers)
    assert listing.status_code == 200
    text = listing.text
    assert "sk-test-1234567890" not in text
    assert listing.json()["items"][0]["fingerprint"]


def test_reveal_requires_admin_and_is_audited(client, admin_headers, master_key):
    created = _create(client, admin_headers)
    reveal = client.post(f"/api/v1/secrets/{created['id']}:reveal", headers=admin_headers)
    assert reveal.status_code == 200, reveal.text
    assert reveal.json()["data"]["value"] == "sk-test-1234567890"

    audit = client.get("/api/v1/audit-events?action=secret.reveal", headers=admin_headers)
    assert audit.status_code == 200
    assert any("sk-test-1234567890" not in str(e) for e in audit.json()["items"])
    # 审计详情不含明文
    assert "sk-test-1234567890" not in audit.text


def test_secret_ciphertext_not_plaintext(client, admin_headers, master_key):
    created = _create(client, admin_headers, value="super-secret-value")
    from console.db.models import Secret

    db = client.app.state.session_factory()
    try:
        row = db.get(Secret, created["id"])
        assert b"super-secret-value" not in row.encrypted_value
        assert len(row.nonce) == 12
    finally:
        db.close()


def test_rotate_and_rekey_with_previous_key(client, admin_headers, monkeypatch):
    monkeypatch.setenv("FA_MASTER_KEY", MASTER_KEY)
    monkeypatch.delenv("FA_MASTER_KEY_PREVIOUS", raising=False)
    monkeypatch.delenv("FA_MASTER_KEY_VERSION", raising=False)
    secretbox.reset_key_cache()

    created = _create(client, admin_headers, value="first-value-123")

    # 主密钥轮换：新密钥 + 旧密钥保留，旧密文仍可解密
    monkeypatch.setenv("FA_MASTER_KEY_VERSION", "2")
    monkeypatch.setenv("FA_MASTER_KEY", NEXT_KEY)
    monkeypatch.setenv("FA_MASTER_KEY_PREVIOUS", MASTER_KEY)
    monkeypatch.setenv("FA_MASTER_KEY_PREVIOUS_VERSION", "1")
    secretbox.reset_key_cache()
    reveal = client.post(f"/api/v1/secrets/{created['id']}:reveal", headers=admin_headers)
    assert reveal.status_code == 200, reveal.text
    assert reveal.json()["data"]["value"] == "first-value-123"

    rekey_gate = confirmed(client, admin_headers, action="secret.rekey",
                           target_type="secret", target_id="all")
    rekey = client.post("/api/v1/secrets:rekey", headers={**admin_headers, **rekey_gate})
    assert rekey.status_code == 200, rekey.text
    assert rekey.json()["data"]["rekeyed"] == 1

    # 去掉旧密钥后仍可解密（已 rekey 到 v2）
    monkeypatch.delenv("FA_MASTER_KEY_PREVIOUS")
    secretbox.reset_key_cache()
    reveal2 = client.post(f"/api/v1/secrets/{created['id']}:reveal", headers=admin_headers)
    assert reveal2.status_code == 200
    assert reveal2.json()["data"]["key_version"] == 2


def test_secret_rotation_endpoint(client, admin_headers, master_key):
    created = _create(client, admin_headers, value="old-value-123")
    # SEC-007：轮换属高风险，需二次确认凭据（绑定要写入的新值）
    gate = confirmed(client, admin_headers, action="secret.rotate", target_type="secret",
                     target_id=created["id"], intent={"value": "new-value-456"})
    rotated = client.post(
        f"/api/v1/secrets/{created['id']}/rotate",
        json={"value": "new-value-456"},
        headers={**admin_headers, **gate},
    )
    assert rotated.status_code == 200
    assert rotated.json()["data"]["rotated_at"]
    reveal = client.post(f"/api/v1/secrets/{created['id']}:reveal", headers=admin_headers)
    assert reveal.json()["data"]["value"] == "new-value-456"


def test_bound_secret_cannot_be_deleted(client, admin_headers, master_key):
    created = _create(client, admin_headers)
    binding = client.post(
        "/api/v1/secret-bindings",
        json={"secret_id": created["id"], "resource_type": "provider",
              "resource_id": "preset-1", "purpose": "api_key"},
        headers=admin_headers,
    )
    assert binding.status_code == 201, binding.text

    # 有凭据但仍被引用 → 409 SECRET_IN_USE（闸门不是删除守卫的替代品）
    gate = confirmed(client, admin_headers, action="secret.delete", target_type="secret",
                     target_id=created["id"])
    denied = client.delete(f"/api/v1/secrets/{created['id']}",
                           headers={**admin_headers, **gate})
    assert denied.status_code == 409
    assert denied.json()["error"]["code"] == "SECRET_IN_USE"

    assert client.delete(
        f"/api/v1/secret-bindings/{binding.json()['data']['id']}", headers=admin_headers
    ).status_code == 204
    gate2 = confirmed(client, admin_headers, action="secret.delete", target_type="secret",
                      target_id=created["id"])
    assert client.delete(
        f"/api/v1/secrets/{created['id']}", headers={**admin_headers, **gate2}
    ).status_code == 204


def test_missing_master_key_fails_closed(client, admin_headers, monkeypatch):
    monkeypatch.delenv("FA_MASTER_KEY", raising=False)
    secretbox.reset_key_cache()
    response = client.post(
        "/api/v1/secrets", json={"name": "no-key", "value": "some-value-123"},
        headers=admin_headers,
    )
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "SECRET_BACKEND_UNAVAILABLE"
