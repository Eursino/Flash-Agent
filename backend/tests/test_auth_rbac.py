"""B-02 验收：登录、Cookie/CSRF、限流、RBAC 越权（含 viewer 发布 → 403）。"""

from __future__ import annotations

from fastapi.testclient import TestClient

from tests.conftest import ADMIN_PASSWORD, ORIGIN, VIEWER_PASSWORD, auth_headers, login


def test_login_sets_httponly_session_and_readable_csrf_cookie(client: TestClient) -> None:
    response = client.post(
        "/api/v1/auth/login",
        json={"username": "admin", "password": ADMIN_PASSWORD},
        headers={"Origin": ORIGIN},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["data"]["user"]["username"] == "admin"
    assert "system_admin" in body["data"]["user"]["roles"]

    cookies = {c.name: c for c in response.cookies.jar}
    session_cookie = cookies["fa_session"]
    csrf_cookie = cookies["fa_csrf"]
    assert session_cookie is not None
    # Starlette 的 set_cookie 会把 httponly 写进 Set-Cookie 头
    raw_headers = response.headers.get_list("set-cookie")
    assert any("fa_session=" in h and "HttpOnly" in h for h in raw_headers)
    assert any("fa_csrf=" in h and "HttpOnly" not in h for h in raw_headers)
    assert "SameSite=lax" in "".join(raw_headers)


def test_me_returns_permissions(client: TestClient) -> None:
    csrf = login(client, "admin", ADMIN_PASSWORD)
    response = client.get("/api/v1/auth/me")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["roles"] == ["system_admin"]
    assert "configs:publish" in data["permissions"]
    assert data["grants"][0]["scope_type"] == "global"
    assert csrf


def test_login_wrong_password_is_401_and_audited(client: TestClient, app) -> None:
    response = client.post(
        "/api/v1/auth/login",
        json={"username": "admin", "password": "WrongPassword123!"},
        headers={"Origin": ORIGIN},
    )
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "INVALID_CREDENTIALS"

    from console.db.models import AuditEvent

    with app.state.session_factory() as db:
        events = db.query(AuditEvent).filter(AuditEvent.action == "auth.login").all()
        assert any(e.outcome == "failure" for e in events)
        assert all(e.actor_id is not None or e.target_id for e in events)


def test_login_rate_limit_blocks_after_failures(client: TestClient) -> None:
    for _ in range(5):
        response = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "WrongPassword123!"},
            headers={"Origin": ORIGIN},
        )
        assert response.status_code == 401
    blocked = client.post(
        "/api/v1/auth/login",
        json={"username": "admin", "password": ADMIN_PASSWORD},
        headers={"Origin": ORIGIN},
    )
    assert blocked.status_code == 429
    assert blocked.json()["error"]["code"] == "RATE_LIMITED"
    assert blocked.json()["error"]["details"]["retry_after_seconds"] >= 1


def test_unauthenticated_request_is_401(client: TestClient) -> None:
    response = client.get("/api/v1/runtimes")
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "UNAUTHENTICATED"


