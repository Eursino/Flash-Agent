"""企微入站媒体管线（图片 / 文件 / 语音）：解析 → 下载 → AES 解密 → 工作区落盘。

人类实测缺口（t_fd917460）：企微发图片/附件给 Runtime，旧实现只在回调里抽出
``[图片]`` / ``[文件: name]`` 占位符，**媒体从未下载**，模型既看不到内容也不知道
文件在哪。本模块把「附件」变成工作区里真实存在的文件 + 可注入模型上下文的结构。

## 协议依据

官方组织 ``WecomTeam`` 的 Python SDK 1.0.1 ``examples/basic.py``（见
``docs/evidence/def014/official_sdk_evidence.txt:142-162``）::

    @ws_client.on("message.image")
    async def on_image_message(frame):
        body = frame.get("body", {})
        image_url = body.get("image", {}).get("url")
        aes_key = body.get("image", {}).get("aeskey")
        buffer, filename = await ws_client.download_file(image_url, aes_key)

即回调体里给的是**临时下载地址 ``url`` + 媒体密钥 ``aeskey``**（``file`` 段同构，
另外带 ``name``）。企业微信媒体文件是 **AES-256-CBC**：密钥为 ``aeskey`` 的
base64 解码（32 字节），IV 取密钥前 16 字节，明文按 PKCS#7 填充。

## 安全红线

- 只接受 ``http/https`` 下载地址，拒绝其它 scheme（防 ``file://`` 本地读取）；
- 下载有**大小上限**（先按 ``Content-Length`` 预判，再边下边计数，超限即断开）；
- 解密有上限（解压后同样检查），解密失败如实报错，绝不把密文当文件落盘；
- 文件名只由 ``<msg_id>_<序号><扩展名>`` 组成（白名单字符 + 扩展名白名单），
  原文件名只作为**展示名**保留，绝不参与拼路径（防路径穿越）；
- 图片按魔数嗅探真实类型，非白名单图片格式拒绝；
- 可执行/脚本类扩展名一律拒绝落盘（附件只作上下文，不允许变成可执行载荷）。

## 上限（自定，文档化）

| 项 | 默认值 | 环境变量 |
| --- | --- | --- |
| 单个媒体大小 | 20 MiB | ``FA_MEDIA_MAX_BYTES`` |
| 单条消息媒体个数 | 10 | ``FA_MEDIA_MAX_FILES`` |
| 单个下载超时 | 20s | ``FA_MEDIA_TIMEOUT_SECONDS`` |

模块只依赖 ``httpx`` + ``cryptography``（均为既有依赖），不依赖 Runtime 其它模块。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import ipaddress
import logging
import os
import re
import socket
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Protocol
from urllib.parse import urljoin, urlparse

import httpx
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

logger = logging.getLogger("flashagent.runtime.channels.media")

#: 支持的媒体类型（与企微回调 ``msgtype`` / 出站 ``SEND_MSG_TYPES`` 同集合）。
MEDIA_KINDS = ("image", "file", "voice", "video")

DEFAULT_MAX_BYTES = 20 * 1024 * 1024
DEFAULT_MAX_FILES = 10
DEFAULT_TIMEOUT_SECONDS = 20.0

#: 图片白名单（魔数嗅探结果）→ 扩展名。非白名单图片一律拒绝。
IMAGE_MIME_BY_MAGIC: tuple[tuple[bytes, str, str], ...] = (
    (b"\x89PNG\r\n\x1a\n", "image/png", ".png"),
    (b"\xff\xd8\xff", "image/jpeg", ".jpg"),
    (b"GIF87a", "image/gif", ".gif"),
    (b"GIF89a", "image/gif", ".gif"),
    (b"BM", "image/bmp", ".bmp"),
)
IMAGE_MIMES = frozenset({mime for _, mime, _ in IMAGE_MIME_BY_MAGIC} | {"image/webp"})

#: 可执行/脚本类扩展名黑名单：附件只作上下文，不允许落成可执行载荷。
BLOCKED_EXTENSIONS = frozenset(
    {
        ".exe", ".dll", ".so", ".dylib", ".bat", ".cmd", ".com", ".ps1", ".sh",
        ".bash", ".zsh", ".js", ".mjs", ".vbs", ".scr", ".msi", ".apk", ".jar",
        ".lnk", ".reg", ".hta", ".py", ".rb", ".pl", ".php",
    }
)

#: 扩展名白名单（仅字母数字，最长 8）：写入磁盘时只允许这种形态。
_SAFE_EXT = re.compile(r"^\.[a-z0-9]{1,8}$")
_SAFE_SEGMENT = re.compile(r"[^A-Za-z0-9._-]+")


class MediaError(RuntimeError):
    """媒体管线的稳定错误（``code`` 直接进日志/回执，不含凭据）。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class MediaDecryptError(MediaError):
    def __init__(self, message: str = "媒体解密失败（aeskey 非法或数据损坏）") -> None:
        super().__init__("DECRYPT_FAILED", message)


