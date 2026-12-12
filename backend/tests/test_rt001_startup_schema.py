"""RT-001（G-01）：启动期读缓存配置 + Runtime ID 做 Schema 校验。

审计补证轮定性为**功能缺失**：缺 ``provider.base_url`` / 缺 ``runner`` 段 /
``runner.max_model_calls="abc"`` / 缺 ``schema_version`` 时 Runtime 照常启动并执行，
``/ready`` 200、``/v1/execute`` 200（静默回落 env 或内置默认），坏数值要到执行时才 500；
``applied`` 坏 + ``last_good`` 好时也不回退。

本文件是效果级断言（驱动真实 app 生命周期与真实 HTTP 接口）：
- 缺关键字段 → **进程拒绝启动**（lifespan 抛 ``StartupSchemaError``）+ 明确错误日志 +
  ``startup.json`` 如实记录；
- 即便绕过 lifespan，``/v1/execute`` / ``/v1/compare`` 也 503 拒绝执行；
- ``applied`` 坏 + ``last_good`` 好 → 回退 last_good 继续服务（不打断在线 Runtime）；
- Runtime ID 非法 → 拒绝启动；无缓存配置 → env 引导仍可启动（口径文档化）。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from runtime.config_store import RuntimeStateStore
from runtime.service import create_app
from runtime.startup_validation import StartupSchemaError
from shared.protocols.config_schema import default_runtime_config

INTERNAL_TOKEN = "rt001-token"
STORE_LOGGER = "flashagent.runtime.store"


class _LogCollector(logging.Handler):
    """显式挂在目标 logger 上的收集器。

    ``caplog`` 依赖 root handler + ``propagate`` 链：全量套件里其他用例只要把
    ``flashagent*`` 的 ``propagate`` 关掉、把 logger ``disabled`` 掉，或全局
    ``logging.disable(...)``，本文件的断言就会在**没有真实回归**的情况下空转
    （实测全量跑时 ``caplog.text`` 为 ``''``）。所以这里直接把 handler 挂到
    目标 logger 上，并在捕获期间临时修正 ``disabled``/``level``/全局闸门。
    """

    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:  # pragma: no cover - 直通
        self.messages.append(record.getMessage())

    @property
    def text(self) -> str:
        return "\n".join(self.messages)


@contextlib.contextmanager
def _captured_logs(logger_name: str = STORE_LOGGER):
    logger = logging.getLogger(logger_name)
    collector = _LogCollector()
    previous_disabled = logger.disabled
    previous_level = logger.level
    previous_disable = logging.root.manager.disable
    logger.addHandler(collector)
    try:
        logger.disabled = False
        logger.setLevel(logging.DEBUG)
        logging.disable(logging.NOTSET)
        yield collector
    finally:
        logger.removeHandler(collector)
        logger.disabled = previous_disabled
        logger.setLevel(previous_level)
        logging.disable(previous_disable)



def _entry(version_id: str, body: dict, *, sha: str = "sha") -> dict:
    return {
        "version_id": version_id,
        "version_no": 1,
        "sha256": sha,
        "body": body,
        "change_class": "hot_reload",
    }


def _store(tmp_path: Path, body: dict, name: str = "rt", *, valid_history: bool = False):
    store = RuntimeStateStore(tmp_path / name)
    store.good_observation_seconds = 0
    store.apply_config(**_entry("v-bad", body, sha="bad"))
    if valid_history:
        good = default_runtime_config()
        store.apply_config(**_entry("v-good", good, sha="good"))
        store.confirm_healthy("v-good")
        store.apply_config(**_entry("v-bad", body, sha="bad"))
    return store


def _broken(**mutate) -> dict:  # noqa: ANN003
    body = default_runtime_config()
    for key in mutate.get("drop", []):
        if "." in key:
            head, leaf = key.split(".", 1)
            body.get(head, {}).pop(leaf, None)
        else:
            body.pop(key, None)
    body.update(mutate.get("patch", {}))
    return body


# ---------------------------------------------------------------------------
# 1) 缺关键字段 → 拒绝启动（效果级：真实 app 生命周期）
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("label", "body", "expected_field"),
    [
        ("missing provider.base_url", _broken(drop=["provider.base_url"]), "provider.base_url"),
        ("missing runner section", _broken(drop=["runner"]), "runner.mode"),
        (
            "non-integer max_model_calls",
            _broken(patch={"runner": {**default_runtime_config()["runner"],
                                      "max_model_calls": "abc"}}),
            "runner.max_model_calls",
        ),
        ("missing schema_version", _broken(drop=["schema_version"]), "schema_version"),
    ],
)
def test_startup_refuses_to_serve_when_critical_fields_missing(
    tmp_path: Path, label: str, body: dict, expected_field: str, monkeypatch
) -> None:
    monkeypatch.setenv("FA_RUNTIME_INTERNAL_TOKEN", INTERNAL_TOKEN)
    monkeypatch.setenv("FA_LAST_GOOD_PROBE", "0")
    monkeypatch.delenv("FA_RUNTIME_ID", raising=False)

    store = _store(tmp_path, body)

    with _captured_logs() as logs:
        app = create_app(store=store, client=None, state_dir=str(tmp_path / "rt"),
                         enable_channels=False)
        with pytest.raises(StartupSchemaError) as excinfo:
            with TestClient(app):
                pytest.fail(f"{label}: 缺关键字段仍启动并进入服务状态（RT-001 未生效）")

    errors = excinfo.value.validation.errors
    assert any(error.startswith(expected_field) for error in errors), (label, errors)
    # 明确错误日志（不是 traceback 也不是静默；显式 handler 断言真实落日志）
    assert "STARTUP_SCHEMA_INVALID" in logs.text, logs.text
    assert expected_field in logs.text, logs.text
    # 状态如实落盘（重启后仍能查到上次为什么没起来）
    startup = json.loads((tmp_path / "rt" / "startup.json").read_text(encoding="utf-8"))
    assert startup["ok"] is False
    assert startup["status"] == "invalid"
    assert startup["code"] == "STARTUP_SCHEMA_INVALID"
    assert any(expected_field in error for error in startup["errors"])
    assert startup["runtime_id"], "启动校验结论必须带 Runtime ID"


# ---------------------------------------------------------------------------
# 2) 绕过 lifespan 也不能执行：/v1/execute、/v1/compare 503 明确错误码
# ---------------------------------------------------------------------------
def test_execute_and_compare_refuse_when_startup_invalid(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("FA_RUNTIME_INTERNAL_TOKEN", INTERNAL_TOKEN)
    monkeypatch.setenv("FA_LAST_GOOD_PROBE", "0")
    monkeypatch.delenv("FA_RUNTIME_ID", raising=False)

    store = _store(tmp_path, _broken(drop=["provider.base_url"]))
    app = create_app(store=store, client=None, state_dir=str(tmp_path / "rt"),
                     enable_channels=False)
    assert app.state.startup_validation["ok"] is False

    async def call() -> tuple[httpx.Response, httpx.Response]:
        transport = httpx.ASGITransport(app=app)
        headers = {"X-Runtime-Token": INTERNAL_TOKEN}
        async with httpx.AsyncClient(transport=transport, base_url="http://rt") as api:
            execute = await api.post(
                "/v1/execute",
                json={"messages": [{"role": "user", "content": "hi"}], "mode": "direct"},
                headers=headers,
            )
            compare = await api.post(
                "/v1/compare",
                json={"messages": [{"role": "user", "content": "hi"}],
                      "engines": ["flash"]},
                headers=headers,
            )
        return execute, compare

    execute, compare = asyncio.run(call())
    for response in (execute, compare):
        assert response.status_code == 503, response.text
        detail = response.json()["detail"]
        assert detail["code"] == "STARTUP_SCHEMA_INVALID"
        assert any("provider.base_url" in error for error in detail["errors"])


# ---------------------------------------------------------------------------
# 3) 合法配置：正常启动，/ready 200，健康接口如实回报校验结论
# ---------------------------------------------------------------------------
def test_valid_config_starts_and_reports_validation(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("FA_RUNTIME_INTERNAL_TOKEN", INTERNAL_TOKEN)
    monkeypatch.setenv("FA_LAST_GOOD_PROBE", "0")
    monkeypatch.delenv("FA_RUNTIME_ID", raising=False)

    store = RuntimeStateStore(tmp_path / "rt")
    store.apply_config(**_entry("v-ok", default_runtime_config()))
    app = create_app(store=store, client=None, state_dir=str(tmp_path / "rt"),
                     enable_channels=False)
    with TestClient(app) as api:
        health = api.get("/health").json()
        ready = api.get("/ready")
        config = api.get("/v1/config").json()

    assert ready.status_code == 200, ready.text
    assert health["config_valid"] is True
    validation = health["startup_validation"]
    assert validation["ok"] is True
    assert validation["source"] == "applied"
    assert validation["version_id"] == "v-ok"
    assert config["summary"]["startup_validation"]["ok"] is True


# ---------------------------------------------------------------------------
# 4) applied 坏 + last_good 好 → 回退 last_good（不再指向坏版本）
# ---------------------------------------------------------------------------
def test_applied_invalid_falls_back_to_last_good(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("FA_RUNTIME_INTERNAL_TOKEN", INTERNAL_TOKEN)
    monkeypatch.setenv("FA_LAST_GOOD_PROBE", "0")
    monkeypatch.delenv("FA_RUNTIME_ID", raising=False)

    store = _store(tmp_path, _broken(drop=["provider"]), valid_history=True)
    with _captured_logs() as logs:
        app = create_app(store=store, client=None, state_dir=str(tmp_path / "rt"),
                         enable_channels=False)
        with TestClient(app) as api:
            health = api.get("/health").json()
            ready = api.get("/ready")
            config = api.get("/v1/config").json()

    assert ready.status_code == 200, ready.text
    validation = health["startup_validation"]
    assert validation["ok"] is True
    assert validation["status"] == "fallback_last_good"
    assert validation["source"] == "last_good"
    assert validation["version_id"] == "v-good"
    assert validation["fallback_from_version_id"] == "v-bad"
    # 生效配置真的是 last_good（不是坏版本）
    assert config["config"]["provider"]["base_url"] == "http://mock-llm:8090/v1"
    assert store.effective_config()["provider"]["model"] == "mock-small"
    # 坏版本被标记 unhealthy，config.json 的 last_error 写明原因与回退目标
    summary = config["summary"]
    assert summary["unhealthy_version_id"] == "v-bad"
    assert summary["last_error"]["code"] == "STARTUP_SCHEMA_INVALID"
    assert summary["last_error"]["fallback_version_id"] == "v-good"
    assert "STARTUP_CONFIG_FALLBACK" in logs.text, logs.text


# ---------------------------------------------------------------------------
# 5) Runtime ID 校验：非法 ID 拒绝启动；与控制面声明不一致也拒绝
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("runtime_id", ["bad id/with space", "-leading-dash", "x" * 80])
def test_invalid_runtime_id_refuses_startup(
    tmp_path: Path, runtime_id: str, monkeypatch
) -> None:
    monkeypatch.setenv("FA_RUNTIME_INTERNAL_TOKEN", INTERNAL_TOKEN)
    monkeypatch.setenv("FA_LAST_GOOD_PROBE", "0")
    monkeypatch.setenv("FA_RUNTIME_ID", runtime_id)

    store = RuntimeStateStore(tmp_path / "rt")
    store.apply_config(**_entry("v-ok", default_runtime_config()))
    app = create_app(store=store, client=None, state_dir=str(tmp_path / "rt"),
                     enable_channels=False)
    with pytest.raises(StartupSchemaError) as excinfo:
        with TestClient(app):
            pytest.fail(f"非法 Runtime ID {runtime_id!r} 仍启动")
    assert excinfo.value.validation.code == "RUNTIME_ID_INVALID"
    assert any("RUNTIME_ID_INVALID" in error for error in excinfo.value.validation.errors)


def test_runtime_id_mismatch_with_declared_refuses_startup(tmp_path: Path) -> None:
    store = RuntimeStateStore(tmp_path / "rt")
    store.apply_config(**_entry("v-ok", default_runtime_config()))
    validation = store.validate_startup(
        runtime_id="runtime-a", declared_runtime_id="runtime-b"
    )
    assert validation.ok is False
    assert validation.code == "RUNTIME_ID_INVALID"
    assert any("不一致" in error for error in validation.errors)


# ---------------------------------------------------------------------------
# 6) 首次引导（无缓存配置）：env 解析可用则允许启动，口径如实标 env_bootstrap
# ---------------------------------------------------------------------------
def test_env_bootstrap_without_cached_config_is_allowed(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("FA_RUNTIME_INTERNAL_TOKEN", INTERNAL_TOKEN)
    monkeypatch.setenv("FA_LAST_GOOD_PROBE", "0")
    monkeypatch.delenv("FA_RUNTIME_ID", raising=False)
    monkeypatch.delenv("FA_PROVIDER_BASE_URL", raising=False)
    monkeypatch.delenv("FA_PROVIDER_MODEL", raising=False)

    app = create_app(store=None, client=None, state_dir=str(tmp_path / "fresh"),
                     enable_channels=False)
    with TestClient(app) as api:
        health = api.get("/health").json()
    validation = health["startup_validation"]
    assert validation["ok"] is True
    assert validation["status"] == "env_bootstrap"
    assert validation["source"] == "env"
    assert validation["version_id"] is None


# ---------------------------------------------------------------------------
# 7) 校验器本身：关键字段清单覆盖（防止清单被悄悄删项）
# ---------------------------------------------------------------------------
def test_critical_field_checklist_is_complete() -> None:
    from runtime.startup_validation import config_errors

    assert config_errors({}) != []
    assert config_errors(default_runtime_config()) == []

    body = default_runtime_config()
    body["provider"]["model"] = ""
    assert any(error.startswith("provider.model") for error in config_errors(body))

    body = default_runtime_config()
    body["runner"]["max_model_calls"] = True  # bool 不能冒充整数预算
    assert any("不是整数" in error for error in config_errors(body))
