"""mTLS 的**部署闭环**与**可观测性**回归（MAJOR-1 / MINOR-2 / MINOR-4）。

两段：

1. ``compose`` 渲染核验（本机没有 docker compose CLI，用 PyYAML + 变量插值子集自己渲染）：
   ``deploy/docker-compose.yml`` 的 node 服务必须把三个 TLS 变量透传进容器、把证书目录
   只读挂到 ``/etc/docker/tls``、并且健康检查按 ``/ready`` 的 ``status`` 判定
   （否则 TLS 配错时容器仍是"静默 healthy"）；``deploy/.env.example`` 必须与之一致。
2. API 面：TLS 材料缺失/损坏时 ``/ready`` 报 ``degraded`` 且 ``POST /actions/*`` 仍是
   503 ``BACKEND_UNAVAILABLE``（不是只等第一次动作才暴露）。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.docker_tls_certs import client_and_server_material

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = ROOT / "deploy" / "docker-compose.yml"
ENV_EXAMPLE = ROOT / "deploy" / ".env.example"
ROOT_ENV_EXAMPLE = ROOT / ".env.example"

TLS_VARS = ("FA_NODE_DOCKER_TLS_CA", "FA_NODE_DOCKER_TLS_CERT", "FA_NODE_DOCKER_TLS_KEY")
TLS_CONTAINER_DIR = "/etc/docker/tls"

_INTERP = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


def _interpolate(value: str, env: dict[str, str]) -> str:
    def repl(match: re.Match[str]) -> str:
        name, default = match.group(1), match.group(2)
        if name in env and env[name] != "":
            return env[name]
        if default is not None:
            return default
        pytest.fail(f"compose 引用了未设置的变量 {name}（无默认值）")
        return ""  # pragma: no cover

    return _INTERP.sub(repl, value)


def _render_mapping(value: Any, env: dict[str, str]) -> dict[str, str]:
    if value is None:
        return {}
    pairs: list[tuple[Any, Any]] = []
    if isinstance(value, dict):
        pairs = list(value.items())
    elif isinstance(value, list):
        for item in value:
            key, _, val = str(item).partition("=")
            pairs.append((key, val))
    else:  # pragma: no cover
        pytest.fail(f"既不是 mapping 也不是 list：{type(value)!r}")
    return {str(key): _interpolate(str(val), env) for key, val in pairs}


def _node(env: dict[str, str]) -> dict[str, Any]:
    service = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]["node"]
    volumes = [_interpolate(str(item), env) for item in (service.get("volumes") or [])]
    return {
        "environment": _render_mapping(service.get("environment"), env),
        "volumes": volumes,
        "healthcheck": service.get("healthcheck") or {},
    }


CASES = [
    pytest.param({}, id="defaults"),
    pytest.param(
        {
            "FA_NODE_DOCKER_API": "tcp://192.168.112.55:2376",
            "FA_NODE_DOCKER_TLS_CA": "/etc/docker/tls/ca.pem",
            "FA_NODE_DOCKER_TLS_CERT": "/etc/docker/tls/client-cert.pem",
            "FA_NODE_DOCKER_TLS_KEY": "/etc/docker/tls/client-key.pem",
            "SSL_CERT_FILE": "/etc/docker/tls/ca.pem",
            "FA_NODE_DOCKER_TLS_DIR": "/etc/flash-agent/docker-tls",
        },
        id="mtls-configured",
    ),
]


@pytest.mark.parametrize("env", CASES)
def test_node_service_passes_tls_env_into_container(env: dict[str, str]) -> None:
    """MAJOR-1：三个 TLS 变量 + SSL_CERT_FILE 必须由 compose 透传（否则部署方配了也没用）。"""
    environment = _node(env)["environment"]
    for name in (*TLS_VARS, "SSL_CERT_FILE"):
        assert name in environment, f"compose 的 node 服务没有透传 {name}"
        expected = env.get(name, "")
        assert environment[name] == expected


@pytest.mark.parametrize("env", CASES)
def test_node_service_mounts_cert_dir_read_only(env: dict[str, str]) -> None:
    """证书目录必须挂到容器内 ``/etc/docker/tls`` 且只读（私钥不进镜像层）。"""
    volumes = _node(env)["volumes"]
    matches = [v for v in volumes if v.endswith(f":{TLS_CONTAINER_DIR}:ro")]
    assert matches, f"node 服务缺少 {TLS_CONTAINER_DIR} 只读挂载：{volumes}"
    host_dir = env.get("FA_NODE_DOCKER_TLS_DIR", "./docker-tls")
    assert matches[0].split(":", 1)[0] == host_dir

    # 默认宿主目录必须在仓库里存在：否则首次 compose up 会由 docker daemon 以 root
    # 身份自动创建一个空目录（开发机上是噪音，也可能与部署方的真实证书目录混淆）。
    if "FA_NODE_DOCKER_TLS_DIR" not in env:
        assert (COMPOSE.parent / "docker-tls").is_dir()


def test_node_healthcheck_fails_when_tls_degraded() -> None:
    """MAJOR-1/MINOR-2：健康检查必须按 ``/ready`` 的 status 判定，不能只看 HTTP 200。"""
    healthcheck = _node({})["healthcheck"]
    test = healthcheck.get("test")
    assert isinstance(test, list) and test[:2] == ["CMD", "python"]
    command = " ".join(str(part) for part in test)
    assert "127.0.0.1:8092/ready" in command
    assert "'ok'" in command or '"ok"' in command, command
    assert "SystemExit" in command


def test_env_example_documents_the_three_tls_vars() -> None:
    """MINOR-4：env 示例必须与 compose 入口同名同空位，且不夹带任何真实证书材料。"""
    text = ENV_EXAMPLE.read_text(encoding="utf-8")
    for name in (*TLS_VARS, "SSL_CERT_FILE", "FA_NODE_DOCKER_TLS_DIR"):
        assert re.search(rf"^{name}=", text, flags=re.MULTILINE), f".env.example 缺少 {name}"
    assert "BEGIN" not in text.upper(), ".env.example 里不应出现 PEM 材料"
    # 值必须是空（示例不能让人误以为已配置）：非空的值会让 /ready 之外的行为不可预测
    for line in text.splitlines():
        if line.startswith(TLS_VARS) or line.startswith("SSL_CERT_FILE="):
            assert line.rstrip().endswith("="), f"示例变量必须是空值：{line!r}"


def test_root_env_example_also_documents_tls_vars() -> None:
    text = ROOT_ENV_EXAMPLE.read_text(encoding="utf-8")
    for name in (*TLS_VARS, "FA_NODE_DOCKER_API"):
        assert re.search(rf"^{name}=", text, flags=re.MULTILINE), f"根 .env.example 缺少 {name}"


# --- API 面：/ready 暴露 TLS 配置错误（MINOR-2）--------------------------------


@pytest.fixture(scope="module")
def tls_kit(tmp_path_factory: pytest.TempPathFactory) -> dict[str, str]:
    """一套可用材料（CA + 客户端证书/私钥 + 服务端证书/私钥）。"""
    return client_and_server_material(tmp_path_factory.mktemp("docker-tls-deploy"))


@pytest.fixture()
def action_token(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    monkeypatch.setenv("FA_NODE_ACTION_TOKEN", "test-node-token")
    monkeypatch.delenv("FA_ALLOW_INSECURE_INTERNAL", raising=False)
    return {"X-Node-Token": "test-node-token"}


def _client(backend: Any):  # noqa: ANN202
    from fastapi.testclient import TestClient

    from node.service import create_app

    app = create_app(backend=backend)
    return TestClient(app)


def test_ready_reports_degraded_when_tls_material_broken(
    action_token, tmp_path: Path, tls_kit, caplog
) -> None:
    """坏 CA：``/ready`` 必须是 degraded + docker_tls.state=error（不是静默 ok）。"""
    import logging

    from node.backends import DockerApiBackend, DockerTlsConfig

    backend = DockerApiBackend(
        "tcp://127.0.0.1:2376",
        tls=DockerTlsConfig(
            ca=str(tmp_path / "missing-ca.pem"),
            cert=tls_kit["client_cert"],
            key=tls_kit["client_key"],
        ),
    )
    with caplog.at_level(logging.WARNING, logger="node.service"):
        with _client(backend) as client:
            health = client.get("/health")
            assert health.status_code == 200  # 存活探针仍是 200（liveness）

            ready = client.get("/ready").json()
            assert ready["status"] == "degraded", ready
            assert ready["degraded_reasons"] == ["docker_tls_error"]
            assert ready["docker_tls"]["state"] == "error"
            assert "TLS 证书读取失败" in ready["docker_tls"]["error"]
            assert "10001" in ready["docker_tls"]["error"]

            # 动作面仍是 503（fail-closed），且错误里有原因
            response = client.post("/actions/health", headers=action_token)
            assert response.status_code == 503, response.text
            assert response.json()["error"]["code"] == "BACKEND_UNAVAILABLE"
            assert "TLS" in response.json()["error"]["message"]

    # 启动期也必须有告警日志（不得静默 healthy）
    assert any("TLS 降级" in record.getMessage() for record in caplog.records), caplog.text


def test_ready_reports_missing_when_api_configured_without_tls(action_token) -> None:
    from node.backends import DockerApiBackend

    with _client(DockerApiBackend("tcp://127.0.0.1:2376")) as client:
        ready = client.get("/ready").json()
        assert ready["status"] == "degraded", ready
        assert ready["degraded_reasons"] == ["docker_tls_missing"]
        assert ready["docker_tls"]["state"] == "missing"


def test_ready_ok_when_tls_material_is_usable(action_token, tls_kit) -> None:
    from node.backends import DockerApiBackend, DockerTlsConfig

    backend = DockerApiBackend(
        "tcp://127.0.0.1:2376",
        tls=DockerTlsConfig(
            ca=tls_kit["ca"],
            cert=tls_kit["client_cert"],
            key=tls_kit["client_key"],
        ),
    )
    with _client(backend) as client:
        ready = client.get("/ready").json()
        assert ready["status"] == "ok", ready
        assert ready["degraded_reasons"] == []
        assert ready["docker_tls"]["state"] == "ok"


def test_ready_ok_without_docker_backend(action_token) -> None:
    """开发态（未配置 Docker API）：TLS 不适用，/ready 不应误报 degraded。"""
    from node.backends import UnavailableBackend

    with _client(UnavailableBackend()) as client:
        ready = client.get("/ready").json()
        assert ready["status"] == "ok", ready
        assert ready["docker_tls"]["state"] == "not_configured"
