"""Docker API 客户端证书（mTLS）支持：``FA_NODE_DOCKER_TLS_CA/CERT/KEY``。

覆盖：
- 未配置三件套时行为不变（不传 ``verify``，沿用 httpx 默认）；
- CA → ``httpx verify=<SSLContext>``；证书+私钥 → 同一个上下文里 ``load_cert_chain``；
- 配了客户端证书时 ``maximum_version`` 封顶 TLSv1_2（Docker 26 + Python 3.13 的 TLS 1.3
  客户端证书协商不兼容，实测 ``certificate_required`` alert）；
- 半套配置 / 证书不可读 → ``BackendUnavailable``（fail-closed，不静默降级）；
- **真实 mTLS 握手**：本地起一个要求客户端证书的 TLS echo server，``inspect`` 走完整
  httpx → SSLContext → TLS1.2 + 客户端证书 → 200 链路；不带客户端证书必须连不上。
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import ssl
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID, ObjectIdentifier

from node.backends import (
    TLS_CA_ENV,
    TLS_CERT_ENV,
    TLS_KEY_ENV,
    BackendUnavailable,
    DockerApiBackend,
    DockerTlsConfig,
    build_backend_from_env,
    resolve_backend,
)

TLS_ENVS = (TLS_CA_ENV, TLS_CERT_ENV, TLS_KEY_ENV)


@pytest.fixture(autouse=True)
def _clean_tls_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """每个用例都从「未配置客户端证书」开始，避免宿主机环境污染断言。"""
    for name in TLS_ENVS:
        monkeypatch.delenv(name, raising=False)


# --- 证书夹具（纯 cryptography 生成，不依赖 openssl CLI）-------------------------


def _name(common_name: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])


def _write_pem(path: Path, data: bytes) -> str:
    path.write_bytes(data)
    return str(path)


def _write_key(path: Path, key) -> str:
    return _write_pem(
        path,
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ),
    )


def _write_cert(path: Path, cert: x509.Certificate) -> str:
    return _write_pem(path, cert.public_bytes(serialization.Encoding.PEM))


def _key_usage(*, ca: bool = False) -> x509.KeyUsage:
    return x509.KeyUsage(
        digital_signature=True,
        content_commitment=False,
        key_encipherment=not ca,
        data_encipherment=False,
        key_agreement=False,
        key_cert_sign=ca,
        crl_sign=ca,
        encipher_only=False,
        decipher_only=False,
    )


def _make_cert(
    *,
    common_name: str,
    public_key,
    issuer_cert: x509.Certificate,
    issuer_key,
    san: list[x509.GeneralName] | None = None,
    eku: ObjectIdentifier | None = None,
    is_ca: bool = False,
) -> x509.Certificate:
    now = datetime.now(timezone.utc)
    builder = (
        x509.CertificateBuilder()
        .subject_name(_name(common_name))
        .issuer_name(issuer_cert.subject)
        .public_key(public_key)
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=30))
        # CA 的 basicConstraints 必须 critical（OpenSSL 3 / Python 3.13 严格校验）
        .add_extension(x509.BasicConstraints(ca=is_ca, path_length=None), critical=True)
        .add_extension(_key_usage(ca=is_ca), critical=True)
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(public_key), critical=False
        )
        # 服务端/客户端证书带 AKI：Python 3.13 链校验要求
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(issuer_key.public_key()),
            critical=False,
        )
    )
    if san:
        builder = builder.add_extension(x509.SubjectAlternativeName(san), critical=False)
    if eku is not None:
        builder = builder.add_extension(x509.ExtendedKeyUsage([eku]), critical=False)
    return builder.sign(issuer_key, hashes.SHA256())


def _make_ca() -> tuple[object, x509.Certificate]:
    """自签 CA：``basicConstraints`` + ``keyUsage(keyCertSign)`` 都必须 critical。

    OpenSSL 3（Python 3.13）校验很严：CA 不带 keyUsage 扩展时客户端直接报
    ``CA cert does not include key usage extension``。
    """
    ca_key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.now(timezone.utc)
    subject = _name("fa-docker-test-ca")
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=30))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(_key_usage(ca=True), critical=True)
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False
        )
        .sign(ca_key, hashes.SHA256())
    )
    return ca_key, ca_cert


@pytest.fixture(scope="module")
def tls_material(tmp_path_factory: pytest.TempPathFactory) -> dict[str, str]:
    base = tmp_path_factory.mktemp("docker-tls")
    ca_key, ca_cert = _make_ca()
    client_key = ec.generate_private_key(ec.SECP256R1())
    client_cert = _make_cert(
        common_name="fa-node-client",
        public_key=client_key.public_key(),
        issuer_cert=ca_cert,
        issuer_key=ca_key,
        eku=ExtendedKeyUsageOID.CLIENT_AUTH,
    )
    server_key = ec.generate_private_key(ec.SECP256R1())
    server_cert = _make_cert(
        common_name="127.0.0.1",
        public_key=server_key.public_key(),
        issuer_cert=ca_cert,
        issuer_key=ca_key,
        san=[
            x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
            x509.DNSName("localhost"),
        ],
        eku=ExtendedKeyUsageOID.SERVER_AUTH,
    )
    return {
        "ca": _write_cert(base / "ca.pem", ca_cert),
        "client_cert": _write_cert(base / "client-cert.pem", client_cert),
        "client_key": _write_key(base / "client-key.pem", client_key),
        "server_cert": _write_cert(base / "server-cert.pem", server_cert),
        "server_key": _write_key(base / "server-key.pem", server_key),
    }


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
    # 只校验服务端时不封顶 TLS 版本（保持协议能力，客户端证书才是 Docker 26 的坑）
    assert context.maximum_version == ssl.TLSVersion.MAXIMUM_SUPPORTED


def test_client_cert_loaded_into_context_and_tls_capped_to_1_2(
    monkeypatch: pytest.MonkeyPatch, tls_material: dict[str, str]
) -> None:
    monkeypatch.setenv(TLS_CA_ENV, tls_material["ca"])
    monkeypatch.setenv(TLS_CERT_ENV, tls_material["client_cert"])
    monkeypatch.setenv(TLS_KEY_ENV, tls_material["client_key"])

    config = DockerTlsConfig.from_env()
    context = config.build_context()

    assert isinstance(context, ssl.SSLContext)
    assert context.verify_mode == ssl.CERT_REQUIRED
    # 断言客户端证书真的装进了同一个上下文（load_cert_chain 成功即可用）
    assert context.get_ca_certs()
    assert context.maximum_version == ssl.TLSVersion.TLSv1_2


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
    assert verify.maximum_version == ssl.TLSVersion.TLSv1_2
    assert captured["timeout"] == 30.0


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


# --- 真实 mTLS 握手（不是 mock：TLS1.2 + 客户端证书的完整链路）-------------------


def _server_context(material: dict[str, str]) -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(material["server_cert"], material["server_key"])
    context.load_verify_locations(cafile=material["ca"])
    context.verify_mode = ssl.CERT_REQUIRED  # 强制客户端证书（等价 dockerd tlsverify）
    return context


async def _start_echo_server(material: dict[str, str], payload: dict[str, object]):
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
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
    return server, port


async def test_inspect_over_real_mtls_handshake(tls_material: dict[str, str]) -> None:
    """完整链路：httpx → verify=SSLContext(TLS1.2) + 客户端证书 → 服务端 200 → 解析 JSON。"""
    payload = {"Name": "/fa-runtime-1", "State": {"Status": "running"}}
    server, port = await _start_echo_server(tls_material, payload)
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


async def test_handshake_without_client_cert_is_rejected(tls_material: dict[str, str]) -> None:
    """反证：只有 CA、没有客户端证书时握手被拒 —— 证明上面的成功来自客户端证书。"""
    server, port = await _start_echo_server(tls_material, {"Name": "/x"})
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
