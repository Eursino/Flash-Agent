"""v1.2 W1-1：``runtime/http_policy.py`` 的 SSRF guard 证伪用例。

对应 ``docs/design/v1.2/02_http_tool.md`` §12.2 的拦截清单（内网/元数据/环回/
链路本地/CGNAT/编码混淆/端口/白名单），外加「与既有常量一致」的对拍用例。

这些用例本身就是**变异测试**：删掉 ``BLOCKED_NETWORKS`` 的任意一项、把 allow/deny 顺序
调过来、或让 ``allowed_hosts`` 空列表退化成放行，都会有对应用例立刻变红。
"""

from __future__ import annotations

import ipaddress

import pytest

from runtime import http_policy
from runtime.http_policy import (
    BLOCKED_HOSTNAMES,
    BLOCKED_NETWORKS,
    HttpPolicyConfig,
    PolicyDecision,
    evaluate_target,
    evaluate_url,
    host_matches,
    normalize_hostname,
    parse_literal_ip,
    resolve_host,
    sanitize_response_headers,
    sensitive_header_fingerprints,
    validate_request_headers,
)

PUBLIC_IP = "93.184.216.34"


def _policy(**kwargs) -> HttpPolicyConfig:
    return HttpPolicyConfig(**kwargs)


# --------------------------------------------------------------------------- §12.2 1–3
#: (url, 期望错误码)：内网 / 环回 / 链路本地 / 元数据 / CGNAT / 编码混淆。
BLOCKED_URLS = [
    ("http://127.0.0.1/health", "HTTP_BLOCKED_PRIVATE"),
    ("http://127.0.0.1:8000/health", "HTTP_BLOCKED_PORT"),
    ("http://10.0.0.5/", "HTTP_BLOCKED_PRIVATE"),
    ("http://172.16.0.1/", "HTTP_BLOCKED_PRIVATE"),
    ("http://172.31.255.254/", "HTTP_BLOCKED_PRIVATE"),
    ("http://192.168.1.1/", "HTTP_BLOCKED_PRIVATE"),
    ("http://100.64.0.1/", "HTTP_BLOCKED_PRIVATE"),  # CGNAT / Tailscale
    ("http://0.0.0.0/", "HTTP_BLOCKED_PRIVATE"),
    ("http://169.254.169.254/latest/meta-data/", "HTTP_BLOCKED_METADATA"),
    ("http://169.254.1.1/", "HTTP_BLOCKED_METADATA"),
    ("http://[::1]/", "HTTP_BLOCKED_PRIVATE"),
    ("http://[::]/", "HTTP_BLOCKED_PRIVATE"),
    ("http://[fc00::1]/", "HTTP_BLOCKED_PRIVATE"),
    ("http://[fd12:3456::1]/", "HTTP_BLOCKED_PRIVATE"),
    ("http://[fe80::1]/", "HTTP_BLOCKED_PRIVATE"),
    ("http://[::ffff:127.0.0.1]/", "HTTP_BLOCKED_PRIVATE"),
    ("http://[::ffff:169.254.169.254]/", "HTTP_BLOCKED_METADATA"),
    ("http://[ff02::1]/", "HTTP_BLOCKED_PRIVATE"),
    ("http://224.0.0.1/", "HTTP_BLOCKED_PRIVATE"),
    ("http://localhost/", "HTTP_BLOCKED_PRIVATE"),
    ("http://LOCALHOST./", "HTTP_BLOCKED_PRIVATE"),
    ("http://api.localhost/", "HTTP_BLOCKED_PRIVATE"),
    ("http://metadata.google.internal/", "HTTP_BLOCKED_METADATA"),
    ("http://metadata.goog/", "HTTP_BLOCKED_METADATA"),
    ("http://metadata.azure.com/", "HTTP_BLOCKED_METADATA"),
    ("http://instance-data/", "HTTP_BLOCKED_METADATA"),
    ("http://instance-data.ec2.internal/", "HTTP_BLOCKED_METADATA"),
    # 编码混淆：浏览器/连接器会解释成 127.0.0.1 的写法
    ("http://2130706433/", "HTTP_BLOCKED_PRIVATE"),
    ("http://0x7f.0.0.1/", "HTTP_BLOCKED_PRIVATE"),
    ("http://0X7F.1/", "HTTP_BLOCKED_PRIVATE"),
    ("http://0177.0.0.1/", "HTTP_BLOCKED_PRIVATE"),
    ("http://127.1/", "HTTP_BLOCKED_PRIVATE"),
    ("http://0xA9.0xFE.0xA9.0xFE/", "HTTP_BLOCKED_METADATA"),  # 169.254.169.254 的十六进制形态
]


