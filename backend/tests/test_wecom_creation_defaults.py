"""企微 Channel **创建期默认层**（人体工学：新建表单预填官方长连接地址）。

人类要求：建企微 Channel 时默认填入官方长连接地址，不要每次手填。这里把该要求固化成
两条互不干扰的断言面：

1. **创建期默认层**（新增）：``settings-schema`` 契约里 ``creation_defaults`` 给出
   ``long_connection_url = wss://openws.work.weixin.qq.com``、``outbound_url = ""``
   （企微机器人标准出站=长连接回帧，无需 URL）；
2. **运行期语义不回归**（守护）：``defaults`` / ``apply_channel_defaults`` / 适配器
   ``WeComConfig`` 仍把 ``long_connection_url`` 默认成 ``""``（留空=不做长连接），
   服务端创建接口也不会偷偷注入预填值——预填只是前端表单的事。
"""

from __future__ import annotations

import pytest

from runtime.channels.wecom import WeComConfig
from runtime.channels.wecom_protocol import DEFAULT_BOT_WS_URL, OFFICIAL_GATEWAY_HOST
from shared.protocols.channel_schema import (
    CHANNEL_SETTINGS,
    CREATION_DEFAULT_UNSET,
    WECOM_OFFICIAL_LONG_CONNECTION_URL,
    apply_channel_defaults,
    channel_settings_contract,
    channel_settings_creation_defaults,
    channel_settings_defaults,
    normalize_channel_settings,
)

OFFICIAL_URL = "wss://openws.work.weixin.qq.com"


# ---------------------------------------------------------------------------
# 契约源：创建期默认层
# ---------------------------------------------------------------------------
def test_official_url_is_the_documented_gateway():
    """事实核对：部署指南 07 §企微 的官方长连接地址（专用 ws 网关，不是 qyapi websocket）。"""
    assert WECOM_OFFICIAL_LONG_CONNECTION_URL == OFFICIAL_URL
    assert "qyapi.weixin.qq.com" not in WECOM_OFFICIAL_LONG_CONNECTION_URL
    # 协议层与契约层同源（MINOR-05：不得有第二套硬编码）
    assert DEFAULT_BOT_WS_URL == WECOM_OFFICIAL_LONG_CONNECTION_URL
    assert OFFICIAL_GATEWAY_HOST == "openws.work.weixin.qq.com"


def test_wecom_creation_defaults_prefill_official_gateway():
    creation = channel_settings_creation_defaults("wecom")
    assert creation["long_connection_url"] == OFFICIAL_URL
    # 出站无需 URL：标准方式就是长连接回帧
    assert creation["outbound_url"] == ""
    # 预填是**完整**键集（表单可整组回填），与 keys/defaults 同键
    wecom = channel_settings_contract()["channel_types"]["wecom"]
    assert set(creation) == set(wecom["keys"]) == set(wecom["defaults"])
    # 只有一个键被创建期默认层改写，其余沿用运行期默认
    assert {k for k in creation if creation[k] != wecom["defaults"][k]} == {
        "long_connection_url"
    }


@pytest.mark.parametrize("channel_type", ["web", "cli", "other"])
def test_non_wecom_creation_defaults_equal_runtime_defaults(channel_type: str):
    """其它通道类型没有创建期覆盖：预填值 = 运行期默认值。"""
    assert channel_settings_creation_defaults(channel_type) == channel_settings_defaults(
        channel_type
    )


def test_creation_default_only_declared_where_needed():
    """哨兵语义：未声明的键回落到 ``default``，声明的键显式给出创建期值。"""
    specs = CHANNEL_SETTINGS["wecom"]
    overridden = {
        key for key, spec in specs.items() if spec.creation_default is not CREATION_DEFAULT_UNSET
    }
    assert overridden == {"long_connection_url", "outbound_url"}
    assert specs["long_connection_url"].creation_default == OFFICIAL_URL
    assert specs["long_connection_url"].default == ""


def test_creation_default_is_accepted_by_the_same_contract_writer():
    """预填值必须能通过写入口径校验（否则“默认填进去的表单”提交就 400）。"""
    cleaned = normalize_channel_settings(
        "wecom", {"long_connection_url": channel_settings_creation_defaults("wecom")["long_connection_url"]}
    )
    assert cleaned["long_connection_url"] == OFFICIAL_URL


