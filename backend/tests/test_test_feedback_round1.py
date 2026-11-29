"""BUG-001 / CR-001 / CR-002 回归用例（测试反馈第 1 轮）。

- BUG-001：ProviderPreset 的 PV-003 标准配置项（context_window_tokens / timeout_ms）
  是**一等字段**，不能落进 PV-004 额外参数白名单被判"未知选项"；
- CR-001：Provider 允许无密钥，密钥无最小长度限制；
- CR-002：context_window_tokens 上限 1M（2048~1048576）。

CR-003（模型发现端点）用例见 ``tests/test_provider_discovery.py``。
"""

from __future__ import annotations

import json

import pytest

from tests.confirm_helpers import confirmed
from tests.conftest import ADMIN_PASSWORD, ORIGIN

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
    """前端真实负载必须被接受，且响应保持规范字段名。"""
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


def test_bug001_patch_accepts_canonical_options(client, admin_headers):
    """PATCH 走同一条校验链：规范字段可更新，别名同样可读。"""
    created = client.post(
        "/api/v1/provider-presets",
        json=_preset_body(name="patch-canonical"), headers=admin_headers,
    )
    assert created.status_code == 201, created.text
    preset_id = created.json()["data"]["id"]
    patched = client.patch(
        f"/api/v1/provider-presets/{preset_id}",
        json={"options": {"context_window_tokens": 1048576, "timeout_ms": 600000}},
        headers=admin_headers,
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["data"]["options"]["context_window_tokens"] == 1048576
    assert patched.json()["data"]["options"]["timeout_ms"] == 600000


def test_bug001_legacy_stored_options_read_as_canonical(client, admin_headers):
    """历史行（存的是 context_window/timeout_seconds）读出来必须是规范字段。"""
    from console.db.models import ProviderPreset

    factory = client.app.state.session_factory
    with factory() as session:
        session.add(
            ProviderPreset(
                id="legacy-preset-1", name="legacy-stored",
                base_url="http://llama.local:8080/v1", model_id="qwen2.5-27b",
                provider_kind="openai_compatible",
                options_json=json.dumps({"vendor": "llama_cpp", "context_window": 16384,
                                         "timeout_seconds": 30}),
                secret_ref_id=None,
                created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z",
            )
        )
        session.commit()

    response = client.get("/api/v1/provider-presets/legacy-preset-1", headers=admin_headers)
    assert response.status_code == 200, response.text
    options = response.json()["data"]["options"]
    assert options["context_window_tokens"] == 16384
    assert options["timeout_ms"] == 30000
    assert "context_window" not in options
    assert "timeout_seconds" not in options


# ---------------------------------------------------------------------------
# CR-002：上下文窗口 2K（2048）~1M（1048576）（v1.3 B4 文案双写人类口径）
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
    assert "2K（2048）~1M（1048576）" in error["message"], error["message"]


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
    # 明文不回显：响应里没有 value 字段值
    assert response.json()["data"].get("value") is None
    assert f'"value": "{value}"' not in response.text


def test_cr001_empty_secret_value_rejected_with_guidance(client, admin_headers, monkeypatch):
    """空字符串不是"无密钥"：显式提示不绑定密钥引用，而不是长度错误。"""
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


def test_cr001_secret_rotate_allows_short_value(client, admin_headers, monkeypatch):
    monkeypatch.setenv("FA_MASTER_KEY", "unit-test-master-key-with-32-characters!!")
    from console.security import secretbox

    secretbox.reset_key_cache()
    created = client.post(
        "/api/v1/secrets", json={"name": "rotate.short", "value": "long-enough-value"},
        headers=admin_headers,
    )
    assert created.status_code == 201, created.text
    secret_id = created.json()["data"]["id"]
    gate = confirmed(client, admin_headers, action="secret.rotate", target_type="secret",
                     target_id=secret_id, intent={"value": "x"})
    rotated = client.post(
        f"/api/v1/secrets/{secret_id}/rotate", json={"value": "x"},
        headers={**admin_headers, **gate},
    )
    assert rotated.status_code == 200, rotated.text
    assert rotated.json()["data"]["rotated_at"]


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
    # 密钥只以引用形式存在，不进 options、不回显
    assert "secret_value" not in data
    assert "value" not in data.get("options", {})


def test_cr001_unknown_secret_ref_rejected(client, admin_headers):
    response = client.post(
        "/api/v1/provider-presets",
        json={**_preset_body(name="bad-secret-ref"), "secret_ref_id": "not-exist"},
        headers=admin_headers,
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "SECRET_NOT_FOUND"


def test_admin_login_headers_still_work(client, admin_headers):
    """冒烟：确认本文件夹具与全局 conftest 一致。"""
    me = client.get("/api/v1/auth/me", headers={**admin_headers, "Origin": ORIGIN})
    assert me.status_code == 200
    assert me.json()["data"]["username"] == "admin"
    assert ADMIN_PASSWORD
