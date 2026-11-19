"""B-06 资源 CRUD：权限、审计、版本化、防目录穿越、MCP 发现缓存/白名单/风险分级。"""

from __future__ import annotations

import json

import pytest

from tests.conftest import ORIGIN, VIEWER_PASSWORD, auth_headers, login


def _create_profile(client, headers, slug="contract-bot"):
    response = client.post(
        "/api/v1/profiles",
        json={"name": "合同助手", "slug": slug, "description": "合同问答"},
        headers=headers,
    )
    assert response.status_code == 201, response.text
    return response.json()["data"]


def test_profile_artifact_versioning(client, admin_headers):
    profile = _create_profile(client, admin_headers)
    base = f"/api/v1/profiles/{profile['id']}/artifacts"

    first = client.post(base, json={"kind": "SOUL", "body": "# SOUL v1"}, headers=admin_headers)
    assert first.status_code == 201, first.text
    assert first.json()["data"]["path"] == "SOUL.md"
    assert first.json()["data"]["version"] == 1

    second = client.post(base, json={"kind": "SOUL", "body": "# SOUL v2"}, headers=admin_headers)
    assert second.status_code == 201
    assert second.json()["data"]["version"] == 2
    assert second.json()["data"]["sha256"] != first.json()["data"]["sha256"]

    skill = client.post(
        base,
        json={"kind": "SKILL", "path": "skills/search.md", "body": "search skill"},
        headers=admin_headers,
    )
    assert skill.status_code == 201

    latest = client.get(base, headers=admin_headers)
    assert latest.status_code == 200
    items = latest.json()["items"]
    assert {(item["kind"], item["version"]) for item in items} == {("SOUL", 2), ("SKILL", 1)}
    assert "body" not in items[0] or items[0].get("body") is None

    all_versions = client.get(f"{base}?latest_only=false&include_body=true", headers=admin_headers)
    assert all_versions.json()["total"] == 3
    soul_v1 = next(i for i in all_versions.json()["items"] if i["kind"] == "SOUL" and i["version"] == 1)
    assert soul_v1["body"] == "# SOUL v1"


@pytest.mark.parametrize(
    "path",
    ["../etc/passwd", "/etc/passwd", "skills/../../secret.md", "C:/windows/x.md",
     "skills//x.md", "skills/./x.md", "skills\\x.md"],
)
def test_artifact_path_traversal_rejected(client, admin_headers, path):
    profile = _create_profile(client, admin_headers, slug="traversal-bot")
    response = client.post(
        f"/api/v1/profiles/{profile['id']}/artifacts",
        json={"kind": "SKILL", "path": path, "body": "x"},
        headers=admin_headers,
    )
    assert response.status_code in {400, 422}, response.text
    assert response.json()["error"]["code"].startswith("ARTIFACT_PATH")


def test_provider_preset_whitelist_and_secret_masking(client, admin_headers, monkeypatch):
    monkeypatch.setenv("FA_MASTER_KEY", "unit-test-master-key-with-32-characters!!")
    from console.security import secretbox

    secretbox.reset_key_cache()
    secret = client.post(
        "/api/v1/secrets", json={"name": "provider.key", "value": "sk-test-1234567890"},
        headers=admin_headers,
    )
    assert secret.status_code == 201, secret.text
    secret_id = secret.json()["data"]["id"]

    ok = client.post(
        "/api/v1/provider-presets",
        json={
            "name": "llama-local",
            "base_url": "http://llama.local:8080/v1",
            "model_id": "qwen2.5-27b",
            "provider_kind": "openai_compatible",
            "options": {
                "vendor": "llama_cpp",
                "max_tokens": 512,
                "temperature": 0.1,
                "context_window": 32768,
                "extra_params": {"top_k": 20, "repeat_penalty": 1.05},
            },
            "secret_ref_id": secret_id,
        },
        headers=admin_headers,
    )
    assert ok.status_code == 201, ok.text
    data = ok.json()["data"]
    assert data["vendor"] == "llama_cpp"
    assert data["secret_configured"] is True
    assert "sk-test-1234567890" not in ok.text
    assert data["capabilities"]["streaming"] == "verified"

    for bad_options, code in [
        ({"extra_params": {"api_key": "leak"}}, "PROVIDER_EXTRA_PARAM_REJECTED"),
        ({"extra_params": {"shell_command": "rm -rf /"}}, "PROVIDER_EXTRA_PARAM_REJECTED"),
        ({"temperature": 9}, "INVALID_PROVIDER_OPTION"),
        ({"unknown_option": 1}, "INVALID_PROVIDER_OPTION"),
    ]:
        bad = client.post(
            "/api/v1/provider-presets",
            json={
                "name": f"bad-{code}-{len(str(bad_options))}",
                "base_url": "http://llama.local:8080/v1",
                "model_id": "m",
                "options": bad_options,
            },
            headers=admin_headers,
        )
        assert bad.status_code == 400, bad.text
        assert bad.json()["error"]["code"] == code


