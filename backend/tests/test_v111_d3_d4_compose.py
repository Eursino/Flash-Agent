"""v1.1.1 D3/D4 部署缺陷证伪用例（基线红 → 修复绿）。

D3：``deploy/docker-compose.yml`` 曾把 console 的 ``FA_ALLOWED_ORIGINS`` 写死为
``http://localhost:5173,http://localhost:8000``。用 ``http://192.168.112.55`` 打开 Console
时，浏览器对**同源 POST** 也带 ``Origin: http://192.168.112.55``，白名单不含它就是
403 ``ORIGIN_NOT_ALLOWED``（写操作全部失败）。修法：改成 ``.env`` 驱动
``${FA_ALLOWED_ORIGINS:-http://localhost:5173,http://localhost:8000}``，``deploy/.env.example``
给出含部署主机的示例，docs/deployment 说明。

D4：compose 各服务无 ``restart`` 策略，宿主重启 / 容器异常退出后不会自动拉起。

用例只做**静态渲染断言**（不跑 docker compose）：compose 变量插值取 ``${VAR}`` /
``${VAR:-default}`` 子集，与 ``test_info_compose_ownership_labels.py`` 同一口径。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = ROOT / "deploy" / "docker-compose.yml"
ENV_EXAMPLE = ROOT / "deploy" / ".env.example"
DOCS = ROOT / "docs" / "deployment"

#: 修复后必须存在的「.env 驱动」默认值（仅本地开发拓扑）。
LOCAL_DEFAULT = "http://localhost:5173,http://localhost:8000"
#: 部署主机示例（需求 D3 里的真实主机）。
DEPLOY_HOST_ORIGIN = "http://192.168.112.55"

_INTERP = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


def _compose() -> dict[str, Any]:
    return yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))


def _interpolate(value: str, env: dict[str, str]) -> str:
    """compose 变量插值子集：``${VAR}`` / ``${VAR:-default}``（缺省值可为空串）。"""

    def repl(match: re.Match[str]) -> str:
        name, default = match.group(1), match.group(2)
        if name in env and env[name] != "":
            return env[name]
        if default is not None:
            return default
        raise AssertionError(f"compose 引用了未设置的变量 {name} 且无默认值")

    return _INTERP.sub(repl, value)


def _console_env() -> dict[str, Any]:
    env = _compose()["services"]["console"]["environment"]
    assert isinstance(env, dict), "console.environment 应为 mapping"
    return env


# --- D3 ---


def test_console_allowed_origins_is_env_driven_not_hardcoded():
    """console 的 Origin 白名单必须是 ``${FA_ALLOWED_ORIGINS:-<local default>}``。"""
    raw = _console_env().get("FA_ALLOWED_ORIGINS")
    assert raw is not None, "console 未声明 FA_ALLOWED_ORIGINS（Origin 校验会退化成空白名单）"
    assert isinstance(raw, str)
    # 修复前这里是裸字面量，既不含变量引用、也无法被 deploy/.env 覆盖。
    assert "${FA_ALLOWED_ORIGINS" in raw, f"FA_ALLOWED_ORIGINS 仍是写死的字面量：{raw!r}"
    assert raw == "${FA_ALLOWED_ORIGINS:-" + LOCAL_DEFAULT + "}", raw


def test_console_allowed_origins_renders_deploy_host_from_env():
    """``deploy/.env`` 里配置部署主机后，渲染值必须就是它（不是 localhost 默认值）。"""
    raw = _console_env()["FA_ALLOWED_ORIGINS"]
    rendered = _interpolate(raw, {"FA_ALLOWED_ORIGINS": DEPLOY_HOST_ORIGIN})
    assert rendered == DEPLOY_HOST_ORIGIN
    assert "localhost" not in rendered


def test_console_allowed_origins_falls_back_to_local_defaults():
    """未配置时退回本地开发默认值（不能渲染成空串 —— 空白名单会让所有写操作 403）。"""
    raw = _console_env()["FA_ALLOWED_ORIGINS"]
    assert _interpolate(raw, {}) == LOCAL_DEFAULT


def test_env_example_documents_deploy_host_origin():
    text = ENV_EXAMPLE.read_text(encoding="utf-8")
    lines = [line.strip() for line in text.splitlines()]
    assert any(line.startswith("FA_ALLOWED_ORIGINS") for line in lines), (
        "deploy/.env.example 缺少 FA_ALLOWED_ORIGINS 行"
    )
    # 示例必须给出「含部署主机」的写法，而不是只重复 localhost 默认值。
    assert DEPLOY_HOST_ORIGIN in text, "deploy/.env.example 未给出部署主机 Origin 示例"
    assert "ORIGIN_NOT_ALLOWED" in text, "deploy/.env.example 未说明 403 ORIGIN_NOT_ALLOWED 后果"


def test_deployment_docs_explain_env_driven_origins():
    docs = (
        (DOCS / "02_console.md").read_text(encoding="utf-8")
        + (DOCS / "03_frontend.md").read_text(encoding="utf-8")
    )
    assert "FA_ALLOWED_ORIGINS" in docs
    # 文档必须说明「由 deploy/.env 驱动」，否则部署方仍会按写死 localhost 理解。
    assert re.search(r"`deploy/\.env`[^\n]*FA_ALLOWED_ORIGINS|FA_ALLOWED_ORIGINS[^\n]*deploy/\.env", docs), (
        "文档未说明 compose 的 FA_ALLOWED_ORIGINS 由 deploy/.env 驱动"
    )


# --- D4 ---


def test_every_compose_service_restarts_unless_stopped():
    services = _compose()["services"]
    assert set(services) >= {"postgres", "console", "runtime", "node"}, sorted(services)
    missing = {
        name: service.get("restart")
        for name, service in services.items()
        if service.get("restart") != "unless-stopped"
    }
    assert not missing, f"以下服务缺 restart: unless-stopped：{missing}"


def test_restart_policy_documented():
    doc = (DOCS / "08_operations.md").read_text(encoding="utf-8")
    assert "restart: unless-stopped" in doc
    # 语义说明：人工 stop 后不自动拉起（unless-stopped vs always）。
    assert "unless-stopped" in doc and "人工" in doc
