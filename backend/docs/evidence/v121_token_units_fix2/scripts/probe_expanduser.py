"""证伪探针（t_d4058a32 / 审查 R2 MINOR-N1）：

``FA_CONFIG_ENV_FILE`` 写成展开不了的 ``~未知用户`` 时，基线（a24a663）与修复分支的
**真实行为对照**。本文件只在两棵树上各跑一次、打印、**不断言**（基线上必然红／抛）。

覆盖三条真实入口：
1. ``max_output_tokens()``（请求期每个校验链路的第一跳）；
2. ``POST /api/v1/provider-presets`` / ``POST /api/v1/config-templates``（写接口，基线上 500）；
3. ``create_app`` + lifespan（启动期 ``token_limits_snapshot()``，基线上起不来）。
"""

from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient

UNKNOWN_HOME = "~fa-no-such-user-9f3a/deploy/.env"
ORIGIN = "http://localhost:5173"
ADMIN_PASSWORD = "AdminPassw0rd!2026"


def _preset_body() -> dict:
    return {
        "name": f"probe-eu-{uuid.uuid4().hex[:8]}",
        "base_url": "http://mock-llm:8090/v1",
        "model_id": "mock-small",
        "provider_kind": "openai_compatible",
        "options": {"max_tokens": 4096},
    }


def _template_body() -> dict:
    """在坏 env 生效**之前**构造：否则基线连 body 都造不出来（同样是证据，但这里要状态码）。"""
    from shared.protocols.config_schema import default_runtime_config

    body = default_runtime_config()
    body["provider"]["max_tokens"] = 4096
    return body


def _set_unknown_home(monkeypatch) -> None:
    from shared.protocols.env_source import reset_env_file_cache

    monkeypatch.setenv("FA_CONFIG_ENV_FILE", UNKNOWN_HOME)
    monkeypatch.delenv("FA_CONFIG_MAX_OUTPUT_TOKENS", raising=False)
    reset_env_file_cache()


@pytest.fixture()
def admin_client(seeded):
    """在**同一个** client 上登录；服务端异常不转成测试失败，直接看状态码。"""
    with TestClient(seeded, base_url="http://testserver", raise_server_exceptions=False) as c:
        resp = c.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": ADMIN_PASSWORD},
            headers={"Origin": ORIGIN},
        )
        assert resp.status_code == 200, resp.text
        headers = {"X-CSRF-Token": resp.json()["data"]["csrf_token"], "Origin": ORIGIN}
        yield c, headers


def test_probe_request_path(admin_client, monkeypatch):
    from shared.protocols.providers import max_output_tokens

    client, headers = admin_client
    preset_body = _preset_body()
    template_body = _template_body()

    _set_unknown_home(monkeypatch)

    try:
        print("\nPROBE EU1 max_output_tokens ->", max_output_tokens())
    except Exception as exc:  # noqa: BLE001
        print(f"\nPROBE EU1 max_output_tokens -> RAISED {type(exc).__name__}: {exc}")

    preset = client.post("/api/v1/provider-presets", json=preset_body, headers=headers)
    print("PROBE EU2 POST /provider-presets ->", preset.status_code)
    if preset.status_code != 201:
        print("PROBE EU2 body ->", preset.text[:200])

    template = client.post(
        "/api/v1/config-templates",
        json={
            "name": f"probe-eu-tpl-{uuid.uuid4().hex[:8]}",
            "scope_type": "global",
            "scope_id": "",
            "body": template_body,
        },
        headers=headers,
    )
    print("PROBE EU3 POST /config-templates ->", template.status_code)
    if template.status_code != 201:
        print("PROBE EU3 body ->", template.text[:200])


def test_probe_startup(settings, monkeypatch):
    """启动期：lifespan 里打 ``token_limits_snapshot()``。"""
    from console.main import create_app

    _set_unknown_home(monkeypatch)
    try:
        app = create_app(settings)
        with TestClient(app, base_url="http://testserver", raise_server_exceptions=False) as c:
            print("PROBE EU4 startup -> ok, /health =", c.get("/health").status_code)
    except Exception as exc:  # noqa: BLE001
        print(f"PROBE EU4 startup -> RAISED {type(exc).__name__}: {exc}")


def test_probe_warning_once(monkeypatch):
    """修复分支：同一坏值只落一条 WARNING（基线没有 logger / 先抛了）。"""
    from shared.protocols import env_source as env_source_module
    from shared.protocols.env_source import reset_env_file_cache, env_file_path

    # 独立坏值：前面用例已经把 UNKNOWN_HOME 的「只告警一次」额度用掉了。
    eu5_home = "~fa-no-such-user-eu5/deploy/.env"
    monkeypatch.setenv("FA_CONFIG_ENV_FILE", eu5_home)
    monkeypatch.delenv("FA_CONFIG_MAX_OUTPUT_TOKENS", raising=False)
    reset_env_file_cache()
    logger = getattr(env_source_module, "logger", None)
    if logger is None:
        try:
            print("PROBE EU5 env_file_path ->", env_file_path())
        except Exception as exc:  # noqa: BLE001
            print(f"PROBE EU5 env_file_path -> RAISED {type(exc).__name__}: {exc}")
        return
    from unittest.mock import patch

    with patch.object(logger, "warning") as warn:
        first = env_file_path()
        second = env_file_path()
    print(f"PROBE EU5 env_file_path -> {first} / {second}, warnings={warn.call_count}")
