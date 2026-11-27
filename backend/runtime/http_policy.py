"""Agent 出站 HTTP 策略（SSRF fail-closed）——``http_request`` 工具的唯一校验入口。

为什么必须新写一份而不是复用 Console 的 ``console.services.url_policy``
--------------------------------------------------------------------------
Console 的出站策略**故意放行内网**（本地模型 ``127.0.0.1``/``10.x`` 是正常用法），只拦
链路本地与云元数据；把那份口径用到 agent 工具上等于允许 agent 探测内网
（设计包 ``docs/design/v1.2/02_http_tool.md`` §2.4 的结论）。因此这里自持一张**更严**的
拦截表，与 nanobot 上游 ``nanobot/security/network.py`` 的 ``_BLOCKED_NETWORKS`` 逐项一致，
但**不 import 它**（flash runner 环境没有 ``nanobot`` 依赖）。

与仓库内既有常量的关系（``tests/test_v12_w11_http_policy.py`` 对拍）
-------------------------------------------------------------------
- ``console.services.url_policy.BLOCKED_HOSTNAMES`` / ``BLOCKED_NETWORKS`` 必须**是本模块的子集**
  （Console 更宽松，Agent 更严格），两份元数据域名表不允许漂移；
- nanobot 上游 ``_BLOCKED_NETWORKS`` 在可导入时必须与 :data:`BLOCKED_NETWORKS` **等价**。

公开接口（校验流水线，失败即拒）
------------------------------
:func:`evaluate_url`     —— 纯同步：长度/控制字符 → scheme → userinfo/fragment → 端口 →
                            allow/deny → 元数据域名/环回 → 字面 IP 网段（含十进制/十六进制/
                            点分缩写等编码混淆形态）。
:func:`evaluate_target`  —— 在上述基础上做 DNS 解析，并**对每个解析出的 IP 复检**；
                            返回 :class:`PolicyDecision`（含 ``resolved_ips`` 供连接固定）。
:class:`PinnedIPDecision` 的 ``resolved_ips`` 交给 ``runtime.http_tool.PinnedIPTransport``
固定进 TCP 连接，避免「校验公网、连接时二次解析到内网」的 DNS rebinding。

敏感头口径见 :func:`validate_request_headers` / :func:`sensitive_header_fingerprints` /
:func:`sanitize_response_headers`：请求头值不落日志、审计只留 ``sha256[:16]``，响应
``Set-Cookie`` 打码。
"""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import re
import socket
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

# --------------------------------------------------------------------------- 错误码
# 与设计包 §11 一一对应（``HTTP_INVALID_METHOD`` / ``HTTP_INVALID_ARGUMENT`` 是参数级
# 拒绝的补充码：schema 的 enum/值域正常会先挡掉，但内置工具处理器仍需独立 fail-closed）。
HTTP_INVALID_URL = "HTTP_INVALID_URL"
HTTP_INVALID_METHOD = "HTTP_INVALID_METHOD"
HTTP_INVALID_ARGUMENT = "HTTP_INVALID_ARGUMENT"
HTTP_BLOCKED_SCHEME = "HTTP_BLOCKED_SCHEME"
HTTP_BLOCKED_PRIVATE = "HTTP_BLOCKED_PRIVATE"
HTTP_BLOCKED_METADATA = "HTTP_BLOCKED_METADATA"
HTTP_BLOCKED_HOST = "HTTP_BLOCKED_HOST"
HTTP_BLOCKED_PORT = "HTTP_BLOCKED_PORT"
HTTP_REDIRECT_LIMIT = "HTTP_REDIRECT_LIMIT"
HTTP_REDIRECT_BLOCKED = "HTTP_REDIRECT_BLOCKED"
HTTP_TIMEOUT = "HTTP_TIMEOUT"
HTTP_TOO_LARGE = "HTTP_TOO_LARGE"
HTTP_REQUEST_FAILED = "HTTP_REQUEST_FAILED"
HTTP_HEADERS_INVALID = "HTTP_HEADERS_INVALID"
HTTP_BUDGET_EXCEEDED = "HTTP_BUDGET_EXCEEDED"