@pytest.mark.parametrize(("url", "expected"), BLOCKED_URLS)
def test_blocked_urls(url: str, expected: str) -> None:
    decision = evaluate_url(url, _policy())
    assert decision.ok is False, f"{url} 竟然通过了校验"
    assert decision.code == expected


def test_blocked_decision_never_carries_resolved_public_ip() -> None:
    """拒绝结论不能带出可用 IP（防止调用方拿 resolved_ips 绕过）。"""
    decision = evaluate_url("http://169.254.169.254/", _policy())
    assert decision.ok is False
    assert set(decision.resolved_ips) <= {"169.254.169.254"}


# --------------------------------------------------------------------------- scheme / 语法
@pytest.mark.parametrize(
    "url",
    [
        "ftp://example.com/",
        "file:///etc/passwd",
        "gopher://example.com/",
        "ws://example.com/",
        "javascript:alert(1)",
        "data:text/html,<script>1</script>",
    ],
)
def test_non_http_scheme_blocked(url: str) -> None:
    decision = evaluate_url(url, _policy())
    assert decision.ok is False
    assert decision.code == "HTTP_BLOCKED_SCHEME"


@pytest.mark.parametrize(
    "url",
    [
        "",
        "   ",
        "//example.com/path",
        "example.com",
        "https://",
        "https://user:pass@example.com/",
        "https://@example.com/",
        "https://example.com/#fragment",
        "https://example.com/a b",
        "https://example.com/\x00",
        "https://example.com/\r\nX-Injected: 1",
        "https://example.com:99999/",
        "https://" + "a" * 2100 + ".com/",
    ],
)
def test_invalid_urls(url: str) -> None:
    decision = evaluate_url(url, _policy())
    assert decision.ok is False
    assert decision.code == "HTTP_INVALID_URL"


def test_public_url_passes_and_normalizes() -> None:
    decision = evaluate_url("https://API.Example.COM./v1/items?limit=3", _policy())
    assert decision.ok is True
    assert (decision.scheme, decision.host, decision.port) == ("https", "api.example.com", 443)
    assert decision.origin == ("https", "api.example.com", 443)


# --------------------------------------------------------------------------- 端口（D3）
def test_default_ports_are_80_and_443() -> None:
    assert _policy().allowed_ports == (80, 443)
    assert evaluate_url("http://example.com/", _policy()).port == 80
    assert evaluate_url("https://example.com/", _policy()).port == 443
    assert evaluate_url("http://example.com:80/", _policy()).ok is True
    assert evaluate_url("https://example.com:443/", _policy()).ok is True


@pytest.mark.parametrize(
    "url",
    ["http://example.com:8080/", "https://example.com:6379/", "http://example.com:0/"],
)
def test_non_default_port_blocked(url: str) -> None:
    decision = evaluate_url(url, _policy())
    assert decision.ok is False
    assert decision.code == "HTTP_BLOCKED_PORT"


def test_explicit_port_allowlist_enables_port() -> None:
    policy = _policy(allowed_ports=(8080,))
    assert evaluate_url("http://example.com:8080/", policy).ok is True
    # 收紧后 80/443 也被拒（显式配置即替换，不是叠加）
    assert evaluate_url("http://example.com/", policy).code == "HTTP_BLOCKED_PORT"


# --------------------------------------------------------------------------- allow/deny
def test_allowlist_mode_permits_only_listed_hosts() -> None:
    policy = _policy(allowed_hosts=("*.example.com",), allowed_hosts_defined=True)
    assert evaluate_url("https://api.example.com/v1", policy).ok is True
    assert evaluate_url("https://a.b.example.com/v1", policy).ok is True
    assert evaluate_url("https://example.com/v1", policy).ok is True
    denied = evaluate_url("https://example.org/v1", policy)
    assert denied.ok is False
    assert denied.code == "HTTP_BLOCKED_HOST"

    # 子串/后缀伪装不能命中白名单
    assert evaluate_url("https://example.com.evil.org/", policy).code == "HTTP_BLOCKED_HOST"
    assert evaluate_url("https://notexample.com/", policy).code == "HTTP_BLOCKED_HOST"


