"""Docker API 客户端证书（mTLS）支持：``FA_NODE_DOCKER_TLS_CA/CERT/KEY``。

覆盖：
- 未配置三件套时行为不变（不传 ``verify``，沿用 httpx 默认）；
- CA → ``httpx verify=<SSLContext>``；证书+私钥 → 同一个上下文里 ``load_cert_chain``；
- **不封顶 TLS 版本**（2026-11-24 真机复测：TLS1.3 + 客户端证书可用；本地真实握手断言
  实际协商版本是 ``TLSv1.3``，而不是只断言属性）；
- 半套配置 / 证书不可读 / 加密私钥 → ``BackendUnavailable``（fail-closed，不静默降级，
  也不进入交互式口令提示）；
- SSLContext 缓存：成功构造后不再读盘；
- ``tls_report`` 的四态（``ok|missing|error|not_configured``，MINOR-2）；
- **真实 mTLS 握手**：本地起一个要求客户端证书的 TLS echo server，``inspect`` 走完整
  httpx → SSLContext → TLS1.3 + 客户端证书 → 200 链路；不带客户端证书、或客户端信任
  另一套 CA（服务端证书由别的 CA 签发）都必须连不上。

证书材料由 ``tests/docker_tls_certs.py`` 生成（与部署闭环用例共用）。
"""

from __future__ import annotations

import asyncio
import json
import ssl
from pathlib import Path

import httpx
import pytest

from node.backends import (
    TLS_CA_ENV,
    TLS_CERT_ENV,
    TLS_KEY_ENV,
    BackendUnavailable,
    DockerApiBackend,
    DockerTlsConfig,
    UnavailableBackend,
    build_backend_from_env,
    docker_tls_report,
    resolve_backend,
)
from tests.docker_tls_certs import client_and_server_material, foreign_material

TLS_ENVS = (TLS_CA_ENV, TLS_CERT_ENV, TLS_KEY_ENV)


@pytest.fixture(autouse=True)
def _clean_tls_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """每个用例都从「未配置客户端证书」开始，避免宿主机环境污染断言。"""
    for name in TLS_ENVS:
        monkeypatch.delenv(name, raising=False)


# --- 证书夹具（生成器在 tests/docker_tls_certs.py，供两个 TLS 用例文件共用）-------


@pytest.fixture(scope="module")
def tls_material(tmp_path_factory: pytest.TempPathFactory) -> dict[str, str]:
    return client_and_server_material(tmp_path_factory.mktemp("docker-tls"))


@pytest.fixture(scope="module")
def foreign_ca(tmp_path_factory: pytest.TempPathFactory) -> dict[str, str]:
    """另一套完全独立的 CA（用于「客户端信任的 CA 不是服务端证书签发者」负向用例）。"""
    return foreign_material(tmp_path_factory.mktemp("docker-tls-foreign"))


# --- 配置解析 / SSLContext 构造 ------------------------------------------------