def _env_int(name: str, default: int, *, minimum: int = 1) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return max(minimum, int(raw))
    except ValueError:
        return default


def _env_float(name: str, default: float, *, minimum: float = 1.0) -> float:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return max(minimum, float(raw))
    except ValueError:
        return default


@dataclass(frozen=True, slots=True)
class MediaLimits:
    """媒体管线上限（自定并文档化：超出即如实回执，绝不悄悄丢）。"""

    max_bytes: int = DEFAULT_MAX_BYTES
    max_files: int = DEFAULT_MAX_FILES
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS

    @classmethod
    def from_env(cls) -> "MediaLimits":
        return cls(
            max_bytes=_env_int("FA_MEDIA_MAX_BYTES", DEFAULT_MAX_BYTES),
            max_files=_env_int("FA_MEDIA_MAX_FILES", DEFAULT_MAX_FILES),
            timeout_seconds=_env_float("FA_MEDIA_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS),
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "max_bytes": self.max_bytes,
            "max_files": self.max_files,
            "timeout_seconds": self.timeout_seconds,
        }


@dataclass(slots=True)
class MediaRef:
    """协议解析出的**待下载**媒体引用（未落盘、未解密）。"""

    kind: str
    url: str = ""
    aeskey: str = ""
    name: str = ""
    media_id: str = ""


@dataclass(slots=True)
class Attachment:
    """已落盘的附件（工作区相对路径 + 类型 + 展示名 + 指纹）。"""

    kind: str
    path: str = ""
    name: str = ""
    mime: str = ""
    size: int = 0
    sha256: str = ""
    media_id: str = ""

    @property
    def is_image(self) -> bool:
        return self.kind == "image" and bool(self.path)

    def to_payload(self) -> dict[str, Any]:
        """给 Runtime ``ExecuteRequest.attachments`` 的结构（工作区相对路径）。"""
        return {
            "kind": self.kind,
            "path": self.path,
            "name": self.name,
            "mime": self.mime,
            "size": self.size,
            "sha256": self.sha256,
        }


@dataclass(slots=True)
class IngestResult:
    """一条消息的媒体处理结果（成功附件 + 失败明细，两者都如实上报）。"""

    attachments: list[Attachment] = field(default_factory=list)
    errors: list[dict[str, Any]] = field(default_factory=list)

    @property
    def has_images(self) -> bool:
        return any(item.is_image for item in self.attachments)

    def error_text(self, error: dict[str, Any]) -> str:
        return MEDIA_ERROR_TEXT.get(str(error.get("code") or ""), "接收失败")

    def context_lines(self) -> list[str]:
        """注入模型上下文的附件说明（**路径 + 类型 + 名称**，含失败如实回执）。

        与 ``runtime.media_context.attachment_context_lines`` **同格式**：通道先把说明
        写进消息文本（用户可见/审批记录），Runtime 侧据此幂等去重，模型只看到一份清单。
        """
        lines: list[str] = []
        for item in self.attachments:
            label = MEDIA_LABEL.get(item.kind, item.kind)
            display = item.name or Path(item.path).name
            lines.append(
                f"[{label}: {display} | 类型 {item.mime or '未知'} | 大小 {item.size} 字节"
                f" | 工作区路径 {item.path}]"
            )
        for error in self.errors:
            label = MEDIA_LABEL.get(str(error.get("kind") or ""), str(error.get("kind") or "媒体"))
            display = str(error.get("name") or "")
            reason = self.error_text(error)
            lines.append(f"[{label} 未能接收{('：' + display) if display else ''} | {reason}]")
        return lines


MEDIA_LABEL = {"image": "图片", "file": "文件", "voice": "语音", "video": "视频"}

#: 失败原因 → 用户可读文案（如实回执，不暴露内部报文）。
MEDIA_ERROR_TEXT: dict[str, str] = {
    "MISSING_URL": "消息缺少下载地址",
    "MEDIA_ID_UNSUPPORTED": "该消息只提供 media_id，当前协议不支持直接下载",
    "BAD_URL": "下载地址非法",
    "BAD_SCHEME": "下载地址协议不被允许（只支持 https；明文 http 仅限白名单）",
    "BLOCKED_HOST": "下载地址指向内网/保留地址，已拒绝",
    "DNS_FAILED": "下载地址解析失败",
    "TOO_MANY_REDIRECTS": "重定向次数超过上限",
    "DOWNLOAD_FAILED": "下载失败",
    "TOO_LARGE": "超过大小上限",
    "DECRYPT_FAILED": "解密失败（aeskey 非法或数据损坏）",
    "TYPE_REJECTED": "文件类型不被允许",
    "TOO_MANY": "单条消息附件数超过上限",
    "WRITE_FAILED": "写入工作区失败",
}


# ---------------------------------------------------------------------------
# 解密 / 类型嗅探
# ---------------------------------------------------------------------------
def decode_aes_key(aeskey: str) -> bytes:
    """企微 ``aeskey`` → 32 字节密钥（base64；43 字符缺省补齐一个 ``=``）。"""
    value = (aeskey or "").strip()
    if not value:
        raise MediaDecryptError("消息缺少 aeskey，无法解密")
    padded = value + "=" * (-len(value) % 4)
    try:
        key = base64.b64decode(padded, validate=True)
    except Exception as exc:  # noqa: BLE001 - 任何解码失败都归为密钥非法
        raise MediaDecryptError() from exc
    if len(key) != 32:
        raise MediaDecryptError(f"aeskey 长度非法（解码后 {len(key)} 字节，应为 32）")
    return key


def decrypt_media(data: bytes, aeskey: str) -> bytes:
    """企业微信媒体文件解密：AES-256-CBC，IV=密钥前 16 字节，PKCS#7 去填充。"""
    if not data:
        raise MediaDecryptError("媒体内容为空")
    key = decode_aes_key(aeskey)
    decryptor = Cipher(algorithms.AES(key), modes.CBC(key[:16])).decryptor()
    plain = decryptor.update(data) + decryptor.finalize()
    pad = plain[-1] if plain else 0
    if pad < 1 or pad > 32 or pad > len(plain):
        raise MediaDecryptError()
    # PKCS#7：填充字节必须全部等于 pad，否则视为数据/密钥不匹配（不静默吞）。
    if plain[-pad:] != bytes([pad]) * pad:
        raise MediaDecryptError()
    return plain[:-pad]


def sniff_image(data: bytes) -> tuple[str, str] | None:
    """图片魔数嗅探；返回 ``(mime, ext)``，非白名单图片返回 ``None``。"""
    for magic, mime, ext in IMAGE_MIME_BY_MAGIC:
        if data.startswith(magic):
            return mime, ext
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp", ".webp"
    return None


def sanitize_segment(value: str, *, fallback: str = "msg", limit: int = 64) -> str:
    """文件名/目录段白名单化：只保留 ``[A-Za-z0-9._-]``，防路径穿越。"""
    cleaned = _SAFE_SEGMENT.sub("_", str(value or "")).strip("._-")
    cleaned = cleaned[:limit]
    return cleaned or fallback


def safe_extension(name: str, *, fallback: str = "") -> str:
    """从展示名取扩展名；不合白名单形态一律丢弃。"""
    suffix = Path(str(name or "")).suffix.lower()
    return suffix if _SAFE_EXT.match(suffix) else fallback


# ---------------------------------------------------------------------------
# 目标地址策略（SSRF 面收口：MAJOR-M4）
# ---------------------------------------------------------------------------
#: 拒绝目标解析到这些网段：私网 / 回环 / 链路本地（含云元数据 169.254.169.254）/
#: 保留 / 组播 / 未指定 / CGNAT。判定用「解析后的地址」，不能只看 URL 字面量
#: （``http://internal.example`` 这类域名同样会解析到内网）。
BLOCKED_IPV4_NETWORKS = (
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("100.64.0.0/10"),    # CGNAT（RFC 6598）
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),   # 链路本地：含 169.254.169.254 元数据
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.0.0.0/24"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("198.18.0.0/15"),
    ipaddress.ip_network("224.0.0.0/4"),
    ipaddress.ip_network("240.0.0.0/4"),
)
BLOCKED_IPV6_NETWORKS = (
    ipaddress.ip_network("::/128"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),         # 唯一本地地址
    ipaddress.ip_network("fe80::/10"),        # 链路本地
    ipaddress.ip_network("ff00::/8"),         # 组播
)
#: 重定向默认上限（跟随次数，不是跳数）。
DEFAULT_MAX_REDIRECTS = 3


