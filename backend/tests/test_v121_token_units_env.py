"""v1.2.1 TOKEN-UNITS-ENV：token 上限 env 可配置 + K/M 单位输入（人类批准 t_f9c88ee8）。

人类批准的三条增强：

1. 上限改 ``.env`` 可配置：
   - ``FA_CONFIG_MAX_INPUT_TOKENS``（``provider.context_window`` 上限，默认 1048576 = 1M）
   - ``FA_CONFIG_MAX_OUTPUT_TOKENS``（``provider.max_tokens`` 上限，默认 393216 = 384K）
2. 配 provider 时最大输入/输出 token 允许 M/K 单位（不分大小写），减少输入错误；
3. 单位口径是二进制：**K = 1024、M = 1048576**（与 ``384K = 393216``、``1M = 1048576``
   的人类直觉一致）。

本文件锁的证伪点（基线 ``f899870`` 上全红：上限是 131072 的静态常量、单位字符串一律
「类型非法」）：

- 解析表：``1M`` / ``262k`` / ``384K`` / ``1.5M`` / 整数 / 纯数字字符串；
- 非法单位（``1G`` / ``abc`` / ``-1k`` / 空串）→ 明确校验错误，且**只有一条**中文文案
  （不再重复 schema 的英文正则串）；
- 超 env 上限拒（validate 与 Provider Preset API 两条链路都拒）；
- **改 env 上限实时生效**（同一进程里 setenv 后下一条请求按新上限判）；
- 存储恒为 int（模板/版本写入后回读是 int，不是 ``"262k"``）；
- 纯整数路径完全向后兼容（1 / 1024 / 32768 / 131072 仍合法）。
"""

from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient

from console.services.config_service import validate_config_body
from shared.protocols import providers as provider_protocols
from shared.protocols.config_schema import (
    RUNTIME_CONFIG_SCHEMA,
    config_errors,
    default_runtime_config,
    normalize_token_units,
    sync_token_bounds,
    token_unit_errors,
)
from shared.protocols.providers import (
    DEFAULT_MAX_INPUT_TOKENS,
    DEFAULT_MAX_OUTPUT_TOKENS,
    ENV_MAX_INPUT_TOKENS,
    ENV_MAX_OUTPUT_TOKENS,
    TokenUnitError,
    parse_token_limit,
)

KIB = 1024
MIB = 1024 * 1024


@pytest.fixture(autouse=True)
def _default_token_env(monkeypatch: pytest.MonkeyPatch, tmp_path):
    """默认口径：两个 env 覆盖都清掉（宿主机若设了别的上限，结论会被带偏）。

    t_9bd98757：providers 现在还会现读 ``.env``（``FA_CONFIG_ENV_FILE``），这里指向一个
    不存在的文件，保证用例只依赖显式 setenv 的值。
    """
    from shared.protocols.env_source import ENV_FILE_VAR, reset_env_file_cache

    monkeypatch.delenv(ENV_MAX_INPUT_TOKENS, raising=False)
    monkeypatch.delenv(ENV_MAX_OUTPUT_TOKENS, raising=False)
    monkeypatch.setenv(ENV_FILE_VAR, str(tmp_path / "no-such.env"))
    reset_env_file_cache()
    sync_token_bounds()


@pytest.fixture()
def app(settings):
    from console.main import create_app

    settings.control_enabled = False
    return create_app(settings)


@pytest.fixture()
def client(seeded):
    with TestClient(seeded, base_url="http://testserver") as test_client:
        yield test_client


def _full_config(**provider_fields) -> dict:
    body = default_runtime_config()
    body["provider"].update(provider_fields)
    return body


