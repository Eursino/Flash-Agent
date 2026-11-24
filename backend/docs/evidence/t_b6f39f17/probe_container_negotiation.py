"""容器内（fa-node-a，Python 3.13 / OpenSSL 3.x）真机复测 TLS1.2/1.3 协商。

从 stdin 执行（docker exec -i fa-node-a python -），不在容器里落文件。
证书路径取容器内的 /etc/docker/tls（compose/docker run 的挂载点）。
"""
import socket
import ssl
import sys

HOST = "192.168.112.55"
PORT = 2376
D = "/etc/docker/tls"
print("python", sys.version.split()[0], "openssl", ssl.OPENSSL_VERSION)


def ctx(*, maximum=None, minimum=None):
    c = ssl.create_default_context(cafile=f"{D}/ca.pem")
    c.load_cert_chain(f"{D}/client-cert.pem", f"{D}/client-key.pem")
    if maximum is not None:
        c.maximum_version = maximum
    if minimum is not None:
        c.minimum_version = minimum
    return c


def probe(label, context):
    raw = socket.create_connection((HOST, PORT), timeout=10)
    try:
        wrapped = context.wrap_socket(raw, server_hostname=HOST)
        try:
            wrapped.sendall(
                b"GET /_ping HTTP/1.1\r\nHost: %s\r\nConnection: close\r\n\r\n" % HOST.encode()
            )
            data = wrapped.recv(4096).decode("latin-1", "replace")
            return {
                "label": label,
                "negotiated": wrapped.version(),
                "cipher": (wrapped.cipher() or ("",))[0],
                "status": data.split("\r\n", 1)[0],
                "body": data.rsplit("\r\n\r\n", 1)[-1].strip()[:16],
            }
        finally:
            wrapped.close()
    finally:
        try:
            raw.close()
        except OSError:
            pass


for label, kwargs in (
    ("no-cap(1.2-1.3)", {}),
    ("cap-max-1.2", {"maximum": ssl.TLSVersion.TLSv1_2}),
    ("force-min-1.3", {"minimum": ssl.TLSVersion.TLSv1_3}),
):
    try:
        print(probe(label, ctx(**kwargs)))
    except Exception as exc:  # noqa: BLE001
        print({"label": label, "error": f"{type(exc).__name__}: {exc}"})