def _env_host_set(name: str) -> frozenset[str]:
    raw = os.environ.get(name, "") or ""
    return frozenset(item.strip().lower() for item in raw.split(",") if item.strip())


def _host_matches(host: str, allowed: frozenset[str]) -> bool:
    """主机白名单匹配：精确名；``*.example.com`` 匹配任意子域。"""
    candidate = (host or "").strip().lower().rstrip(".")
    if not candidate:
        return False
    for entry in allowed:
        pattern = entry.rstrip(".")
        if pattern == candidate:
            return True
        if pattern.startswith("*.") and candidate.endswith(pattern[1:]):
            return True
    return False


def blocked_address_reason(address: str) -> str | None:
    """``"10.1.2.3"`` → 拒绝原因；公网地址返回 ``None``。"""
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:
        return "地址非法"
    # IPv4-mapped IPv6（::ffff:127.0.0.1）必须按内层地址判定，否则绕过。
    mapped = getattr(parsed, "ipv4_mapped", None)
    if mapped is not None:
        parsed = mapped
    networks = BLOCKED_IPV4_NETWORKS if parsed.version == 4 else BLOCKED_IPV6_NETWORKS
    for network in networks:
        if parsed in network:
            if parsed.is_loopback:
                return "回环地址"
            if parsed.is_link_local:
                return "链路本地地址（含云元数据）"
            if parsed.is_multicast:
                return "组播地址"
            if str(parsed) in {"0.0.0.0", "::"}:
                return "未指定地址"
            return "私网/保留地址"
    return None


