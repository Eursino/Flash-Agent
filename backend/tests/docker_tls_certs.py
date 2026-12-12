"""测试用的 Docker API TLS 证书材料生成器（纯 cryptography，不依赖 openssl CLI）。

被 ``tests/test_node_docker_tls.py`` 与 ``tests/test_node_docker_tls_deploy.py`` 共用：
两处都需要"一套 CA + 客户端证书 + 服务端证书"和"另一套独立 CA"来验证真实握手。
"""

from __future__ import annotations

import ipaddress
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID, ObjectIdentifier


def _name(common_name: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])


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


def write_pem(path: Path, data: bytes) -> str:
    path.write_bytes(data)
    return str(path)


def write_key(path: Path, key, *, password: bytes | None = None) -> str:
    encryption = (
        serialization.BestAvailableEncryption(password)
        if password
        else serialization.NoEncryption()
    )
    return write_pem(
        path,
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            encryption,
        ),
    )


def write_cert(path: Path, cert: x509.Certificate) -> str:
    return write_pem(path, cert.public_bytes(serialization.Encoding.PEM))


def make_cert(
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


def make_ca(common_name: str = "fa-docker-test-ca") -> tuple[object, x509.Certificate]:
    """自签 CA：``basicConstraints`` + ``keyUsage(keyCertSign)`` 都必须 critical。

    OpenSSL 3（Python 3.13）校验很严：CA 不带 keyUsage 扩展时客户端直接报
    ``CA cert does not include key usage extension``。
    """
    ca_key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.now(timezone.utc)
    subject = _name(common_name)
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


def client_and_server_material(base: Path) -> dict[str, str]:
    """一套可用材料：客户端信任的 CA + 客户端证书/私钥 + 服务端证书/私钥。"""
    ca_key, ca_cert = make_ca()
    client_key = ec.generate_private_key(ec.SECP256R1())
    client_cert = make_cert(
        common_name="fa-node-client",
        public_key=client_key.public_key(),
        issuer_cert=ca_cert,
        issuer_key=ca_key,
        eku=ExtendedKeyUsageOID.CLIENT_AUTH,
    )
    server_key = ec.generate_private_key(ec.SECP256R1())
    server_cert = make_cert(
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
        "ca": write_cert(base / "ca.pem", ca_cert),
        "client_cert": write_cert(base / "client-cert.pem", client_cert),
        "client_key": write_key(base / "client-key.pem", client_key),
        "client_key_encrypted": write_key(
            base / "client-key-encrypted.pem", client_key, password=b"secret"
        ),
        "server_cert": write_cert(base / "server-cert.pem", server_cert),
        "server_key": write_key(base / "server-key.pem", server_key),
    }


def foreign_material(base: Path) -> dict[str, str]:
    """另一套完全独立的 CA：服务端证书由它签发（客户端不信任 → 必须校验失败）。"""
    ca_key, ca_cert = make_ca("fa-docker-test-ca-other")
    server_key = ec.generate_private_key(ec.SECP256R1())
    server_cert = make_cert(
        common_name="127.0.0.1",
        public_key=server_key.public_key(),
        issuer_cert=ca_cert,
        issuer_key=ca_key,
        san=[x509.IPAddress(ipaddress.ip_address("127.0.0.1"))],
        eku=ExtendedKeyUsageOID.SERVER_AUTH,
    )
    return {
        "ca": write_cert(base / "ca.pem", ca_cert),
        "server_cert": write_cert(base / "server-cert.pem", server_cert),
        "server_key": write_key(base / "server-key.pem", server_key),
    }