# --------------------------------------------------------------------------- 硬上限
#: 请求 URL 上限（§4.3）
MAX_URL_LENGTH = 2048
#: 请求头个数上限（§4.3）
MAX_REQUEST_HEADERS = 32
#: 单个请求头值长度上限（§4.3）
MAX_HEADER_VALUE_LENGTH = 4096
#: 响应体读取上限：**不可**配置超过该值（§4.3）
MAX_RESPONSE_BYTES = 262144
#: 超时上限（§4.3）
MAX_TIMEOUT_SECONDS = 30.0
#: 默认超时（§4.3）
DEFAULT_TIMEOUT_SECONDS = 10.0
#: 重定向上限（§5.4：比 nanobot 的 5 更严）
MAX_REDIRECTS = 3
#: 允许的默认端口（D3：其他端口需显式配置）
DEFAULT_ALLOWED_PORTS: tuple[int, ...] = (80, 443)
#: 每次 run 的调用数上限（§4.3；预算由 ``http_tool.HttpCallBudget`` 在 W1-2 实现，
#: 默认值与 ``MODE_LIMITS["complex"]["max_tool_rounds"]`` 对齐 = 8 个工具批次上限）
MAX_REQUESTS_PER_RUN = 8
#: 写工具请求体上限（§4.3：JSON 由模型自行序列化，按 UTF-8 字节数计）
MAX_REQUEST_BODY_BYTES = 65536
#: 配置值域下限（与 §7 的 Schema 值域一致）
MIN_RESPONSE_BYTES = 1024

#: URL 中的控制字符（含 C1 段）——出现即拒，避免 CRLF/头注入与解析歧义。
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f]")
#: 请求头名（RFC 7230 token）。
_HEADER_NAME = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")

# --------------------------------------------------------------------------- 拦截表
#: 云元数据网段：命中报 ``HTTP_BLOCKED_METADATA`` 而不是笼统的 ``PRIVATE``。
METADATA_NETWORKS: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = (
    ipaddress.ip_network("169.254.0.0/16"),
)

#: 私网/环回/CGNAT/链路本地/未指定地址：与 nanobot ``_BLOCKED_NETWORKS`` 逐项一致。
BLOCKED_NETWORKS: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = (
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("100.64.0.0/10"),  # CGNAT（Tailscale 等；v1.2 不做豁免）
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),  # 链路本地 + 云元数据
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("::/128"),  # 未指定地址
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),  # IPv6 ULA
    ipaddress.ip_network("fe80::/10"),  # IPv6 链路本地
)

#: 常见云厂商元数据域名（与 ``console.services.url_policy.BLOCKED_HOSTNAMES`` 同表）。
BLOCKED_HOSTNAMES: frozenset[str] = frozenset(
    {
        "metadata",
        "metadata.google.internal",
        "metadata.goog",
        "metadata.azure.com",
        "instance-data",
        "instance-data.ec2.internal",
    }
)

#: 敏感请求头：值不落日志/审计明文，只记 ``sha256[:16]``。
SENSITIVE_HEADER_NAMES: frozenset[str] = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "cookie",
        "set-cookie",
        "set-cookie2",
        "x-api-key",
        "api-key",
        "x-auth-token",
        "x-access-token",
        "x-csrf-token",
    }
)

#: 禁止调用方覆盖的请求头：覆盖它们等于改写 HTTP 帧语义（走私/长度欺骗/连接复用劫持）。
FORBIDDEN_REQUEST_HEADERS: frozenset[str] = frozenset(
    {
        "host",
        "content-length",
        "transfer-encoding",
        "connection",
        "proxy-connection",
        "upgrade",
        "te",
        "trailer",
        "keep-alive",
    }
)

#: 允许的读工具方法（D2：读/写拆两个工具）。
READ_ONLY_METHODS: frozenset[str] = frozenset({"GET", "HEAD"})
#: 写工具方法（D2/§4.1：``http_request_write``）；GET/HEAD 不在其中，读写方法集不相交。
WRITE_METHODS: frozenset[str] = frozenset({"POST", "PUT", "PATCH", "DELETE", "OPTIONS"})
ALL_METHODS: frozenset[str] = READ_ONLY_METHODS | WRITE_METHODS
#: 写工具省略 ``method`` 时的默认值（写工具的存在本身就是写语义，不能默认成只读方法）。
DEFAULT_WRITE_METHOD = "POST"

