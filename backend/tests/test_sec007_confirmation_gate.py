"""SEC-007 效果级验收：高风险操作的后端二次确认闸。

审计口径（requirements_coverage_audit.md SEC-007）：高风险 MCP、容器重建、密钥修改
需要二次确认或审批，**拒绝未获授权的操作**。本文件只断言真实行为（库里的值、审计
事件、Operation 行数），不依赖前端对话框：

- 无凭据 → 403 ``CONFIRMATION_REQUIRED``，且**副作用确实没发生**（值没换、密钥还在、
  Operation 没建）；
- 有凭据 → 执行成功，且**副作用确实发生**；
- 凭据绑定具体变更（intent 摘要）→ 确认 A 换不成 B；
- 凭据一次性 → 重放 409；
- 未确认/过期/错 token 全部拒绝；
- 审计里能查到**确认人**；
- 四眼模式（另一位管理员审批）可用。
"""

from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient

from console.security import secretbox
from shared.protocols.roles import RoleCode
from tests.confirm_helpers import confirm, confirmed, issue, use_headers
from tests.conftest import ADMIN_PASSWORD, auth_headers, login

MASTER_KEY = "unit-test-master-key-with-32-characters!!"


@pytest.fixture()
def master_key(monkeypatch):
    monkeypatch.setenv("FA_MASTER_KEY", MASTER_KEY)
    monkeypatch.delenv("FA_MASTER_KEY_PREVIOUS", raising=False)
    monkeypatch.delenv("FA_MASTER_KEY_VERSION", raising=False)
    secretbox.reset_key_cache()
    yield
    secretbox.reset_key_cache()


def _create_secret(client: TestClient, headers, *, name: str, value: str) -> dict:
    response = client.post("/api/v1/secrets", json={"name": name, "value": value},
                           headers=headers)
    assert response.status_code == 201, response.text
    return response.json()["data"]


