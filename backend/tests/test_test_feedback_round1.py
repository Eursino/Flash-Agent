"""BUG-001 / CR-001 / CR-002 / CR-003 回归用例（测试反馈第 1 轮）。

- BUG-001：ProviderPreset 的 PV-003 标准配置项（context_window_tokens / timeout_ms）
  是**一等字段**，不能落进 PV-004 额外参数白名单被判"未知选项"；
- CR-001：Provider 允许无密钥，密钥无最小长度限制；
- CR-002：context_window_tokens 上限 1M（2048~1048576）；
- CR-003：模型发现端点（代理上游 OpenAI 兼容 GET /v1/models）。
"""

from __future__ import annotations

import json

import httpx
import pytest

from tests.conftest import ADMIN_PASSWORD, ORIGIN, auth_headers, login

# 前端 ProviderView.buildInput() 的真实负载（BUG-001 现场）
FRONTEND_PAYLOAD = {
    "name": "mock-small-local",
    "base_url": "http://mock-llm:8090/v1",
    "model_id": "mock-small",
    "provider_kind": "openai_compatible",
    "secret_ref_id": None,
    "options": {
        "context_window_tokens": 32768,
        "timeout_ms": 120000,
        "max_tokens": 4096,
        "temperature": 0.7,
        "stream": True,
        "enable_thinking": False,
        "reasoning_effort": "none",
        "extra_params": {},
    },
}


def _preset_body(**overrides) -> dict:
    body = json.loads(json.dumps(FRONTEND_PAYLOAD))
    body.update(overrides)
    return body


# ---------------------------------------------------------------------------
# BUG-001
# ---------------------------------------------------------------------------
def test_bug001_frontend_payload_accepted_and_canonical(client, admin_headers):
    """前端真实负载必须被接受，且 response 保持规范字段名。"""
    response = client.post("/api/v1/provider-presets", json=FRONTEND_PAYLOAD, headers=admin_headers)
    assert response.status_code == 201, response.text
    data = response.json()["data"]
    assert data["options"]["context_window_tokens"] == 32768
    assert data["options"]["timeout_ms"] == 120000
    # 规范字段落库后不应再出现历史别名键
    assert "context_window" not in data["options"]
    assert "timeout_seconds" not in data["options"]
    assert data["options"]["max_tokens"] == 4096
    assert data["options"]["vendor"] == "openai_compatible"

    # 读取详情同样返回规范字段
    detail = client.get(f"/api/v1/provider-presets/{data['id']}", headers=admin_headers)
    assert detail.status_code == 200
    assert detail.json()["data"]["options"]["context_window_tokens"] == 32768
    assert detail.json()["data"]["options"]["timeout_ms"] == 120000


def test_bug001_legacy_alias_input_still_accepted(client, admin_headers):
    """历史别名入参（context_window / timeout_seconds）归一为规范字段，秒→毫秒。"""
    body = _preset_body(name="legacy-alias", options={
        "context_window": 65536,
        "timeout_seconds": 45,
        "max_tokens": 512,
    })
    response = client.post("/api/v1/provider-presets", json=body, headers=admin_headers)
    assert response.status_code == 201, response.text
    options = response.json()["data"]["options"]
    assert options["context_window_tokens"] == 65536
    assert options["timeout_ms"] == 45000


def test_bug001_alias_conflict_rejected(client, admin_headers):
    """别名与规范名同时给出且取值不一致 → 拒绝，避免静默取一个。"""
    body = _preset_body(name="alias-conflict", options={
        "context_window_tokens": 32768,
        "context_window": 65536,
    })
    response = client.post("/api/v1/provider-presets", json=body, headers=admin_headers)
    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "INVALID_PROVIDER_OPTION"
    assert "冲突" in response.json()["error"]["message"]


def test_bug001_unknown_option_lists_supported_fields(client, admin_headers):
    """真未知键仍然拒绝（PV-004 防线不放松），错误信息回列标准字段。"""
    body = _preset_body(name="unknown-opt", options={"context_window_tokens": 32768,
                                                    "shell_command": "rm -rf /"})
    response = client.post("/api/v1/provider-presets", json=body, headers=admin_headers)
    assert response.status_code == 400, response.text
    error = response.json()["error"]
    assert error["code"] == "INVALID_PROVIDER_OPTION"
    assert "shell_command" in error["message"]
    assert "context_window_tokens" in error["message"]


# ---------------------------------------------------------------------------
# CR-002：上下文窗口 2048~1048576
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("value", [2048, 262144, 1048576])
def test_cr002_context_window_bounds_accepted(client, admin_headers, value):
    body = _preset_body(name=f"ctx-{value}", options={
        "context_window_tokens": value, "timeout_ms": 5000,
    })
    response = client.post("/api/v1/provider-presets", json=body, headers=admin_headers)
    assert response.status_code == 201, response.text
    assert response.json()["data"]["options"]["context_window_tokens"] == value


