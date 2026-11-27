"""v1.1.1 D1/D2 缺陷证伪用例（基线红 → 修复绿）。

D1「新注册 Runtime 无法删除、恒显示已注销」
------------------------------------------
根因（取证见 docs/evidence/v111_fix_be/）：``DELETE /api/v1/runtimes/{id}`` 的语义一直是
**软注销**（``status='revoked'`` + 撤销凭证/注册令牌），全系统没有物理删除路径；而
``revoked`` 是终态 —— 预登记（pending）的机器一注销就永远留在列表里显示「已注销」。
修复：新增 ``POST /api/v1/runtimes/{id}:purge``（仅 pending/revoked；有在途任务 409），
连带清理从属行、保留审计；``DELETE`` 保持软注销语义（向后兼容）。

D2「配置模板 validate 报 api_key_ref 密钥引用不存在或无法解密」
--------------------------------------------------------------
根因：Console 密钥管理返回 ``{id, name}``，「从资源插入 Provider 预设」把
``secret_ref_id``（UUID）写进 ``api_key_ref``，而解析只按 ``Secret.name`` 查 → 同一枚
密钥被误报「不存在或无法解密」（实测库内 ``rt-1-scope-r4`` 模板的 ``api_key_ref`` 就是
密钥 id ``a4e76b50-…``）。修复：引用同时接受名称与 id；并把「不存在」
（``SECRET_REF_NOT_FOUND``）与「存在但解密失败」（``SECRET_REF_DECRYPT_FAILED``）
拆成两个 code —— 后者是主密钥/密文问题，错误指引必须不同。
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from console.db.base import begin_immediate
from console.db.models import (
    AuditEvent,
    DeviceCredential,
    EnrollmentToken,
    Operation,
    Runtime,
    RuntimeTag,
    Secret,
)
from console.security import secretbox
from shared.protocols.config_schema import default_runtime_config
from tests.conftest import VIEWER_PASSWORD, auth_headers, login

API = "/api/v1"
#: 测试主密钥（Secret 接口要求 FA_MASTER_KEY 由外部注入；缺失即 503 的 fail-closed 行为
#: 由 test_def016 等用例单独覆盖，本文件只关心 SecretRef 解析口径）。
MASTER_KEY = "unit-test-master-key-with-32-characters!!"


@pytest.fixture(autouse=True)
def _master_key(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("FA_MASTER_KEY", MASTER_KEY)
    monkeypatch.delenv("FA_MASTER_KEY_PREVIOUS", raising=False)
    monkeypatch.delenv("FA_MASTER_KEY_VERSION", raising=False)
    secretbox.reset_key_cache()
    yield
    secretbox.reset_key_cache()


def now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


# ---------------------------------------------------------------------------
# 造数
# ---------------------------------------------------------------------------
def _create_runtime(client: TestClient, headers: dict[str, str], *, name: str) -> dict:
    response = client.post(f"{API}/runtimes", json={"name": name, "node_id": None}, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()["data"]


def _set_status(app, runtime_id: str, status: str) -> None:
    with app.state.session_factory() as db:
        begin_immediate(db)
        runtime = db.get(Runtime, runtime_id)
        runtime.status = status
        db.commit()


def _create_secret(client: TestClient, headers: dict[str, str], *, name: str) -> dict:
    response = client.post(f"{API}/secrets", json={"name": name, "value": "sk-v111-test"}, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()["data"]


def _create_version_with_ref(
    client: TestClient, headers: dict[str, str], *, api_key_ref: str, name: str
) -> dict:
    template = client.post(
        f"{API}/config-templates",
        json={"name": name, "scope_type": "global", "scope_id": "", "body": {"schema_version": "1.0"}},
        headers=headers,
    )
    assert template.status_code == 201, template.text
    body = default_runtime_config()
    body["provider"]["api_key_ref"] = api_key_ref
    version = client.post(
        f"{API}/config-versions",
        json={"template_id": template.json()["data"]["id"], "body": body, "change_summary": "v111-d2"},
        headers=headers,
    )
    assert version.status_code == 201, version.text
    return version.json()["data"]


def _validate(client: TestClient, headers: dict[str, str], version_id: str) -> dict:
    response = client.post(f"{API}/config-versions/{version_id}/validate", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["data"]


# ---------------------------------------------------------------------------
# D2 —— api_key_ref 接受密钥 id / 区分不存在与解密失败
# ---------------------------------------------------------------------------
def test_api_key_ref_accepts_secret_id(client, admin_headers):
    """「从资源插入 Provider 预设」写的是 secret id —— 校验必须通过（D2 主缺陷）。"""
    secret = _create_secret(client, admin_headers, name=f"v111-id-{uuid.uuid4().hex[:8]}")
    version = _create_version_with_ref(
        client, admin_headers, api_key_ref=secret["id"], name=f"v111-tpl-id-{uuid.uuid4().hex[:8]}"
    )
    outcome = _validate(client, admin_headers, version["id"])
    assert outcome["valid"] is True, outcome
    assert outcome["issues"] == [], outcome["issues"]


def test_api_key_ref_accepts_secret_name(client, admin_headers):
    """历史/文档口径（引用填密钥名称）保持可用。"""
    secret = _create_secret(client, admin_headers, name=f"v111-name-{uuid.uuid4().hex[:8]}")
    version = _create_version_with_ref(
        client,
        admin_headers,
        api_key_ref=secret["name"],
        name=f"v111-tpl-name-{uuid.uuid4().hex[:8]}",
    )
    outcome = _validate(client, admin_headers, version["id"])
    assert outcome["valid"] is True, outcome


def test_api_key_ref_missing_reports_not_found(client, admin_headers):
    """不存在的引用 → ``SECRET_REF_NOT_FOUND``，文案只说「不存在」。"""
    missing_ref = str(uuid.uuid4())
    version = _create_version_with_ref(
        client, admin_headers, api_key_ref=missing_ref, name=f"v111-tpl-miss-{uuid.uuid4().hex[:8]}"
    )
    outcome = _validate(client, admin_headers, version["id"])
    assert outcome["valid"] is False
    assert len(outcome["issues"]) == 1, outcome["issues"]
    issue = outcome["issues"][0]
    assert issue["code"] == "SECRET_REF_NOT_FOUND", issue
    assert issue["details"]["ref"] == missing_ref
    assert issue["details"]["reason"] == "not_found"
    assert "不存在" in issue["message"]
    assert "无法解密" not in issue["message"], "「不存在」与「解密失败」必须区分"


def test_api_key_ref_decrypt_failure_reports_separate_code(client, admin_headers, app):
    """密钥在库内但解不开 → ``SECRET_REF_DECRYPT_FAILED``（不是「不存在」）。"""
    secret = _create_secret(client, admin_headers, name=f"v111-broken-{uuid.uuid4().hex[:8]}")
    with app.state.session_factory() as db:
        begin_immediate(db)
        row = db.get(Secret, secret["id"])
        # 模拟「密文与当前 FA_MASTER_KEY/key_version 不一致 / 密文损坏」。
        row.encrypted_value = b"\x00" * 33
        db.commit()
    version = _create_version_with_ref(
        client, admin_headers, api_key_ref=secret["id"], name=f"v111-tpl-broken-{uuid.uuid4().hex[:8]}"
    )
    outcome = _validate(client, admin_headers, version["id"])
    assert outcome["valid"] is False
    codes = [issue["code"] for issue in outcome["issues"]]
    assert codes == ["SECRET_REF_DECRYPT_FAILED"], outcome["issues"]
    issue = outcome["issues"][0]
    assert issue["details"]["reason"] == "decrypt_failed"
    assert "存在但无法解密" in issue["message"]
    assert "FA_MASTER_KEY" in issue["message"]


# ---------------------------------------------------------------------------
# D1 —— 物理删除已注销/待注册 Runtime
# ---------------------------------------------------------------------------
def test_purge_pending_runtime_removes_it_from_list(client, admin_headers, app):
    runtime = _create_runtime(client, admin_headers, name=f"v111-purge-pending-{uuid.uuid4().hex[:8]}")
    response = client.post(f"{API}/runtimes/{runtime['id']}:purge", headers=admin_headers)
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["deleted"] is True
    assert data["status_before"] == "pending"
    assert data["id"] == runtime["id"]

    listed = client.get(
        f"{API}/runtimes", params={"keyword": runtime["id"]}, headers=admin_headers
    ).json()
    assert listed["total"] == 0, listed
    assert client.get(f"{API}/runtimes/{runtime['id']}", headers=admin_headers).status_code == 404
    with app.state.session_factory() as db:
        assert db.get(Runtime, runtime["id"]) is None


def test_purge_revoked_runtime_releases_dependents_and_keeps_audit(client, admin_headers, app):
    runtime = _create_runtime(client, admin_headers, name=f"v111-purge-revoked-{uuid.uuid4().hex[:8]}")
    rid = runtime["id"]
    # 走真实端点上标签 + 注销（软注销），再补一条凭证/注册令牌，验证连带清理。
    tags = client.put(f"{API}/runtimes/{rid}/tags", json={"tags": ["v111"]}, headers=admin_headers)
    assert tags.status_code == 200, tags.text
    revoked = client.delete(f"{API}/runtimes/{rid}", headers=admin_headers)
    assert revoked.status_code == 200, revoked.text
    assert revoked.json()["data"]["status"] == "revoked"

    with app.state.session_factory() as db:
        begin_immediate(db)
        db.add(DeviceCredential(
            id=str(uuid.uuid4()), device_type="runtime", device_id=rid,
            credential_hash=f"hash-{uuid.uuid4().hex}", status="revoked",
            issued_at=now(), expires_at=now(), revoked_at=now(),
        ))
        db.add(EnrollmentToken(
            id=str(uuid.uuid4()), device_type="runtime", target_id=rid,
            token_hash=f"tok-{uuid.uuid4().hex}", expires_at=now(), revoked_at=now(),
            created_at=now(),
        ))
        db.commit()

    response = client.post(f"{API}/runtimes/{rid}:purge", headers=admin_headers)
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["status_before"] == "revoked"
    assert data["released"]["tags"] == 1, data["released"]
    assert data["released"]["credentials"] == 1, data["released"]
    assert data["released"]["enrollment_tokens"] == 1, data["released"]

    with app.state.session_factory() as db:
        assert db.get(Runtime, rid) is None
        assert db.query(RuntimeTag).filter(RuntimeTag.runtime_id == rid).count() == 0
        assert db.query(DeviceCredential).filter(DeviceCredential.device_id == rid).count() == 0
        assert db.query(EnrollmentToken).filter(EnrollmentToken.target_id == rid).count() == 0
        # 审计不删：物理删除留痕，且 before/after 都是显式快照。
        audit = (
            db.query(AuditEvent)
            .filter(AuditEvent.action == "runtime.purge", AuditEvent.target_id == rid)
            .one()
        )
        assert audit.outcome == "success"
        assert audit.before_sha256 and audit.after_sha256


def test_purge_rejects_active_runtime(client, admin_headers, app):
    runtime = _create_runtime(client, admin_headers, name=f"v111-purge-online-{uuid.uuid4().hex[:8]}")
    _set_status(app, runtime["id"], "online")
    response = client.post(f"{API}/runtimes/{runtime['id']}:purge", headers=admin_headers)
    assert response.status_code == 409, response.text
    error = response.json()["error"]
    assert error["code"] == "RUNTIME_NOT_PURGEABLE"
    assert error["details"]["allowed"] == ["pending", "revoked"]
    with app.state.session_factory() as db:
        assert db.get(Runtime, runtime["id"]) is not None, "拒绝时不得留下半删状态"


def test_purge_rejects_in_flight_operation(client, admin_headers, app):
    runtime = _create_runtime(client, admin_headers, name=f"v111-purge-busy-{uuid.uuid4().hex[:8]}")
    with app.state.session_factory() as db:
        begin_immediate(db)
        db.add(Operation(
            id=str(uuid.uuid4()), runtime_id=runtime["id"], node_id=None,
            operation_type="restart", idempotency_key=f"v111-{uuid.uuid4().hex}",
            status="queued", phase="", requested_by=None, request_json="{}",
            created_at=now(),
        ))
        db.commit()
    response = client.post(f"{API}/runtimes/{runtime['id']}:purge", headers=admin_headers)
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "RUNTIME_BUSY"
    with app.state.session_factory() as db:
        assert db.get(Runtime, runtime["id"]) is not None


def test_purge_requires_write_permission(client, admin_headers):
    runtime = _create_runtime(client, admin_headers, name=f"v111-purge-authz-{uuid.uuid4().hex[:8]}")
    viewer = auth_headers(login(client, "viewer", VIEWER_PASSWORD))
    response = client.post(f"{API}/runtimes/{runtime['id']}:purge", headers=viewer)
    assert response.status_code == 403, response.text


def test_delete_keeps_soft_revoke_semantics(client, admin_headers, app):
    """向后兼容：``DELETE /runtimes/{id}`` 仍是软注销（行保留、status=revoked）。"""
    runtime = _create_runtime(client, admin_headers, name=f"v111-soft-revoke-{uuid.uuid4().hex[:8]}")
    response = client.delete(f"{API}/runtimes/{runtime['id']}", headers=admin_headers)
    assert response.status_code == 200, response.text
    with app.state.session_factory() as db:
        row = db.get(Runtime, runtime["id"])
        assert row is not None
        assert row.status == "revoked"
