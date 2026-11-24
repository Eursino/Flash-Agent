"""媒体下载器 SSRF 收口（MAJOR-M4）：效果级用例，默认策略必须拒绝内网/回环/元数据。

审查证据（``docs/code_review_report_media_r1.md`` M4）：
- P3b 明文 ``http://`` 下载成功；
- P3c 我方媒体服务器 307 到 ``http://127.0.0.1:<内部端口>/secret``，旧下载器**跟随**
  并取回内部内容 ``INTERNAL-SECRET-42``（内网探测 + 数据外带）。

本文件用**真实 HTTP 服务 + 真实 httpx 请求**验证修复后的行为，不依赖被测代码自报：
1. 默认拒绝明文 http（受控白名单除外）；
2. 目标解析到私网/回环/链路本地/云元数据/IPv4-mapped 一律 ``BLOCKED_HOST``，且**不发出请求**；
3. **重定向后再次校验**：首跳合法、次跳内网 → 拒绝；
4. 重定向次数有上限（不会无限跟随）；
5. ``MediaIngestor`` 把拒绝如实记成 ``BLOCKED_HOST``（不落盘、不静默）；
6. 放行时行为不变（受控白名单 https 正常下载，防止「一刀切」导致真实媒体全挂）。
"""

from __future__ import annotations

import base64
import ipaddress
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable, Iterable

import pytest

from runtime.channels.media import (
    HttpMediaFetcher,
    MediaError,
    MediaHostPolicy,
    MediaIngestor,
    MediaLimits,
    MediaRef,
    blocked_address_reason,
)

#: 测试用「DNS」：完全由用例决定解析结果，不依赖真实网络。
PUBLIC_IP = "93.184.216.34"
INTERNAL_IP = "10.1.2.3"
LOOPBACK_IP = "127.0.0.1"
METADATA_IP = "169.254.169.254"


def _resolver(mapping: dict[str, str | list[str]]) -> Callable[[str, int], list[str]]:
    def resolve(host: str, port: int) -> list[str]:
        key = (host or "").lower()
        if key not in mapping:
            raise OSError(f"unknown host {host}")
        value = mapping[key]
        return [value] if isinstance(value, str) else list(value)

    return resolve


def _policy(
    mapping: dict[str, str | list[str]],
    *,
    http_hosts: Iterable[str] = (),
    private_hosts: Iterable[str] = (),
    max_redirects: int = 3,
) -> MediaHostPolicy:
    return MediaHostPolicy(
        http_allowed_hosts=frozenset(http_hosts),
        private_allowed_hosts=frozenset(private_hosts),
        max_redirects=max_redirects,
        resolver=_resolver(mapping),
    )


class _Server:
    """最小 HTTP 服务（真实 socket）：统计命中数并按需返回重定向/内容。"""

    def __init__(self, handler: type[BaseHTTPRequestHandler]) -> None:
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> "_Server":
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self._server.server_port}"

    @property
    def hits(self) -> int:
        return int(getattr(self._server.RequestHandlerClass, "hits", 0))


def _handler(redirect_to: str | None, body: bytes = b"--") -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        hits = 0

        def do_GET(self) -> None:  # noqa: N802 - http.server 约定
            type(self).hits += 1
            if redirect_to:
                self.send_response(307)
                self.send_header("Location", redirect_to)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: object, **kwargs: object) -> None:  # 静音
            return

    return Handler


# ---------------------------------------------------------------------------
# 1. 地址判定（纯函数面）：内网/回环/链路本地/元数据/IPv4-mapped 全部命中
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "address",
    [
        INTERNAL_IP,
        "172.16.5.5",
        "192.168.1.10",
        LOOPBACK_IP,
        METADATA_IP,
        "fd00::1",
        "::1",
        "fe80::1",
        "0.0.0.0",
        "100.64.1.1",
        "::ffff:127.0.0.1",
    ],
)
def test_blocked_address_reason_covers_internal_ranges(address: str) -> None:
    assert blocked_address_reason(address), address


@pytest.mark.parametrize("address", [PUBLIC_IP, "8.8.8.8", "2606:4700:4700::1111"])
def test_blocked_address_reason_allows_public(address: str) -> None:
    assert blocked_address_reason(address) is None, address