@pytest.mark.parametrize("value", [2047, 1048577])
def test_cr002_context_window_out_of_range(client, admin_headers, value):
    body = _preset_body(name=f"ctx-bad-{value}", options={
        "context_window_tokens": value, "timeout_ms": 5000,
    })
    response = client.post("/api/v1/provider-presets", json=body, headers=admin_headers)
    assert response.status_code == 400, response.text
    error = response.json()["error"]
    assert error["code"] == "INVALID_PROVIDER_OPTION"
    assert "2048~1048576" in error["message"]


def test_cr002_timeout_ms_bounds(client, admin_headers):
    too_small = client.post(
        "/api/v1/provider-presets",
        json=_preset_body(name="timeout-small", options={"timeout_ms": 999}),
        headers=admin_headers,
    )
    assert too_small.status_code == 400
    assert "timeout_ms" in too_small.json()["error"]["message"]
    too_big = client.post(
        "/api/v1/provider-presets",
        json=_preset_body(name="timeout-big", options={"timeout_ms": 600001}),
        headers=admin_headers,
    )
    assert too_big.status_code == 400


def test_cr002_openapi_contract_carries_options_schema(client):
    """契约（OpenAPI）必须声明 PV-003 一等字段与 1M 上限。"""
    spec = client.get("/openapi.json").json()
    options = spec["components"]["schemas"]["ProviderPresetCreate"]["properties"]["options"]
    props = options["properties"]
    assert props["context_window_tokens"]["maximum"] == 1048576
    assert props["context_window_tokens"]["minimum"] == 2048
    assert props["timeout_ms"]["maximum"] == 600000
    assert props["timeout_ms"]["minimum"] == 1000
    assert "context_window" not in props
    assert "timeout_seconds" not in props


# ---------------------------------------------------------------------------
# CR-001：密钥策略
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("value", ["k", "1", "sk-短密钥", "a" * 4096])
def test_cr001_secret_any_length(client, admin_headers, monkeypatch, value):
    monkeypatch.setenv("FA_MASTER_KEY", "unit-test-master-key-with-32-characters!!")
    from console.security import secretbox

    secretbox.reset_key_cache()
    response = client.post(
        "/api/v1/secrets",
        json={"name": f"anylen-{len(value)}", "value": value},
        headers=admin_headers,
    )
    assert response.status_code == 201, response.text
    assert value not in response.text  # 不回显明文


def test_cr001_empty_secret_value_rejected_with_guidance(client, admin_headers, monkeypatch):
    """空字符串不是"无密钥"：应显式提示不绑定密钥引用，而不是长度错误。"""
    monkeypatch.setenv("FA_MASTER_KEY", "unit-test-master-key-with-32-characters!!")
    from console.security import secretbox

    secretbox.reset_key_cache()
    response = client.post(
        "/api/v1/secrets", json={"name": "empty.key", "value": ""}, headers=admin_headers,
    )
    assert response.status_code == 400, response.text
    error = response.json()["error"]
    assert error["code"] == "SECRET_VALUE_REQUIRED"
    assert "不绑定" in error["message"]


def test_cr001_provider_without_secret(client, admin_headers):
    """本地模型不需要密钥：secret_ref_id 缺省/None 均可创建，且序列化标记未配置。"""
    omitted = client.post(
        "/api/v1/provider-presets",
        json={
            "name": "local-omitted",
            "base_url": "http://127.0.0.1:8090/v1",
            "model_id": "local-model",
            "options": {"context_window_tokens": 8192, "timeout_ms": 30000},
        },
        headers=admin_headers,
    )
    assert omitted.status_code == 201, omitted.text
    data = omitted.json()["data"]
    assert data["secret_ref_id"] is None
    assert data["secret_configured"] is False

    explicit_null = client.post(
        "/api/v1/provider-presets",
        json={**_preset_body(name="local-null"), "secret_ref_id": None},
        headers=admin_headers,
    )
    assert explicit_null.status_code == 201, explicit_null.text
    assert explicit_null.json()["data"]["secret_configured"] is False


def test_cr001_provider_with_one_char_secret(client, admin_headers, monkeypatch):
    monkeypatch.setenv("FA_MASTER_KEY", "unit-test-master-key-with-32-characters!!")
    from console.security import secretbox

    secretbox.reset_key_cache()
    secret = client.post(
        "/api/v1/secrets", json={"name": "one.char", "value": "k"}, headers=admin_headers,
    )
    assert secret.status_code == 201, secret.text
    secret_id = secret.json()["data"]["id"]

    created = client.post(
        "/api/v1/provider-presets",
        json={**_preset_body(name="with-one-char"), "secret_ref_id": secret_id},
        headers=admin_headers,
    )
    assert created.status_code == 201, created.text
    data = created.json()["data"]
    assert data["secret_configured"] is True
    assert "k" not in json.dumps(data.get("options"))  # 密钥不进 options