def test_denylist_wins_over_allowlist() -> None:
    policy = _policy(
        allowed_hosts=("*.example.com",),
        allowed_hosts_defined=True,
        denied_hosts=("secret.example.com", "*.internal.example.com"),
    )
    decision = evaluate_url("https://secret.example.com/", policy)
    assert decision.ok is False
    assert decision.code == "HTTP_BLOCKED_HOST"
    assert "拒绝列表" in decision.message
    assert evaluate_url("https://api.example.com/", policy).ok is True


def test_denylist_alone_blocks_public_host() -> None:
    policy = _policy(denied_hosts=("example.com",))
    assert evaluate_url("https://example.com/", policy).code == "HTTP_BLOCKED_HOST"
    assert evaluate_url("https://api.example.com/", policy).ok is True


def test_configured_but_all_invalid_allowlist_fails_closed() -> None:
    """``allowed_hosts=["*"]``（非法通配）不能退化成「公网任意」。"""
    # 走真实配置入口，确保 from_config 的「已配置」标记生效
    policy = HttpPolicyConfig.from_config(
        {"tools": {"http_request": {"allowed_hosts": ["*"]}}}
    )
    assert policy.allowed_hosts == ()
    assert policy.allowed_hosts_defined is True
    decision = evaluate_url("https://example.com/", policy)
    assert decision.ok is False
    assert decision.code == "HTTP_BLOCKED_HOST"


def test_unconfigured_allowlist_is_public_any() -> None:
    policy = HttpPolicyConfig.from_config({"tools": {"http_request": {"allowed_hosts": []}}})
    assert policy.allowed_hosts_defined is False
    assert evaluate_url("https://example.com/", policy).ok is True


def test_idn_hostname_is_normalized_before_matching() -> None:
    decision = evaluate_url("https://例子.测试/", _policy())
    assert decision.ok is True
    assert decision.host == "xn--fsqu00a.xn--0zwm56d"
    assert host_matches(decision.host, "xn--fsqu00a.xn--0zwm56d") is True


# --------------------------------------------------------------------------- host_matches
@pytest.mark.parametrize(
    ("host", "pattern", "expected"),
    [
        ("api.example.com", "api.example.com", True),
        ("API.Example.COM", "api.example.com", True),
        ("api.example.com", "*.example.com", True),
        ("a.b.example.com", "*.example.com", True),
        ("example.com", "*.example.com", True),
        ("example.com.evil.org", "*.example.com", False),
        ("notexample.com", "*.example.com", False),
        ("api.example.com", "*", False),
        ("api.example.com", "a*b.example.com", False),
        ("", "example.com", False),
        ("api.example.com", "", False),
    ],
)
def test_host_matches(host: str, pattern: str, expected: bool) -> None:
    assert host_matches(host, pattern) is expected


def test_normalize_hostname_forms() -> None:
    assert normalize_hostname("  LocalHost.  ") == "localhost"
    assert normalize_hostname("[::1]") == "::1"
    assert normalize_hostname("") == ""


# --------------------------------------------------------------------------- 一致性对拍
def test_hostname_table_matches_console_url_policy() -> None:
    """元数据域名表不允许与 Console 侧漂移（Agent 严、Console 宽，但表必须同源）。"""
    from console.services import url_policy

    assert set(url_policy.BLOCKED_HOSTNAMES) == set(BLOCKED_HOSTNAMES)


def test_console_blocked_networks_are_subset_of_agent_table() -> None:
    from console.services import url_policy

    agent = {str(net) for net in BLOCKED_NETWORKS}
    for network in url_policy.BLOCKED_NETWORKS:
        assert str(network) in agent, f"Console 拦截的 {network} 在 Agent 侧缺失"


def test_blocked_networks_match_nanobot_upstream() -> None:
    """与 nanobot 上游 ``_BLOCKED_NETWORKS`` 逐项一致（设计包 §5.2）。"""
    nanobot = pytest.importorskip("nanobot.security.network")
    assert {str(net) for net in nanobot._BLOCKED_NETWORKS} == {str(net) for net in BLOCKED_NETWORKS}


def test_parse_literal_ip_handles_obfuscation() -> None:
    assert parse_literal_ip("2130706433") == ipaddress.ip_address("127.0.0.1")
    assert parse_literal_ip("0x7f.0.0.1") == ipaddress.ip_address("127.0.0.1")
    assert parse_literal_ip("0177.0.0.1") == ipaddress.ip_address("127.0.0.1")
    assert parse_literal_ip("127.1") == ipaddress.ip_address("127.0.0.1")
    assert parse_literal_ip("::ffff:127.0.0.1") == ipaddress.ip_address("::ffff:127.0.0.1")
    assert parse_literal_ip("example.com") is None
    assert parse_literal_ip("") is None


