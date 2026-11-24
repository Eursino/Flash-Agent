"""真机 TLS1.2/1.3 协商复测（只读：/_ping、/version）。

对同一台 Docker 26.1.4（192.168.112.55:2376）用同一套客户端证书，
分别测：不封顶（1.2-1.3）、封顶 1.2、强制 1.3。
结论只来自实测握手版本与 HTTP 状态。
"""
from __future__ import annotations

import socket
import ssl
import sys

HOST = "192.168.112.55"
PORT = 2376
BASE = "/opt/data/profiles/backend_dev/cache/scratch/mtls"


def ctx(*, maximum=None, minimum=None) -> ssl.SSLContext:
    c = ssl.create_default_context(cafile=f"{BASE}/ca.pem")
    c.load_cert_chain(f"{BASE}/client-cert.pem", f"{BASE}/client-key.pem")
    if maximum is not None:
        c.maximum_version = maximum
    if minimum is not None:
        c.minimum_version = minimum
    return c


def probe(label: str, context: ssl.SSLContext | None) -> dict:
    raw = socket.create_connection((HOST, PORT), timeout=10)
    try:
        if context is None:
            sock = context = ssl.create_default_context(cafile=f"{BASE}/ca.pem")
            # 只用 CA、不带客户端证书
            tls = ssl.create_default_context(cafile=f"{BASE}/ca.pem")
            wrapped = tls.wrap_socket(raw, server_hostname=HOST)
        else:
            wrapped = context.wrap_socket(raw, server_hostname=HOST)
        try:
            version = wrapped.version()
            cipher = wrapped.cipher()
            wrapped.sendall(b"GET /_ping HTTP/1.1\r\nHost: %s\r\nConnection: close\r\n\r\n" % HOST.encode())
            data = wrapped.recv(4096).decode("latin-1", "replace")
            status = data.split("\r\n", 1)[0]
            body = data.rsplit("\r\n\r\n", 1)[-1].strip()
            return {"label": label, "negotiated": version, "cipher": cipher[0] if cipher else None,
                    "status": status, "body": body[:60]}
        finally:
            wrapped.close()
    finally:
        try:
            raw.close()
        except OSError:
            pass


def main() -> int:
    cases = [
        ("no-cap(default 1.2-1.3)+client-cert", ctx()),
        ("cap-max-TLS1.2+client-cert", ctx(maximum=ssl.TLSVersion.TLSv1_2)),
        ("force-min-TLS1.3+client-cert", ctx(minimum=ssl.TLSVersion.TLSv1_3)),
        ("CA-only(no client cert)", None),
    ]
    rows = []
    for label, c in cases:
        try:
            rows.append(probe(label, c))
        except Exception as exc:  # noqa: BLE001
            rows.append({"label": label, "error": f"{type(exc).__name__}: {exc}"})
    for r in rows:
        print(r)
    return 0


if __name__ == "__main__":
    sys.exit(main())
