"""CR-003：Provider 模型发现端点（PV-005）—— 契约/集成用例。

网络层用 httpx.MockTransport 替换，Console 路由 / 鉴权 / 审计 / 密钥链路全部真实。
"""

from __future__ import annotations

import json

import httpx
import pytest

from tests.conftest import auth_headers, login


def _install_transport(client, handler) -> None:
    """注入 httpx.MockTransport：只替换「到上游的网络层」。"""
    client.app.state.provider_discovery_transport = httpx.MockTransport(handler)


def _models_handler(seen: list[httpx.Request], models: list[dict] | None = None):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        payload = models or [
            {"id": "mock-small", "object": "model", "owned_by": "mock"},
            {"id": "qwen2.5-27b", "object": "model", "owned_by": "mock"},
        ]
        return httpx.Response(200, json={"object": "list", "data": payload})

    return handler


def test_discover_models_without_key(client, admin_headers):
    seen: list[httpx.Request] = []
    _install_transport(client, _models_handler(seen))
    response = client.post(
        "/api/v1/provider-presets/discover-models",
        json={"base_url": "http://mock-llm:8090/v1", "timeout_ms": 5000},
        headers=admin_headers,
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert [m["id"] for m in data["models"]] == ["mock-small", "qwen2.5-27b"]
    assert data["count"] == 2
    assert data["auth_mode"] == "none"
    # 无密钥时绝不发送 Authorization 头
    assert len(seen) == 1
    assert "authorization" not in {k.lower() for k in seen[0].headers}
    assert str(seen[0].url) == "http://mock-llm:8090/v1/models"


def test_discover_models_with_inline_short_key(client, admin_headers):
    seen: list[httpx.Request] = []
    _install_transport(client, _models_handler(seen))
    response = client.post(
        "/api/v1/provider-presets/discover-models",
        json={"base_url": "http://mock-llm:8090/v1", "api_key": "k"},
        headers=admin_headers,
    )
    assert response.status_code == 200, response.text
    assert response.json()["data"]["auth_mode"] == "inline"
    assert seen[0].headers["authorization"] == "Bearer k"
    assert "Bearer k" not in response.text


def test_discover_models_with_secret_ref(client, admin_headers, monkeypatch):
    monkeypatch.setenv("FA_MASTER_KEY", "unit-test-master-key-with-32-characters!!")
    from console.security import secretbox

    secretbox.reset_key_cache()
    secret = client.post(
        "/api/v1/secrets", json={"name": "disc.key", "value": "k"}, headers=admin_headers,
    )
    assert secret.status_code == 201, secret.text
    secret_id = secret.json()["data"]["id"]

    seen: list[httpx.Request] = []
    _install_transport(client, _models_handler(seen))
    response = client.post(
        "/api/v1/provider-presets/discover-models",
        json={"base_url": "http://mock-llm:8090/v1", "secret_ref_id": secret_id},
        headers=admin_headers,
    )
    assert response.status_code == 200, response.text
    assert response.json()["data"]["auth_mode"] == "secret_ref"
    assert seen[0].headers["authorization"] == "Bearer k"


def test_discover_models_by_preset(client, admin_headers, monkeypatch):
    monkeypatch.setenv("FA_MASTER_KEY", "unit-test-master-key-with-32-characters!!")
    from console.security import secretbox

    secretbox.reset_key_cache()
    secret = client.post(
        "/api/v1/secrets", json={"name": "preset.key", "value": "k"}, headers=admin_headers,
    )
    secret_id = secret.json()["data"]["id"]
    preset = client.post(
        "/api/v1/provider-presets",
        json={
            "name": "discover-by-preset",
            "base_url": "http://mock-llm:8090/v1",
            "model_id": "mock-small",
            "options": {"context_window_tokens": 32768, "timeout_ms": 120000},
            "secret_ref_id": secret_id,
        },
        headers=admin_headers,
    )
    assert preset.status_code == 201, preset.text
    preset_id = preset.json()["data"]["id"]

    seen: list[httpx.Request] = []
    _install_transport(client, _models_handler(seen))
    response = client.post(
        "/api/v1/provider-presets/discover-models",
        json={"preset_id": preset_id},
        headers=admin_headers,
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["preset_id"] == preset_id
    assert data["base_url"] == "http://mock-llm:8090/v1"
    assert data["auth_mode"] == "preset_secret_ref"
    assert seen[0].headers["authorization"] == "Bearer k"


def test_discover_models_requires_base_url_or_preset(client, admin_headers):
    response = client.post(
        "/api/v1/provider-presets/discover-models", json={}, headers=admin_headers,
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "DISCOVERY_TARGET_REQUIRED"


def test_discover_models_preset_not_found(client, admin_headers):
    response = client.post(
        "/api/v1/provider-presets/discover-models",
        json={"preset_id": "nope"},
        headers=admin_headers,
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "PROVIDER_NOT_FOUND"


def test_discover_models_rejects_inline_key_with_secret_ref(client, admin_headers):
    response = client.post(
        "/api/v1/provider-presets/discover-models",
        json={
            "base_url": "http://mock-llm:8090/v1",
            "secret_ref_id": "some-ref",
            "api_key": "k",
        },
        headers=admin_headers,
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "DISCOVERY_CREDENTIAL_CONFLICT"


@pytest.mark.parametrize(
    "status_code,error_code,http_status",
    [
        (401, "PROVIDER_DISCOVERY_UNAUTHORIZED", 400),
        (403, "PROVIDER_DISCOVERY_UNAUTHORIZED", 400),
        (500, "PROVIDER_DISCOVERY_UPSTREAM_ERROR", 502),
        (429, "PROVIDER_DISCOVERY_UPSTREAM_ERROR", 502),
    ],
)
def test_discover_models_upstream_errors(
    client, admin_headers, status_code, error_code, http_status
):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, json={"error": {"message": "upstream says no"}})

    _install_transport(client, handler)
    response = client.post(
        "/api/v1/provider-presets/discover-models",
        json={"base_url": "http://mock-llm:8090/v1", "api_key": "super-secret-key"},
        headers=admin_headers,
    )
    assert response.status_code == http_status, response.text
    error = response.json()["error"]
    assert error["code"] == error_code
    assert f"HTTP {status_code}" in error["message"]
    assert "super-secret-key" not in response.text


@pytest.mark.parametrize(
    "exc",
    [
        httpx.ConnectError("connection refused"),
        httpx.ConnectTimeout("connect timeout"),
    ],
)
def test_discover_models_network_errors(client, admin_headers, exc):
    def handler(request: httpx.Request) -> httpx.Response:
        raise exc

    _install_transport(client, handler)
    response = client.post(
        "/api/v1/provider-presets/discover-models",
        json={"base_url": "http://dead-host:9/v1", "timeout_ms": 2000},
        headers=admin_headers,
    )
    assert response.status_code == 502, response.text
    assert response.json()["error"]["code"] == "PROVIDER_DISCOVERY_NETWORK_ERROR"


def test_discover_models_read_timeout(client, admin_headers):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("read timed out")

    _install_transport(client, handler)
    response = client.post(
        "/api/v1/provider-presets/discover-models",
        json={"base_url": "http://slow-host:9/v1", "timeout_ms": 1000},
        headers=admin_headers,
    )
    assert response.status_code == 504, response.text
    assert response.json()["error"]["code"] == "PROVIDER_DISCOVERY_TIMEOUT"


@pytest.mark.parametrize(
    "body",
    [
        "<html>not json</html>",
        {"object": "list"},
        {"data": "not-a-list"},
        {"data": [{"object": "model"}, "junk"]},
    ],
)
def test_discover_models_incompatible_upstream(client, admin_headers, body):
    def handler(request: httpx.Request) -> httpx.Response:
        if isinstance(body, str):
            return httpx.Response(200, text=body, headers={"content-type": "text/html"})
        return httpx.Response(200, json=body)

    _install_transport(client, handler)
    response = client.post(
        "/api/v1/provider-presets/discover-models",
        json={"base_url": "http://mock-llm:8090/v1"},
        headers=admin_headers,
    )
    assert response.status_code == 502, response.text
    assert response.json()["error"]["code"] == "PROVIDER_DISCOVERY_INCOMPATIBLE"


def test_discover_models_permission_config_editor(client, seeded):
    """CR-003 权限：config_editor+ 可用；tester/viewer 被拒。"""
    from console.db.models import Role, User, UserRole
    from console.security.passwords import hash_password
    from shared.protocols.roles import RoleCode

    factory = client.app.state.session_factory
    with factory() as session:
        for username, role_code in (("editor", RoleCode.CONFIG_EDITOR), ("tester", RoleCode.TESTER)):
            role = session.query(Role).filter(Role.code == role_code.value).one()
            session.add(
                User(
                    id=f"user-{username}", username=username, display_name=username,
                    password_hash=hash_password("EditorPassw0rd!2026"), status="active",
                    created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z",
                )
            )
            session.flush()
            session.add(
                UserRole(user_id=f"user-{username}", role_id=role.id, scope_type="global",
                         scope_id="")
            )
        session.commit()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"object": "list", "data": [{"id": "m1"}]})

    _install_transport(client, handler)

    editor_headers = auth_headers(login(client, "editor", "EditorPassw0rd!2026"))
    allowed = client.post(
        "/api/v1/provider-presets/discover-models",
        json={"base_url": "http://mock-llm:8090/v1"},
        headers=editor_headers,
    )
    assert allowed.status_code == 200, allowed.text

    tester_headers = auth_headers(login(client, "tester", "EditorPassw0rd!2026"))
    denied = client.post(
        "/api/v1/provider-presets/discover-models",
        json={"base_url": "http://mock-llm:8090/v1"},
        headers=tester_headers,
    )
    assert denied.status_code == 403, denied.text


def test_discover_models_audited_without_secret(client, admin_headers):
    seen: list[httpx.Request] = []
    _install_transport(client, _models_handler(seen))
    response = client.post(
        "/api/v1/provider-presets/discover-models",
        json={"base_url": "http://mock-llm:8090/v1", "api_key": "very-secret-key-value"},
        headers=admin_headers,
    )
    assert response.status_code == 200, response.text
    events = client.get(
        "/api/v1/audit-events?action=provider.preset.discover_models&page_size=20",
        headers=admin_headers,
    )
    assert events.status_code == 200
    items = events.json()["items"]
    assert items, "模型发现必须写审计"
    event = items[0]
    assert event["outcome"] == "success"
    assert event["detail"]["model_count"] == 2
    assert event["detail"]["auth_mode"] == "inline"
    assert "very-secret-key-value" not in json.dumps(event, ensure_ascii=False)


def test_discover_models_failure_audited(client, admin_headers):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"message": "nope"}})

    _install_transport(client, handler)
    client.post(
        "/api/v1/provider-presets/discover-models",
        json={"base_url": "http://mock-llm:8090/v1", "api_key": "bad-key-value"},
        headers=admin_headers,
    )
    events = client.get(
        "/api/v1/audit-events?action=provider.preset.discover_models&page_size=20",
        headers=admin_headers,
    )
    items = events.json()["items"]
    assert any(
        e["outcome"] == "failure"
        and e["detail"].get("error_code") == "PROVIDER_DISCOVERY_UNAUTHORIZED"
        for e in items
    )


