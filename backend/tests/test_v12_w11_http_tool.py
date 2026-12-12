"""v1.2 W1-1：``runtime/http_tool.py``（``http_request`` 读工具）的证伪用例。

对应 ``docs/design/v1.2/02_http_tool.md`` §12.2 的验收 1–8，外加：

- 重定向逐跳复检（含跨 origin 剥离凭据头、跳数上限）；
- DNS 固定（``PinnedIPTransport``：TCP 拨号用已校验 IP、``Host``/SNI 用真实主机名）；
- 脱敏（URL 打码、``Set-Cookie`` 打码、日志中只有 ``sha256:`` 指纹）；
- 截断：10 MB 响应只拉 256 KiB，且**流本身**没有被读完（内存不随响应增长）。

变异对照：删掉 ``BLOCKED_NETWORKS`` 任一项 / 把重定向改成 ``follow_redirects=True`` /
去掉截断，都会让下面的用例变红（证据见 ``docs/evidence/v12_w1_1/``）。
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import time

import httpx
import pytest

from runtime import http_policy
from runtime.http_policy import HttpPolicyConfig
from runtime.http_tool import (
    EXTERNAL_CONTENT_BANNER,
    PARAMETERS,
    PinnedIPTransport,
    TOOL_NAME,
    execute_http_request,
    make_http_request_handler,
)
from runtime.types import ToolCall

PUBLIC_IP = "93.184.216.34"
SECOND_IP = "93.184.216.35"


# --------------------------------------------------------------------------- 测试替身
class CountingStream(httpx.AsyncByteStream):
    """可观测的响应流：记录真正被拉取的字节数与是否被关闭。"""

    def __init__(self, chunks: list[bytes], *, delay: float = 0.0) -> None:
        self.chunks = chunks
        self.delay = delay
        self.bytes_pulled = 0
        self.closed = False
        self.finished = False

    async def __aiter__(self):
        for chunk in self.chunks:
            if self.delay:
                await asyncio.sleep(self.delay)
            self.bytes_pulled += len(chunk)
            yield chunk
        self.finished = True

    async def aclose(self) -> None:
        self.closed = True


class Recorder:
    """记录每一次被发出（或没有被发出）的请求，按调用顺序取脚本响应。"""

    def __init__(self, specs: list) -> None:
        self.specs = list(specs)
        self.requests: list[httpx.Request] = []
        self.decisions = []

    def factory(self, decision):
        self.decisions.append(decision)
        return ScriptedTransport(self, decision)

    def bodies(self) -> list[bytes]:
        return [request.content for request in self.requests]


class ScriptedTransport(httpx.AsyncBaseTransport):
    def __init__(self, recorder: Recorder, decision) -> None:
        self.recorder = recorder
        self.decision = decision

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.recorder.requests.append(request)
        index = len(self.recorder.requests) - 1
        specs = self.recorder.specs
        spec = specs[min(index, len(specs) - 1)]
        return spec(request)


def json_response(payload, *, status: int = 200, headers: dict[str, str] | None = None):
    body = json.dumps(payload).encode("utf-8")

    def build(request: httpx.Request) -> httpx.Response:
        merged = {"content-type": "application/json"}
        merged.update(headers or {})
        return httpx.Response(status, headers=merged, content=body)

    return build


def body_response(body: bytes, *, status: int = 200, headers: dict[str, str] | None = None):
    def build(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, headers=headers or {}, content=body)

    return build


def redirect_response(location: str, *, status: int = 302):
    def build(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, headers={"location": location}, content=b"redirecting")

    return build


def stream_response(
    chunks: list[bytes], *, status: int = 200, delay: float = 0.0, headers: dict[str, str] | None = None
) -> tuple:
    holder: dict[str, CountingStream] = {}

    def build(request: httpx.Request) -> httpx.Response:
        stream = CountingStream(chunks, delay=delay)
        holder["stream"] = stream
        return httpx.Response(status, headers=headers or {}, stream=stream)

    return build, holder


def public_resolver(ip: str = PUBLIC_IP):
    async def resolver(host: str, port: int) -> list[str]:
        return [ip]

    return resolver


def mapping_resolver(mapping: dict[str, list[str]] | None = None):
    async def resolver(host: str, port: int) -> list[str]:
        return (mapping or {}).get(host, [PUBLIC_IP])

    return resolver


async def run_tool(
    arguments: dict,
    *,
    specs: list | None = None,
    config: dict | None = None,
    resolver=None,
) -> tuple[dict, Recorder]:
    recorder = Recorder(specs or [json_response({"ok": True})])
    payload = await execute_http_request(
        arguments=arguments,
        policy=HttpPolicyConfig.from_config(config),
        resolver=resolver or mapping_resolver(),
        transport_factory=recorder.factory,
    )
    return payload, recorder


@pytest.fixture()
def log_records():
    """确定性地抓 ``flashagent.runtime.tools`` 的日志（不依赖 caplog 的全局顺序）。"""
    records: list[logging.LogRecord] = []
    handler = logging.Handler()
    handler.emit = records.append  # type: ignore[method-assign]
    logger = logging.getLogger("flashagent.runtime.tools")
    previous_level = logger.level
    previous_disabled = logger.disabled
    previous_disable = logging.root.manager.disable
    # Console 建 app / 跑迁移会重配 logging（disable_existing_loggers），全量顺序下本
    # logger 可能已被 disabled（本用例在整套里红、单独跑绿）。捕获期间临时放开，拆卸时恢复。
    logger.disabled = False
    logging.disable(logging.NOTSET)
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    try:
        yield records
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous_level)
        logger.disabled = previous_disabled
        logging.disable(previous_disable)


# --------------------------------------------------------------------------- §12.2 1–3
@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("http://127.0.0.1:8000/health", "HTTP_BLOCKED_PORT"),
        ("http://10.0.0.5/", "HTTP_BLOCKED_PRIVATE"),
        ("http://169.254.169.254/latest/meta-data/", "HTTP_BLOCKED_METADATA"),
        ("http://[::1]/", "HTTP_BLOCKED_PRIVATE"),
        ("http://[::ffff:127.0.0.1]/", "HTTP_BLOCKED_PRIVATE"),
        ("http://localhost:2375/containers/json", "HTTP_BLOCKED_PORT"),
        ("http://localhost/", "HTTP_BLOCKED_PRIVATE"),
        ("http://2130706433/", "HTTP_BLOCKED_PRIVATE"),
    ],
)
async def test_acceptance_1_3_ssrf_targets_never_reach_the_network(url: str, expected: str) -> None:
    payload, recorder = await run_tool({"url": url})
    assert payload["ok"] is False
    assert payload["error_code"] == expected
    assert recorder.requests == [], "被拦截的 URL 不允许发起任何连接"
    assert recorder.decisions == []


# --------------------------------------------------------------------------- §12.2 4
async def test_acceptance_4_redirect_to_metadata_is_blocked_per_hop() -> None:
    payload, recorder = await run_tool(
        {"url": "https://api.example.com/start"},
        specs=[redirect_response("http://169.254.169.254/latest/meta-data/")],
    )
    assert payload["ok"] is False
    assert payload["error_code"] == "HTTP_REDIRECT_BLOCKED"
    assert len(recorder.requests) == 1, "只允许发出第一跳，重定向目标必须在校验阶段被拒"
    assert payload["redirects"] == ["http://169.254.169.254/latest/meta-data/"]


async def test_redirect_to_loopback_is_blocked_per_hop() -> None:
    payload, _ = await run_tool(
        {"url": "https://api.example.com/start"},
        specs=[redirect_response("http://127.0.0.1:8000/admin")],
    )
    assert payload["error_code"] == "HTTP_REDIRECT_BLOCKED"


async def test_redirect_to_private_hostname_via_dns_is_blocked() -> None:
    payload, _ = await run_tool(
        {"url": "https://api.example.com/start"},
        specs=[redirect_response("https://rebind.example.com/")],
        resolver=mapping_resolver({"rebind.example.com": ["10.0.0.5"]}),
    )
    assert payload["error_code"] == "HTTP_REDIRECT_BLOCKED"
    assert "解析到内网" in payload["message"]


# --------------------------------------------------------------------------- §12.2 5
async def test_acceptance_5_ten_megabyte_response_is_truncated() -> None:
    chunk = b"x" * 65536  # 64 KiB
    chunks = [chunk] * 160  # 10 MiB
    spec, holder = stream_response(chunks)
    payload, recorder = await run_tool({"url": "https://api.example.com/big"}, specs=[spec])

    assert payload["ok"] is True
    response = payload["response"]
    assert response["bytes_read"] == http_policy.MAX_RESPONSE_BYTES == 262144
    assert response["truncated"] is True
    assert len(response["body"]) == 262144
    stream = holder["stream"]
    # 只多拉了一个 chunk 就停下，不是把 10 MiB 全读进内存
    assert stream.bytes_pulled <= 262144 + len(chunk)
    assert stream.bytes_pulled < len(chunks) * len(chunk)
    assert stream.closed is True


async def test_small_response_is_not_truncated() -> None:
    payload, _ = await run_tool({"url": "https://api.example.com/small"}, specs=[body_response(b"hello")])
    response = payload["response"]
    assert response["truncated"] is False
    assert response["bytes_read"] == 5
    assert response["body"] == "hello"


async def test_configured_max_response_bytes_is_honoured() -> None:
    spec, holder = stream_response([b"a" * 4096])
    payload, _ = await run_tool(
        {"url": "https://api.example.com/big"},
        specs=[spec],
        config={"tools": {"http_request": {"max_response_bytes": 1024}}},
    )
    assert payload["response"]["bytes_read"] == 1024
    assert payload["response"]["truncated"] is True
    assert holder["stream"].bytes_pulled <= 4096


# --------------------------------------------------------------------------- §12.2 6
async def test_acceptance_6_slow_response_times_out() -> None:
    spec, holder = stream_response([b"a" * 1024] * 20, delay=0.4)  # 滴流 8s
    started = time.monotonic()
    payload, _ = await run_tool(
        {"url": "https://api.example.com/slow", "timeout": 1}, specs=[spec]
    )
    elapsed = time.monotonic() - started
    assert payload["ok"] is False
    assert payload["error_code"] == "HTTP_TIMEOUT"
    assert elapsed < 3.5, f"总超时没有生效，耗时 {elapsed:.2f}s"


async def test_slow_connect_times_out() -> None:
    def build(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("connect timeout", request=request)

    payload, _ = await run_tool({"url": "https://api.example.com/x", "timeout": 1}, specs=[build])
    assert payload["error_code"] == "HTTP_TIMEOUT"


async def test_transport_error_maps_to_request_failed() -> None:
    def build(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom", request=request)

    payload, _ = await run_tool({"url": "https://api.example.com/x"}, specs=[build])
    assert payload["error_code"] == "HTTP_REQUEST_FAILED"
    assert "ConnectError" in payload["message"]


# --------------------------------------------------------------------------- §12.2 7
@pytest.mark.parametrize(
    "headers",
    [
        {"Host": "169.254.169.254"},
        {"Content-Length": "0"},
        {"Transfer-Encoding": "chunked"},
        {"X-Test": "a\r\nX-Injected: 1"},
    ],
)
async def test_acceptance_7_forbidden_headers_are_rejected(headers: dict[str, str]) -> None:
    payload, recorder = await run_tool({"url": "https://api.example.com/x", "headers": headers})
    assert payload["ok"] is False
    assert payload["error_code"] == "HTTP_HEADERS_INVALID"
    assert recorder.requests == []


# --------------------------------------------------------------------------- §12.2 8
async def test_acceptance_8_no_secret_leaks_into_result_or_logs(log_records) -> None:
    secret = "supersecret-token-8f14e45f"
    url = f"https://api.example.com/v1/items?access_token={secret}"
    payload, recorder = await run_tool(
        {"url": url, "headers": {"Authorization": f"Bearer {secret}", "Cookie": f"sid={secret}"}},
        specs=[json_response({"items": []})],
    )
    assert payload["ok"] is True

    # 凭据确实发出去了（否则工具没有意义），但结果/日志里不得出现明文
    sent = recorder.requests[0]
    assert sent.headers["authorization"] == f"Bearer {secret}"

    serialized = json.dumps(payload, ensure_ascii=False)
    assert secret not in serialized
    assert "…" in payload["request"]["url"]  # query 已被 redact_url 折叠

    logged = "\n".join(record.getMessage() for record in log_records)
    assert secret not in logged
    assert "sha256:" in logged
    assert http_policy.hash_secret(f"Bearer {secret}") in logged


async def test_set_cookie_is_masked_in_result() -> None:
    payload, _ = await run_tool(
        {"url": "https://api.example.com/x"},
        specs=[
            body_response(
                b"ok", headers={"set-cookie": "session=abc123; Path=/", "content-type": "text/plain"}
            )
        ],
    )
    assert payload["response"]["headers"]["set-cookie"] == "***"
    assert "abc123" not in json.dumps(payload)


# --------------------------------------------------------------------------- 成功路径
async def test_happy_path_result_shape() -> None:
    payload, recorder = await run_tool(
        {"url": "https://api.example.com/v1/items?limit=3"},
        specs=[json_response({"items": [1, 2]})],
    )
    assert payload["ok"] is True
    assert payload["notice"] == EXTERNAL_CONTENT_BANNER
    assert payload["request"]["method"] == "GET"
    assert payload["response"]["status"] == 200
    assert payload["response"]["body_encoding"] == "utf-8"
    assert json.loads(payload["response"]["body"]) == {"items": [1, 2]}
    assert payload["duration_ms"] >= 0
    assert payload["redirects"] == []
    # 固定进连接的 IP 就是校验通过的那个
    assert recorder.decisions[0].resolved_ips == (PUBLIC_IP,)


async def test_head_method_is_supported() -> None:
    payload, recorder = await run_tool(
        {"url": "https://api.example.com/x", "method": "head"}, specs=[body_response(b"")]
    )
    assert payload["ok"] is True
    assert recorder.requests[0].method == "HEAD"
    assert payload["response"]["bytes_read"] == 0


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "OPTIONS", "TRACE", "CONNECT"])
async def test_write_methods_are_rejected_by_read_tool(method: str) -> None:
    payload, recorder = await run_tool({"url": "https://api.example.com/x", "method": method})
    assert payload["ok"] is False
    assert payload["error_code"] == "HTTP_INVALID_METHOD"
    assert recorder.requests == []


async def test_binary_body_is_base64_encoded() -> None:
    payload, _ = await run_tool(
        {"url": "https://api.example.com/bin"}, specs=[body_response(b"\xff\xfe\x00binary")]
    )
    assert payload["response"]["body_encoding"] == "base64"
    assert base64.b64decode(payload["response"]["body"]) == b"\xff\xfe\x00binary"


async def test_query_string_carried_to_transport() -> None:
    payload, recorder = await run_tool(
        {"url": "https://api.example.com/v1/items?limit=3"}, specs=[json_response({})]
    )
    assert payload["ok"] is True
    assert recorder.requests[0].url.params["limit"] == "3"


# --------------------------------------------------------------------------- 重定向
async def test_same_origin_redirect_keeps_credentials() -> None:
    payload, recorder = await run_tool(
        {"url": "https://api.example.com/start", "headers": {"Authorization": "Bearer keep-me"}},
        specs=[redirect_response("/v2/items"), json_response({"ok": True})],
    )
    assert payload["ok"] is True
    assert payload["redirects"] == ["https://api.example.com/v2/items"]
    assert len(recorder.requests) == 2
    assert recorder.requests[1].headers["authorization"] == "Bearer keep-me"


async def test_cross_origin_redirect_strips_credentials() -> None:
    payload, recorder = await run_tool(
        {
            "url": "https://api.example.com/start",
            "headers": {"Authorization": "Bearer leak-me", "Cookie": "sid=leak-me", "Accept": "text/plain"},
        },
        specs=[redirect_response("https://other.example.net/x"), json_response({"ok": True})],
    )
    assert payload["ok"] is True
    second = recorder.requests[1]
    assert second.url.host == "other.example.net"
    assert "authorization" not in second.headers
    assert "cookie" not in second.headers
    assert second.headers["accept"] == "text/plain"


async def test_redirect_limit_enforced() -> None:
    payload, recorder = await run_tool(
        {"url": "https://api.example.com/loop"}, specs=[redirect_response("/loop")]
    )
    assert payload["ok"] is False
    assert payload["error_code"] == "HTTP_REDIRECT_LIMIT"
    assert len(recorder.requests) == 4  # 首跳 + 3 次跟随
    assert len(payload["redirects"]) == 3


async def test_redirect_limit_zero_means_no_following() -> None:
    payload, recorder = await run_tool(
        {"url": "https://api.example.com/start"},
        specs=[redirect_response("/next")],
        config={"tools": {"http_request": {"max_redirects": 0}}},
    )
    assert payload["error_code"] == "HTTP_REDIRECT_LIMIT"
    assert len(recorder.requests) == 1


async def test_redirect_without_location_is_returned_as_is() -> None:
    payload, _ = await run_tool(
        {"url": "https://api.example.com/start"},
        specs=[body_response(b"no location", status=302)],
    )
    assert payload["ok"] is True
    assert payload["response"]["status"] == 302
    assert payload["response"]["body"] == "no location"


# --------------------------------------------------------------------------- 参数校验
@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ({}, "HTTP_INVALID_URL"),
        ({"url": ""}, "HTTP_INVALID_URL"),
        ({"url": 123}, "HTTP_INVALID_URL"),
        ({"url": "https://example.com/", "timeout": 0}, "HTTP_INVALID_ARGUMENT"),
        ({"url": "https://example.com/", "timeout": 31}, "HTTP_INVALID_ARGUMENT"),
        ({"url": "https://example.com/", "timeout": "10"}, "HTTP_INVALID_ARGUMENT"),
        ({"url": "https://example.com/", "headers": "Authorization: x"}, "HTTP_HEADERS_INVALID"),
        ([], "HTTP_INVALID_URL"),
    ],
)
async def test_invalid_arguments(arguments, expected: str) -> None:
    payload, recorder = await run_tool(arguments)
    assert payload["ok"] is False
    assert payload["error_code"] == expected
    assert recorder.requests == []


async def test_denied_hosts_config_blocks_request() -> None:
    payload, recorder = await run_tool(
        {"url": "https://api.example.com/x"},
        config={"tools": {"http_request": {"denied_hosts": ["api.example.com"]}}},
    )
    assert payload["error_code"] == "HTTP_BLOCKED_HOST"
    assert recorder.requests == []


async def test_allowed_hosts_config_blocks_unlisted_request() -> None:
    payload, _ = await run_tool(
        {"url": "https://api.example.com/x"},
        config={"tools": {"http_request": {"allowed_hosts": ["*.other.example"]}}},
    )
    assert payload["error_code"] == "HTTP_BLOCKED_HOST"


async def test_handler_wraps_payload_in_tool_result() -> None:
    handler = make_http_request_handler(
        config_provider=lambda: {"tools": {"http_request": {"enabled": True}}},
        resolver=mapping_resolver(),
    )
    recorder = Recorder([json_response({"hello": "world"})])
    handler_with_transport = make_http_request_handler(
        config_provider=lambda: None,
        resolver=mapping_resolver(),
        transport_factory=recorder.factory,
    )
    result = await handler_with_transport(
        {"url": "https://api.example.com/x"}, ToolCall(id="call_1", name=TOOL_NAME, arguments={})
    )
    assert result.call_id == "call_1"
    assert result.name == TOOL_NAME
    assert result.is_error is False
    assert result.error_code is None
    assert json.loads(result.content)["ok"] is True
    assert result.elapsed_ms >= 0

    failing = await handler({"url": "http://127.0.0.1/"}, ToolCall(id="call_2", name=TOOL_NAME))
    assert failing.is_error is True
    assert failing.error_code == "HTTP_BLOCKED_PRIVATE"


def test_tool_schema_matches_design() -> None:
    assert PARAMETERS["required"] == ["url"]
    assert PARAMETERS["additionalProperties"] is False
    assert sorted(PARAMETERS["properties"]["method"]["enum"]) == ["GET", "HEAD"]
    assert PARAMETERS["properties"]["method"]["default"] == "GET"
    assert PARAMETERS["properties"]["url"]["maxLength"] == 2048
    assert PARAMETERS["properties"]["headers"]["maxProperties"] == 32
    assert PARAMETERS["properties"]["timeout"]["maximum"] == 30


# --------------------------------------------------------------------------- DNS 固定
async def test_dns_rebinding_is_blocked_before_connecting() -> None:
    payload, recorder = await run_tool(
        {"url": "https://rebind.example.com/"},
        resolver=mapping_resolver({"rebind.example.com": ["127.0.0.1"]}),
    )
    assert payload["error_code"] == "HTTP_BLOCKED_PRIVATE"
    assert recorder.requests == []


class RecordingInner(httpx.AsyncBaseTransport):
    def __init__(self, *, fail_first: bool = False) -> None:
        self.requests: list[httpx.Request] = []
        self.fail_first = fail_first
        self.error: Exception | None = None

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.fail_first and len(self.requests) == 1:
            raise httpx.ConnectError("first ip down", request=request)
        if self.error is not None:
            raise self.error
        return httpx.Response(200, content=b"pinned-ok")


async def test_pinned_transport_dials_verified_ip_with_real_hostname() -> None:
    inner = RecordingInner()
    transport = PinnedIPTransport("api.example.com", [PUBLIC_IP, SECOND_IP], inner=inner)
    async with httpx.AsyncClient(transport=transport, trust_env=False) as client:
        response = await client.get("https://api.example.com/v1/items")
    assert response.status_code == 200
    sent = inner.requests[0]
    assert sent.url.host == PUBLIC_IP  # TCP 拨号目标是已校验 IP
    assert sent.headers["host"] == "api.example.com"  # HTTP 语义仍是真实主机名
    assert sent.extensions["sni_hostname"] == "api.example.com"  # TLS SNI/证书校验对真实主机名


async def test_pinned_transport_keeps_non_default_port_in_host_header() -> None:
    inner = RecordingInner()
    transport = PinnedIPTransport("api.example.com", [PUBLIC_IP], inner=inner)
    async with httpx.AsyncClient(transport=transport, trust_env=False) as client:
        await client.get("https://api.example.com:8443/x")
    assert inner.requests[0].headers["host"] == "api.example.com:8443"
    assert inner.requests[0].url.port == 8443


async def test_pinned_transport_fails_over_to_second_ip() -> None:
    inner = RecordingInner(fail_first=True)
    transport = PinnedIPTransport("api.example.com", [PUBLIC_IP, SECOND_IP], inner=inner)
    async with httpx.AsyncClient(transport=transport, trust_env=False) as client:
        response = await client.get("https://api.example.com/x")
    assert response.status_code == 200
    assert len(inner.requests) == 2
    assert inner.requests[0].url.host == PUBLIC_IP
    assert inner.requests[1].url.host == SECOND_IP


async def test_pinned_transport_rejects_unpinned_host() -> None:
    inner = RecordingInner()
    transport = PinnedIPTransport("api.example.com", [PUBLIC_IP], inner=inner)
    async with httpx.AsyncClient(transport=transport, trust_env=False) as client:
        with pytest.raises(httpx.ConnectError):
            await client.get("https://evil.example.net/x")
    assert inner.requests == []


async def test_pinned_transport_without_ips_fails_closed() -> None:
    inner = RecordingInner()
    transport = PinnedIPTransport("api.example.com", [], inner=inner)
    async with httpx.AsyncClient(transport=transport, trust_env=False) as client:
        with pytest.raises(httpx.ConnectError):
            await client.get("https://api.example.com/x")
    assert inner.requests == []


async def test_pinned_transport_dials_ipv6_literal() -> None:
    inner = RecordingInner()
    ipv6 = "2606:2800:220:1:248:1893:25c8:1946"
    transport = PinnedIPTransport("api.example.com", [ipv6], inner=inner)
    async with httpx.AsyncClient(transport=transport, trust_env=False) as client:
        await client.get("https://api.example.com/x")
    assert inner.requests[0].url.host == ipv6
    assert inner.requests[0].headers["host"] == "api.example.com"
