"""URL 脱敏：出站诊断 / 审计 / 日志里**不得**出现内嵌凭据与查询串。

为什么需要单独一个模块：``McpHttpClient`` 的 404 报文、Console 的 discover 502
诊断（``message`` + ``details.reason`` + 审计 ``detail``）以及 Runtime 侧的工具
发现告警，落地的都是**异常文本里回显的 URL**。URL 一旦带 ``user:pass@`` 或
``?access_token=…``，上面每一条出口都会变成凭据泄露面（AUD-006/007 审查
``m-2``：PROBE-602g/h/i 实测 502 报文经清洗后仍含口令明文）。

``shared`` 是 console 与 runtime 两侧都能 import 的唯一层，所以脱敏口径放在这里，
两侧共用，避免出现「Console 抹了、Runtime 日志没抹」的第二份实现。

口径（与 ``console.services.url_policy`` 的入站校验互补，不替代它）：

- 保留 scheme / host / port / path —— 排障需要知道打的是哪个端点；
- 抹掉 userinfo（``user:pass@``）；
- 查询串整体折成 ``?…``（键名本身也可能敏感，不逐键判断）；
- fragment 丢弃。
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit, urlunsplit

#: 查询串被抹掉后的占位（与既有 502 诊断口径一致：``http://h:8091/mcp?…``）。
REDACTED_QUERY = "…"

#: 文本中的 URL（用于异常文本这类「夹着 URL 的整段话」）。排除常见中英文标点，
#: 避免把句子标点一起吃进 URL 里。
_URL_IN_TEXT = re.compile(r"[a-zA-Z][a-zA-Z0-9+.\-]*://[^\s'\"<>()\[\]{}，。；、]+")


def _netloc_without_userinfo(parts) -> str:  # noqa: ANN001 - urlsplit 结果
    host = parts.hostname or ""
    if not host:
        return ""
    if ":" in host:  # IPv6 字面量要加回方括号，否则拼出来的 URL 不可解析
        host = f"[{host}]"
    try:
        port = parts.port
    except ValueError:  # 端口非法（非数字/越界）：保留 host，交给下游报错
        port = None
    return f"{host}:{port}" if port else host


def redact_url(url: str) -> str:
    """把单个 URL 抹成「可排障但不含凭据」的形态。

    非 URL 文本原样返回（调用方常在异常消息里夹普通文案，不能因为不像 URL 就丢）。
    """
    text = str(url or "").strip()
    if not text or "://" not in text:
        return text
    try:
        parts = urlsplit(text)
    except ValueError:
        return text
    netloc = _netloc_without_userinfo(parts)
    if not netloc:
        return text
    query = REDACTED_QUERY if parts.query else ""
    return urlunsplit((parts.scheme, netloc, parts.path, query, ""))


def redact_urls(text: str) -> str:
    """把一段文本里出现的**每个** URL 都脱敏（异常文本、HTTP 报文片段等）。"""
    source = str(text or "")
    if not source:
        return ""
    return _URL_IN_TEXT.sub(lambda match: redact_url(match.group(0)), source)


def url_has_userinfo(url: str) -> bool:
    """URL 是否内嵌凭据（``user[:pass]@``）—— 出站前的纵深检查用。"""
    text = str(url or "").strip()
    if "://" not in text:
        return False
    try:
        parts = urlsplit(text)
    except ValueError:
        return False
    return bool(parts.username or parts.password)