_DEFAULT_SCHEME_PORTS = {"http": 80, "https": 443}
_SHA256_PREFIX_LENGTH = 16
_MAX_HOST_PATTERNS = 64
_MAX_HOST_PATTERN_LENGTH = 253


# --------------------------------------------------------------------------- 数据类型
@dataclass(frozen=True, slots=True)
class HttpPolicyConfig:
    """``tools.http_request`` 的生效策略（值域在 :meth:`from_config` 里夹紧）。"""

    allowed_hosts: tuple[str, ...] = ()
    #: ``allowed_hosts`` 是否被**显式配置**（空列表 = 公网任意；配置了但全非法 = 全拒）
    allowed_hosts_defined: bool = False
    denied_hosts: tuple[str, ...] = ()
    allowed_ports: tuple[int, ...] = DEFAULT_ALLOWED_PORTS
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    max_response_bytes: int = MAX_RESPONSE_BYTES
    max_redirects: int = MAX_REDIRECTS
    max_requests_per_run: int = MAX_REQUESTS_PER_RUN

    @classmethod
    def from_config(cls, config: Mapping[str, Any] | None) -> HttpPolicyConfig:
        """从 Runtime 生效配置读取策略；**缺失/非法值一律回落默认（fail-closed）**。

        注意 W1-3 才引入 ``tools.http_request`` 的 Schema；本函数对缺失键完全兼容
        （旧配置不带该键 = 默认公网 + 强制 SSRF + 端口 80/443）。
        """
        section: Mapping[str, Any] = {}
        if isinstance(config, Mapping):
            tools = config.get("tools")
            if isinstance(tools, Mapping):
                candidate = tools.get("http_request")
                if isinstance(candidate, Mapping):
                    section = candidate
        raw_allowed = section.get("allowed_hosts")
        return cls(
            allowed_hosts=_host_patterns(raw_allowed),
            allowed_hosts_defined=isinstance(raw_allowed, (list, tuple)) and len(raw_allowed) > 0,
            denied_hosts=_host_patterns(section.get("denied_hosts")),
            allowed_ports=_ports(section.get("allowed_ports")),
            timeout_seconds=_bounded_float(
                section.get("timeout_seconds"), DEFAULT_TIMEOUT_SECONDS, 1.0, MAX_TIMEOUT_SECONDS
            ),
            max_response_bytes=_bounded_int(
                section.get("max_response_bytes"),
                MAX_RESPONSE_BYTES,
                MIN_RESPONSE_BYTES,
                MAX_RESPONSE_BYTES,
            ),
            max_redirects=_bounded_int(section.get("max_redirects"), MAX_REDIRECTS, 0, MAX_REDIRECTS),
            max_requests_per_run=_bounded_int(
                section.get("max_requests_per_run"),
                MAX_REQUESTS_PER_RUN,
                1,
                MAX_REQUESTS_PER_RUN * 2,
            ),
        )


@dataclass(frozen=True, slots=True)
class PolicyDecision:
    """一次 URL 校验的结论；``ok=False`` 时 ``code`` 是 §11 的错误码。"""

    ok: bool
    code: str = ""
    message: str = ""
    url: str = ""
    scheme: str = ""
    host: str = ""
    port: int = 0
    resolved_ips: tuple[str, ...] = field(default_factory=tuple)

    @property
    def origin(self) -> tuple[str, str, int]:
        return (self.scheme, self.host, self.port)


# --------------------------------------------------------------------------- 配置夹紧
def _host_patterns(value: Any) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        return ()
    patterns: list[str] = []
    for item in value:
        if not isinstance(item, str):
            continue
        cleaned = normalize_hostname(item)
        if not cleaned or cleaned == "*" or len(cleaned) > _MAX_HOST_PATTERN_LENGTH:
            continue
        # 只允许 ``*.suffix`` 前缀通配；``*`` / ``a*b`` / ``*.a*b`` 一律忽略（不放大权限）
        wildcard_ok = "*" not in (cleaned[2:] if cleaned.startswith("*.") else cleaned)
        if not wildcard_ok:
            continue
        patterns.append(cleaned)
        if len(patterns) >= _MAX_HOST_PATTERNS:
            break
    return tuple(patterns)