def test_discover_models_rejects_userinfo_url(client, admin_headers):
    response = client.post(
        "/api/v1/provider-presets/discover-models",
        json={"base_url": "http://user:pass@mock-llm:8090/v1"},
        headers=admin_headers,
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INVALID_URL"


def test_discover_models_normalizes_base_url(client, admin_headers):
    """base_url 末尾斜杠归一，/v1 不重复拼接。"""
    seen: list[httpx.Request] = []
    _install_transport(client, _models_handler(seen))
    response = client.post(
        "/api/v1/provider-presets/discover-models",
        json={"base_url": "http://mock-llm:8090/v1/"},
        headers=admin_headers,
    )
    assert response.status_code == 200, response.text
    assert str(seen[0].url) == "http://mock-llm:8090/v1/models"


def test_discover_models_openapi_contract(client):
    spec = client.get("/openapi.json").json()
    path = spec["paths"]["/api/v1/provider-presets/discover-models"]["post"]
    assert path["summary"]
    body_ref = path["requestBody"]["content"]["application/json"]["schema"]["$ref"]
    name = body_ref.rsplit("/", 1)[-1]
    props = spec["components"]["schemas"][name]["properties"]
    assert {"base_url", "preset_id", "secret_ref_id", "api_key", "timeout_ms"} <= set(props)
