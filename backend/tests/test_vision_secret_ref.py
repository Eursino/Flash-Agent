"""SecretRef 解析 / 视觉密钥隔离（审查 MAJOR-M2，安全项）。

审查证据（``docs/code_review_report_media_r1.md`` M2）：
- E3：配置 ``vision.provider=vision-1`` + ``providers[0].api_key_ref=vision-secret``，
  vision 端点实际收到 ``Authorization: Bearer MAIN-E...``（**主模型密钥**）；
- P4：``_vision_provider({... api_key_ref: vision-secret}, main_provider={api_key: MAIN-KEY-AAA})``
  → ``provider.api_key='MAIN-KEY-AAA'``（``api_key_ref`` 被完全忽略）。

修复口径：Console secrets → ``CONFIG_FETCH`` 注入（引用名 → 明文）→ Runtime 0600 落盘 →
按引用解析。**没有独立密钥就如实报错，绝不改用主密钥**。

本文件覆盖：
1. ``_vision_provider`` 的凭证选择（解析引用 / 失败即 fail-closed / 不复用主密钥）；
2. Runtime 状态目录 ``secrets.json`` 的落盘与 0600 权限；
3. ``/v1/execute`` 在主模型 ``api_key_ref`` 未解析时 fail-closed（400）；
4. Console 侧 ``CONFIG_FETCH`` 真的把解析后的明文注入到独立字段（body 仍只有引用），
   以及「引用了不存在的密钥」在校验期就被拒绝。
"""

from __future__ import annotations

import json
import logging
import os
import stat
import uuid
from pathlib import Path

import httpx
import pytest

from console.security import secretbox
from console.services import config_service, secret_service
from runtime.config_store import RuntimeStateStore
from runtime.secret_ref import SecretRefError, resolve_api_key
from runtime.service import _vision_provider, create_app as create_runtime_app

MASTER_KEY = "unit-test-master-key-with-32-characters!!"
VISION_KEY = "VISION-KEY-222"
MAIN_KEY = "MAIN-KEY-AAA"

VISION_CONF = {
    "enabled": True, "mode": "delegated",
    "provider": "vision-1", "base_url": "https://vision.example/v1",
    "model": "vision-model", "api_key_ref": "vision-secret",
}


@pytest.fixture(autouse=True)
def _restore_logging_state():
    """Console 侧建 app / 跑迁移会重配 ``logging``（``disable_existing_loggers``），
    会把**已创建**的 Runtime logger（如 ``flashagent.runtime.startup``）置为 disabled，
    污染后续用 ``caplog`` 断言的用例。这里保存并恢复全部 logger 状态，保证本文件
    对其它测试零副作用（实测：不恢复会让 test_rt001_startup_schema 的 5 条 caplog
    断言在全集里失败）。
    """
    manager = logging.root.manager
    snapshot = {
        name: (logger.disabled, logger.level, logger.propagate)
        for name, logger in list(manager.loggerDict.items())
        if isinstance(logger, logging.Logger)
    }
    yield
    for name, (disabled, level, propagate) in snapshot.items():
        logger = manager.loggerDict.get(name)
        if isinstance(logger, logging.Logger):
            logger.disabled, logger.level, logger.propagate = disabled, level, propagate