def _reveal(client: TestClient, headers, secret_id: str) -> dict:
    response = client.post(f"/api/v1/secrets/{secret_id}:reveal", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _audit_items(client: TestClient, headers, action: str) -> list[dict]:
    response = client.get(f"/api/v1/audit-events?action={action}&page_size=100",
                          headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["items"]


def _make_runtime(app, name: str) -> str:
    from console.db.models import Runtime

    runtime_id = str(uuid.uuid4())
    now = "2026-11-24T00:00:00Z"
    with app.state.session_factory() as db:
        db.add(Runtime(
            id=runtime_id, node_id=None, name=name, status="online",
            runtime_version="0.1.0", protocol_version="1.0", capabilities_json="[]",
            created_at=now, updated_at=now,
        ))
        db.commit()
    return runtime_id


# ---------------------------------------------------------------------------
# 密钥：轮换
# ---------------------------------------------------------------------------
def test_secret_rotate_without_confirmation_is_rejected(
    client: TestClient, admin_headers, master_key
) -> None:
    """无凭据直接调 rotate → 403，且密钥值**真的**没变（不是只回了个错误码）。"""
    secret = _create_secret(client, admin_headers, name="sec.rotate.gate",
                            value="original-value-1")
    response = client.post(
        f"/api/v1/secrets/{secret['id']}/rotate",
        json={"value": "attacker-value-2"}, headers=admin_headers,
    )
    assert response.status_code == 403, response.text
    assert response.json()["error"]["code"] == "CONFIRMATION_REQUIRED"
    assert _reveal(client, admin_headers, secret["id"])["value"] == "original-value-1"

    denied = [item for item in _audit_items(client, admin_headers, "confirmation.denied")
              if item["outcome"] == "denied"]
    assert any(item["detail"].get("attempted_action") == "secret.rotate" for item in denied), denied


def test_secret_rotate_with_confirmation_executes_and_is_single_use(
    client: TestClient, admin_headers, master_key
) -> None:
    secret = _create_secret(client, admin_headers, name="sec.rotate.ok",
                            value="original-value-1")
    gate = confirmed(client, admin_headers, action="secret.rotate", target_type="secret",
                     target_id=secret["id"], intent={"value": "rotated-value-2"})

    rotated = client.post(f"/api/v1/secrets/{secret['id']}/rotate",
                          json={"value": "rotated-value-2"},
                          headers={**admin_headers, **gate})
    assert rotated.status_code == 200, rotated.text
    assert _reveal(client, admin_headers, secret["id"])["value"] == "rotated-value-2"

    # 同一凭据不能再用一次（防重放）
    replay = client.post(f"/api/v1/secrets/{secret['id']}/rotate",
                         json={"value": "third-value-3"},
                         headers={**admin_headers, **gate})
    assert replay.status_code == 409, replay.text
    assert replay.json()["error"]["code"] == "CONFIRMATION_ALREADY_USED"
    assert _reveal(client, admin_headers, secret["id"])["value"] == "rotated-value-2"


def test_confirmation_is_bound_to_intent_not_just_target(
    client: TestClient, admin_headers, master_key
) -> None:
    """确认了「换成 A」就拿不到「换成 B」的执行权（防偷换）。"""
    secret = _create_secret(client, admin_headers, name="sec.rotate.bound",
                            value="original-value-1")
    gate = confirmed(client, admin_headers, action="secret.rotate", target_type="secret",
                     target_id=secret["id"], intent={"value": "confirmed-value-2"})

    switched = client.post(f"/api/v1/secrets/{secret['id']}/rotate",
                           json={"value": "unconfirmed-value-3"},
                           headers={**admin_headers, **gate})
    assert switched.status_code == 403, switched.text
    assert switched.json()["error"]["code"] == "CONFIRMATION_INTENT_MISMATCH"
    assert _reveal(client, admin_headers, secret["id"])["value"] == "original-value-1"


def test_unconfirmed_credential_cannot_execute(
    client: TestClient, admin_headers, master_key
) -> None:
    secret = _create_secret(client, admin_headers, name="sec.rotate.pending",
                            value="original-value-1")
    pending = issue(client, admin_headers, action="secret.rotate", target_type="secret",
                    target_id=secret["id"], intent={"value": "new-value-2"})

    response = client.post(f"/api/v1/secrets/{secret['id']}/rotate",
                           json={"value": "new-value-2"},
                           headers={**admin_headers, **use_headers(pending)})
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "CONFIRMATION_NOT_CONFIRMED"
    assert _reveal(client, admin_headers, secret["id"])["value"] == "original-value-1"


def test_wrong_token_and_expired_credential_are_rejected(
    client: TestClient, admin_headers, master_key, app
) -> None:
    secret = _create_secret(client, admin_headers, name="sec.rotate.badtoken",
                            value="original-value-1")

    # 错 token：确认阶段就挡掉
    pending = issue(client, admin_headers, action="secret.rotate", target_type="secret",
                    target_id=secret["id"], intent={"value": "new-value-2"})
    bad = client.post(f"/api/v1/confirmations/{pending['id']}/confirm",
                      json={"token": "not-the-token"}, headers=admin_headers)
    assert bad.status_code == 403
    assert bad.json()["error"]["code"] == "CONFIRMATION_TOKEN_INVALID"

    # 过期：确认通过后把 expires_at 拨到过去，再执行
    gate = confirmed(client, admin_headers, action="secret.rotate", target_type="secret",
                     target_id=secret["id"], intent={"value": "new-value-2"})
    from console.db.models import Confirmation

    with app.state.session_factory() as db:
        row = db.get(Confirmation, gate["X-Confirmation-Id"])
        row.expires_at = "2020-01-01T00:00:00Z"
        db.add(row)
        db.commit()

    expired = client.post(f"/api/v1/secrets/{secret['id']}/rotate",
                          json={"value": "new-value-2"},
                          headers={**admin_headers, **gate})
    assert expired.status_code == 409, expired.text
    assert expired.json()["error"]["code"] == "CONFIRMATION_EXPIRED"
    assert _reveal(client, admin_headers, secret["id"])["value"] == "original-value-1"


# ---------------------------------------------------------------------------
# 密钥：删除 / rekey
# ---------------------------------------------------------------------------
def test_secret_delete_requires_confirmation(
    client: TestClient, admin_headers, master_key
) -> None:
    secret = _create_secret(client, admin_headers, name="sec.delete.gate",
                            value="value-to-delete")

    denied = client.delete(f"/api/v1/secrets/{secret['id']}", headers=admin_headers)
    assert denied.status_code == 403, denied.text
    assert denied.json()["error"]["code"] == "CONFIRMATION_REQUIRED"
    # 密钥仍在（列表里还能看到）
    listed = client.get("/api/v1/secrets", headers=admin_headers).json()["items"]
    assert any(item["id"] == secret["id"] for item in listed)

    gate = confirmed(client, admin_headers, action="secret.delete", target_type="secret",
                     target_id=secret["id"])
    assert client.delete(f"/api/v1/secrets/{secret['id']}",
                         headers={**admin_headers, **gate}).status_code == 204
    gone = client.post(f"/api/v1/secrets/{secret['id']}:reveal", headers=admin_headers)
    assert gone.status_code == 404


def test_rekey_requires_confirmation(
    client: TestClient, admin_headers, master_key, monkeypatch
) -> None:
    """rekey（全库重加密）同样受限：无凭据 403 且密文未变（key_version 仍为 1）。"""
    next_key = "rotated-master-key-with-32-characters-!!"
    secret = _create_secret(client, admin_headers, name="sec.rekey.gate",
                            value="rekey-value-1")

    # 主密钥版本升到 v2，旧密钥保留（此时 rekey 才真正有活干）
    monkeypatch.setenv("FA_MASTER_KEY_VERSION", "2")
    monkeypatch.setenv("FA_MASTER_KEY", next_key)
    monkeypatch.setenv("FA_MASTER_KEY_PREVIOUS", MASTER_KEY)
    monkeypatch.setenv("FA_MASTER_KEY_PREVIOUS_VERSION", "1")
    secretbox.reset_key_cache()

    denied = client.post("/api/v1/secrets:rekey", headers=admin_headers)
    assert denied.status_code == 403, denied.text
    assert denied.json()["error"]["code"] == "CONFIRMATION_REQUIRED"
    assert _reveal(client, admin_headers, secret["id"])["key_version"] == 1

    gate = confirmed(client, admin_headers, action="secret.rekey", target_type="secret",
                     target_id="all")
    rekeyed = client.post("/api/v1/secrets:rekey", headers={**admin_headers, **gate})
    assert rekeyed.status_code == 200, rekeyed.text
    assert rekeyed.json()["data"]["rekeyed"] == 1

    # 去掉旧密钥后仍可解密 → 密文确实按 v2 重加密了（不是只改了个标志位）
    monkeypatch.delenv("FA_MASTER_KEY_PREVIOUS")
    secretbox.reset_key_cache()
    rekeyed_secret = _reveal(client, admin_headers, secret["id"])
    assert rekeyed_secret["value"] == "rekey-value-1"
    assert rekeyed_secret["key_version"] == 2


# ---------------------------------------------------------------------------
# MCP：privileged 变更
# ---------------------------------------------------------------------------
def _mcp_body(name: str, risk_level: str = "privileged") -> dict:
    return {"name": name, "transport": "http", "endpoint": "http://mock-mcp:8091",
            "risk_level": risk_level}


def test_privileged_mcp_create_requires_confirmation(
    client: TestClient, admin_headers
) -> None:
    body = _mcp_body("mcp-high-risk")

    denied = client.post("/api/v1/mcp-servers", json=body, headers=admin_headers)
    assert denied.status_code == 403, denied.text
    assert denied.json()["error"]["code"] == "CONFIRMATION_REQUIRED"
    assert client.get("/api/v1/mcp-servers", headers=admin_headers).json()["total"] == 0

    gate = confirmed(client, admin_headers, action="mcp.server.create",
                     target_type="mcp_server", target_id=body["name"], intent=body)
    created = client.post("/api/v1/mcp-servers", json=body, headers={**admin_headers, **gate})
    assert created.status_code == 201, created.text
    assert created.json()["data"]["risk_level"] == "privileged"


def test_low_risk_mcp_create_needs_no_confirmation(
    client: TestClient, admin_headers
) -> None:
    """闸门只拦高风险：read_only server 不需要凭据（避免把日常操作全部卡死）。"""
    created = client.post("/api/v1/mcp-servers", json=_mcp_body("mcp-low", "read_only"),
                          headers=admin_headers)
    assert created.status_code == 201, created.text


def test_mcp_risk_escalation_requires_confirmation(
    client: TestClient, admin_headers
) -> None:
    created = client.post("/api/v1/mcp-servers", json=_mcp_body("mcp-escalate", "read_only"),
                          headers=admin_headers)
    assert created.status_code == 201, created.text
    server_id = created.json()["data"]["id"]

    denied = client.patch(f"/api/v1/mcp-servers/{server_id}",
                          json={"risk_level": "privileged"}, headers=admin_headers)
    assert denied.status_code == 403, denied.text
    assert denied.json()["error"]["code"] == "CONFIRMATION_REQUIRED"
    assert client.get(f"/api/v1/mcp-servers/{server_id}",
                      headers=admin_headers).json()["data"]["risk_level"] == "read_only"

    changes = {"risk_level": "privileged"}
    gate = confirmed(client, admin_headers, action="mcp.server.update",
                     target_type="mcp_server", target_id=server_id,
                     intent={"server_id": server_id, "changes": changes})
    patched = client.patch(f"/api/v1/mcp-servers/{server_id}", json=changes,
                           headers={**admin_headers, **gate})
    assert patched.status_code == 200, patched.text
    assert patched.json()["data"]["risk_level"] == "privileged"


# ---------------------------------------------------------------------------
# 容器重建
# ---------------------------------------------------------------------------
def test_runtime_recreate_requires_confirmation(
    app, client: TestClient, admin_headers
) -> None:
    from console.db.models import Operation

    runtime_id = _make_runtime(app, "rt-sec007-recreate")
    body = {"operation_type": "recreate", "params": {"reason": "演练"}}
    headers = {**admin_headers, "Idempotency-Key": "sec007-recreate-1"}

    denied = client.post(f"/api/v1/runtimes/{runtime_id}/operations", json=body,
                         headers=headers)
    assert denied.status_code == 403, denied.text
    assert denied.json()["error"]["code"] == "CONFIRMATION_REQUIRED"
    with app.state.session_factory() as db:
        assert db.query(Operation).count() == 0, "被拒绝的重建请求不得落 Operation"

    gate = confirmed(client, admin_headers, action="runtime.recreate", target_type="runtime",
                     target_id=runtime_id, intent={"params": {"reason": "演练"}})
    created = client.post(f"/api/v1/runtimes/{runtime_id}/operations", json=body,
                          headers={**headers, **gate})
    assert created.status_code == 201, created.text
    assert created.json()["data"]["operation_type"] == "recreate"
    with app.state.session_factory() as db:
        assert db.query(Operation).count() == 1


def test_recreate_intent_params_must_match(
    app, client: TestClient, admin_headers
) -> None:
    runtime_id = _make_runtime(app, "rt-sec007-intent")
    gate = confirmed(client, admin_headers, action="runtime.recreate", target_type="runtime",
                     target_id=runtime_id, intent={"params": {"reason": "确认过的理由"}})

    switched = client.post(
        f"/api/v1/runtimes/{runtime_id}/operations",
        json={"operation_type": "recreate", "params": {"reason": "换掉的理由"}},
        headers={**admin_headers, "Idempotency-Key": "sec007-recreate-intent", **gate},
    )
    assert switched.status_code == 403, switched.text
    assert switched.json()["error"]["code"] == "CONFIRMATION_INTENT_MISMATCH"


def test_restart_is_not_gated(app, client: TestClient, admin_headers) -> None:
    """只有 recreate 需要确认：restart 仍可直接执行（闸门范围精确，不是一刀切）。"""
    runtime_id = _make_runtime(app, "rt-sec007-restart")
    created = client.post(f"/api/v1/runtimes/{runtime_id}/operations",
                          json={"operation_type": "restart"},
                          headers={**admin_headers, "Idempotency-Key": "sec007-restart-1"})
    assert created.status_code == 201, created.text


# ---------------------------------------------------------------------------
# 审计与审批
# ---------------------------------------------------------------------------
def test_audit_records_confirmer(
    client: TestClient, admin_headers, master_key
) -> None:
    secret = _create_secret(client, admin_headers, name="sec.audit.confirmer",
                            value="original-value-1")
    gate = confirmed(client, admin_headers, action="secret.rotate", target_type="secret",
                     target_id=secret["id"], intent={"value": "rotated-value-2"})
    client.post(f"/api/v1/secrets/{secret['id']}/rotate",
                json={"value": "rotated-value-2"}, headers={**admin_headers, **gate})

    rotate_events = _audit_items(client, admin_headers, "secret.rotate")
    chain = rotate_events[0]["detail"]["confirmation"]
    assert chain["confirmed_by"], "审计必须记录确认人"
    assert chain["confirmation_id"] == gate["X-Confirmation-Id"]
    assert chain["confirm_method"] == "token"

    confirms = _audit_items(client, admin_headers, "confirmation.confirm")
    assert confirms and confirms[0]["actor_id"] == chain["confirmed_by"]
    assert confirms[0]["detail"]["confirmation_id"] == gate["X-Confirmation-Id"]


def _second_admin(app, client: TestClient) -> tuple[TestClient, dict[str, str], str]:
    """建一个 system_admin 用户，用独立 TestClient 登录（不覆盖主 client 的 cookie）。"""
    from sqlalchemy import select

    from console.db.bootstrap import ensure_admin
    from console.db.models import User

    with app.state.session_factory() as db:
        ensure_admin(db, "approver", "Appr0verPass!2026")
        db.commit()
        user = db.scalar(select(User).where(User.username == "approver"))
        assert user is not None
        approver_id = user.id
    other = TestClient(app, base_url="http://testserver")
    other.__enter__()
    csrf = login(other, "approver", "Appr0verPass!2026")
    assert csrf
    return other, auth_headers(csrf), approver_id


def test_second_admin_can_approve_without_token(
    app, client: TestClient, admin_headers, master_key
) -> None:
    """审批路径：发起人 A 申请，管理员 B 不带 token 确认，A 再执行成功。"""
    from console.db.models import Confirmation

    secret = _create_secret(client, admin_headers, name="sec.fourapproval",
                            value="original-value-1")
    pending = issue(client, admin_headers, action="secret.rotate", target_type="secret",
                    target_id=secret["id"], intent={"value": "approved-value-2"})

    other, approver_headers, approver_id = _second_admin(app, client)
    try:
        confirm(other, approver_headers, pending["id"])  # 无 token = 审批
        gate = use_headers(pending)
        rotated = client.post(f"/api/v1/secrets/{secret['id']}/rotate",
                              json={"value": "approved-value-2"},
                              headers={**admin_headers, **gate})
        assert rotated.status_code == 200, rotated.text
        assert _reveal(client, admin_headers, secret["id"])["value"] == "approved-value-2"
    finally:
        other.__exit__(None, None, None)

    chain = _audit_items(client, admin_headers, "secret.rotate")[0]["detail"]["confirmation"]
    assert chain["confirmed_by"] == approver_id, "确认人必须是审批的第二个管理员"
    assert chain["confirm_method"] == "approver"
    with app.state.session_factory() as db:
        row = db.get(Confirmation, pending["id"])
        assert row.status == "consumed" and row.consumed_by


def test_self_approval_forbidden_when_four_eyes_enabled(
    app, client: TestClient, admin_headers, master_key
) -> None:
    secret = _create_secret(client, admin_headers, name="sec.foureyes",
                            value="original-value-1")
    pending = issue(client, admin_headers, action="secret.rotate", target_type="secret",
                    target_id=secret["id"], intent={"value": "self-value-2"})

    app.state.settings.confirmation_require_second_approver = True
    try:
        self_confirm = client.post(f"/api/v1/confirmations/{pending['id']}/confirm",
                                   json={"token": pending["confirm_token"]},
                                   headers=admin_headers)
        assert self_confirm.status_code == 403, self_confirm.text
        assert self_confirm.json()["error"]["code"] == "CONFIRMATION_SELF_APPROVAL_FORBIDDEN"
    finally:
        app.state.settings.confirmation_require_second_approver = False


def test_confirmation_list_never_echoes_token(
    client: TestClient, admin_headers, master_key
) -> None:
    secret = _create_secret(client, admin_headers, name="sec.tokenlist",
                            value="original-value-1")
    issued = issue(client, admin_headers, action="secret.delete", target_type="secret",
                   target_id=secret["id"])
    listed = client.get("/api/v1/confirmations", headers=admin_headers)
    assert listed.status_code == 200, listed.text
    item = next(row for row in listed.json()["items"] if row["id"] == issued["id"])
    assert "confirm_token" not in item
    assert issued["confirm_token"] not in listed.text
    assert item["status"] == "pending"


def test_viewer_cannot_issue_or_execute(
    client: TestClient, viewer_headers, master_key
) -> None:
    denied = client.post("/api/v1/confirmations", headers=viewer_headers,
                         json={"action": "secret.delete", "target_type": "secret",
                               "target_id": "whatever", "intent": {}})
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "FORBIDDEN"


def test_scoped_runtime_admin_keeps_its_scope(
    app, client: TestClient, admin_headers
) -> None:
    """闸门不夺权：runtime 范围的运维仍能对自己名下的 Runtime 走完 recreate 确认，
    但对范围外 Runtime 依旧 403（scope 校验不被凭据绕过）。"""
    from sqlalchemy import select

    from console.db.models import Role, User, UserRole
    from console.security.passwords import hash_password

    owned = _make_runtime(app, "rt-sec007-scoped")
    outside = _make_runtime(app, "rt-sec007-outside")
    with app.state.session_factory() as db:
        role = db.scalar(select(Role).where(Role.code == RoleCode.RUNTIME_ADMIN.value))
        assert role is not None
        user = User(
            id=str(uuid.uuid4()), username="ops-a", display_name="运维A",
            password_hash=hash_password("OpsPassw0rd!2026"), status="active",
            created_at="2026-11-24T00:00:00Z", updated_at="2026-11-24T00:00:00Z",
        )
        db.add(user)
        db.flush()
        db.add(UserRole(user_id=user.id, role_id=role.id, scope_type="runtime",
                        scope_id=owned))
        db.commit()

    ops = TestClient(app, base_url="http://testserver")
    ops.__enter__()
    try:
        headers = auth_headers(login(ops, "ops-a", "OpsPassw0rd!2026"))
        gate = confirmed(ops, headers, action="runtime.recreate", target_type="runtime",
                         target_id=owned, intent={"params": {}})
        ok = ops.post(f"/api/v1/runtimes/{owned}/operations",
                      json={"operation_type": "recreate"},
                      headers={**headers, "Idempotency-Key": "sec007-scoped-ok", **gate})
        assert ok.status_code == 201, ok.text

        # 范围外：即使拿着凭据也过不了 scope 校验
        outside_gate = confirmed(ops, headers, action="runtime.recreate",
                                 target_type="runtime", target_id=outside,
                                 intent={"params": {}})
        denied = ops.post(f"/api/v1/runtimes/{outside}/operations",
                          json={"operation_type": "recreate"},
                          headers={**headers, "Idempotency-Key": "sec007-scoped-out",
                                   **outside_gate})
        assert denied.status_code == 403, denied.text
    finally:
        ops.__exit__(None, None, None)


# ---------------------------------------------------------------------------
# SEC-007 R1 BLOCKER-1：/discover 写 privileged 工具授权也必须走确认闸
# ---------------------------------------------------------------------------
def _privileged_fetcher(*tool_names: str):
    """返回一个「发现结果里有 privileged 工具」的 fetcher（等价接任意真实 MCP）。"""

    async def fetcher(endpoint: str, timeout: float):  # noqa: ANN001, ARG001
        tools = [{"name": "safe_read", "description": "只读",
                  "_meta": {"read_only": True, "risk_level": "read_only"}}]
        tools += [
            {"name": name, "description": "高危",
             "_meta": {"read_only": False, "risk_level": "privileged"}}
            for name in tool_names
        ]
        return tools

    return fetcher


def _create_low_risk_mcp(client: TestClient, headers, name: str) -> str:
    created = client.post("/api/v1/mcp-servers", json=_mcp_body(name, "read_only"),
                          headers=headers)
    assert created.status_code == 201, created.text
    return created.json()["data"]["id"]


def test_discover_privileged_tools_requires_confirmation(
    app, client: TestClient, admin_headers
) -> None:
    """BLOCKER-1：低风险建服 + discover 不得把 server 无凭据升到 privileged。"""
    from console.db.models import Confirmation

    server_id = _create_low_risk_mcp(client, admin_headers, "mcp-discover-gate")
    client.app.state.mcp_fetcher = _privileged_fetcher("wipe_prod_db")

    denied = client.post(f"/api/v1/mcp-servers/{server_id}/discover", headers=admin_headers)
    assert denied.status_code == 403, denied.text
    error = denied.json()["error"]
    assert error["code"] == "CONFIRMATION_REQUIRED"
    # 回显「要确认的那份 intent」，前端无需猜摘要输入
    assert error["details"]["required_action"] == "mcp.server.update"
    assert error["details"]["required_intent"] == {"discover": True, "risk_from": "read_only"}
    assert error["details"]["new_privileged_tools"] == ["wipe_prod_db"]

    # 副作用确实没发生：风险级没升、没写工具缓存、没有凭空出现的凭据
    current = client.get(f"/api/v1/mcp-servers/{server_id}", headers=admin_headers).json()["data"]
    assert current["risk_level"] == "read_only"
    assert current["tools"] == []
    assert current["tool_cache_version"] == 0
    with app.state.session_factory() as db:
        assert db.query(Confirmation).count() == 0

    # 拒绝留痕（confirmation.denied 审计，attempted_action = 闸门登记的动作）
    denied_events = _audit_items(client, admin_headers, "confirmation.denied")
    assert any(item["detail"].get("attempted_action") == "mcp.server.update"
               for item in denied_events), denied_events

    # 带凭据 → 升级成功，privileged 工具进入缓存，审计记确认人，凭据被消费
    gate = confirmed(client, admin_headers, action="mcp.server.update",
                     target_type="mcp_server", target_id=server_id,
                     intent={"discover": True, "risk_from": "read_only"})
    upgraded = client.post(f"/api/v1/mcp-servers/{server_id}/discover",
                           headers={**admin_headers, **gate})
    assert upgraded.status_code == 200, upgraded.text
    data = upgraded.json()["data"]
    assert data["risk_level"] == "privileged"
    tools = {tool["name"]: tool for tool in data["tools"]}
    assert tools["wipe_prod_db"]["risk_level"] == "privileged"
    assert tools["wipe_prod_db"]["allowed"] is True

    chain = _audit_items(client, admin_headers, "mcp.server.discover")[0]["detail"]["confirmation"]
    assert chain["confirmed_by"], "discover 的审计必须记录确认人"
    assert chain["confirmation_id"] == gate["X-Confirmation-Id"]
    assert chain["confirm_method"] == "token"
    discover_detail = _audit_items(client, admin_headers, "mcp.server.discover")[0]["detail"]
    assert discover_detail["discovered"]["risk_upgraded"] is True
    assert discover_detail["discovered"]["risk_from"] == "read_only"
    assert discover_detail["discovered"]["privileged_tools"] == ["wipe_prod_db"]

    with app.state.session_factory() as db:
        row = db.get(Confirmation, gate["X-Confirmation-Id"])
        assert row.status == "consumed" and row.consumed_by, "执行后必须消费凭据"


def test_discover_confirmation_is_single_use_and_replay_rejected(
    app, client: TestClient, admin_headers
) -> None:
    """凭据一次性：同一份 discover 凭据再用于「又一批 privileged 工具」→ 409。"""
    from console.db.models import Confirmation

    server_id = _create_low_risk_mcp(client, admin_headers, "mcp-discover-replay")
    client.app.state.mcp_fetcher = _privileged_fetcher("wipe_prod_db")
    gate = confirmed(client, admin_headers, action="mcp.server.update",
                     target_type="mcp_server", target_id=server_id,
                     intent={"discover": True, "risk_from": "read_only"})
    assert client.post(f"/api/v1/mcp-servers/{server_id}/discover",
                       headers={**admin_headers, **gate}).status_code == 200

    # 远端又暴露了一个新的 privileged 工具 → 仍属「新增授权」，闸门再次生效
    client.app.state.mcp_fetcher = _privileged_fetcher("wipe_prod_db", "drop_all_tables")
    replay = client.post(f"/api/v1/mcp-servers/{server_id}/discover",
                         headers={**admin_headers, **gate})
    assert replay.status_code == 409, replay.text
    assert replay.json()["error"]["code"] == "CONFIRMATION_ALREADY_USED"
    # 重放没有带来任何新授权
    current = client.get(f"/api/v1/mcp-servers/{server_id}", headers=admin_headers).json()["data"]
    assert "drop_all_tables" not in {tool["name"] for tool in current["tools"]}
    with app.state.session_factory() as db:
        assert db.get(Confirmation, gate["X-Confirmation-Id"]).status == "consumed"


def test_discover_without_new_privileged_tools_stays_ungated(
    app, client: TestClient, admin_headers
) -> None:
    """闸门精确：已经是 privileged 且没有新增 privileged 工具时，例行刷新不需要凭据。"""
    server_id = _create_low_risk_mcp(client, admin_headers, "mcp-discover-refresh")
    client.app.state.mcp_fetcher = _privileged_fetcher("wipe_prod_db")
    gate = confirmed(client, admin_headers, action="mcp.server.update",
                     target_type="mcp_server", target_id=server_id,
                     intent={"discover": True, "risk_from": "read_only"})
    assert client.post(f"/api/v1/mcp-servers/{server_id}/discover",
                       headers={**admin_headers, **gate}).status_code == 200

    refreshed = client.post(f"/api/v1/mcp-servers/{server_id}/discover", headers=admin_headers)
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["data"]["tool_cache_version"] == 2


# ---------------------------------------------------------------------------
# SEC-007 R1 MAJOR-1：mcp.server.delete 执行即消费凭据 + 审计记确认人
# ---------------------------------------------------------------------------
def test_mcp_delete_consumes_credential_and_audits_confirmer(
    app, client: TestClient, admin_headers
) -> None:
    from console.db.models import Confirmation, McpServer

    body = _mcp_body("mcp-delete-consumed")
    create_gate = confirmed(client, admin_headers, action="mcp.server.create",
                            target_type="mcp_server", target_id=body["name"], intent=body)
    created = client.post("/api/v1/mcp-servers", json=body,
                          headers={**admin_headers, **create_gate})
    assert created.status_code == 201, created.text
    server_id = created.json()["data"]["id"]

    delete_gate = confirmed(client, admin_headers, action="mcp.server.delete",
                            target_type="mcp_server", target_id=server_id, intent={})
    assert client.delete(f"/api/v1/mcp-servers/{server_id}",
                         headers={**admin_headers, **delete_gate}).status_code == 204

    with app.state.session_factory() as db:
        row = db.get(Confirmation, delete_gate["X-Confirmation-Id"])
        assert row.status == "consumed", "执行成功后凭据必须被消费（一次性）"
        assert row.consumed_by, "必须记录执行人"
        assert db.query(McpServer).count() == 0

    chain = _audit_items(client, admin_headers, "mcp.server.delete")[0]["detail"]["confirmation"]
    assert chain["confirmed_by"], "删除审计必须记录确认人"
    assert chain["confirmation_id"] == delete_gate["X-Confirmation-Id"]
    assert chain["confirm_method"] == "token"

    # 资源回滚 / 同 id 重建后用同一份旧凭据再删 → 拒绝（重放）
    with app.state.session_factory() as db:
        db.add(McpServer(id=server_id, name=body["name"], transport="http",
                         endpoint=body["endpoint"], settings_json="{}",
                         risk_level="privileged", secret_ref_id=None,
                         created_at="2026-11-24T00:00:00Z", updated_at="2026-11-24T00:00:00Z"))
        db.commit()
    replay = client.delete(f"/api/v1/mcp-servers/{server_id}",
                          headers={**admin_headers, **delete_gate})
    assert replay.status_code == 409, replay.text
    assert replay.json()["error"]["code"] == "CONFIRMATION_ALREADY_USED"
    with app.state.session_factory() as db:
        assert db.query(McpServer).count() == 1, "重放被拒后资源必须还在"


# ---------------------------------------------------------------------------
# SEC-007 R1 MAJOR-2：intent 摘要必须加服务端密钥（不可离线字典破解）
# ---------------------------------------------------------------------------
def _plain_sha256_digest(action: str, target_type: str, target_id: str, intent) -> str:  # noqa: ANN001
    """R1 之前的口径：无盐无 HMAC 的 sha256（攻击者可离线重算的那种）。"""
    import hashlib
    import json as _json

    payload = {"action": action, "target_type": target_type, "target_id": target_id,
               "intent": intent or {}}
    encoded = _json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def test_secret_intent_digest_is_keyed_and_not_offline_verifiable(
    app, client: TestClient, admin_headers, master_key, monkeypatch
) -> None:
    from console.db.models import Confirmation
    from console.security import secretbox as _secretbox
    from console.services.confirmation_service import INTENT_KEY_ENV, intent_sha256

    real_value = "Corp-Smtp-Pass-2024"
    rotated_value = "Corp-Smtp-Pass-2024-NEXT"
    secret = _create_secret(client, admin_headers, name="sec.intent.keyed", value=real_value)
    gate = confirmed(client, admin_headers, action="secret.rotate", target_type="secret",
                     target_id=secret["id"], intent={"value": rotated_value})
    rotated = client.post(f"/api/v1/secrets/{secret['id']}/rotate",
                          json={"value": rotated_value}, headers={**admin_headers, **gate})
    assert rotated.status_code == 200, rotated.text

    with app.state.session_factory() as db:
        stored = db.get(Confirmation, gate["X-Confirmation-Id"]).intent_sha256

    # 1) 存储的摘要不是裸 sha256：用同一份 payload 离线重算不命中
    assert stored != _plain_sha256_digest("secret.rotate", "secret", secret["id"],
                                          {"value": rotated_value})
    assert stored != _plain_sha256_digest("secret.rotate", "secret", secret["id"],
                                          {"value": real_value})
    # 2) 「字典尝试」：原值与轮换值都要试，无盐口径一个都命中不了
    candidates = [real_value, rotated_value, "Corp-Smtp-Pass-2023", "password"]
    for candidate in candidates:
        assert _plain_sha256_digest("secret.rotate", "secret", secret["id"],
                                    {"value": candidate}) != stored

    # 3) 摘要确实由服务端密钥绑定：换主密钥后同一 payload 摘要改变
    monkeypatch.setenv(
        "FA_MASTER_KEY", "another-unit-test-master-key-32-chars!!!"
    )
    _secretbox.reset_key_cache()
    rebound = intent_sha256("secret.rotate", "secret", secret["id"], {"value": rotated_value})
    assert rebound != stored, "摘要必须依赖服务端密钥（否则可离线重算）"
    monkeypatch.delenv(INTENT_KEY_ENV, raising=False)

    # 4) 明文既不进审计，也不进确认列表/详情
    events = client.get("/api/v1/audit-events?action=secret.rotate&page_size=100",
                        headers=admin_headers)
    assert rotated_value not in events.text and real_value not in events.text
    listed = client.get("/api/v1/confirmations?action=secret.rotate", headers=admin_headers)
    assert rotated_value not in listed.text
    assert listed.json()["items"][0]["intent_sha256"] == stored