def resolve_target_addresses(
    host: str, port: int, resolver: Callable[[str, int], list[str]] | None = None
) -> list[str]:
    """解析目标主机的全部地址（解析失败抛 ``MediaError("DNS_FAILED")``）。"""
    text = (host or "").strip()
    if not text:
        raise MediaError("BAD_URL", "下载地址缺少主机名")
    if resolver is None:
        def _getaddrinfo(hostname: str, port_number: int) -> list[str]:
            infos = socket.getaddrinfo(
                hostname, port_number or 443, type=socket.SOCK_STREAM
            )
            return [str(info[4][0]) for info in infos]

        resolver = _getaddrinfo

    try:
        raw = resolver(text, port)
    except MediaError:
        raise
    except Exception as exc:  # noqa: BLE001 - 解析失败统一成稳定错误码
        raise MediaError("DNS_FAILED", f"下载地址解析失败: {type(exc).__name__}") from exc
    addresses = [str(item) for item in raw or [] if str(item).strip()]
    if not addresses:
        raise MediaError("DNS_FAILED", "下载地址未解析出任何地址")
    return addresses


@dataclass(frozen=True, slots=True)
class MediaHostPolicy:
    """下载目标策略（默认 fail-closed）。

    - 只允许 ``https``；``http`` 仅当主机在 ``http_allowed_hosts`` 白名单（受控环境）；
    - 目标解析结果命中私网/回环/链路本地/元数据/保留网段一律拒绝（每次重定向后**再次**校验）；
    - ``private_allowed_hosts`` 只用于测试/联调明确登记的主机，部署不得放内网地址。

    .. warning::
       校验与实际连接存在固有 TOCTOU 窗口（DNS rebinding）：这里逐跳校验解析结果，
       生产部署应同时在网络层阻断 Runtime → 内网/元数据网段的出站。
    """

    http_allowed_hosts: frozenset[str] = frozenset()
    private_allowed_hosts: frozenset[str] = frozenset()
    max_redirects: int = DEFAULT_MAX_REDIRECTS
    #: 测试注入点：``(host, port) -> [ip, ...]``；缺省走 ``socket.getaddrinfo``。
    resolver: Callable[[str, int], list[str]] | None = None

    @classmethod
    def from_env(cls) -> "MediaHostPolicy":
        return cls(
            http_allowed_hosts=_env_host_set("FA_MEDIA_HTTP_ALLOWED_HOSTS"),
            private_allowed_hosts=_env_host_set("FA_MEDIA_ALLOW_PRIVATE_HOSTS"),
            max_redirects=_env_int("FA_MEDIA_MAX_REDIRECTS", DEFAULT_MAX_REDIRECTS, minimum=0),
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "http_allowed_hosts": sorted(self.http_allowed_hosts),
            "private_allowed_hosts": sorted(self.private_allowed_hosts),
            "max_redirects": self.max_redirects,
        }

    def validate(self, url: str) -> str:
        """校验一次请求目标；返回规范化 URL，非法直接抛 :class:`MediaError`。"""
        parsed = urlparse(url)
        scheme = parsed.scheme.lower()
        host = (parsed.hostname or "").strip().lower()
        if parsed.username or parsed.password:
            raise MediaError("BAD_URL", "下载地址不得内嵌凭据")
        if scheme == "https":
            pass
        elif scheme == "http":
            if not _host_matches(host, self.http_allowed_hosts):
                raise MediaError(
                    "BAD_SCHEME",
                    "明文 http 下载仅允许受控白名单主机（FA_MEDIA_HTTP_ALLOWED_HOSTS）",
                )
        else:
            raise MediaError("BAD_SCHEME", f"下载地址 scheme 不被允许: {scheme or '空'}")
        port = parsed.port or (443 if scheme == "https" else 80)
        addresses = resolve_target_addresses(host, port, self.resolver)
        if not _host_matches(host, self.private_allowed_hosts):
            for address in addresses:
                reason = blocked_address_reason(address)
                if reason:
                    raise MediaError(
                        "BLOCKED_HOST", f"下载目标 {host} 解析到{reason}，已拒绝"
                    )
        return url