def test_ipv4_mapped_loopback_is_blocked_via_inner_address() -> None:
    """``::ffff:127.0.0.1`` 必须按内层 IPv4 判定（否则是最常见的绕过写法）。"""
    assert blocked_address_reason("::ffff:127.0.0.1") == "回环地址"
    assert blocked_address_reason("::ffff:10.0.0.1") == "私网/保留地址"


# ---------------------------------------------------------------------------
# 2. scheme 策略：https 默认放行、明文 http 默认拒绝、白名单 http 放行
# ---------------------------------------------------------------------------
def test_https_public_host_allowed_and_http_rejected_by_default() -> None:
    policy = _policy({"cdn.example.com": PUBLIC_IP})
    assert policy.validate("https://cdn.example.com/a.png")
    with pytest.raises(MediaError) as excinfo:
        policy.validate("http://cdn.example.com/a.png")
    assert excinfo.value.code == "BAD_SCHEME"
    assert "白名单" in str(excinfo.value)


def test_http_allowed_only_for_whitelisted_host() -> None:
    policy = _policy(
        {"media.internal-cdn.example": LOOPBACK_IP, "cdn.example.com": PUBLIC_IP},
        http_hosts={"media.internal-cdn.example"},
        private_hosts={"media.internal-cdn.example"},
    )
    assert policy.validate("http://media.internal-cdn.example/a.png")
    with pytest.raises(MediaError) as excinfo:
        policy.validate("http://cdn.example.com/a.png")
    assert excinfo.value.code == "BAD_SCHEME"


def test_credentials_in_url_rejected() -> None:
    policy = _policy({"cdn.example.com": PUBLIC_IP})
    with pytest.raises(MediaError) as excinfo:
        policy.validate("https://user:pass@cdn.example.com/a.png")
    assert excinfo.value.code == "BAD_URL"


@pytest.mark.parametrize("url", ["file:///etc/passwd", "gopher://cdn.example.com/x",
                                 "ftp://cdn.example.com/x"])
def test_non_http_schemes_rejected(url: str) -> None:
    policy = _policy({"cdn.example.com": PUBLIC_IP})
    with pytest.raises(MediaError) as excinfo:
        policy.validate(url)
    assert excinfo.value.code == "BAD_SCHEME"


# ---------------------------------------------------------------------------
# 3. 内网目标：拒绝且**不发出任何请求**（真实 fetcher，假 DNS）
# ---------------------------------------------------------------------------
async def test_fetch_internal_host_rejected_without_any_request() -> None:
    with _Server(_handler(None, b"INTERNAL-SECRET-42")) as server:
        port = server.base.rsplit(":", 1)[1]
        policy = _policy(
            {"127.0.0.1": LOOPBACK_IP},
            http_hosts={"127.0.0.1"},
            private_hosts=(),  # 未登记 → 回环必须被拒（即便它真的指向本地服务）
        )
        fetcher = HttpMediaFetcher(policy=policy)
        try:
            with pytest.raises(MediaError) as excinfo:
                await fetcher.fetch(f"{server.base}/secret", max_bytes=1024, timeout=5)
        finally:
            await fetcher.aclose()
        assert excinfo.value.code == "BLOCKED_HOST"
        assert "回环" in str(excinfo.value)
        assert server.hits == 0, "被拒目标不得真正发出请求"
        assert port  # 端口取出仅用于可读性（不参与断言）


async def test_fetch_metadata_network_rejected() -> None:
    policy = _policy({"metadata.example": METADATA_IP}, http_hosts={"metadata.example"})
    fetcher = HttpMediaFetcher(policy=policy)
    try:
        with pytest.raises(MediaError) as excinfo:
            await fetcher.fetch(
                "http://metadata.example/latest/meta-data/iam/security-credentials/",
                max_bytes=1024, timeout=5,
            )
    finally:
        await fetcher.aclose()
    assert excinfo.value.code == "BLOCKED_HOST"
    assert "链路本地" in str(excinfo.value)