def test_no_tls_env_keeps_previous_behaviour(monkeypatch: pytest.MonkeyPatch) -> None:
    """未配置三件套：上下文为 None，httpx 不传 verify（与修复前完全一致）。"""
    config = DockerTlsConfig.from_env()
    assert config.enabled is False
    assert config.build_context() is None

    captured: dict[str, object] = {}

    class RecordingClient:
        def __init__(self, **kwargs: object) -> None:
            captured.update(kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", RecordingClient)
    backend = DockerApiBackend("tcp://192.168.112.55:2376")
    backend._http()  # noqa: SLF001 - 断言客户端构造参数
    assert captured == {"timeout": 30.0}


def test_ca_only_verifies_server_and_keeps_default_tls_versions(
    monkeypatch: pytest.MonkeyPatch, tls_material: dict[str, str]
) -> None:
    monkeypatch.setenv(TLS_CA_ENV, tls_material["ca"])
    config = DockerTlsConfig.from_env()
    context = config.build_context()

    assert isinstance(context, ssl.SSLContext)
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True
    assert context.maximum_version == ssl.TLSVersion.MAXIMUM_SUPPORTED


def test_client_cert_loaded_and_tls_version_not_capped(
    monkeypatch: pytest.MonkeyPatch, tls_material: dict[str, str]
) -> None:
    """MINOR-1：不再封顶 TLS1.2 —— 真机实测 TLS1.3 + 客户端证书可用。"""
    monkeypatch.setenv(TLS_CA_ENV, tls_material["ca"])
    monkeypatch.setenv(TLS_CERT_ENV, tls_material["client_cert"])
    monkeypatch.setenv(TLS_KEY_ENV, tls_material["client_key"])

    config = DockerTlsConfig.from_env()
    context = config.build_context()

    assert isinstance(context, ssl.SSLContext)
    assert context.verify_mode == ssl.CERT_REQUIRED
    # 断言客户端证书真的装进了同一个上下文（load_cert_chain 成功即可用）
    assert context.get_ca_certs()
    assert context.maximum_version == ssl.TLSVersion.MAXIMUM_SUPPORTED
    assert context.minimum_version != ssl.TLSVersion.TLSv1_3  # 不强制 1.3，兼容旧服务端


def test_backend_wires_ssl_context_into_httpx_verify(
    monkeypatch: pytest.MonkeyPatch, tls_material: dict[str, str]
) -> None:
    """DockerApiBackend 必须把构造出的 SSLContext 作为 httpx 的 ``verify`` 传下去。"""
    monkeypatch.setenv(TLS_CA_ENV, tls_material["ca"])
    monkeypatch.setenv(TLS_CERT_ENV, tls_material["client_cert"])
    monkeypatch.setenv(TLS_KEY_ENV, tls_material["client_key"])

    captured: dict[str, object] = {}

    class RecordingClient:
        def __init__(self, **kwargs: object) -> None:
            captured.update(kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", RecordingClient)
    backend = DockerApiBackend("tcp://192.168.112.55:2376", tls=DockerTlsConfig.from_env())
    backend._http()  # noqa: SLF001

    verify = captured["verify"]
    assert isinstance(verify, ssl.SSLContext)
    assert verify.maximum_version == ssl.TLSVersion.MAXIMUM_SUPPORTED
    assert captured["timeout"] == 30.0


def test_ssl_context_is_built_once_and_cached(
    monkeypatch: pytest.MonkeyPatch, tls_material: dict[str, str]
) -> None:
    """MINOR-3：证书加载不能每次请求都做（同步读盘 + 解私钥会拖慢事件循环）。"""
    calls = {"n": 0}
    original = DockerTlsConfig.build_context

    def counting(self):  # noqa: ANN001
        calls["n"] += 1
        return original(self)

    monkeypatch.setattr(DockerTlsConfig, "build_context", counting)
    backend = DockerApiBackend(
        "tcp://192.168.112.55:2376",
        tls=DockerTlsConfig(
            ca=tls_material["ca"],
            cert=tls_material["client_cert"],
            key=tls_material["client_key"],
        ),
    )
    first = backend.build_context_once()
    second = backend.build_context_once()
    backend._http()  # noqa: SLF001
    backend._http()  # noqa: SLF001
    assert calls["n"] == 1
    assert first is second


def test_cert_without_key_is_fail_closed(
    monkeypatch: pytest.MonkeyPatch, tls_material: dict[str, str]
) -> None:
    monkeypatch.setenv(TLS_CERT_ENV, tls_material["client_cert"])
    with pytest.raises(BackendUnavailable) as excinfo:
        DockerTlsConfig.from_env().build_context()
    assert TLS_KEY_ENV in str(excinfo.value)


def test_unreadable_ca_is_fail_closed_and_mentions_ownership(tmp_path: Path) -> None:
    """证书文件读不到（含容器 uid 10001 读不了 root 600 的私有 key）→ 明确 503 语义。"""
    config = DockerTlsConfig(ca=str(tmp_path / "missing-ca.pem"))
    with pytest.raises(BackendUnavailable) as excinfo:
        config.build_context()
    message = str(excinfo.value)
    assert "TLS 证书读取失败" in message
    assert "10001" in message


def test_encrypted_private_key_is_rejected_without_prompt(
    tls_material: dict[str, str],
) -> None:
    """MINOR-3：加密私钥必须显式报错，不能退回 ``Enter PEM pass phrase:`` 交互提示。

    用例在任何情况下都会返回（不读 stdin）；若实现退回交互提示，这里会挂住/拿到
    ``OSError(EINVAL)``，断言就失败。
    """
    config = DockerTlsConfig(
        ca=tls_material["ca"],
        cert=tls_material["client_cert"],
        key=tls_material["client_key_encrypted"],
    )
    with pytest.raises(BackendUnavailable) as excinfo:
        config.build_context()
    message = str(excinfo.value)
    assert "加密私钥" in message
    assert TLS_KEY_ENV in message


def test_resolve_backend_carries_env_tls_config(
    monkeypatch: pytest.MonkeyPatch, tls_material: dict[str, str]
) -> None:
    monkeypatch.setenv("FA_NODE_DOCKER_API", "tcp://192.168.112.55:2376")
    monkeypatch.setenv(TLS_CA_ENV, tls_material["ca"])
    monkeypatch.setenv(TLS_CERT_ENV, tls_material["client_cert"])
    monkeypatch.setenv(TLS_KEY_ENV, tls_material["client_key"])

    for backend in (resolve_backend(), build_backend_from_env()):
        assert isinstance(backend, DockerApiBackend)
        assert backend.base_url == "https://192.168.112.55:2376"
        assert backend.tls.ca == tls_material["ca"]
        assert backend.tls.cert == tls_material["client_cert"]
        assert backend.tls.key == tls_material["client_key"]


# --- tls_report（MINOR-2：/ready 可见的准备状态）--------------------------------


def test_tls_report_states(tls_material: dict[str, str], tmp_path: Path) -> None:
    api = "tcp://192.168.112.55:2376"
    # 1) 完全没配 Docker API：不涉及 TLS
    assert docker_tls_report(UnavailableBackend())["state"] == "not_configured"
    # 2) 配了 API 但三件套全空 → missing（degraded）
    no_tls = docker_tls_report(DockerApiBackend(api))
    assert no_tls["state"] == "missing"
    assert no_tls["degraded"] is True
    # 3) 三件套可用 → ok
    ok_backend = DockerApiBackend(
        api,
        tls=DockerTlsConfig(
            ca=tls_material["ca"],
            cert=tls_material["client_cert"],
            key=tls_material["client_key"],
        ),
    )
    ok_report = docker_tls_report(ok_backend)
    assert ok_report["state"] == "ok" and ok_report["degraded"] is False
    # 4) 材料坏掉（CA 路径不存在）→ error（degraded，带原因）
    bad = docker_tls_report(
        DockerApiBackend(
            api,
            tls=DockerTlsConfig(
                ca=str(tmp_path / "nope.pem"),
                cert=tls_material["client_cert"],
                key=tls_material["client_key"],
            ),
        )
    )
    assert bad["state"] == "error" and bad["degraded"] is True
    assert "TLS 证书读取失败" in bad["error"]


# --- 真实 mTLS 握手（不是 mock：TLS1.3 + 客户端证书的完整链路）-------------------


def _server_context(material: dict[str, str]) -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(material["server_cert"], material["server_key"])
    context.load_verify_locations(cafile=material["ca"])
    context.verify_mode = ssl.CERT_REQUIRED  # 强制客户端证书（等价 dockerd tlsverify）
    return context


async def _start_echo_server(material: dict[str, str], payload: dict[str, object]):
    observed: dict[str, str] = {}

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        ssl_object = writer.get_extra_info("ssl_object")
        if ssl_object is not None:
            observed["version"] = ssl_object.version()
            cipher = ssl_object.cipher()
            observed["cipher"] = cipher[0] if cipher else ""
        await reader.readuntil(b"\r\n\r\n")
        body = json.dumps(payload).encode()
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
            + f"Content-Length: {len(body)}\r\n".encode()
            + b"Connection: close\r\n\r\n"
            + body
        )
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0, ssl=_server_context(material))
    port = server.sockets[0].getsockname()[1]
    return server, port, observed