# ---------------------------------------------------------------------------
# 运行期语义不回归（"" = 禁用长连接 / 长连接回帧出站）
# ---------------------------------------------------------------------------
def test_runtime_merge_semantics_unchanged():
    defaults = channel_settings_defaults("wecom")
    assert defaults["long_connection_url"] == ""
    assert defaults["outbound_url"] == ""
    # apply_channel_defaults 是 Runtime 消费端，只认 default 这一层
    merged = apply_channel_defaults("wecom", {})
    assert merged["long_connection_url"] == ""
    assert merged["outbound_url"] == ""
    # 用户显式给值仍然照用
    explicit = apply_channel_defaults("wecom", {"long_connection_url": OFFICIAL_URL})
    assert explicit["long_connection_url"] == OFFICIAL_URL


def test_adapter_config_still_defaults_to_no_long_connection():
    cfg = WeComConfig.from_settings({}, runtime_id="rt")
    assert cfg.long_connection_url == ""
    assert cfg.outbound_url == ""
    cfg2 = WeComConfig.from_settings(
        {"long_connection_url": OFFICIAL_URL}, runtime_id="rt"
    )
    assert cfg2.long_connection_url == OFFICIAL_URL


def test_contract_defaults_field_still_runtime_layer():
    """契约里 ``defaults`` 仍是运行期语义（前端不该拿它预填新建表单）。"""
    wecom = channel_settings_contract()["channel_types"]["wecom"]
    assert wecom["defaults"]["long_connection_url"] == ""
    assert wecom["defaults"]["outbound_url"] == ""
    assert wecom["creation_defaults"]["long_connection_url"] == OFFICIAL_URL


# ---------------------------------------------------------------------------
# API：契约经 settings-schema 暴露给前端
# ---------------------------------------------------------------------------
def test_settings_schema_api_exposes_creation_defaults(client, admin_headers):
    response = client.get("/api/v1/channels/settings-schema", headers=admin_headers)
    assert response.status_code == 200, response.text
    wecom = response.json()["data"]["channel_types"]["wecom"]
    assert wecom["creation_defaults"]["long_connection_url"] == OFFICIAL_URL
    assert wecom["creation_defaults"]["outbound_url"] == ""
    # 运行期口径同时在响应里，且未被创建期默认层污染
    assert wecom["defaults"]["long_connection_url"] == ""
    assert wecom["keys"]["long_connection_url"]["default"] == ""


def test_openapi_extension_exposes_creation_defaults(app):
    spec = app.openapi()
    path = next(p for p in spec["paths"] if p.endswith("/channels/settings-schema"))
    extension = spec["paths"][path]["get"]["x-channel-settings-contract"]
    assert extension["channel_types"]["wecom"]["creation_defaults"][
        "long_connection_url"
    ] == OFFICIAL_URL
    assert extension["channel_types"]["wecom"]["defaults"]["long_connection_url"] == ""


def test_create_channel_does_not_inject_creation_defaults(client, admin_headers):
    """新建接口不自动注入预填值：不填就还是空（运行期语义只由用户显式值决定）。"""
    response = client.post(
        "/api/v1/channels",
        json={"name": "wecom-prefill-guard", "channel_type": "wecom",
              "settings": {"bot_id": "bot-prefill-guard"}},
        headers=admin_headers,
    )
    assert response.status_code == 201, response.text
    settings = response.json()["data"]["settings"]
    assert "long_connection_url" not in settings or settings["long_connection_url"] == ""
    assert "outbound_url" not in settings or settings["outbound_url"] == ""


def test_create_channel_with_prefilled_form_still_works(client, admin_headers):
    """照预填值整组提交（前端“默认值直接可用”的路径）必须 201 且原样落库。"""
    prefill = channel_settings_creation_defaults("wecom")
    payload = dict(prefill)
    payload["bot_id"] = "bot-prefill-ok"
    response = client.post(
        "/api/v1/channels",
        json={"name": "wecom-prefill-ok", "channel_type": "wecom", "settings": payload},
        headers=admin_headers,
    )
    assert response.status_code == 201, response.text
    settings = response.json()["data"]["settings"]
    assert settings["long_connection_url"] == OFFICIAL_URL
    assert settings["outbound_url"] == ""