# ---------------------------------------------------------------------------
# 4. 重定向：跟随前重新校验（审查 P3c 的回归点）
# ---------------------------------------------------------------------------
async def test_redirect_to_internal_endpoint_is_blocked() -> None:
    """首跳合法（受控白名单），307 指向内网 → 必须在跟随前拒绝。"""
    with _Server(_handler(None, b"INTERNAL-SECRET-42")) as internal:
        internal_host = internal.base.rsplit(":", 1)[1]
        with _Server(
            _handler(redirect_to=f"http://internal.example:{internal_host}/secret")
        ) as hop:
            policy = _policy(
                {"127.0.0.1": LOOPBACK_IP, "internal.example": LOOPBACK_IP},
                http_hosts={"127.0.0.1", "internal.example"},
                private_hosts={"127.0.0.1"},  # 只有首跳主机被登记
            )
            fetcher = HttpMediaFetcher(policy=policy)
            try:
                with pytest.raises(MediaError) as excinfo:
                    await fetcher.fetch(f"{hop.base}/start", max_bytes=1024, timeout=5)
            finally:
                await fetcher.aclose()
            assert excinfo.value.code == "BLOCKED_HOST", excinfo.value
            assert hop.hits == 1, "首跳应只请求一次"
            # 重定向目标是「未登记的回环主机」→ 在解析阶段被拒；
            # 若校验失效，httpx 会真的连到该端口，命中数会变成 1。
            assert internal.hits == 0, "重定向到内网端点绝不能被真正请求"


async def test_redirect_to_metadata_host_blocked() -> None:
    with _Server(_handler(redirect_to="http://metadata.example/latest/meta-data/")) as hop:
        policy = _policy(
            {"127.0.0.1": LOOPBACK_IP, "metadata.example": METADATA_IP},
            http_hosts={"127.0.0.1", "metadata.example"},
            private_hosts={"127.0.0.1"},
        )
        fetcher = HttpMediaFetcher(policy=policy)
        try:
            with pytest.raises(MediaError) as excinfo:
                await fetcher.fetch(f"{hop.base}/start", max_bytes=1024, timeout=5)
        finally:
            await fetcher.aclose()
    assert excinfo.value.code == "BLOCKED_HOST"
    assert hop.hits == 1


async def test_redirect_chain_is_bounded() -> None:
    with _Server(_handler(redirect_to="/loop")) as loop:
        policy = _policy(
            {"127.0.0.1": LOOPBACK_IP},
            http_hosts={"127.0.0.1"},
            private_hosts={"127.0.0.1"},
            max_redirects=2,
        )
        fetcher = HttpMediaFetcher(policy=policy)
        try:
            with pytest.raises(MediaError) as excinfo:
                await fetcher.fetch(f"{loop.base}/loop", max_bytes=1024, timeout=5)
        finally:
            await fetcher.aclose()
    assert excinfo.value.code == "TOO_MANY_REDIRECTS"
    assert loop.hits == 3, f"首跳 + 2 次跟随后应停止：{loop.hits}"


# ---------------------------------------------------------------------------
# 5. 放行路径 + Ingestor 如实回执
# ---------------------------------------------------------------------------
async def test_allowed_host_still_downloads(tmp_path: Path) -> None:
    """受控白名单主机（联调/测试用回环）行为不变 —— 修复不能把真实媒体一刀切。"""
    payload = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8AAAwAB"
        "AAG0Hz1HAAAAAElFTkSuQmCC"
    )
    with _Server(_handler(None, payload)) as server:
        policy = _policy(
            {"127.0.0.1": LOOPBACK_IP},
            http_hosts={"127.0.0.1"},
            private_hosts={"127.0.0.1"},
        )
        fetcher = HttpMediaFetcher(policy=policy)
        try:
            data = await fetcher.fetch(f"{server.base}/a.png", max_bytes=1024 * 64,
                                       timeout=5)
        finally:
            await fetcher.aclose()
        assert data == payload
        assert server.hits == 1


async def test_ingestor_reports_blocked_host_without_writing(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    policy = _policy({"evil.example": INTERNAL_IP})
    ingestor = MediaIngestor(
        root=workspace,
        fetcher=HttpMediaFetcher(policy=policy),
        limits=MediaLimits(max_bytes=1024 * 64, max_files=2, timeout_seconds=5),
    )
    result = await ingestor.ingest(
        [MediaRef(kind="file", url="https://evil.example/x.bin", aeskey="", name="x.bin")],
        session_id="dm_x", msg_id="m-ssrf",
    )
    assert result.attachments == []
    assert [error["code"] for error in result.errors] == ["BLOCKED_HOST"]
    assert result.error_text(result.errors[0]).startswith("下载地址指向内网")
    assert not (workspace / "media").exists() or not list((workspace / "media").rglob("*"))