# ---------------------------------------------------------------------------
# 下载
# ---------------------------------------------------------------------------
class MediaFetcher(Protocol):
    async def fetch(self, url: str, *, max_bytes: int, timeout: float) -> bytes: ...


class HttpMediaFetcher:
    """``httpx`` 实现的下载器（可注入 client / 目标策略便于测试）。

    与旧实现的关键差异（MAJOR-M4）：**不自动跟随重定向**，每一跳都单独过
    :meth:`MediaHostPolicy.validate`（scheme + 解析地址），重定向次数有上限。
    """

    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        policy: MediaHostPolicy | None = None,
    ) -> None:
        self._client = client
        self._owns_client = client is None
        self.policy = policy or MediaHostPolicy.from_env()

    async def aclose(self) -> None:
        if self._client is not None and self._owns_client:
            await self._client.aclose()
            self._client = None

    async def _validated(self, url: str) -> str:
        # DNS 解析是阻塞调用：放到线程里，避免卡住事件循环。
        return await asyncio.to_thread(self.policy.validate, url)

    async def fetch(self, url: str, *, max_bytes: int, timeout: float) -> bytes:
        if self._client is None:
            # 重定向由本方法逐跳处理（每跳重新校验），因此显式关闭自动跟随。
            self._client = httpx.AsyncClient(timeout=timeout, follow_redirects=False)
        client = self._client
        current = await self._validated(url)
        redirects = 0
        try:
            while True:
                async with client.stream(
                    "GET", current, timeout=timeout, follow_redirects=False
                ) as response:
                    location = response.headers.get("location")
                    if response.is_redirect and location:
                        if redirects >= self.policy.max_redirects:
                            raise MediaError(
                                "TOO_MANY_REDIRECTS",
                                f"重定向超过 {self.policy.max_redirects} 次，已拒绝",
                            )
                        redirects += 1
                        target = urljoin(current, location)
                        # 关键：重定向目标**重新**过 scheme + 地址校验
                        # （否则内网跳板/元数据端点可绕过首跳检查）。
                        current = await self._validated(target)
                        logger.info(
                            "wecom media redirect hop=%d host=%s",
                            redirects, urlparse(current).hostname or "",
                        )
                        continue
                    if response.status_code >= 400:
                        raise MediaError(
                            "DOWNLOAD_FAILED", f"下载失败 HTTP {response.status_code}"
                        )
                    length = response.headers.get("content-length")
                    if length and length.isdigit() and int(length) > max_bytes:
                        raise MediaError(
                            "TOO_LARGE", f"Content-Length {length} 超过上限 {max_bytes}"
                        )
                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in response.aiter_bytes():
                        total += len(chunk)
                        if total > max_bytes:
                            raise MediaError("TOO_LARGE", f"下载中超过上限 {max_bytes}")
                        chunks.append(chunk)
                    return b"".join(chunks)
        except httpx.TimeoutException as exc:
            raise MediaError("DOWNLOAD_FAILED", f"下载超时: {type(exc).__name__}") from exc
        except httpx.HTTPError as exc:
            raise MediaError("DOWNLOAD_FAILED", f"下载连接失败: {type(exc).__name__}") from exc


