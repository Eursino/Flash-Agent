"""v1.2.1 FIX-MAXTOKENS：``provider.max_tokens`` 上限对齐 131072。

人类实测反馈（配置模板时 Console 报错）::

    provider/max_tokens: 131072 is greater than the maximum of 32768

根因是**两处 schema 上限不一致**：Console 的 Provider 选项契约
（``console/api/schemas.py`` 的 ``PROVIDER_OPTIONS_JSON_SCHEMA``）与服务端范围校验
（``console/services/resource_service.py``）都允许 1~131072，而**发布前 validate**
用的 ``shared/protocols/config_schema.py`` 只允许 1~32768
→ API/UI 放行的配置在 ``POST /config-versions/{id}/validate`` 被拦，配置永远发不出去。

本文件锁三件事（基线红 → 修复绿）：

1. ``max_tokens=131072`` 在**发布前 validate** 必须通过：单层模板校验
   （``validate_config_body(partial=True)``）、完整配置口径（``config_errors``），
   以及真实 HTTP 链路（模板 → 版本 → validate → publish）；
2. 边界 ``131073`` 仍被拒（``maximum`` 承重，不是把上限删掉）；``1`` / ``32768`` 仍接受
   （不放宽下限、不回退旧语义）；
3. **三处上限同源**：契约 Schema = Provider 选项 JSON Schema = ``MAX_TOKENS_RANGE``，
   并把同一个值在 ``POST /provider-presets`` 上真实往返一次，挡住下次再漂移。
"""

from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient

from console.api.schemas import PROVIDER_OPTIONS_JSON_SCHEMA
from shared.protocols import providers as provider_protocols
from shared.protocols.config_schema import (
    RUNTIME_CONFIG_SCHEMA,
    config_errors,
    default_runtime_config,
)
from console.services.config_service import validate_config_body

#: 人类实测反馈里被拦下的那一个值（Console 侧上限，本卡对齐目标）。
CEILING = 131072


@pytest.fixture()
def app(settings):
    """关闭后台调度：本文件只走请求链路，避免 tick 竞态造成 flake。"""
    from console.main import create_app

    settings.control_enabled = False
    return create_app(settings)


@pytest.fixture()
def client(seeded):
    with TestClient(seeded, base_url="http://testserver") as test_client:
        yield test_client


def _provider_only(max_tokens: int) -> dict:
    return {"provider": {"max_tokens": max_tokens}}


def _full_config(max_tokens: int) -> dict:
    body = default_runtime_config()
    body["provider"]["max_tokens"] = max_tokens
    return body


# ---------------------------------------------------------------------------
# 1) 发布前 validate：131072 必须通过（基线红）
# ---------------------------------------------------------------------------
def test_partial_validate_accepts_131072():
    """单层模板校验（模板/版本草稿口径）不得拦 131072。"""
    outcome = validate_config_body(_provider_only(CEILING), partial=True)
    assert outcome.valid is True, outcome.errors
    assert outcome.errors == []


def test_full_config_errors_accepts_131072():
    """完整配置口径（Runtime 启动期/热应用同源判定）同样不得拦 131072。"""
    errors = config_errors(_full_config(CEILING))
    assert errors == [], errors