@pytest.fixture()
def master_key(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("FA_MASTER_KEY", MASTER_KEY)
    monkeypatch.delenv("FA_MASTER_KEY_PREVIOUS", raising=False)
    monkeypatch.delenv("FA_MASTER_KEY_VERSION", raising=False)
    secretbox.reset_key_cache()
    yield
    secretbox.reset_key_cache()


# ---------------------------------------------------------------------------
# 1. 凭证选择（运行时）
# ---------------------------------------------------------------------------
def test_vision_provider_uses_resolved_ref_not_main_key(monkeypatch) -> None:
    """有 ``api_key_ref`` 且已注入 → 用**该引用**的密钥，主密钥不参与。"""
    monkeypatch.delenv("FA_VISION_API_KEY", raising=False)
    provider, reason = _vision_provider(
        VISION_CONF,
        timeout_seconds=30,
        secret_lookup={"vision-secret": VISION_KEY},
        main_has_key=True,
    )
    assert provider is not None, reason
    assert provider.api_key == VISION_KEY
    assert provider.api_key != MAIN_KEY
    assert reason == ""


def test_vision_provider_fails_closed_when_ref_unresolved(monkeypatch) -> None:
    """引用没被注入 → 报错（含引用名，不含明文），**不**回落到主密钥。"""
    monkeypatch.delenv("FA_VISION_API_KEY", raising=False)
    provider, reason = _vision_provider(
        VISION_CONF,
        timeout_seconds=30,
        secret_lookup={},  # Console 没注入
        main_has_key=True,
    )
    assert provider is None
    assert "vision-secret" in reason and "未被解析" in reason
    assert MAIN_KEY not in reason


def test_vision_provider_refuses_main_key_without_independent_key(monkeypatch) -> None:
    """没写 api_key_ref、也没有 FA_VISION_API_KEY，而主模型有密钥 → 拒绝复用（M2 核心）。"""
    monkeypatch.delenv("FA_VISION_API_KEY", raising=False)
    conf = {key: value for key, value in VISION_CONF.items() if key != "api_key_ref"}
    provider, reason = _vision_provider(
        conf, timeout_seconds=30, secret_lookup={}, main_has_key=True,
    )
    assert provider is None
    assert "独立密钥" in reason and "拒绝复用主模型密钥" in reason


def test_vision_provider_uses_explicit_env_key(monkeypatch) -> None:
    """显式 ``FA_VISION_API_KEY`` 是「该用途自己的」密钥，允许使用。"""
    monkeypatch.setenv("FA_VISION_API_KEY", "VISION-ENV-KEY")
    conf = {key: value for key, value in VISION_CONF.items() if key != "api_key_ref"}
    provider, reason = _vision_provider(
        conf, timeout_seconds=30, secret_lookup={}, main_has_key=True,
    )
    assert provider is not None, reason
    assert provider.api_key == "VISION-ENV-KEY"


def test_vision_provider_allows_empty_key_for_keyless_local_model(monkeypatch) -> None:
    """主模型本身无密钥（本地无鉴权模型）时，视觉端点同样可以无密钥（不是「偷用」）。"""
    monkeypatch.delenv("FA_VISION_API_KEY", raising=False)
    conf = {key: value for key, value in VISION_CONF.items() if key != "api_key_ref"}
    provider, reason = _vision_provider(
        conf, timeout_seconds=30, secret_lookup={}, main_has_key=False,
    )
    assert provider is not None, reason
    assert provider.api_key == ""


def test_resolve_api_key_rejects_empty_value() -> None:
    with pytest.raises(SecretRefError) as excinfo:
        resolve_api_key("vision-secret", {"vision-secret": ""})
    assert excinfo.value.code == "SECRET_REF_UNRESOLVED"
    with pytest.raises(SecretRefError):
        resolve_api_key("", {"vision-secret": VISION_KEY})


# ---------------------------------------------------------------------------
# 2. 注入值落盘（0600，可重启复用）
# ---------------------------------------------------------------------------
def test_secret_values_are_persisted_with_0600(tmp_path: Path) -> None:
    store = RuntimeStateStore(tmp_path / "runtime")
    store.save_secret_values({"vision-secret": VISION_KEY})
    path = tmp_path / "runtime" / "secrets.json"
    assert path.exists()
    mode = stat.S_IMODE(os.stat(path).st_mode)
    assert mode == 0o600, oct(mode)
    # 新实例（= 重启）仍能读到，且内容只含引用名 → 明文
    assert RuntimeStateStore(tmp_path / "runtime").secret_values() == {
        "vision-secret": VISION_KEY
    }
    # 空 map 覆盖（fail-closed）：不沿用旧值
    store.save_secret_values({})
    assert store.secret_values() == {}


# ---------------------------------------------------------------------------
# 3. /v1/execute：主模型 api_key_ref 未解析 → fail-closed（400）
# ---------------------------------------------------------------------------
async def test_execute_fails_closed_when_provider_ref_unresolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FA_RUNTIME_INTERNAL_TOKEN", "m2-token")
    store = RuntimeStateStore(tmp_path / "runtime")
    store.apply_config(
        version_id="v-m2", version_no=1, sha256="a" * 64,
        change_class="component_restart",
        body={
            "schema_version": "1.0",
            "runner": {"mode": "fast_tool", "max_model_calls": 1, "max_tool_rounds": 0},
            "provider": {
                "base_url": "https://main.example/v1",
                "model": "main-model",
                "api_key_ref": "main-secret",  # 未注入
            },
        },
    )
    app = create_runtime_app(store=store, state_dir=str(tmp_path / "runtime"),
                             enable_channels=False)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://rt") as api:
            response = await api.post(
                "/v1/execute",
                json={"messages": [{"role": "user", "content": "hi"}]},
                headers={"X-Runtime-Token": "m2-token"},
            )
    assert response.status_code == 400, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "SECRET_REF_UNRESOLVED"
    assert detail["ref"] == "main-secret"
    assert MAIN_KEY not in response.text


# ---------------------------------------------------------------------------
# 4. Console：CONFIG_FETCH 注入解析后的明文（body 仍只有引用）
# ---------------------------------------------------------------------------
async def _make_runtime(app) -> str:
    from tests.test_control_protocol import make_runtime

    runtime_id, _ = await make_runtime(app, name="rt-secret")
    return runtime_id


async def _connect_and_hello(app, runtime_id: str):
    from tests.test_control_protocol import connect, hello

    ws, connection = await connect(app, "runtime", runtime_id)
    await hello(app, connection, ws, device_type="runtime", device_id=runtime_id)
    return ws, connection


def _config_body_with_refs(ref: str = "vision-secret") -> dict:
    from shared.protocols.config_schema import default_runtime_config

    body = default_runtime_config()
    body["provider"]["vision"] = {
        "enabled": True, "provider": "vision-1", "api_key_ref": ref,
    }
    body["providers"] = [
        {"name": "vision-1", "base_url": "https://vision.example/v1",
         "model": "vision-model", "api_key_ref": ref},
    ]
    return body


def _publish(app, runtime_id: str, body: dict, name: str = "secret-config"):
    with app.state.session_factory() as db:
        template = config_service.create_template(
            db, name=name, scope_type="runtime", scope_id=runtime_id,
            body=body, created_by=None,
        )
        version = config_service.create_version(
            db, template_id=template.id, body=body, change_summary=name, created_by=None,
        )
        config_service.validate_version(db, version.id)
        config_service.publish_version(db, version_id=version.id, publisher_id="system")
        db.commit()
        return version.id


async def test_config_fetch_injects_resolved_secret(
    app, master_key, monkeypatch: pytest.MonkeyPatch
) -> None:
    from shared.protocols.envelope import EnvelopeType

    from tests.test_control_protocol import send

    runtime_id = await _make_runtime(app)
    with app.state.session_factory() as db:
        secret_service.create_secret(db, name="vision-secret", value=VISION_KEY)
        db.commit()

    version_id = _publish(app, runtime_id, _config_body_with_refs())
    ws, connection = await _connect_and_hello(app, runtime_id)

    await send(app, connection, 2, EnvelopeType.CONFIG_FETCH, {"version_id": version_id},
               runtime_id=runtime_id, correlation_id=version_id)
    ack = await ws.wait_for(lambda e: e.type is EnvelopeType.ACK
                            and "secrets" in (e.payload.get("result") or {}))
    result = ack.payload["result"]
    # 独立的注入字段：引用名 → 明文
    assert result["secrets"] == {"vision-secret": VISION_KEY}
    # 配置体里仍然只有引用（明文绝不进 body / 版本快照 / 导出）
    assert VISION_KEY not in json.dumps(result["body"], ensure_ascii=False)
    assert result["body"]["providers"][0]["api_key_ref"] == "vision-secret"


async def test_unknown_secret_ref_rejected_at_validation(app, master_key) -> None:
    runtime_id = await _make_runtime(app)
    body = _config_body_with_refs(ref="missing-secret")
    with app.state.session_factory() as db:
        template = config_service.create_template(
            db, name="bad-ref", scope_type="runtime", scope_id=runtime_id,
            body=body, created_by=None,
        )
        version = config_service.create_version(
            db, template_id=template.id, body=body, change_summary="bad-ref", created_by=None,
        )
        outcome = config_service.validate_version(db, version.id)
        db.commit()
        assert outcome.valid is False
        assert any("missing-secret" in error for error in outcome.errors), outcome.errors
        from console.db.models import ConfigVersion

        assert db.get(ConfigVersion, version.id).status == "draft"
