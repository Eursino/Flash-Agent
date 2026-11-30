"""通道决策审计上报（v1.3.1 AUDIT-FIX P2-1，Runtime 侧）。

审计链缺口：Console 决策写 ``fa_audit_events`` 的 ``channel.approve``，而**真实企微
卡片/文本决策发生在 Runtime 进程内**，此前只留在本地通道日志里，Console 审计窗口
0 行。本模块把决策事件按设备身份上报 Console（``POST
/api/v1/runtimes/self/channel-decisions:audit``），并**始终先写本地 JSONL**：

1. 本地留档（``<state_dir>/audit/channel_decisions-YYYYMMDD.jsonl``，0600、追加写、
   8 MiB 轮转为 ``.1``）：Console 不可达/未上线时仍然可追溯，且与工具审计同目录口径；
2. 上报（设备凭据，2s 超时）：成功/失败都返回结构化结果；
3. **审计是旁路**：任何异常只告警，绝不把一次合法决策变成失败。

字段白名单与 Console 落库口径在 :mod:`shared.protocols.channel_audit`（两端同一份）。
"""

from __future__ import annotations

import json
import logging
import os
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from shared.protocols.channel_audit import normalize_event

logger = logging.getLogger("flashagent.runtime.channel_audit")

AUDIT_PATH = "/api/v1/runtimes/self/channel-decisions:audit"
CREDENTIAL_HEADER = "X-Device-Credential"
#: 本地审计文件上限（与工具审计同口径 8 MiB；超出轮转为 ``.1``）。
MAX_FILE_BYTES = 8 * 1024 * 1024
_FILE_PREFIX = "channel_decisions-"


def _value(source: Any) -> str:
    """允许传固定值或惰性 callable（凭据要等 enrollment 之后才有）。"""
    if callable(source):
        try:
            return str(source() or "")
        except Exception:  # noqa: BLE001 - 惰性取值失败按空处理
            return ""
    return str(source or "")


class ChannelDecisionAuditClient:
    """把一条通道决策事件写本地留档并上报 Console。"""

    def __init__(
        self,
        *,
        console_url: str | Callable[[], str] = "",
        credential: str | Callable[[], str] = "",
        runtime_id: str | Callable[[], str] = "",
        state_dir: str | Path | None = None,
        timeout_seconds: float = 2.0,
        client_factory: Callable[..., Any] | None = None,
    ) -> None:
        self._console_url = console_url
        self._credential = credential
        self._runtime_id = runtime_id
        self._state_dir = Path(state_dir) if state_dir else None
        self._timeout = float(timeout_seconds)
        self._client_factory = client_factory or httpx.AsyncClient
        #: 可观测：本进程上报成功/失败条数（Console 通道状态/排障用）。
        self.sent = 0
        self.failed = 0
        self.last_error = ""

    # --- 本地留档 ---
    def _file_path(self) -> Path | None:
        if self._state_dir is None:
            return None
        day = datetime.now(timezone.utc).strftime("%Y%m%d")
        directory = self._state_dir / "audit"
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError:
            return None
        return directory / f"{_FILE_PREFIX}{day}.jsonl"

    def _write_local(self, event: dict[str, Any]) -> None:
        """追加一行本地留档（失败只告警：审计是旁路）。"""
        path = self._file_path()
        if path is None:
            return
        try:
            if path.exists() and path.stat().st_size >= MAX_FILE_BYTES:
                os.replace(path, path.with_suffix(path.suffix + ".1"))
            with path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n")
            try:
                os.chmod(path, 0o600)
            except OSError:  # pragma: no cover - 某些文件系统不支持 chmod
                pass
        except OSError as exc:  # pragma: no cover - 磁盘异常
            logger.warning("channel decision audit local write failed: %s", exc)

    # --- 上报 ---
    def _url(self) -> str:
        base = _value(self._console_url).rstrip("/")
        return f"{base}{AUDIT_PATH}" if base else ""

    async def record(self, event: dict[str, Any]) -> dict[str, Any]:
        """归一化 + 本地留档 + 上报一条决策事件（永不抛错）。

        返回 ``{"status": "sent"|"skipped"|"failed", "error": ...}``；``skipped`` 表示
        事件结构非法（缺 ``approval_id``/未知 ``source``/``outcome``）或未配置 Console。
        """
        normalized = normalize_event(event)
        if normalized is None:
            logger.warning("channel decision audit event rejected (structure)")
            return {"status": "skipped", "error": "INVALID_EVENT"}
        self._write_local(normalized)
        url = self._url()
        credential = _value(self._credential)
        if not url or not credential:
            self.last_error = "CONSOLE_NOT_CONFIGURED"
            return {"status": "skipped", "error": self.last_error}
        try:
            async with self._client_factory(timeout=self._timeout) as client:
                response = await client.post(
                    url,
                    headers={CREDENTIAL_HEADER: credential},
                    json={"events": [normalized]},
                )
        except Exception as exc:  # noqa: BLE001 - 网络异常不改变决策结果
            self.failed += 1
            self.last_error = f"CONSOLE_UNREACHABLE: {type(exc).__name__}"
            logger.warning("channel decision audit upload failed: %s", type(exc).__name__)
            return {"status": "failed", "error": self.last_error}
        if response.status_code >= 300:
            self.failed += 1
            self.last_error = f"CONSOLE_{response.status_code}"
            logger.warning(
                "channel decision audit rejected status=%s", response.status_code
            )
            return {"status": "failed", "error": self.last_error}
        self.sent += 1
        self.last_error = ""
        return {"status": "sent", "error": ""}

    # --- 可观测 ---
    def snapshot(self) -> dict[str, Any]:
        return {
            "sent": self.sent,
            "failed": self.failed,
            "last_error": self.last_error,
            "runtime_id": _value(self._runtime_id),
            "state_dir": str(self._state_dir) if self._state_dir else "",
            "at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "monotonic": time.monotonic(),
        }


__all__ = ["AUDIT_PATH", "ChannelDecisionAuditClient", "CREDENTIAL_HEADER"]