def _ports(value: Any) -> tuple[int, ...]:
    if not isinstance(value, (list, tuple)):
        return DEFAULT_ALLOWED_PORTS
    ports: list[int] = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, int):
            continue
        if 1 <= item <= 65535 and item not in ports:
            ports.append(item)
    return tuple(ports) or DEFAULT_ALLOWED_PORTS


def _bounded_int(value: Any, default: int, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    return max(minimum, min(maximum, value))


def _bounded_float(value: Any, default: float, minimum: float, maximum: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    return max(minimum, min(maximum, float(value)))


# --------------------------------------------------------------------------- 主机/IP 判定
def normalize_hostname(host: str) -> str:
    """主机名归一：小写、去尾点、去 IPv6 方括号、IDN → punycode ASCII。"""
    value = str(host or "").strip()
    if value.startswith("[") and value.endswith("]"):
        value = value[1:-1]
    value = value.rstrip(".").lower()
    if not value or value.isascii():
        return value
    try:
        return value.encode("idna").decode("ascii").lower()
    except UnicodeError:  # 非法 IDN：保留原样，后续解析/匹配自然失败
        return value


def parse_literal_ip(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """把字面 IP 解析成地址对象，**包含编码混淆形态**。

    ``inet_aton`` 与 libc 的 ``getaddrinfo`` 同源，因此 ``2130706433``、
    ``0x7f.0.0.1``、``0177.0.0.1``、``127.1`` 这些浏览器/解析器会当成 ``127.0.0.1``
    的写法都先在这里归一，避免「Python 不认识、连接器认识」的判定差
    （设计包 §12.2 第 1–2 条的编码混淆清单）。
    """
    cleaned = normalize_hostname(host)
    if not cleaned:
        return None
    try:
        return ipaddress.ip_address(cleaned)
    except ValueError:
        pass
    try:
        packed = socket.inet_aton(cleaned)
    except OSError:
        return None
    return ipaddress.IPv4Address(packed)


def _candidate_addresses(address: ipaddress.IPv4Address | ipaddress.IPv6Address):
    """把 IPv4-mapped IPv6（``::ffff:127.0.0.1``）归一成 IPv4 后再判定。"""
    yield address
    mapped = getattr(address, "ipv4_mapped", None)
    if mapped is not None:
        yield mapped


def classify_ip(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> str | None:
    """返回拦截错误码；``None`` 表示该 IP 可出网。"""
    for candidate in _candidate_addresses(address):
        if any(candidate in network for network in METADATA_NETWORKS):
            return HTTP_BLOCKED_METADATA
        if any(candidate in network for network in BLOCKED_NETWORKS):
            return HTTP_BLOCKED_PRIVATE
        if candidate.is_multicast:
            return HTTP_BLOCKED_PRIVATE
    return None


def is_metadata_hostname(host: str) -> bool:
    return normalize_hostname(host) in BLOCKED_HOSTNAMES


def host_matches(host: str, pattern: str) -> bool:
    """主机名匹配：精确，或 ``*.suffix`` 前缀通配（涵盖 suffix 本身与其子域）。

    两侧都先 :func:`normalize_hostname`（IDN/punycode/大小写统一）；不允许裸 ``*``。
    """
    candidate = normalize_hostname(host)
    rule = normalize_hostname(pattern)
    if not candidate or not rule:
        return False
    if rule.startswith("*."):
        suffix = rule[2:]
        if not suffix or "*" in suffix:
            return False
        return candidate == suffix or candidate.endswith("." + suffix)
    return candidate == rule


def _host_denied(host: str, policy: HttpPolicyConfig) -> str:
    """denied 永远优先；返回命中的规则（空串表示未命中）。"""
    for rule in policy.denied_hosts:
        if host_matches(host, rule):
            return rule
    return ""


def _host_allowed(host: str, policy: HttpPolicyConfig) -> bool:
    if not policy.allowed_hosts_defined:  # 未配置 = 公网任意（仍过 SSRF 网段检查）
        return True
    # 配置了白名单（即便是全非法项）→ 未命中即拒，绝不退化成「放行一切」
    return any(host_matches(host, rule) for rule in policy.allowed_hosts)


# --------------------------------------------------------------------------- URL 校验
def evaluate_url(url: Any, policy: HttpPolicyConfig) -> PolicyDecision:
    """同步校验（不含 DNS）：失败即返回带错误码的 :class:`PolicyDecision`。"""
    if not isinstance(url, str):
        return PolicyDecision(ok=False, code=HTTP_INVALID_URL, message="url 必须是字符串")
    candidate = url.strip()
    if not candidate:
        return PolicyDecision(ok=False, code=HTTP_INVALID_URL, message="url 不能为空")
    if len(candidate) > MAX_URL_LENGTH:
        return PolicyDecision(
            ok=False, code=HTTP_INVALID_URL, message=f"url 超过 {MAX_URL_LENGTH} 字符上限"
        )
    if _CONTROL_CHARS.search(candidate) or any(char.isspace() for char in candidate):
        return PolicyDecision(
            ok=False, code=HTTP_INVALID_URL, message="url 不允许包含空白或控制字符"
        )
    try:
        parts = urlsplit(candidate)
        host = parts.hostname or ""
        port = parts.port
    except ValueError:
        return PolicyDecision(ok=False, code=HTTP_INVALID_URL, message="url 无法解析")

    scheme = (parts.scheme or "").lower()
    if not scheme:
        return PolicyDecision(ok=False, code=HTTP_INVALID_URL, message="url 缺少 scheme")
    if scheme not in _DEFAULT_SCHEME_PORTS:
        return PolicyDecision(
            ok=False, code=HTTP_BLOCKED_SCHEME, message=f"只允许 http/https，拒绝 {scheme}"
        )
    if not host:
        return PolicyDecision(ok=False, code=HTTP_INVALID_URL, message="url 缺少主机名")
    if parts.username or parts.password or "@" in parts.netloc:
        return PolicyDecision(
            ok=False,
            code=HTTP_INVALID_URL,
            message="url 不允许内嵌用户名/口令（凭据只能放请求头）",
        )
    if parts.fragment:
        return PolicyDecision(ok=False, code=HTTP_INVALID_URL, message="url 不允许携带 fragment")

    normalized_host = normalize_hostname(host)
    effective_port = port if port is not None else _DEFAULT_SCHEME_PORTS[scheme]
    if effective_port not in policy.allowed_ports:
        return PolicyDecision(
            ok=False,
            code=HTTP_BLOCKED_PORT,
            message=f"端口 {effective_port} 不在允许列表 {list(policy.allowed_ports)}",
            url=candidate,
            scheme=scheme,
            host=normalized_host,
            port=effective_port,
        )

    denied_rule = _host_denied(normalized_host, policy)
    if denied_rule:
        return PolicyDecision(
            ok=False,
            code=HTTP_BLOCKED_HOST,
            message=f"主机 {normalized_host} 命中拒绝列表（{denied_rule}）",
            url=candidate,
            scheme=scheme,
            host=normalized_host,
            port=effective_port,
        )
    if not _host_allowed(normalized_host, policy):
        return PolicyDecision(
            ok=False,
            code=HTTP_BLOCKED_HOST,
            message=f"主机 {normalized_host} 不在 allowed_hosts 白名单",
            url=candidate,
            scheme=scheme,
            host=normalized_host,
            port=effective_port,
        )

    if is_metadata_hostname(normalized_host):
        return PolicyDecision(
            ok=False,
            code=HTTP_BLOCKED_METADATA,
            message=f"主机 {normalized_host} 是云元数据域名，已拒绝",
            url=candidate,
            scheme=scheme,
            host=normalized_host,
            port=effective_port,
        )
    if normalized_host == "localhost" or normalized_host.endswith(".localhost"):
        return PolicyDecision(
            ok=False,
            code=HTTP_BLOCKED_PRIVATE,
            message=f"主机 {normalized_host} 是环回地址，已拒绝",
            url=candidate,
            scheme=scheme,
            host=normalized_host,
            port=effective_port,
        )

    literal = parse_literal_ip(normalized_host)
    if literal is not None:
        code = classify_ip(literal)
        if code is not None:
            return PolicyDecision(
                ok=False,
                code=code,
                message=f"地址 {format_ip(literal)} 位于内网/环回/链路本地/元数据网段，已拒绝",
                url=candidate,
                scheme=scheme,
                host=normalized_host,
                port=effective_port,
                resolved_ips=(str(literal),),
            )
        return PolicyDecision(
            ok=True,
            url=candidate,
            scheme=scheme,
            host=normalized_host,
            port=effective_port,
            resolved_ips=(str(literal),),
        )

    return PolicyDecision(
        ok=True,
        url=candidate,
        scheme=scheme,
        host=normalized_host,
        port=effective_port,
    )


def format_ip(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> str:
    """IP 的字符串形式（IPv6 不带方括号；仅用于日志/报文）。"""
    return str(address)


async def resolve_host(host: str, port: int, *, timeout: float = 5.0) -> list[str]:
    """DNS 解析（AF_UNSPEC + TCP），去重并剥掉 IPv6 scope id。"""
    loop = asyncio.get_running_loop()
    try:
        infos = await asyncio.wait_for(
            loop.getaddrinfo(host, port, family=socket.AF_UNSPEC, type=socket.SOCK_STREAM),
            timeout=timeout,
        )
    except (OSError, TimeoutError):
        return []
    resolved: list[str] = []
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        address = str(sockaddr[0]).split("%", 1)[0]
        if address and address not in resolved:
            resolved.append(address)
    return resolved


Resolver = Callable[[str, int], Awaitable[list[str]]]


async def evaluate_target(
    url: Any,
    policy: HttpPolicyConfig,
    *,
    resolver: Resolver | None = None,
) -> PolicyDecision:
    """完整校验：同步部分 + DNS 解析 + 每个解析 IP 的网段复检。"""
    decision = evaluate_url(url, policy)
    if not decision.ok or decision.resolved_ips:
        return decision
    resolve = resolver or resolve_host
    try:
        ips = await resolve(decision.host, decision.port)
    except Exception:  # noqa: BLE001 - 解析器异常一律按「解析失败」处理（fail-closed）
        ips = []
    if not ips:
        return PolicyDecision(
            ok=False,
            code=HTTP_REQUEST_FAILED,
            message=f"DNS 解析失败：{decision.host}",
            url=decision.url,
            scheme=decision.scheme,
            host=decision.host,
            port=decision.port,
        )
    for raw in ips:
        try:
            address = ipaddress.ip_address(str(raw).split("%", 1)[0])
        except ValueError:
            return PolicyDecision(
                ok=False,
                code=HTTP_REQUEST_FAILED,
                message=f"DNS 返回了非法地址：{raw}",
                url=decision.url,
                scheme=decision.scheme,
                host=decision.host,
                port=decision.port,
            )
        code = classify_ip(address)
        if code is not None:
            return PolicyDecision(
                ok=False,
                code=code,
                message=f"{decision.host} 解析到内网/环回/链路本地/元数据地址 {raw}，已拒绝",
                url=decision.url,
                scheme=decision.scheme,
                host=decision.host,
                port=decision.port,
                resolved_ips=(raw,),
            )
    return PolicyDecision(
        ok=True,
        url=decision.url,
        scheme=decision.scheme,
        host=decision.host,
        port=decision.port,
        resolved_ips=tuple(str(item) for item in ips),
    )


# --------------------------------------------------------------------------- 请求头
def validate_request_headers(
    headers: Any,
) -> tuple[dict[str, str], str, str]:
    """校验模型传入的请求头，返回 ``(headers, code, message)``；``code`` 为空表示通过。"""
    if headers is None:
        return {}, "", ""
    if not isinstance(headers, Mapping):
        return {}, HTTP_HEADERS_INVALID, "headers 必须是对象"
    if len(headers) > MAX_REQUEST_HEADERS:
        return {}, HTTP_HEADERS_INVALID, f"请求头个数超过 {MAX_REQUEST_HEADERS} 上限"
    cleaned: dict[str, str] = {}
    for raw_name, raw_value in headers.items():
        if not isinstance(raw_name, str) or not _HEADER_NAME.match(raw_name):
            return {}, HTTP_HEADERS_INVALID, f"非法请求头名：{raw_name!r}"
        lowered = raw_name.lower()
        if lowered in FORBIDDEN_REQUEST_HEADERS:
            return {}, HTTP_HEADERS_INVALID, f"不允许覆盖 HTTP 帧头 {raw_name}"
        if not isinstance(raw_value, str):
            return {}, HTTP_HEADERS_INVALID, f"请求头 {raw_name} 的值必须是字符串"
        if len(raw_value) > MAX_HEADER_VALUE_LENGTH:
            return {}, HTTP_HEADERS_INVALID, f"请求头 {raw_name} 的值超过 {MAX_HEADER_VALUE_LENGTH} 字符"
        if "\r" in raw_value or "\n" in raw_value or "\x00" in raw_value:
            return {}, HTTP_HEADERS_INVALID, f"请求头 {raw_name} 的值含 CR/LF/NUL"
        cleaned[raw_name] = raw_value
    return cleaned, "", ""


def hash_secret(value: str) -> str:
    """敏感值的可追溯指纹：``sha256:<16 hex>``（不可逆，用于审计比对）。"""
    digest = hashlib.sha256(str(value).encode("utf-8")).hexdigest()
    return f"sha256:{digest[:_SHA256_PREFIX_LENGTH]}"


def sensitive_header_fingerprints(headers: Mapping[str, str] | None) -> dict[str, str]:
    """审计用：只留敏感头的名字 + 值指纹，**不含明文**。"""
    fingerprints: dict[str, str] = {}
    for name, value in dict(headers or {}).items():
        lowered = str(name).lower()
        if lowered in SENSITIVE_HEADER_NAMES:
            fingerprints[lowered] = hash_secret(str(value))
    return fingerprints


def sanitize_response_headers(headers: Mapping[str, str] | Iterable[tuple[str, str]]) -> dict[str, str]:
    """响应头回给模型前打码：``set-cookie``/``set-cookie2`` 的值替换为 ``***``。"""
    items = headers.items() if isinstance(headers, Mapping) else headers
    sanitized: dict[str, str] = {}
    for name, value in items:
        lowered = str(name).lower()
        text = "***" if lowered in {"set-cookie", "set-cookie2"} else str(value)
        if lowered in sanitized:
            sanitized[lowered] = f"{sanitized[lowered]}, {text}"
        else:
            sanitized[lowered] = text
    return sanitized


def strip_sensitive_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """跨 origin 重定向时剥离凭据头（§5.4）。"""
    return {
        name: value
        for name, value in headers.items()
        if str(name).lower() not in SENSITIVE_HEADER_NAMES
    }


__all__ = [
    "ALL_METHODS",
    "BLOCKED_HOSTNAMES",
    "BLOCKED_NETWORKS",
    "DEFAULT_ALLOWED_PORTS",
    "DEFAULT_TIMEOUT_SECONDS",
    "DEFAULT_WRITE_METHOD",
    "FORBIDDEN_REQUEST_HEADERS",
    "HTTP_BLOCKED_HOST",
    "HTTP_BLOCKED_METADATA",
    "HTTP_BLOCKED_PORT",
    "HTTP_BLOCKED_PRIVATE",
    "HTTP_BLOCKED_SCHEME",
    "HTTP_BUDGET_EXCEEDED",
    "HTTP_HEADERS_INVALID",
    "HTTP_INVALID_ARGUMENT",
    "HTTP_INVALID_METHOD",
    "HTTP_INVALID_URL",
    "HTTP_REDIRECT_BLOCKED",
    "HTTP_REDIRECT_LIMIT",
    "HTTP_REQUEST_FAILED",
    "HTTP_TIMEOUT",
    "HTTP_TOO_LARGE",
    "HttpPolicyConfig",
    "MAX_REDIRECTS",
    "MAX_REQUEST_BODY_BYTES",
    "MAX_REQUEST_HEADERS",
    "MAX_RESPONSE_BYTES",
    "MAX_TIMEOUT_SECONDS",
    "MAX_URL_LENGTH",
    "METADATA_NETWORKS",
    "PolicyDecision",
    "READ_ONLY_METHODS",
    "SENSITIVE_HEADER_NAMES",
    "WRITE_METHODS",
    "classify_ip",
    "evaluate_target",
    "evaluate_url",
    "hash_secret",
    "host_matches",
    "is_metadata_hostname",
    "normalize_hostname",
    "parse_literal_ip",
    "resolve_host",
    "sanitize_response_headers",
    "sensitive_header_fingerprints",
    "strip_sensitive_headers",
    "validate_request_headers",
]