# ---------------------------------------------------------------------------
# 落盘
# ---------------------------------------------------------------------------
@dataclass(slots=True)
class MediaIngestor:
    """把 :class:`MediaRef` 变成工作区里的真实文件（失败如实记录）。"""

    root: str | Path
    fetcher: MediaFetcher | None = None
    limits: MediaLimits = field(default_factory=MediaLimits.from_env)

    def __post_init__(self) -> None:
        self.root = Path(self.root)
        if self.fetcher is None:
            self.fetcher = HttpMediaFetcher()

    @property
    def media_root(self) -> Path:
        return Path(self.root) / "media"

    async def ingest(
        self, refs: Iterable[MediaRef], *, session_id: str, msg_id: str
    ) -> IngestResult:
        result = IngestResult()
        pending = [ref for ref in refs if ref is not None]
        session_dir = self.media_root / sanitize_segment(session_id, fallback="session")
        if not pending:
            return result
        for index, ref in enumerate(pending):
            if index >= self.limits.max_files:
                result.errors.append(
                    {
                        "kind": ref.kind,
                        "name": ref.name,
                        "code": "TOO_MANY",
                        "detail": f"超过单条消息 {self.limits.max_files} 个附件的上限",
                    }
                )
                continue
            attachment, error = await self._ingest_one(
                ref, session_dir=session_dir, msg_id=msg_id, index=index
            )
            if attachment is not None:
                result.attachments.append(attachment)
            if error is not None:
                result.errors.append(error)
        if result.attachments or result.errors:
            logger.info(
                "wecom media ingest session=%s msg_id=%s attachments=%d errors=%d kinds=%s",
                session_dir.name, msg_id, len(result.attachments), len(result.errors),
                sorted({item.kind for item in result.attachments}),
            )
        return result

    async def _ingest_one(
        self, ref: MediaRef, *, session_dir: Path, msg_id: str, index: int
    ) -> tuple[Attachment | None, dict[str, Any] | None]:
        base_error = {"kind": ref.kind, "name": ref.name}
        if not ref.url:
            code = "MEDIA_ID_UNSUPPORTED" if ref.media_id else "MISSING_URL"
            return None, {**base_error, "code": code}
        try:
            raw = await self._fetch(ref)
            data = decrypt_media(raw, ref.aeskey) if ref.aeskey else raw
        except MediaError as exc:
            logger.warning(
                "wecom media fetch failed kind=%s code=%s detail=%s",
                ref.kind, exc.code, str(exc)[:160],
            )
            return None, {**base_error, "code": exc.code, "detail": str(exc)[:200]}
        except Exception as exc:  # noqa: BLE001 - 单条媒体异常不得中断整条消息
            logger.warning("wecom media fetch error kind=%s error=%s", ref.kind,
                           type(exc).__name__)
            return None, {**base_error, "code": "DOWNLOAD_FAILED",
                          "detail": type(exc).__name__}

        ext = safe_extension(ref.name)
        if ref.kind == "image":
            sniffed = sniff_image(data)
            if sniffed is None:
                return None, {**base_error, "code": "TYPE_REJECTED",
                              "detail": "图片内容不是白名单格式（png/jpeg/gif/webp/bmp）"}
            mime, sniffed_ext = sniffed
            ext = sniffed_ext
        else:
            mime = _guess_mime(ext)
            if ext in BLOCKED_EXTENSIONS:
                return None, {**base_error, "code": "TYPE_REJECTED",
                              "detail": f"扩展名 {ext} 属于可执行/脚本类，拒绝落盘"}
        if len(data) > self.limits.max_bytes:
            return None, {**base_error, "code": "TOO_LARGE",
                          "detail": f"{len(data)} > {self.limits.max_bytes}"}

        filename = f"{sanitize_segment(msg_id, fallback='msg', limit=48)}_{index}{ext}"
        target = session_dir / filename
        try:
            _atomic_write_bytes(target, data)
        except OSError as exc:
            logger.warning("wecom media write failed path=%s error=%s", target.name,
                           type(exc).__name__)
            return None, {**base_error, "code": "WRITE_FAILED",
                          "detail": type(exc).__name__}
        relative = target.relative_to(self.root).as_posix()
        return (
            Attachment(
                kind=ref.kind,
                path=relative,
                name=ref.name or filename,
                mime=mime,
                size=len(data),
                sha256=hashlib.sha256(data).hexdigest(),
                media_id=ref.media_id,
            ),
            None,
        )

    async def _fetch(self, ref: MediaRef) -> bytes:
        fetcher = self.fetcher or HttpMediaFetcher()
        return await fetcher.fetch(
            ref.url, max_bytes=self.limits.max_bytes, timeout=self.limits.timeout_seconds
        )