async def test_inspect_over_real_mtls_handshake_with_tls13(
    tls_material: dict[str, str],
) -> None:
    """完整链路：httpx → verify=SSLContext + 客户端证书 → 服务端 200，且实际协商 TLS1.3。

    MINOR-1/MINOR-6：断言的是**服务端观测到的实际协商版本**，而不是 ``context.maximum_version``
    属性 —— 若将来有人重新加回封顶，这条用例会失败。
    """
    payload = {"Name": "/fa-runtime-1", "State": {"Status": "running"}}
    server, port, observed = await _start_echo_server(tls_material, payload)
    async with server:
        backend = DockerApiBackend(
            f"https://127.0.0.1:{port}",
            tls=DockerTlsConfig(
                ca=tls_material["ca"],
                cert=tls_material["client_cert"],
                key=tls_material["client_key"],
            ),
        )
        try:
            detail = await backend.inspect("fa-runtime-1")
        finally:
            await backend.aclose()
    assert detail == payload
    assert observed["version"] == "TLSv1.3", observed


async def test_handshake_without_client_cert_is_rejected(tls_material: dict[str, str]) -> None:
    """反证：只有 CA、没有客户端证书时握手被拒 —— 证明上面的成功来自客户端证书。"""
    server, port, _ = await _start_echo_server(tls_material, {"Name": "/x"})
    async with server:
        backend = DockerApiBackend(
            f"https://127.0.0.1:{port}",
            tls=DockerTlsConfig(ca=tls_material["ca"]),
        )
        try:
            with pytest.raises((httpx.ConnectError, httpx.ReadError, httpx.RemoteProtocolError)):
                await backend.inspect("fa-runtime-1")
        finally:
            await backend.aclose()


async def test_handshake_with_foreign_ca_is_rejected(
    tls_material: dict[str, str], foreign_ca: dict[str, str]
) -> None:
    """MINOR-6：服务端证书由**别的 CA** 签发时必须校验失败（证明 verify=<ctx> 真的生效）。

    客户端信任 ``ca.pem``，服务端用 ``foreign_ca`` 的证书 → ``CERTIFICATE_VERIFY_FAILED``。
    """
    server, port, _ = await _start_echo_server(foreign_ca, {"Name": "/x"})
    async with server:
        backend = DockerApiBackend(
            f"https://127.0.0.1:{port}",
            tls=DockerTlsConfig(
                ca=tls_material["ca"],
                cert=tls_material["client_cert"],
                key=tls_material["client_key"],
            ),
        )
        try:
            with pytest.raises(httpx.ConnectError):
                await backend.inspect("fa-runtime-1")
        finally:
            await backend.aclose()