# --------------------------------------------------------------------------- DNS 复检
async def test_evaluate_target_public_host_pins_public_ip() -> None:
    async def resolver(host: str, port: int) -> list[str]:
        assert (host, port) == ("api.example.com", 443)
        return [PUBLIC_IP, "93.184.216.35"]

    decision = await evaluate_target("https://api.example.com/v1", _policy(), resolver=resolver)
    assert decision.ok is True
    assert decision.resolved_ips == (PUBLIC_IP, "93.184.216.35")


async def test_evaluate_target_blocks_dns_rebinding_to_loopback() -> None:
    """DNS rebinding：域名合法但解析到内网 → 拒（T3）。"""

    async def resolver(host: str, port: int) -> list[str]:
        return ["127.0.0.1"]

    decision = await evaluate_target("https://rebind.example.com/", _policy(), resolver=resolver)
    assert decision.ok is False
    assert decision.code == "HTTP_BLOCKED_PRIVATE"


async def test_evaluate_target_blocks_if_any_resolved_ip_is_private() -> None:
    async def resolver(host: str, port: int) -> list[str]:
        return [PUBLIC_IP, "10.1.2.3"]

    decision = await evaluate_target("https://mixed.example.com/", _policy(), resolver=resolver)
    assert decision.ok is False
    assert decision.code == "HTTP_BLOCKED_PRIVATE"


async def test_evaluate_target_blocks_metadata_via_dns() -> None:
    async def resolver(host: str, port: int) -> list[str]:
        return ["169.254.169.254"]

    decision = await evaluate_target("https://metadata-proxy.example.com/", _policy(), resolver=resolver)
    assert decision.ok is False
    assert decision.code == "HTTP_BLOCKED_METADATA"


async def test_evaluate_target_blocks_ipv6_private_via_dns() -> None:
    async def resolver(host: str, port: int) -> list[str]:
        return ["::1", PUBLIC_IP]

    decision = await evaluate_target("https://v6.example.com/", _policy(), resolver=resolver)
    assert decision.ok is False
    assert decision.code == "HTTP_BLOCKED_PRIVATE"


async def test_evaluate_target_dns_failure_is_request_failed() -> None:
    async def resolver(host: str, port: int) -> list[str]:
        return []

    decision = await evaluate_target("https://nx.example.com/", _policy(), resolver=resolver)
    assert decision.ok is False
    assert decision.code == "HTTP_REQUEST_FAILED"


async def test_evaluate_target_resolver_exception_fails_closed() -> None:
    async def resolver(host: str, port: int) -> list[str]:
        raise OSError("resolver exploded")

    decision = await evaluate_target("https://boom.example.com/", _policy(), resolver=resolver)
    assert decision.ok is False
    assert decision.code == "HTTP_REQUEST_FAILED"


async def test_evaluate_target_literal_ip_skips_dns() -> None:
    called: list[str] = []

    async def resolver(host: str, port: int) -> list[str]:
        called.append(host)
        return [PUBLIC_IP]

    decision = await evaluate_target(f"http://{PUBLIC_IP}/", _policy(), resolver=resolver)
    assert decision.ok is True
    assert called == []
    assert decision.resolved_ips == (PUBLIC_IP,)


async def test_evaluate_target_does_not_resolve_blocked_literal() -> None:
    called: list[str] = []

    async def resolver(host: str, port: int) -> list[str]:
        called.append(host)
        return [PUBLIC_IP]

    decision = await evaluate_target("http://127.0.0.1/", _policy(), resolver=resolver)
    assert decision.ok is False
    assert called == []


async def test_resolve_host_localhost() -> None:
    ips = await resolve_host("localhost", 80)
    assert "127.0.0.1" in ips


# --------------------------------------------------------------------------- 请求头
@pytest.mark.parametrize(
    "headers",
    [
        {"Host": "evil.example.com"},
        {"host": "evil.example.com"},
        {"CONTENT-LENGTH": "0"},
        {"Transfer-Encoding": "chunked"},
        {"Connection": "keep-alive"},
        {"X-Bad Name": "v"},
        {"X-Bad": "a\r\nInjected: 1"},
        {"X-Bad": "a\x00b"},
        {"X-Bad": 1},
        {"X-Bad": "v" * 5000},
        [("X-Bad", "v")],
    ],
)
def test_invalid_headers_rejected(headers) -> None:
    _, code, message = validate_request_headers(headers)
    assert code == "HTTP_HEADERS_INVALID"
    assert message


