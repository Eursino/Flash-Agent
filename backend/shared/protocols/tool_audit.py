"""``TOOL_AUDIT`` 事件契约（Console / Runtime 共用，v1.2 F2 · W1-4）。

设计依据：``docs/design/v1.2/02_http_tool.md`` §9（审计与可观测）、D6（落点
``TOOL_AUDIT`` → Console ``fa_audit_events``）、D6b（每次调用 1 条，含读工具）。

为什么把字段白名单放在 ``shared``：Runtime 负责**生成**事件、Console 负责**落库**，
两侧必须对「哪些字段允许跨线、每个字段长什么样、脱敏到什么程度」有同一份定义。
Console 侧绝不能因为 Runtime 传了什么就存什么 —— 审计表是 append-only 的，
一旦明文凭据写进去就再也删不干净。

脱敏口径（硬约束）：

- ``url`` 只保留 scheme/host/port/path，查询串整体折成 ``…``（``redact_url``）；
- 请求头**只有敏感头的 ``sha256[:16]`` 指纹**，没有明文值；
  Console 收到非指纹形态的值时不会落库原文，而是**现场哈希**（纵深防御）；
- ``blocked_reason``（SSRF guard 拒绝原因）会再跑一遍 ``redact_urls``；
- 未列入 :data:`EVENT_FIELDS` 的键一律丢弃（``additionalProperties`` 的反面语义）。
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from shared.protocols.envelope import utc_now_rfc3339
from shared.protocols.urls import redact_url, redact_urls

#: Runtime 能力名：Console 只有在对端声明该能力时才期待 ``TOOL_AUDIT`` 信封。
TOOL_AUDIT_CAPABILITY = "tool_audit"

#: 单批事件上限（§9.2：批次 ≤32 条）。
MAX_EVENTS_PER_BATCH = 32

#: Console 审计动作名（D6 规定；读/写工具共用，工具名放 ``target_id``）。
AUDIT_ACTION = "tool.http_request"
AUDIT_TARGET_TYPE = "tool"

#: 认的审计工具名（其余工具不产生 TOOL_AUDIT；白名单防伪造任意 action）。
#: ``local_exec``（t_ad5ccbad）：命令 / workdir / 退出码 / 输出摘要，凭据脱敏。
SUPPORTED_TOOLS: tuple[str, ...] = ("http_request", "http_request_write", "local_exec")

RISK_LEVELS: frozenset[str] = frozenset({"read_only", "business_write", "privileged"})
OUTCOMES: frozenset[str] = frozenset({"success", "failure"})

#: 敏感值指纹形态：``sha256:<16 hex>``（与 ``runtime.http_policy.hash_secret`` 同口径）。
SENSITIVE_FINGERPRINT_RE = re.compile(r"^sha256:[0-9a-f]{16}$")
_ERROR_CODE_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
_METHOD_RE = re.compile(r"^[A-Z]{1,16}$")

#: 事件字段白名单（顺序即 Console ``detail_json`` 的键序，便于人工核对）。
EVENT_FIELDS: tuple[str, ...] = (
    "ts",
    "runtime_id",
    "session_key",
    "call_id",
    "tool",
    "risk_level",
    "approval_id",
    "method",
    "url",
    "host",
    "port",
    "status",
    "bytes_read",
    "duration_ms",
    "redirects",
    "truncated",
    "sensitive_headers",
    "budget",
    "outcome",
    "error_code",
    "blocked_reason",
    # t_ad5ccbad：local_exec 专用字段（HTTP 事件恒为空/False，键集合保持统一）。
    "command",
    "workdir",
    "exit_code",
    "stdout_summary",
    "stderr_summary",
    "auto_approved",
)

_STRING_LIMITS: dict[str, int] = {
    "ts": 40,
    "runtime_id": 64,
    "session_key": 200,
    "call_id": 128,
    "tool": 64,
    "risk_level": 32,
    "approval_id": 64,
    "method": 16,
    "url": 2048,
    "host": 253,
    "outcome": 16,
    "error_code": 64,
    "blocked_reason": 200,
    "command": 2000,
    "workdir": 200,
    "stdout_summary": 500,
    "stderr_summary": 500,
}

_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


def _text(value: Any, limit: int) -> str:
    text = str(value if value is not None else "").strip()
    text = _CONTROL_CHARS.sub("", text)
    return text[:limit]


def _int(value: Any, *, minimum: int = 0, maximum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return minimum
    number = int(value)
    if number < minimum:
        return minimum
    if maximum is not None and number > maximum:
        return maximum
    return number


def fingerprint(value: Any) -> str:
    """敏感头值的指纹；非字符串/空值返回空串（调用方据此丢弃）。"""
    if not isinstance(value, str) or not value:
        return ""
    import hashlib

    return f"sha256:{hashlib.sha256(value.encode('utf-8')).hexdigest()[:16]}"


#: 命令行/输出摘要里的凭据形态（t_ad5ccbad）。审计是长期留存载体，命令与输出
#: 都可能夹带 ``export API_KEY=...`` / ``Authorization: Bearer ...``——一律折成 ``***``。
_BEARER_RE = re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]{6,}")
_SECRET_KV_RE = re.compile(
    r"(?i)("
    r"(?:api[_-]?key|api[_-]?token|access[_-]?token|auth[_-]?token|refresh[_-]?token|"
    r"token|secret|password|passwd|pwd|private[_-]?key|client[_-]?secret|authorization)"
    r"\s*[:=]\s*)"
    r"(\"[^\"]*\"|'[^']*'|(?:Bearer\s+)?[^\s,;]+)"
)
_SECRET_FLAG_RE = re.compile(
    r"(?i)(--?(?:password|passwd|token|secret|api-key|apikey|auth-token)\s+)([^\s,;]+)"
)


def redact_secrets(value: Any) -> str:
    """把文本里的凭据折成 ``***``，再顺带脱敏 URL（查询串/userinfo）。

    只做「明显凭据形态」的替换（key=value / --flag value / Bearer），不猜业务语义：
    宁可多遮一个普通值，也不让审计 JSONL 长期留存明文凭据。
    """
    text = str(value or "")
    text = _BEARER_RE.sub("Bearer ***", text)
    text = _SECRET_KV_RE.sub(lambda match: f"{match.group(1)}***", text)
    text = _SECRET_FLAG_RE.sub(lambda match: f"{match.group(1)}***", text)
    return redact_urls(text)


def normalize_sensitive_headers(raw: Any) -> dict[str, str]:
    """把 ``{name: value}`` 收敛成 ``{name: sha256[:16]}``；**永不保留明文**。

    幂等：已经是 ``sha256:<16 hex>`` 的值原样保留；其它形态（含 Runtime 误传的明文）
    现场哈希 —— Console 不该相信对端已经脱敏。
    """
    if not isinstance(raw, Mapping):
        return {}
    cleaned: dict[str, str] = {}
    for name, value in list(raw.items())[:32]:
        key = _text(name, 64).lower()
        if not key:
            continue
        if isinstance(value, str) and SENSITIVE_FINGERPRINT_RE.match(value):
            cleaned[key] = value
            continue
        digest = fingerprint(value)
        if digest:
            cleaned[key] = digest
    return cleaned


def normalize_event(raw: Any) -> dict[str, Any] | None:
    """把一条原始事件收敛成**只含白名单字段**的 dict；不可用返回 ``None``。

    失败条件（Console 跳过并计数，不 NACK 整批 —— 一条脏数据不该丢掉 31 条真审计）：
    非对象、``tool`` 不在 :data:`SUPPORTED_TOOLS`、``outcome`` 非法、``call_id`` 为空。

    t_ad5ccbad：``local_exec`` 事件额外带 ``command`` / ``workdir`` / ``exit_code`` /
    输出摘要 / ``auto_approved``；命令与摘要在这里**再脱敏一次**（两边同一份口径，
    Console 不信任对端已脱敏）。
    """
    if not isinstance(raw, Mapping):
        return None
    tool = _text(raw.get("tool"), _STRING_LIMITS["tool"])
    if tool not in SUPPORTED_TOOLS:
        return None
    outcome = _text(raw.get("outcome"), _STRING_LIMITS["outcome"]).lower()
    if outcome not in OUTCOMES:
        return None
    call_id = _text(raw.get("call_id"), _STRING_LIMITS["call_id"])
    if not call_id:
        return None
    risk_level = _text(raw.get("risk_level"), _STRING_LIMITS["risk_level"]) or "read_only"
    if risk_level not in RISK_LEVELS:
        risk_level = "read_only"

    ts = _text(raw.get("ts"), _STRING_LIMITS["ts"]) or utc_now_rfc3339()
    method = _text(raw.get("method"), _STRING_LIMITS["method"]).upper()
    if not _METHOD_RE.match(method):
        method = ""
    error_code = _text(raw.get("error_code"), _STRING_LIMITS["error_code"])
    if error_code and not _ERROR_CODE_RE.match(error_code):
        error_code = ""

    status: int | None = None
    raw_status = raw.get("status")
    if isinstance(raw_status, (int, float)) and not isinstance(raw_status, bool):
        status = _int(raw_status, minimum=0, maximum=599) or None
        if status == 0:
            status = None

    budget_raw = raw.get("budget") if isinstance(raw.get("budget"), Mapping) else {}
    sequence = budget_raw.get("sequence") if isinstance(budget_raw, Mapping) else None
    budget = {
        "sequence": (
            None
            if sequence is None
            else _int(sequence, minimum=0, maximum=1_000_000) or None
        ),
        "used": _int(budget_raw.get("used") if isinstance(budget_raw, Mapping) else 0,
                     maximum=1_000_000),
        "limit": _int(budget_raw.get("limit") if isinstance(budget_raw, Mapping) else 0,
                      maximum=1_000_000),
    }

    raw_exit = raw.get("exit_code")
    exit_code: int | None = None
    if isinstance(raw_exit, (int, float)) and not isinstance(raw_exit, bool):
        exit_code = max(-256, min(255, int(raw_exit)))

    event: dict[str, Any] = {
        "ts": ts,
        "runtime_id": _text(raw.get("runtime_id"), _STRING_LIMITS["runtime_id"]),
        "session_key": _text(raw.get("session_key"), _STRING_LIMITS["session_key"]),
        "call_id": call_id,
        "tool": tool,
        "risk_level": risk_level,
        "approval_id": _text(raw.get("approval_id"), _STRING_LIMITS["approval_id"]),
        "method": method,
        "url": redact_url(_text(raw.get("url"), _STRING_LIMITS["url"])),
        "host": _text(raw.get("host"), _STRING_LIMITS["host"]).lower(),
        "port": _int(raw.get("port"), maximum=65535),
        "status": status,
        "bytes_read": _int(raw.get("bytes_read"), maximum=10 * 1024 * 1024),
        "duration_ms": _int(raw.get("duration_ms"), maximum=86_400_000),
        "redirects": _int(raw.get("redirects"), maximum=16),
        "truncated": bool(raw.get("truncated")),
        "sensitive_headers": normalize_sensitive_headers(raw.get("sensitive_headers")),
        "budget": budget,
        "outcome": outcome,
        "error_code": error_code or None,
        "blocked_reason": (
            redact_urls(_text(raw.get("blocked_reason"), _STRING_LIMITS["blocked_reason"]))
            if outcome == "failure"
            else ""
        ),
        "command": redact_secrets(_text(raw.get("command"), _STRING_LIMITS["command"])),
        "workdir": redact_secrets(_text(raw.get("workdir"), _STRING_LIMITS["workdir"])),
        "exit_code": exit_code,
        "stdout_summary": redact_secrets(
            _text(raw.get("stdout_summary"), _STRING_LIMITS["stdout_summary"])
        ),
        "stderr_summary": redact_secrets(
            _text(raw.get("stderr_summary"), _STRING_LIMITS["stderr_summary"])
        ),
        "auto_approved": raw.get("auto_approved") is True,
    }
    # 键集合必须与白名单逐字段一致（防止后续维护往这里塞额外字段）。
    assert tuple(event) == EVENT_FIELDS
    return event


__all__ = [
    "AUDIT_ACTION",
    "AUDIT_TARGET_TYPE",
    "EVENT_FIELDS",
    "MAX_EVENTS_PER_BATCH",
    "OUTCOMES",
    "RISK_LEVELS",
    "SUPPORTED_TOOLS",
    "TOOL_AUDIT_CAPABILITY",
    "fingerprint",
    "normalize_event",
    "normalize_sensitive_headers",
]