def test_http_validate_and_publish_accept_131072(client, admin_headers):
    """真实产品链路：模板 → 版本 → validate → publish，全程不得因 max_tokens 被拦。"""
    name = f"max-tokens-ceiling-{uuid.uuid4().hex[:8]}"
    template = client.post(
        "/api/v1/config-templates",
        json={"name": name, "scope_type": "global", "scope_id": "", "body": _full_config(CEILING)},
        headers=admin_headers,
    )
    assert template.status_code == 201, template.text
    template_id = template.json()["data"]["id"]

    version = client.post(
        "/api/v1/config-versions",
        json={
            "template_id": template_id,
            "body": _full_config(CEILING),
            "change_summary": "max_tokens=131072 不再被发布前 validate 拦截",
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
    assert data["valid"] is True, data
    assert data["errors"] == [], data

    published = client.post(
        f"/api/v1/config-versions/{version_id}/publish", headers=admin_headers
    )
    assert published.status_code == 200, published.text
    assert published.json()["data"]["version"]["status"] == "published"


# ---------------------------------------------------------------------------
# 2) 边界承重：131073 仍拒；1 / 32768 仍接受
# ---------------------------------------------------------------------------
def test_partial_validate_rejects_131073():
    """上限只对齐不取消：131073 必须仍被 ``maximum`` 拦下（同一条错误文案契约）。"""
    outcome = validate_config_body(_provider_only(CEILING + 1), partial=True)
    assert outcome.valid is False, outcome.errors
    assert any(
        "provider/max_tokens" in text and str(CEILING + 1) in text
        for text in outcome.errors
    ), outcome.errors


def test_http_validate_rejects_131073(client, admin_headers):
    """HTTP 侧同样是「校验不通过」而不是 500：越界返回 valid=False + 可读错误。"""
    name = f"max-tokens-overflow-{uuid.uuid4().hex[:8]}"
    template = client.post(
        "/api/v1/config-templates",
        json={"name": name, "scope_type": "global", "scope_id": "", "body": _full_config(1024)},
        headers=admin_headers,
    )
    assert template.status_code == 201, template.text
    template_id = template.json()["data"]["id"]

    version = client.post(
        "/api/v1/config-versions",
        json={
            "template_id": template_id,
            "body": _provider_only(CEILING + 1),
            "change_summary": "越界 max_tokens 必须被拒",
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


@pytest.mark.parametrize("value", [1, 1024, 32768, CEILING])
def test_accepts_inclusive_range_around_ceiling(value):
    """闭区间两端与旧上限都仍被接受（对齐不是把别人的合法配置打红）。"""
    outcome = validate_config_body(_provider_only(value), partial=True)
    assert outcome.valid is True, outcome.errors


def test_rejects_below_minimum():
    """下限承重：0 仍被 ``minimum`` 拦下。"""
    outcome = validate_config_body(_provider_only(0), partial=True)
    assert outcome.valid is False, outcome.errors
    assert any("provider/max_tokens" in text for text in outcome.errors), outcome.errors


# ---------------------------------------------------------------------------
# 3) 三处上限同源（防再次漂移）+ Console 侧真实往返
# ---------------------------------------------------------------------------
def test_max_tokens_ceiling_single_source():
    """契约 Schema / Provider 选项 JSON Schema / 共享常量三处上限必须一致。"""
    contract = RUNTIME_CONFIG_SCHEMA["properties"]["provider"]["properties"]["max_tokens"]
    option_schema = PROVIDER_OPTIONS_JSON_SCHEMA["properties"]["max_tokens"]
    low, high = provider_protocols.MAX_TOKENS_RANGE

    assert high == CEILING
    assert low == 1
    assert contract["minimum"] == low
    assert contract["maximum"] == high
    assert option_schema["minimum"] == low
    assert option_schema["maximum"] == high


@pytest.fixture()
def preset_body():
    def _make(max_tokens: int) -> dict:
        return {
            "name": f"max-tokens-preset-{uuid.uuid4().hex[:8]}",
            "base_url": "http://mock-llm:8090/v1",
            "model_id": "mock-small",
            "provider_kind": "openai_compatible",
            "options": {"max_tokens": max_tokens},
        }

    return _make


def test_provider_preset_accepts_ceiling(client, admin_headers, preset_body):
    """Console 侧（服务端范围校验）对 131072 真实往返：创建 → 回读。"""
    created = client.post(
        "/api/v1/provider-presets", json=preset_body(CEILING), headers=admin_headers
    )
    assert created.status_code == 201, created.text
    preset = created.json()["data"]
    assert preset["options"]["max_tokens"] == CEILING

    readback = client.get(f"/api/v1/provider-presets/{preset['id']}", headers=admin_headers)
    assert readback.status_code == 200, readback.text
    assert readback.json()["data"]["options"]["max_tokens"] == CEILING


def test_provider_preset_rejects_ceiling_plus_one(client, admin_headers, preset_body):
    """Console 侧上限同样承重：131073 → 400 INVALID_PROVIDER_OPTION。"""
    rejected = client.post(
        "/api/v1/provider-presets", json=preset_body(CEILING + 1), headers=admin_headers
    )
    assert rejected.status_code == 400, rejected.text
    error = rejected.json()["error"]
    assert error["code"] == "INVALID_PROVIDER_OPTION", error
    assert "max_tokens" in error["message"], error
