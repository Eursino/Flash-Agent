"""``TOOL_AUDIT`` 审计的 Runtime 侧：事件构造 + 本地 JSONL 缓冲（v1.2 W1-4）。

设计依据：``docs/design/v1.2/02_http_tool.md`` §9.1（字段）、§9.2（D6 落点）。

三件事，缺一不可：

1. **字段构造**：从一次工具调用的「参数 + 结果载荷 + 运行上下文」拼出 §9.1 结构；
   脱敏不在这里发明第二套口径 —— URL 走 ``shared.protocols.urls.redact_url``，
   敏感头走 ``runtime.http_policy.sensitive_header_fingerprints``，最终统一过
   ``shared.protocols.tool_audit.normalize_event`` 的字段白名单。
2. **本地 JSONL**（断网缓冲）：``<state_dir>/audit/tool_calls-YYYYMMDD.jsonl``，0600、
   追加写、单文件 8 MiB 轮转（``.1``）、保留 7 天。**这条路径与 Console 是否在线无关**，
   即使 Console 老版本 NACK ``UNSUPPORTED_TYPE``，本地仍留下可追溯记录。
3. **上报缓冲**：把同一份事件放进 ``RuntimeStateStore`` 的内存队列，由
   ``RuntimeControlClient`` 的 ``TOOL_AUDIT`` 批次循环 peek → 发送 → ACK 后出队
   （与 ``METRICS_BATCH`` 的 C-03 语义一致：发失败不出队）。

审计是**旁路**：写文件/入队失败只告警，绝不能把工具调用变成失败。
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from runtime.http_policy import normalize_hostname, sensitive_header_fingerprints
from shared.protocols.tool_audit import fingerprint, normalize_event

logger = logging.getLogger("flashagent.runtime.tool_audit")

#: 内置本地执行工具名（与 ``runtime.local_exec.TOOL_NAME`` 同值；不反向 import 成环）。
LOCAL_EXEC_TOOL_NAME = "local_exec"

#: 单个 JSONL 文件上限（§9.2：8 MiB 轮转）。
MAX_AUDIT_FILE_BYTES = 8 * 1024 * 1024
#: 本地审计文件保留天数（§9.2：最多保留 7 天）。
AUDIT_RETENTION_DAYS = 7
#: 文件名前缀（轮转/清理都按它匹配）。
_AUDIT_FILE_PREFIX = "tool_calls-"

#: SSRF guard 拒绝类错误码前缀：只有这些才写 ``blocked_reason``。
_GUARD_BLOCK_PREFIXES: tuple[str, ...] = ("HTTP_BLOCKED_", "HTTP_REDIRECT_BLOCKED")

#: 默认 scheme → 端口（与 ``runtime.http_tool`` 的同名常量一致；避免反向 import 成环）。
_DEFAULT_SCHEME_PORTS = {"http": 80, "https": 443}


def _origin(url: str) -> tuple[str, int]:
    """``(host, port)``：URL 里能解析出来就解析，解析不出来返回空。"""
    try:
        parts = urlsplit(str(url or ""))
    except ValueError:
        return "", 0
    if not parts.hostname:
        return "", 0
    try:
        port = parts.port or _DEFAULT_SCHEME_PORTS.get(parts.scheme.lower(), 0)
    except ValueError:
        port = 0
    return normalize_hostname(parts.hostname), int(port)


def _blocked_reason(payload: Mapping[str, Any], error_code: str) -> str:
    """只有 guard 拒绝才返回原因（§9.1: "SSRF 拦截原因（若被 guard 拒）"）。"""
    if not error_code.startswith(_GUARD_BLOCK_PREFIXES):
        return ""
    message = payload.get("message")
    return str(message) if isinstance(message, str) else ""


def build_event(
    *,
    tool: str,
    risk_level: str,
    call_id: str,
    arguments: Any,
    payload: Mapping[str, Any],
    elapsed_ms: int,
    context: Mapping[str, Any] | None = None,
    sequence: int | None = None,
    budget: Mapping[str, Any] | None = None,
    default_method: str = "GET",
) -> dict[str, Any]:
    """一次工具调用 → §9.1 审计事件（已脱敏、已过白名单）。

    ``payload`` 是 :func:`runtime.http_tool.execute_http_request` 的返回字典
    （成功有 ``request``/``response``，失败有 ``error_code``/``message``）。
    """
    ctx: dict[str, Any] = dict(context or {})
    args: dict[str, Any] = dict(arguments) if isinstance(arguments, Mapping) else {}
    raw_request = payload.get("request")
    raw_response = payload.get("response")
    request: dict[str, Any] = dict(raw_request) if isinstance(raw_request, Mapping) else {}
    response: dict[str, Any] = dict(raw_response) if isinstance(raw_response, Mapping) else {}

    ok = bool(payload.get("ok"))
    error_code = str(payload.get("error_code") or "") if not ok else ""

    raw_url = str(request.get("url") or args.get("url") or "")
    host = str(request.get("host") or "")
    port = request.get("port")
    if not host:
        host, derived_port = _origin(str(args.get("url") or ""))
        port = port if port else derived_port

    raw_headers = args.get("headers")
    headers: dict[str, str] = (
        {str(name): str(value) for name, value in raw_headers.items()}
        if isinstance(raw_headers, Mapping)
        else {}
    )
    method = str(request.get("method") or args.get("method") or default_method or "")

    event: dict[str, Any] = {
        "ts": ctx.get("ts") or "",
        "runtime_id": str(ctx.get("runtime_id") or ""),
        "session_key": str(ctx.get("session_key") or ""),
        "call_id": call_id,
        "tool": tool,
        "risk_level": risk_level,
        "approval_id": str(ctx.get("approval_id") or ""),
        "method": method,
        "url": raw_url,
        "host": host,
        "port": port if isinstance(port, (int, float)) else 0,
        "status": response.get("status"),
        "bytes_read": response.get("bytes_read", 0),
        "duration_ms": int(payload.get("duration_ms") or elapsed_ms or 0),
        "redirects": len(payload.get("redirects") or []),
        "truncated": bool(response.get("truncated")),
        # 只有敏感头及其指纹（明文值不落任何出口）。
        "sensitive_headers": sensitive_header_fingerprints(headers),
        "budget": {
            "sequence": sequence,
            "used": int((budget or {}).get("used") or 0),
            "limit": int((budget or {}).get("limit") or 0),
        },
        "outcome": "success" if ok else "failure",
        "error_code": error_code,
        "blocked_reason": _blocked_reason(payload, error_code),
    }
    normalized = normalize_event(event)
    if normalized is None:  # pragma: no cover - 构造端字段恒定合法（防御性兜底）
        logger.warning("工具审计事件无法规范化 tool=%s call_id=%s", tool, call_id)
        return event
    return normalized


def build_local_exec_event(
    *,
    call_id: str,
    command: Any,
    workdir: Any,
    payload: Mapping[str, Any],
    auto_approved: bool,
    context: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """一次 ``local_exec`` 调用 → TOOL_AUDIT 事件（t_ad5ccbad）。

    审计是免审批的**兜底留痕**：即使调用跳过了人工审批（``auto_approved=true``），
    命令 / workdir / 退出码 / 输出摘要也必须落盘。事件统一过
    ``shared.protocols.tool_audit.normalize_event``（字段白名单 + 凭据脱敏）。
    """
    ctx: dict[str, Any] = dict(context or {})
    ok = bool(payload.get("ok"))
    raw_exit = payload.get("exit_code")
    exit_code = (
        int(raw_exit)
        if isinstance(raw_exit, (int, float)) and not isinstance(raw_exit, bool)
        else None
    )
    succeeded = ok and (exit_code in (None, 0))
    error_code = ""
    if not ok:
        error_code = str(payload.get("error_code") or "LOCAL_EXEC_FAILED")
    elif exit_code not in (None, 0):
        error_code = "LOCAL_EXEC_EXIT_NONZERO"
    stdout = str(payload.get("stdout") or "")
    stderr = str(payload.get("stderr") or "")
    event: dict[str, Any] = {
        "ts": ctx.get("ts") or "",
        "runtime_id": str(ctx.get("runtime_id") or ""),
        "session_key": str(ctx.get("session_key") or ""),
        # 无 call_id（直接调用处理器）时给一个稳定可追溯的随机 id，避免事件被丢弃。
        "call_id": str(call_id or "") or uuid.uuid4().hex,
        "tool": LOCAL_EXEC_TOOL_NAME,
        "risk_level": "privileged",
        "approval_id": str(ctx.get("approval_id") or ""),
        "method": "",
        "url": "",
        "host": "",
        "port": 0,
        "status": None,
        "bytes_read": len(stdout.encode("utf-8", "replace"))
        + len(stderr.encode("utf-8", "replace")),
        "duration_ms": int(payload.get("duration_ms") or 0),
        "redirects": 0,
        "truncated": bool(
            payload.get("stdout_truncated") or payload.get("stderr_truncated")
        ),
        "sensitive_headers": {},
        "budget": {"sequence": None, "used": 0, "limit": 0},
        "outcome": "success" if succeeded else "failure",
        "error_code": error_code,
        "blocked_reason": "",
        "command": str(command or ""),
        "workdir": str(workdir or ""),
        "exit_code": exit_code,
        "stdout_summary": stdout,
        "stderr_summary": stderr,
        "auto_approved": bool(auto_approved),
    }
    normalized = normalize_event(event)
    if normalized is None:  # pragma: no cover - 构造端字段恒定合法（防御性兜底）
        logger.warning("local_exec 审计事件无法规范化 call_id=%s", call_id)
        return event
    return normalized


def audit_path(root: str | Path, date: str) -> Path:
    return Path(root) / "audit" / f"{_AUDIT_FILE_PREFIX}{date}.jsonl"


def _clean_date(value: str) -> str:
    digits = "".join(ch for ch in str(value)[:10] if ch.isdigit())
    return digits if len(digits) == 8 else datetime.now(timezone.utc).strftime("%Y%m%d")


class ToolAuditWriter:
    """把审计事件写入「本地 JSONL + 上报队列」的唯一入口。

    ``store`` 提供 ``record_tool_audit(event)``（内存队列）；``root`` 缺省取
    ``store.root``。两者都可缺省（纯文件/纯内存的测试场景）。
    """

    def __init__(
        self,
        *,
        store: Any = None,
        root: str | Path | None = None,
        clock: Callable[[], str] | None = None,
    ) -> None:
        base = root if root is not None else getattr(store, "root", None)
        self.root: Path | None = Path(base) if base is not None else None
        self.store = store
        from shared.protocols.envelope import utc_now_rfc3339

        self._clock = clock or utc_now_rfc3339

    def record(self, event: Mapping[str, Any]) -> bool:
        """记录一条事件；任何失败都只告警（审计是旁路，不能影响工具结果）。"""
        normalized = normalize_event(dict(event))
        if normalized is None:
            logger.warning("丢弃无法规范化的工具审计事件 tool=%s", event.get("tool"))
            return False
        if not normalized.get("ts"):
            normalized["ts"] = self._clock()
        if self.store is not None:
            try:
                self.store.record_tool_audit(normalized)
            except Exception:  # noqa: BLE001 - 审计旁路
                logger.warning("工具审计入队失败 call_id=%s", normalized.get("call_id"),
                               exc_info=True)
        self._append_jsonl(normalized)
        return True

    # --- 本地 JSONL（0600 / 8MiB 轮转 / 7 天保留） ---
    def _append_jsonl(self, event: Mapping[str, Any]) -> None:
        if self.root is None:
            return
        try:
            path = audit_path(self.root, _clean_date(str(event.get("ts") or "")))
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            self._rotate(path)
            line = json.dumps(dict(event), ensure_ascii=False, sort_keys=True) + "\n"
            fd = os.open(path, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
            try:
                os.write(fd, line.encode("utf-8"))
            finally:
                os.close(fd)
            try:
                os.chmod(path, 0o600)
            except OSError:  # pragma: no cover - 权限收紧失败不阻断
                pass
            self.prune()
        except Exception:  # noqa: BLE001 - 审计旁路
            logger.warning("工具审计本地落盘失败 call_id=%s", event.get("call_id"),
                           exc_info=True)

    @staticmethod
    def _rotate(path: Path) -> None:
        try:
            if path.exists() and path.stat().st_size >= MAX_AUDIT_FILE_BYTES:
                path.replace(path.with_name(path.name + ".1"))
        except OSError:  # pragma: no cover
            logger.warning("工具审计轮转失败 path=%s", path, exc_info=True)

    def prune(self, *, now: datetime | None = None) -> int:
        """删除超过保留期的本地审计文件；返回删除条数。"""
        if self.root is None:
            return 0
        directory = self.root / "audit"
        if not directory.exists():
            return 0
        cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=AUDIT_RETENTION_DAYS)
        removed = 0
        try:
            for candidate in directory.glob(f"{_AUDIT_FILE_PREFIX}*"):
                if not candidate.is_file():
                    continue
                mtime = datetime.fromtimestamp(candidate.stat().st_mtime, tz=timezone.utc)
                if mtime < cutoff:
                    candidate.unlink(missing_ok=True)
                    removed += 1
        except OSError:  # pragma: no cover
            logger.warning("工具审计清理失败", exc_info=True)
        return removed


__all__ = [
    "AUDIT_RETENTION_DAYS",
    "MAX_AUDIT_FILE_BYTES",
    "ToolAuditWriter",
    "audit_path",
    "build_event",
    "fingerprint",
]