# ---------------------------------------------------------------------------
# 1) 单位解析表（K=1024 / M=1048576，不分大小写）
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("1M", 1 * MIB),
        ("1m", 1 * MIB),
        ("262k", 262 * KIB),
        ("384K", 384 * KIB),
        ("1.5M", 1572864),
        ("1024", 1024),
        (1024, 1024),
        (1048576.0, 1048576),
        ("  262k  ", 262 * KIB),
    ],
)
def test_parse_token_limit_accepts_ints_and_units(raw, expected):
    assert parse_token_limit(raw) == expected


def test_parse_token_limit_matches_human_table():
    """人类口径对账：384K=393216、1M=1048576（不是 1000 进制）。"""
    assert parse_token_limit("384K") == 393216
    assert parse_token_limit("1M") == 1048576
    assert parse_token_limit("262k") == 268288


@pytest.mark.parametrize("raw", ["1G", "abc", "-1k", "", "  ", "1.5", "1mB", True, None, [1]])
def test_parse_token_limit_rejects_illegal_values(raw):
    with pytest.raises(TokenUnitError):
        parse_token_limit(raw)


# ---------------------------------------------------------------------------
# 2) 默认上限（env 未设置）
# ---------------------------------------------------------------------------
def test_defaults_are_1m_input_and_384k_output():
    assert provider_protocols.max_input_tokens() == 1048576
    assert provider_protocols.max_output_tokens() == 393216
    assert provider_protocols.max_tokens_range() == (1, 393216)
    assert provider_protocols.context_window_tokens_range() == (2048, 1048576)
    assert provider_protocols.runtime_context_window_range() == (1024, 1048576)
    assert (DEFAULT_MAX_INPUT_TOKENS, DEFAULT_MAX_OUTPUT_TOKENS) == (1048576, 393216)


# ---------------------------------------------------------------------------
# 3) 配置 Schema：接受单位字符串、非法单位单一文案、整数兼容
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("field", "raw"),
    [("max_tokens", "262k"), ("max_tokens", "384K"), ("context_window", "1M"), ("context_window", "262k")],
)
def test_validate_config_body_accepts_unit_strings(field, raw):
    outcome = validate_config_body({"provider": {field: raw}}, partial=True)
    assert outcome.valid is True, outcome.errors


def test_validate_config_body_accepts_units_in_full_config():
    body = _full_config(max_tokens="262k", context_window="1M")
    errors = config_errors(body)
    assert errors == [], errors


def test_normalize_token_units_returns_int_copy():
    body = {"provider": {"max_tokens": "384K", "context_window": "1M", "base_url": "http://x/v1"}}
    normalized, errors = normalize_token_units(body)
    assert errors == []
    assert normalized["provider"]["max_tokens"] == 393216
    assert normalized["provider"]["context_window"] == 1048576
    # 不原地改入参（调用方决定是否落库）
    assert body["provider"]["max_tokens"] == "384K"
    assert body["provider"]["context_window"] == "1M"


@pytest.mark.parametrize("raw", ["1G", "abc", "-1k", "1.5"])
def test_validate_config_body_rejects_illegal_units_with_single_message(raw):
    outcome = validate_config_body({"provider": {"max_tokens": raw}}, partial=True)
    assert outcome.valid is False
    # 一处错误一种说法：不出现 schema 的英文 pattern 文案
    assert len(outcome.errors) == 1, outcome.errors
    assert outcome.errors[0].startswith("provider/max_tokens:")
    assert "K/M" in outcome.errors[0]
    assert token_unit_errors({"provider": {"max_tokens": raw}}) == outcome.errors


def test_validate_config_body_rejects_unit_over_default_ceiling():
    """384.5K = 393728 > 393216：单位换算后仍要过 maximum（文案沿用 schema 同源）。"""
    outcome = validate_config_body({"provider": {"max_tokens": "384.5K"}}, partial=True)
    assert outcome.valid is False, outcome.errors
    assert any(
        "provider/max_tokens" in text and "393728" in text and "393216" in text
        for text in outcome.errors
    ), outcome.errors