def test_csrf_required_for_unsafe_methods(client: TestClient) -> None:
    login(client, "admin", ADMIN_PASSWORD)
    response = client.post(
        "/api/v1/users",
        json={"username": "newuser", "password": "StrongPassw0rd!x", "roles": ["viewer"]},
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "CSRF_INVALID"


def test_origin_validation_rejects_unknown_origin(client: TestClient) -> None:
    csrf = login(client, "admin", ADMIN_PASSWORD)
    response = client.post(
        "/api/v1/users",
        json={"username": "newuser", "password": "StrongPassw0rd!x", "roles": ["viewer"]},
        headers={"X-CSRF-Token": csrf, "Origin": "http://evil.example.com"},
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "ORIGIN_NOT_ALLOWED"


def test_viewer_cannot_publish_config(client: TestClient, viewer_headers) -> None:
    """核心验收：viewer 既不能建草稿也不能发布（403）。"""
    template = client.post(
        "/api/v1/config-templates",
        json={"name": "t1", "scope_type": "global", "body": {"schema_version": "1.0"}},
        headers=viewer_headers,
    )
    assert template.status_code == 403
    assert template.json()["error"]["message"].startswith("缺少权限: configs:write")

    publish = client.post(
        "/api/v1/config-versions/does-not-matter/publish", headers=viewer_headers
    )
    assert publish.status_code == 403
    assert publish.json()["error"]["message"].startswith("缺少权限: configs:publish")


def test_viewer_cannot_create_users_or_runtimes(client: TestClient, viewer_headers) -> None:
    users = client.post(
        "/api/v1/users",
        json={"username": "attacker1", "password": "StrongPassw0rd!x"},
        headers=viewer_headers,
    )
    assert users.status_code == 403
    runtimes = client.post(
        "/api/v1/runtimes", json={"name": "r1"}, headers=viewer_headers
    )
    assert runtimes.status_code == 403


def test_viewer_can_read_runtimes(client: TestClient, viewer_headers) -> None:
    response = client.get("/api/v1/runtimes")
    assert response.status_code == 200
    assert response.json()["items"] == []


def test_admin_create_user_then_login(client: TestClient, admin_headers) -> None:
    created = client.post(
        "/api/v1/users",
        json={
            "username": "editor1",
            "password": "EditorPassw0rd!1",
            "display_name": "配置编辑",
            "roles": ["config_editor"],
            "scope_type": "global",
        },
        headers=admin_headers,
    )
    assert created.status_code == 201, created.text
    assert created.json()["data"]["username"] == "editor1"

    client.cookies.clear()
    csrf = login(client, "editor1", "EditorPassw0rd!1")
    me = client.get("/api/v1/auth/me").json()["data"]
    assert me["roles"] == ["config_editor"]
    # 配置编辑者可写草稿，但不可发布
    assert "configs:write" in me["permissions"]
    assert "configs:publish" not in me["permissions"]
    assert csrf


def test_disabled_user_is_rejected_and_sessions_revoked(app, client: TestClient, admin_headers) -> None:
    from sqlalchemy import select

    from console.db.models import User

    # 另一个独立 cookie jar 的 viewer 会话
    with TestClient(app, base_url="http://testserver") as viewer_client:
        login(viewer_client, "viewer", VIEWER_PASSWORD)
        assert viewer_client.get("/api/v1/auth/me").status_code == 200

        with app.state.session_factory() as db:
            user_id = db.scalar(select(User.id).where(User.username == "viewer"))

        patch = client.patch(
            f"/api/v1/users/{user_id}", json={"status": "disabled"}, headers=admin_headers
        )
        assert patch.status_code == 200

        # 已签发的会话立即失效（强制退出）
        assert viewer_client.get("/api/v1/auth/me").status_code == 401

    client.cookies.clear()
    response = client.post(
        "/api/v1/auth/login",
        json={"username": "viewer", "password": VIEWER_PASSWORD},
        headers={"Origin": ORIGIN},
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "ACCOUNT_DISABLED"


def test_logout_revokes_session(client: TestClient) -> None:
    csrf = login(client, "admin", ADMIN_PASSWORD)
    assert client.get("/api/v1/auth/me").status_code == 200
    logout = client.post("/api/v1/auth/logout", headers=auth_headers(csrf))
    assert logout.status_code == 200
    assert client.get("/api/v1/auth/me").status_code == 401


def test_password_hash_is_argon2id(app, client: TestClient) -> None:
    from sqlalchemy import select

    from console.db.models import User

    with app.state.session_factory() as db:
        user = db.scalar(select(User).where(User.username == "admin"))
        assert user.password_hash.startswith("$argon2id$")
        assert ADMIN_PASSWORD not in user.password_hash
