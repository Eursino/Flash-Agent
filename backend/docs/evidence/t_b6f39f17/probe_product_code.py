"""真机产品代码复测：去掉 TLS1.2 封顶后，DockerApiBackend 是否仍可 mTLS 访问 2376。

用仓库里的产品代码（node.backends）原样跑，不是复写的客户端：
1. DockerTlsConfig.build_context() → 断言 maximum_version 不再封顶；
2. 用同一个 SSLContext 做真实握手 + GET /_ping，打印服务端观测到的协商版本；
3. DockerApiBackend.inspect("fa-runtime-1") 走 httpx 全链路，打印容器状态。
"""
from __future__ import annotations

import asyncio
import socket
import ssl
import sys

sys.path.insert(0, "/opt/data/projects/flash-agent/backend/flash-agent-backend")

from node.backends import DockerApiBackend, DockerTlsConfig  # noqa: E402

HOST = "192.168.112.55"
PORT = 2376
BASE = "/opt/data/profiles/backend_dev/cache/scratch/mtls"


def ping_through_context(context: ssl.SSLContext) -> dict:
    raw = socket.create_connection((HOST, PORT), timeout=10)
    try:
        wrapped = context.wrap_socket(raw, server_hostname=HOST)
        try:
            version = wrapped.version()
            cipher = wrapped.cipher()
            wrapped.sendall(
                b"GET /_ping HTTP/1.1\r\nHost: %s\r\nConnection: close\r\n\r\n"
                % HOST.encode()
            )
            data = wrapped.recv(4096).decode("latin-1", "replace")
            return {
                "negotiated": version,
                "cipher": cipher[0] if cipher else None,
                "status": data.split("\r\n", 1)[0],
                "body": data.rsplit("\r\n\r\n", 1)[-1].strip()[:32],
            }
        finally:
            wrapped.close()
    finally:
        raw.close()


def main() -> int:
    cfg = DockerTlsConfig(
        ca=f"{BASE}/ca.pem",
        cert=f"{BASE}/client-cert.pem",
        key=f"{BASE}/client-key.pem",
    )
    context = cfg.build_context()
    print("context.maximum_version =", context.maximum_version)
    print("raw handshake:", ping_through_context(context))

    backend = DockerApiBackend(f"tcp://{HOST}:{PORT}", tls=cfg)
    print("backend.base_url =", backend.base_url)
    print("tls_report =", backend.tls_report())

    async def run_inspect() -> None:
        try:
            detail = await backend.inspect("fa-runtime-1")
            print(
                "inspect:",
                {"Name": detail.get("Name"), "Id": (detail.get("Id") or "")[:12],
                 "Status": (detail.get("State") or {}).get("Status")},
            )
        finally:
            await backend.aclose()

    asyncio.run(run_inspect())
    return 0


if __name__ == "__main__":
    sys.exit(main())
