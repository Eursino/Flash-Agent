"""证据探针：企微 Channel「创建期默认层」契约 + 运行期语义不回归。

运行：``.venv/bin/python docs/evidence/wecom_creation_defaults/probe_creation_defaults.py``
只依赖进程内契约（不起服务），API 侧口径由 ``tests/test_wecom_creation_defaults.py`` 覆盖。
"""

from __future__ import annotations

import json

from runtime.channels.wecom import WeComConfig
from runtime.channels.wecom_protocol import DEFAULT_BOT_WS_URL, OFFICIAL_GATEWAY_HOST
from shared.protocols.channel_schema import (
    WECOM_OFFICIAL_LONG_CONNECTION_URL,
    apply_channel_defaults,
    channel_settings_contract,
    channel_settings_creation_defaults,
    channel_settings_defaults,
    normalize_channel_settings,
)


def main() -> dict:
    contract = channel_settings_contract()
    wecom = contract["channel_types"]["wecom"]
    creation = wecom["creation_defaults"]
    runtime_defaults = wecom["defaults"]
    merged = apply_channel_defaults("wecom", {})
    cfg = WeComConfig.from_settings({}, runtime_id="rt")

    report = {
        "official_url_constant": WECOM_OFFICIAL_LONG_CONNECTION_URL,
        "creation_defaults": {
            "long_connection_url": creation["long_connection_url"],
            "outbound_url": creation["outbound_url"],
            "key_set_matches_keys": sorted(creation) == sorted(wecom["keys"]),
        },
        "runtime_layer_unchanged": {
            "defaults.long_connection_url": runtime_defaults["long_connection_url"],
            "defaults.outbound_url": runtime_defaults["outbound_url"],
            "apply_channel_defaults.long_connection_url":
                merged["long_connection_url"],
            "apply_channel_defaults.outbound_url": merged["outbound_url"],
            "adapter_cfg.long_connection_url": cfg.long_connection_url,
            "adapter_cfg.outbound_url": cfg.outbound_url,
            "creation_defaults_differs_from_defaults":
                creation != runtime_defaults,
        },
        "single_source": {
            "proto_default_ws_url": DEFAULT_BOT_WS_URL,
            "proto_official_host": OFFICIAL_GATEWAY_HOST,
            "proto_matches_contract":
                DEFAULT_BOT_WS_URL == WECOM_OFFICIAL_LONG_CONNECTION_URL,
        },
        "prefill_is_acceptable_by_writer": normalize_channel_settings(
            "wecom", {"long_connection_url": creation["long_connection_url"]}
        )["long_connection_url"],
        "other_channel_types_creation_defaults": {
            ct: channel_settings_creation_defaults(ct)
            for ct in ("web", "cli", "other")
        },
        "defaults_helper_still_runtime_layer":
            channel_settings_defaults("wecom")["long_connection_url"],
    }

    # 断言式自检（探针即证据：不通过就直接抛错）
    assert creation["long_connection_url"] == WECOM_OFFICIAL_LONG_CONNECTION_URL
    assert creation["outbound_url"] == ""
    assert runtime_defaults["long_connection_url"] == ""
    assert merged["long_connection_url"] == ""
    assert cfg.long_connection_url == ""
    assert cfg.outbound_url == ""
    assert DEFAULT_BOT_WS_URL == WECOM_OFFICIAL_LONG_CONNECTION_URL
    return report


if __name__ == "__main__":
    print(json.dumps(main(), ensure_ascii=False, indent=2))