def test_mcp_discovery_cache_whitelist_and_risk(client, admin_headers):
    created = client.post(
        "/api/v1/mcp-servers",
        json={
            "name": "mock-mcp",
            "transport": "http",
            "endpoint": "http://mock-mcp:8091",
            "risk_level": "read_only",
            "settings": {"allowed_tools": ["search_docs"], "call_timeout_ms": 5000},
        },
        headers=admin_headers,
    )
    assert created.status_code == 201, created.text
    server_id = created.json()["data"]["id"]

    async def fake_fetcher(endpoint: str, timeout: float):  # noqa: ANN001
        assert endpoint == "http://mock-mcp:8091"
        return [
            {"name": "search_docs", "description": "搜索", "_meta": {"read_only": True}},
            {"name": "create_ticket", "description": "建单",
             "_meta": {"read_only": False, "risk_level": "business_write"}},
        ]

    client.app.state.mcp_fetcher = fake_fetcher
    first = client.post(f"/api/v1/mcp-servers/{server_id}/discover", headers=admin_headers)
    assert first.status_code == 200, first.text
    data = first.json()["data"]
    assert data["tool_cache_version"] == 1
    assert {t["name"] for t in data["tools"]} == {"search_docs", "create_ticket"}
    # 发现写工具 → 服务端风险等级自动升级
    assert data["risk_level"] == "business_write"
    allowed = {t["name"]: t["allowed"] for t in data["tools"]}
    assert allowed["search_docs"] is True and allowed["create_ticket"] is False

    # 白名单收紧后再次发现：缓存版本递增，工具仍被标记为不可见
    patched = client.patch(
        f"/api/v1/mcp-servers/{server_id}",
        json={"settings": {"allowed_tools": ["search_docs"], "call_timeout_ms": 5000}},
        headers=admin_headers,
    )
    assert patched.status_code == 200
    second = client.post(f"/api/v1/mcp-servers/{server_id}/discover", headers=admin_headers)
    assert second.json()["data"]["tool_cache_version"] == 2

    # M-03：stdio 传输在 V1 不交付 → Schema 层直接拒绝（不再"存得下、永远用不了"）
    stdio = client.post(
        "/api/v1/mcp-servers",
        json={"name": "stdio-mcp", "transport": "stdio",
              "settings": {"command": "python", "args": ["-m", "mocks.mock_mcp"]}},
        headers=admin_headers,
    )
    assert stdio.status_code == 400, stdio.text
    assert stdio.json()["error"]["code"] == "VALIDATION_ERROR"
    assert "stdio" in json.dumps(stdio.json(), ensure_ascii=False)

    patched_transport = client.patch(
        f"/api/v1/mcp-servers/{server_id}", json={"transport": "stdio"}, headers=admin_headers
    )
    assert patched_transport.status_code == 400
    assert patched_transport.json()["error"]["code"] == "VALIDATION_ERROR"