def _guess_mime(ext: str) -> str:
    mapping = {
        ".pdf": "application/pdf",
        ".txt": "text/plain",
        ".md": "text/markdown",
        ".csv": "text/csv",
        ".json": "application/json",
        ".doc": "application/msword",
        ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".xls": "application/vnd.ms-excel",
        ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ".ppt": "application/vnd.ms-powerpoint",
        ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        ".zip": "application/zip",
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".gif": "image/gif",
        ".webp": "image/webp",
        ".bmp": "image/bmp",
        ".mp3": "audio/mpeg",
        ".amr": "audio/amr",
        ".mp4": "video/mp4",
    }
    return mapping.get(ext, "application/octet-stream")


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    import tempfile

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, 0o640)
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def resolve_media_root(
    *, env_value: str | None = None, state_dir: str | Path | None = None
) -> Path:
    """工作区根：``FA_RUNTIME_WORKSPACE`` 优先，其次 state_dir 同级 ``workspace``。

    与部署文档 ``docs/deployment/05_runtime.md`` 的 ``FA_RUNTIME_WORKSPACE=/workspace``
    同源（compose 已挂 runtime-workspace 卷）。
    """
    explicit = (env_value if env_value is not None
                else os.environ.get("FA_RUNTIME_WORKSPACE", "")) or ""
    if explicit.strip():
        return Path(explicit.strip())
    base = Path(state_dir) if state_dir else Path("var/runtime")
    return base.parent / "workspace"


__all__ = [
    "Attachment",
    "BLOCKED_EXTENSIONS",
    "DEFAULT_MAX_BYTES",
    "DEFAULT_MAX_FILES",
    "DEFAULT_TIMEOUT_SECONDS",
    "HttpMediaFetcher",
    "IMAGE_MIMES",
    "IngestResult",
    "MEDIA_ERROR_TEXT",
    "MEDIA_KINDS",
    "MediaDecryptError",
    "MediaError",
    "MediaFetcher",
    "MediaIngestor",
    "MediaLimits",
    "MediaRef",
    "decode_aes_key",
    "decrypt_media",
    "resolve_media_root",
    "safe_extension",
    "sanitize_segment",
    "sniff_image",
]