def test_cr001_unknown_secret_ref_rejected(client, admin_headers):
    response = client.post(
        "/api/v1/provider-presets",
        json={**_preset_body(name="bad-secret-ref"), "secret_ref_id": "not-exist"},
        headers=admin_headers,
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "SECRET_NOT_FOUND"


# ---------------------------------------------------------------------------
# CR-003：模型发现端点
# ---------------------------------------------------------------------------
def _install_transport(client, handler) -> None:
    """注入 httpx.MockTransport：只替换「到上游的网络层」，Console 路由/鉴权/审计全真实。"""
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


def test_cr003_discover_models_without_key(client, admin_headers):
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


def test_cr003_discover_models_with_inline_short_key(client, admin_headers):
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
    # 明文密钥不得回显
    assert "Bearer k" not in response.text


def test_cr003_discover_models_with_secret_ref(client, admin_headers, monkeypatch):
    monkeypatch.setenv("FA_MASTER_KEY", "unit-test-master-key-with-32-characters!!")
    from console.security import secretbox

    secretbox.reset_key_cache()
    secret = client.post(
        "/api/v1/secrets", json={"name": "disc.key", "value": "k"}, headers=admin_headers,
    )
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


def test_cr003_discover_models_by_preset(client, admin_headers, monkeypatch):
    monkeypatch.setenv("FA_MASTER_KEY", "unit-test-master-key-with-32-characters!!")
    from console.security import secretbox

    secretbox.reset_key_cache()
    secret = client.post(
        "/api/v1/secrets", json={"name": "preset.key", "value": "k"}, headers=admin_headers,
    )
    secret_id = secret.json()["data"]["id"]
    preset = client.post(
        "/api/v1/provider-presets",
        json={**_preset_body(name="discover-by-preset"), "secret_ref_id": secret_id},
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


def test_cr003_discover_models_requires_base_url_or_preset(client, admin_headers):
    response = client.post(
        "/api/v1/provider-presets/discover-models", json={}, headers=admin_headers,
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "DISCOVERY_TARGET_REQUIRED"


@pytest.mark.parametrize(
    "status_code,error_code,http_status",
    [
        (401, "PROVIDER_DISCOVERY_UNAUTHORIZED", 400),
        (403, "PROVIDER_DISCOVERY_UNAUTHORIZED", 400),
        (500, "PROVIDER_DISCOVERY_UPSTREAM_ERROR", 502),
        (429, "PROVIDER_DISCOVERY_UPSTREAM_ERROR", 502),
    ],
)
def test_cr003_discover_models_upstream_errors(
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
def test_cr003_discover_models_network_errors(client, admin_headers, exc):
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


def test_cr003_discover_models_read_timeout(client, admin_headers):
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
def test_cr003_discover_models_incompatible_upstream(client, admin_headers, body):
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


def test_cr003_discover_models_permission_config_editor(client, seeded):
    """config_editor+ 可用；tester/viewer 无写权限被拒。"""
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


def test_cr003_discover_models_audited_without_secret(client, admin_headers):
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


def test_cr003_discover_models_failure_audited(client, admin_headers):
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
    assert any(e["outcome"] == "failure" and e["detail"].get("error_code")
               == "PROVIDER_DISCOVERY_UNAUTHORIZED" for e in items)


def test_cr003_discover_models_rejects_userinfo_url(client, admin_headers):
    response = client.post(
        "/api/v1/provider-presets/discover-models",
        json={"base_url": "http://user:pass@mock-llm:8090/v1"},
        headers=admin_headers,
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INVALID_URL"


def test_cr003_discover_models_custom_adapter_kind_still_uses_models_path(
    client, admin_headers
):
    """base_url 已含 /v1 时不得重复拼接；末尾斜杠被归一。"""
    seen: list[httpx.Request] = []
    _install_transport(client, _models_handler(seen))
    response = client.post(
        "/api/v1/provider-presets/discover-models",
        json={"base_url": "http://mock-llm:8090/v1/"},
        headers=admin_headers,
    )
    assert response.status_code == 200, response.text
    assert str(seen[0].url) == "http://mock-llm:8090/v1/models"


def test_admin_login_headers_still_work(client, admin_headers):
    """冒烟：确认本文件夹具与全局 conftest 一致（防止跨文件按错误方式登录）。"""
    me = client.get("/api/v1/auth/me", headers={**admin_headers, "Origin": ORIGIN})
    assert me.status_code == 200
    assert me.json()["data"]["username"] == "admin"
    assert ADMIN_PASSWORD