def test_mcp_stdio_settings_validation_kept_for_legacy_rows(client, admin_headers):
    """M-03：即使 Schema 禁用 stdio，服务层的命令/参数白名单校验仍需保留（历史数据/内部调用）。"""
    from console.api.errors import ApiError
    from console.services.resource_service import validate_mcp_settings

    with pytest.raises(ApiError) as command_rejected:
        validate_mcp_settings("stdio", {"command": "bash", "args": ["-c", "rm -rf /"]})
    assert command_rejected.value.code == "MCP_COMMAND_REJECTED"

    with pytest.raises(ApiError) as args_rejected:
        validate_mcp_settings("stdio", {"command": "python", "args": ["-c", "x; rm -rf /"]})
    assert args_rejected.value.code == "MCP_ARGS_REJECTED"

    # 合法 stdio 配置仍可通过服务层校验（供后续版本实现 stdio 时复用）
    cleaned = validate_mcp_settings("stdio", {"command": "python", "args": ["-m", "mocks.mock_mcp"]})
    assert cleaned["command"] == "python"


def test_channel_settings_validation(client, admin_headers):
    ok = client.post(
        "/api/v1/channels",
        json={"name": "wecom-main", "channel_type": "wecom",
              "settings": {"bot_id": "bot-1", "allowed_users": ["zhangsan"],
                           "allowed_groups": ["group-1"], "require_mention": True,
                           "max_segment_chars": 1200, "write_approval_required": True}},
        headers=admin_headers,
    )
    assert ok.status_code == 201, ok.text
    assert ok.json()["data"]["settings"]["require_mention"] is True

    bad = client.post(
        "/api/v1/channels",
        json={"name": "wecom-bad", "channel_type": "wecom",
              "settings": {"shell_command": "rm -rf /"}},
        headers=admin_headers,
    )
    assert bad.status_code == 400
    assert bad.json()["error"]["code"] == "INVALID_CHANNEL_SETTING"

    bad_segment = client.post(
        "/api/v1/channels",
        json={"name": "wecom-bad2", "channel_type": "wecom",
              "settings": {"max_segment_chars": 999999}},
        headers=admin_headers,
    )
    assert bad_segment.status_code == 400


def test_viewer_cannot_write_resources(client, admin_headers):
    viewer_headers = auth_headers(login(client, "viewer", VIEWER_PASSWORD))
    response = client.post(
        "/api/v1/profiles",
        json={"name": "x", "slug": "x-bot"},
        headers=viewer_headers,
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "FORBIDDEN"
    # 只读列表允许
    assert client.get("/api/v1/profiles", headers=viewer_headers).status_code == 200


def test_resource_writes_are_audited(client, admin_headers):
    profile = _create_profile(client, admin_headers, slug="audited-bot")
    events = client.get(
        "/api/v1/audit-events?action=profile.create", headers=admin_headers
    )
    assert events.status_code == 200
    matched = [e for e in events.json()["items"] if e["target_id"] == profile["id"]]
    assert matched and matched[0]["outcome"] == "success"


def test_audit_denied_is_recorded(client, admin_headers):
    viewer_headers = auth_headers(login(client, "viewer", VIEWER_PASSWORD))
    denied = client.post("/api/v1/mcp-servers", json={"name": "x", "transport": "http",
                                                     "endpoint": "http://x"},
                         headers=viewer_headers)
    assert denied.status_code == 403
    # 重新以 admin 登录（TestClient 的 cookie 会被 viewer 登录覆盖）
    from tests.conftest import ADMIN_PASSWORD

    admin_again = auth_headers(login(client, "admin", ADMIN_PASSWORD))
    events = client.get("/api/v1/audit-events?action=authorization.denied", headers=admin_again)
    assert events.status_code == 200
    assert any(e["outcome"] == "denied" for e in events.json()["items"])