@pytest.mark.parametrize("raw", [0, "0k"])
def test_minimum_still_binds_after_normalization(raw):
    outcome = validate_config_body({"provider": {"max_tokens": raw}}, partial=True)
    assert outcome.valid is False, outcome.errors
    assert any("provider/max_tokens" in text for text in outcome.errors), outcome.errors


@pytest.mark.parametrize("value", [1, 1024, 32768, 131072, 393216])
def test_integer_path_is_backward_compatible(value):
    outcome = validate_config_body({"provider": {"max_tokens": value}}, partial=True)
    assert outcome.valid is True, outcome.errors


# ---------------------------------------------------------------------------
# 4) env 上限：读取、实时生效、非法 env 回落默认
# ---------------------------------------------------------------------------
def test_env_overrides_are_read_each_call(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv(ENV_MAX_OUTPUT_TOKENS, "524288")
    monkeypatch.setenv(ENV_MAX_INPUT_TOKENS, "262144")
    assert provider_protocols.max_output_tokens() == 524288
    assert provider_protocols.max_input_tokens() == 262144
    assert provider_protocols.max_tokens_range() == (1, 524288)
    assert provider_protocols.context_window_tokens_range() == (2048, 262144)


def test_env_override_moves_validate_ceiling_live(monkeypatch: pytest.MonkeyPatch):
    """同一个进程内改 env → 下一条 validate 立刻按新上限判（不需重导入/重启）。"""
    monkeypatch.setenv(ENV_MAX_OUTPUT_TOKENS, "524288")
    sync_token_bounds()

    contract = RUNTIME_CONFIG_SCHEMA["properties"]["provider"]["properties"]["max_tokens"]
    assert contract["maximum"] == 524288

    accepted = validate_config_body({"provider": {"max_tokens": "500K"}}, partial=True)
    assert accepted.valid is True, accepted.errors

    rejected = validate_config_body({"provider": {"max_tokens": "1M"}}, partial=True)
    assert rejected.valid is False, rejected.errors
    assert any(
        "provider/max_tokens" in text and "1048576" in text and "524288" in text
        for text in rejected.errors
    ), rejected.errors


def test_env_override_moves_input_ceiling_live(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv(ENV_MAX_INPUT_TOKENS, "262144")
    sync_token_bounds()

    assert validate_config_body({"provider": {"context_window": "256k"}}, partial=True).valid is True
    rejected = validate_config_body({"provider": {"context_window": "1M"}}, partial=True)
    assert rejected.valid is False, rejected.errors
    assert any("provider/context_window" in text for text in rejected.errors), rejected.errors


@pytest.mark.parametrize("bad", ["abc", "0", "-1024", "12.5"])
def test_invalid_env_value_falls_back_to_default(monkeypatch: pytest.MonkeyPatch, bad):
    """env 写错是 fail-safe：回落默认上限（收紧方向）+ 不再放行任意大。"""
    monkeypatch.setenv(ENV_MAX_OUTPUT_TOKENS, bad)
    assert provider_protocols.max_output_tokens() == DEFAULT_MAX_OUTPUT_TOKENS
    monkeypatch.setenv(ENV_MAX_INPUT_TOKENS, bad)
    assert provider_protocols.max_input_tokens() == DEFAULT_MAX_INPUT_TOKENS


# ---------------------------------------------------------------------------
# 5) 存储恒为 int（模板 / 版本写入口径）
# ---------------------------------------------------------------------------
def test_template_body_stored_as_int(client, admin_headers):
    name = f"token-units-template-{uuid.uuid4().hex[:8]}"
    created = client.post(
        "/api/v1/config-templates",
        json={
            "name": name,
            "scope_type": "global",
            "scope_id": "",
            "body": _full_config(max_tokens="262k", context_window="1M"),
        },
        headers=admin_headers,
    )
    assert created.status_code == 201, created.text
    template_id = created.json()["data"]["id"]

    readback = client.get(f"/api/v1/config-templates/{template_id}", headers=admin_headers)
    assert readback.status_code == 200, readback.text
    stored = readback.json()["data"]["body"]["provider"]
    assert stored["max_tokens"] == 268288
    assert stored["context_window"] == 1048576
    assert isinstance(stored["max_tokens"], int)
    assert isinstance(stored["context_window"], int)


def test_version_body_stored_as_int(client, admin_headers):
    name = f"token-units-version-{uuid.uuid4().hex[:8]}"
    template = client.post(
        "/api/v1/config-templates",
        json={"name": name, "scope_type": "global", "scope_id": "", "body": _full_config()},
        headers=admin_headers,
    )
    assert template.status_code == 201, template.text
    template_id = template.json()["data"]["id"]

    version = client.post(
        "/api/v1/config-versions",
        json={
            "template_id": template_id,
            "body": _full_config(max_tokens="384K", context_window="512k"),
            "change_summary": "单位字符串落库归一为 int",
        },
        headers=admin_headers,
    )
    assert version.status_code == 201, version.text
    version_id = version.json()["data"]["id"]
    # 创建响应本身就是归一后的 body
    created_body = version.json()["data"]["body"]["provider"]
    assert created_body["max_tokens"] == 393216
    assert created_body["context_window"] == 524288

    listed = client.get(
        f"/api/v1/config-versions?template_id={template_id}", headers=admin_headers
    )
    assert listed.status_code == 200, listed.text
    items = listed.json()["items"]
    matched = next(item for item in items if item["id"] == version_id)
    assert matched["body"]["provider"]["max_tokens"] == 393216
    assert matched["body"]["provider"]["context_window"] == 524288


# ---------------------------------------------------------------------------
# 6) 真实 HTTP 链路：单位字符串 validate + publish；超限被 validate 拦
# ---------------------------------------------------------------------------
def test_http_validate_and_publish_with_units(client, admin_headers):
    name = f"token-units-publish-{uuid.uuid4().hex[:8]}"
    template = client.post(
        "/api/v1/config-templates",
        json={"name": name, "scope_type": "global", "scope_id": "", "body": _full_config()},
        headers=admin_headers,
    )
    assert template.status_code == 201, template.text
    template_id = template.json()["data"]["id"]

    version = client.post(
        "/api/v1/config-versions",
        json={
            "template_id": template_id,
            "body": _full_config(max_tokens="262k", context_window="1M"),
            "change_summary": "K/M 单位输入可发布",
        },
        headers=admin_headers,
    )
    assert version.status_code == 201, version.text
    version_id = version.json()["data"]["id"]

    validated = client.post(
        f"/api/v1/config-versions/{version_id}/validate", headers=admin_headers
    )
    assert validated.status_code == 200, validated.text
    assert validated.json()["data"]["valid"] is True, validated.text

    published = client.post(
        f"/api/v1/config-versions/{version_id}/publish", headers=admin_headers
    )
    assert published.status_code == 200, published.text
    assert published.json()["data"]["version"]["status"] == "published"


def test_http_validate_rejects_illegal_unit(client, admin_headers):
    name = f"token-units-illegal-{uuid.uuid4().hex[:8]}"
    template = client.post(
        "/api/v1/config-templates",
        json={"name": name, "scope_type": "global", "scope_id": "", "body": _full_config()},
        headers=admin_headers,
    )
    assert template.status_code == 201, template.text
    template_id = template.json()["data"]["id"]

    version = client.post(
        "/api/v1/config-versions",
        json={
            "template_id": template_id,
            "body": _full_config(max_tokens="1G"),
            "change_summary": "1G 非法单位必须被 validate 拦",
        },
        headers=admin_headers,
    )
    assert version.status_code == 201, version.text
    version_id = version.json()["data"]["id"]

    validated = client.post(
        f"/api/v1/config-versions/{version_id}/validate", headers=admin_headers
    )
    assert validated.status_code == 200, validated.text
    data = validated.json()["data"]
    assert data["valid"] is False, data
    assert any("provider/max_tokens" in text for text in data["errors"]), data["errors"]


# ---------------------------------------------------------------------------
# 7) Provider Preset（Console 服务端范围校验）：单位解析 + env 实时生效
# ---------------------------------------------------------------------------
def _preset_body(options: dict) -> dict:
    return {
        "name": f"token-units-preset-{uuid.uuid4().hex[:8]}",
        "base_url": "http://mock-llm:8090/v1",
        "model_id": "mock-small",
        "provider_kind": "openai_compatible",
        "options": options,
    }


def test_provider_preset_accepts_units_and_stores_int(client, admin_headers):
    created = client.post(
        "/api/v1/provider-presets",
        json=_preset_body({"max_tokens": "262k", "context_window_tokens": "1M"}),
        headers=admin_headers,
    )
    assert created.status_code == 201, created.text
    preset = created.json()["data"]
    assert preset["options"]["max_tokens"] == 268288
    assert preset["options"]["context_window_tokens"] == 1048576

    readback = client.get(f"/api/v1/provider-presets/{preset['id']}", headers=admin_headers)
    assert readback.status_code == 200, readback.text
    options = readback.json()["data"]["options"]
    assert options["max_tokens"] == 268288
    assert options["context_window_tokens"] == 1048576
    assert isinstance(options["max_tokens"], int)


@pytest.mark.parametrize("bad", ["1G", "abc", "-1k"])
def test_provider_preset_rejects_illegal_units(client, admin_headers, bad):
    rejected = client.post(
        "/api/v1/provider-presets", json=_preset_body({"max_tokens": bad}), headers=admin_headers
    )
    assert rejected.status_code == 400, rejected.text
    error = rejected.json()["error"]
    assert error["code"] == "INVALID_PROVIDER_OPTION", error
    assert "max_tokens" in error["message"], error


def test_provider_preset_ceiling_follows_env_live(client, admin_headers, monkeypatch):
    """改 env 上限实时生效（人类要求的「设 FA_CONFIG_MAX_OUTPUT_TOKENS 则 500K 接受、1M 拒」）。"""
    monkeypatch.setenv(ENV_MAX_OUTPUT_TOKENS, "524288")

    accepted = client.post(
        "/api/v1/provider-presets", json=_preset_body({"max_tokens": "500K"}), headers=admin_headers
    )
    assert accepted.status_code == 201, accepted.text
    assert accepted.json()["data"]["options"]["max_tokens"] == 512000

    rejected = client.post(
        "/api/v1/provider-presets", json=_preset_body({"max_tokens": "1M"}), headers=admin_headers
    )
    assert rejected.status_code == 400, rejected.text
    assert rejected.json()["error"]["code"] == "INVALID_PROVIDER_OPTION"


def test_provider_preset_input_ceiling_follows_env_live(client, admin_headers, monkeypatch):
    monkeypatch.setenv(ENV_MAX_INPUT_TOKENS, "262144")

    accepted = client.post(
        "/api/v1/provider-presets",
        json=_preset_body({"context_window_tokens": "256k"}),
        headers=admin_headers,
    )
    assert accepted.status_code == 201, accepted.text

    rejected = client.post(
        "/api/v1/provider-presets",
        json=_preset_body({"context_window_tokens": "1M"}),
        headers=admin_headers,
    )
    assert rejected.status_code == 400, rejected.text


def test_provider_preset_integer_options_unchanged(client, admin_headers):
    """纯整数路径完全向后兼容（默认上限 393216 与旧值 131072 都接受）。"""
    created = client.post(
        "/api/v1/provider-presets",
        json=_preset_body({"max_tokens": 131072, "context_window_tokens": 32768}),
        headers=admin_headers,
    )
    assert created.status_code == 201, created.text
    options = created.json()["data"]["options"]
    assert options["max_tokens"] == 131072
    assert options["context_window_tokens"] == 32768