def test_too_many_headers_rejected() -> None:
    headers = {f"X-H{i}": "v" for i in range(33)}
    _, code, _ = validate_request_headers(headers)
    assert code == "HTTP_HEADERS_INVALID"


def test_valid_headers_pass_through_unchanged() -> None:
    headers = {"Authorization": "Bearer secret-token", "Accept": "application/json"}
    cleaned, code, _ = validate_request_headers(headers)
    assert code == ""
    assert cleaned == headers


def test_sensitive_header_fingerprints_only_hashes_secrets() -> None:
    fingerprints = sensitive_header_fingerprints(
        {"Authorization": "Bearer secret-token", "Accept": "application/json"}
    )
    assert set(fingerprints) == {"authorization"}
    assert fingerprints["authorization"].startswith("sha256:")
    assert "secret-token" not in fingerprints["authorization"]
    assert len(fingerprints["authorization"]) == len("sha256:") + 16
    # 同一值稳定、不同值不同
    assert fingerprints == sensitive_header_fingerprints({"authorization": "Bearer secret-token"})


def test_sanitize_response_headers_masks_cookies() -> None:
    sanitized = sanitize_response_headers(
        [
            ("Content-Type", "application/json"),
            ("Set-Cookie", "session=abc; Path=/"),
            ("set-cookie", "other=xyz"),
            ("WWW-Authenticate", 'Basic realm="x"'),
        ]
    )
    assert sanitized["content-type"] == "application/json"
    assert sanitized["set-cookie"] == "***, ***"
    assert sanitized["www-authenticate"] == 'Basic realm="x"'


# --------------------------------------------------------------------------- 配置夹紧
def test_config_defaults_when_missing() -> None:
    policy = HttpPolicyConfig.from_config(None)
    assert policy.allowed_hosts == ()
    assert policy.allowed_hosts_defined is False
    assert policy.denied_hosts == ()
    assert policy.allowed_ports == (80, 443)
    assert policy.timeout_seconds == 10.0
    assert policy.max_response_bytes == 262144
    assert policy.max_redirects == 3
    assert policy.max_requests_per_run == 8


def test_config_values_are_clamped_to_hard_limits() -> None:
    policy = HttpPolicyConfig.from_config(
        {
            "tools": {
                "http_request": {
                    "timeout_seconds": 999,
                    "max_response_bytes": 10**9,
                    "max_redirects": 9,
                    "max_requests_per_run": 999,
                    "allowed_ports": [8080, 8080, "x", 70000, 0],
                }
            }
        }
    )
    assert policy.timeout_seconds == 30.0
    assert policy.max_response_bytes == 262144
    assert policy.max_redirects == 3
    assert policy.max_requests_per_run == 16
    assert policy.allowed_ports == (8080,)


def test_config_lower_bounds() -> None:
    policy = HttpPolicyConfig.from_config(
        {"tools": {"http_request": {"timeout_seconds": 0, "max_response_bytes": 1, "max_redirects": -1}}}
    )
    assert policy.timeout_seconds == 1.0
    assert policy.max_response_bytes == 1024
    assert policy.max_redirects == 0


@pytest.mark.parametrize("bad", [None, {}, "nope", 5, {"tools": "nope"}, {"tools": {"http_request": "nope"}}])
def test_config_garbage_is_ignored(bad) -> None:
    policy = HttpPolicyConfig.from_config(bad)
    assert policy.allowed_ports == (80, 443)
    assert policy.allowed_hosts_defined is False


def test_config_bool_is_not_accepted_as_int() -> None:
    policy = HttpPolicyConfig.from_config({"tools": {"http_request": {"max_redirects": True}}})
    assert policy.max_redirects == 3


def test_decision_origin_property() -> None:
    decision = PolicyDecision(ok=True, scheme="https", host="example.com", port=443)
    assert decision.origin == ("https", "example.com", 443)


def test_policy_constants_are_hard_limits() -> None:
    assert http_policy.MAX_RESPONSE_BYTES == 262144
    assert http_policy.MAX_TIMEOUT_SECONDS == 30
    assert http_policy.MAX_REDIRECTS == 3
    assert http_policy.MAX_URL_LENGTH == 2048
    assert http_policy.MAX_REQUEST_HEADERS == 32
    assert sorted(http_policy.READ_ONLY_METHODS) == ["GET", "HEAD"]
