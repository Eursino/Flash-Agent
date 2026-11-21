"""出站 URL 校验（SSRF 收敛）：scheme / userinfo / query / 链路本地与云元数据地址。

Provider Base URL 与模型发现（CR-003）共用同一套口径，写入路径与出站路径必须一致，
否则会出现「写入接受、出站拒绝」或反过来「写入放行、Console 向外打内网元数据」。

策略口径：

- 只允许 ``http(s)``，必须带 host；
- 不允许 URL 内嵌用户名/密码（凭据只能走 ``secret_ref_id``，否则会进日志）；
- 不允许 query / fragment：模型发现要在 Base URL 后拼 ``/models``，带查询串必成畸形 URL；
- **内网地址放行**：本地模型（127.0.0.1 / 10.x / 172.16-31.x / 192.168.x）是正常用法；
- **链路本地/云元数据地址一律拒止**：``169.254.0.0/16``（含 169.254.169.254）、
  ``fe80::/10``（含 IPv4-mapped）与常见元数据域名没有任何业务理由，放行等于把
  Console 变成云元数据读取原语（MINOR-02）。
"""

from __future__ import annotations

import ipaddress
from typing import Any
from urllib.parse import urlparse

from console.api.errors import ApiError

#: 常见云厂商元数据域名（不区分大小写，允许尾随点）
BLOCKED_HOSTNAMES = frozenset(
    {
        "metadata",
        "metadata.google.internal",
        "metadata.goog",
        "metadata.azure.com",
        "instance-data",
        "instance-data.ec2.internal",
    }
)

#: 链路本地网段：IPv4 云元数据 + IPv6 link-local
BLOCKED_NETWORKS = (
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("fe80::/10"),
)

MAX_URL_LENGTH = 500


def _host_is_blocked(host: str) -> bool:
    """host 是否为链路本地/元数据地址（字面 IP 或知名元数据域名）。"""
    cleaned = host.strip().strip("[]").rstrip(".").lower()
    if not cleaned:
        return True
    if cleaned in BLOCKED_HOSTNAMES:
        return True
    try:
        address = ipaddress.ip_address(cleaned)
    except ValueError:
        # 域名不做 DNS 解析：解析结果随环境变化，且会把校验变成一次网络调用；
        # 内网域名是本地模型的正常用法，字面链路本地 IP 已足够堵住元数据入口。
        return False
    candidates = [address]
    mapped = getattr(address, "ipv4_mapped", None)
    if mapped is not None:  # ::ffff:169.254.169.254
        candidates.append(mapped)
    return any(
        any(candidate in network for network in BLOCKED_NETWORKS) for candidate in candidates
    )


def validate_outbound_url(value: str, field: str) -> str:
    """校验 Console 将要访问/持久化的 http(s) URL，返回去掉尾斜杠的规范形式。"""
    value = (value or "").strip()
    if len(value) > MAX_URL_LENGTH:
        raise ApiError(400, "URL_TOO_LONG", f"{field} 过长")
    try:
        parsed = urlparse(value)
        host = parsed.hostname
    except ValueError as exc:
        raise ApiError(400, "INVALID_URL", f"{field} 不是合法 URL") from exc
    if parsed.scheme not in {"http", "https"} or not parsed.netloc or not host:
        raise ApiError(400, "INVALID_URL", f"{field} 必须是 http(s) URL")
    if parsed.username or parsed.password:
        # 凭据只能走 secret_ref_id；URL 内嵌 userinfo 既会进日志，也会被上游忽略
        raise ApiError(400, "INVALID_URL", f"{field} 不允许内嵌用户名/密码，请使用 secret_ref_id")
    if parsed.query or parsed.fragment:
        raise ApiError(
            400, "INVALID_URL",
            f"{field} 不允许携带查询参数或片段（? / #），请填写到版本段为止（如 https://host/v1）",
        )
    if _host_is_blocked(host):
        raise ApiError(
            400, "INVALID_URL",
            f"{field} 指向链路本地/云元数据地址（{host}），已拒绝",
        )
    return value.rstrip("/")


def validate_channel_endpoint_url(value: str, spec: Any = None, key: str | None = None) -> str:
    """Channel 端点 URL（ws/wss/http/https）：host 口径与出站策略一致。

    与 Provider Base URL 的区别：真实长连接/出站地址可能需要查询串（如 ``?bot_id=``），
    因此这里**允许 query**，但仍然拒绝 URL 内嵌凭据（凭据只走 ``secret_env``/SecretRef）。

    ``key``：调用方传入的设置键名（如 ``long_connection_url``），用于让 400 消息
    **指名出错的字段**（MINOR-02：此前固定为笼统的 "channel endpoint"）。
    """
    schemes = tuple(getattr(spec, "schemes", ("http", "https")) or ("http", "https"))
    field = key or "channel endpoint"
    value = (value or "").strip()
    if len(value) > MAX_URL_LENGTH:
        raise ApiError(400, "URL_TOO_LONG", f"{field} 过长")
    try:
        parsed = urlparse(value)
        host = parsed.hostname
    except ValueError as exc:
        raise ApiError(400, "INVALID_URL", f"{field} 不是合法 URL") from exc
    if parsed.scheme not in schemes or not parsed.netloc or not host:
        raise ApiError(400, "INVALID_URL", f"{field} 必须是 {'/'.join(schemes)} URL")
    if parsed.username or parsed.password:
        raise ApiError(400, "INVALID_URL", f"{field} 不允许内嵌用户名/密码，请使用 secret_env")
    if _host_is_blocked(host):
        raise ApiError(
            400, "INVALID_URL", f"{field} 指向链路本地/云元数据地址（{host}），已拒绝"
        )
    return value
