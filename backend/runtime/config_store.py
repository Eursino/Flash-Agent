"""Runtime 本地状态：last_good 配置缓存、Session 与测试会话隔离（RT-006）。

- 所有写入使用 ``tmp + os.replace`` 原子替换，崩溃不会留下半个文件；
- ``config.json`` 同时保留 ``applied`` 与 ``last_good``：应用失败时运行内核继续用
  last_good 服务（Console 断连/配置坏版本不影响现有服务，AT-011）；
- Session 与测试 Session 分目录存放，测试永远不写生产 Session（TEST-001）；
- 设备凭证单独文件、权限 0600，明文不进入日志。
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

STATE_VERSION = 1

#: 遥测缓冲上限（C-03）：超出时丢弃最旧的样本并计数，防止长时间断连把内存吃满。
MAX_METRICS_BUFFER = 2000


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class RuntimeStateStore:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "sessions").mkdir(exist_ok=True)
        (self.root / "test_sessions").mkdir(exist_ok=True)
        self._config_path = self.root / "config.json"
        self._credential_path = self.root / "credential.json"
        self._config: dict[str, Any] = self._load_config()
        self.metrics_buffer: list[dict[str, Any]] = []
        self._metrics_seq = 0
        self.metrics_dropped = 0

    # --- 基础 IO ---
    def _atomic_write(self, path: Path, payload: dict[str, Any], mode: int | None = None) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            if mode is not None:
                os.chmod(tmp_name, mode)
            os.replace(tmp_name, path)
        finally:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)

    def _load_config(self) -> dict[str, Any]:
        if not self._config_path.exists():
            return {"state_version": STATE_VERSION, "applied": None, "last_good": None,
                    "last_error": None, "history": []}
        try:
            value = json.loads(self._config_path.read_text(encoding="utf-8"))
            return value if isinstance(value, dict) else {}
        except (OSError, ValueError):
            return {"state_version": STATE_VERSION, "applied": None, "last_good": None,
                    "last_error": None, "history": [], "corrupt_recovered": True}

    # --- 配置 ---
    @property
    def applied(self) -> dict[str, Any] | None:
        return self._config.get("applied")

    @property
    def last_good(self) -> dict[str, Any] | None:
        return self._config.get("last_good")

    @property
    def last_error(self) -> dict[str, Any] | None:
        return self._config.get("last_error")

    def effective_config(self) -> dict[str, Any] | None:
        """当前用于服务的配置：applied 优先，否则 last_good。"""
        for key in ("applied", "last_good"):
            entry = self._config.get(key)
            if entry and isinstance(entry.get("body"), dict):
                return entry["body"]
        return None

    def effective_sha256(self) -> str | None:
        for key in ("applied", "last_good"):
            entry = self._config.get(key)
            if entry:
                return entry.get("sha256")
        return None

    def applied_version_id(self) -> str | None:
        entry = self.applied or {}
        return entry.get("version_id")

    def last_good_version_id(self) -> str | None:
        entry = self.last_good or {}
        return entry.get("version_id")

    def apply_config(
        self,
        *,
        version_id: str,
        version_no: int,
        sha256: str,
        body: dict[str, Any],
        change_class: str,
        previous_version_id: str | None = None,
    ) -> dict[str, Any]:
        now = utc_now()
        entry = {
            "version_id": version_id,
            "version_no": version_no,
            "sha256": sha256,
            "change_class": change_class,
            "body": body,
            "applied_at": now,
        }
        self._config["applied"] = entry
        self._config["last_good"] = entry
        self._config["last_error"] = None
        history = self._config.setdefault("history", [])
        history.append(
            {
                "version_id": version_id,
                "sha256": sha256,
                "result": "applied",
                "change_class": change_class,
                "previous_version_id": previous_version_id,
                "at": now,
            }
        )
        self._config["history"] = history[-20:]
        self._atomic_write(self._config_path, self._config)
        return entry

    def record_failure(
        self, *, version_id: str, error_code: str, message: str, sha256: str | None = None
    ) -> None:
        now = utc_now()
        self._config["last_error"] = {
            "version_id": version_id,
            "error_code": error_code,
            "message": message[:500],
            "sha256": sha256,
            "at": now,
        }
        history = self._config.setdefault("history", [])
        history.append(
            {"version_id": version_id, "result": "failed", "error_code": error_code, "at": now}
        )
        self._config["history"] = history[-20:]
        self._atomic_write(self._config_path, self._config)

    def config_summary(self) -> dict[str, Any]:
        applied = self.applied or {}
        last_good = self.last_good or {}
        return {
            "applied_version_id": applied.get("version_id"),
            "applied_version_no": applied.get("version_no"),
            "applied_sha256": applied.get("sha256"),
            "applied_at": applied.get("applied_at"),
            "change_class": applied.get("change_class"),
            "last_good_version_id": last_good.get("version_id"),
            "effective_config_sha256": self.effective_sha256(),
            "last_error": self.last_error,
        }

    # --- 设备凭证 ---
    def load_credential(self) -> dict[str, Any] | None:
        if not self._credential_path.exists():
            return None
        try:
            return json.loads(self._credential_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def save_credential(self, payload: dict[str, Any]) -> None:
        self._atomic_write(self._credential_path, payload, mode=0o600)

    # --- Session ---
    @staticmethod
    def _session_file(directory: Path, key: str) -> Path:
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:20]
        return directory / f"{digest}.json"

    def append_session_turn(
        self, session_key: str, messages: list[dict[str, Any]], *, test: bool = False
    ) -> dict[str, Any]:
        if not session_key:
            return {}
        directory = self.root / ("test_sessions" if test else "sessions")
        path = self._session_file(directory, session_key)
        record = {"session_key": session_key, "messages": [], "updated_at": utc_now()}
        if path.exists():
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass
        record["messages"] = (record.get("messages") or []) + [
            {"role": message.get("role"), "content": message.get("content")}
            for message in messages
            if message.get("role") in {"user", "assistant", "system"} and message.get("content")
        ]
        record["updated_at"] = utc_now()
        self._atomic_write(path, record)
        return record

    def get_session(self, session_key: str, *, test: bool = False) -> dict[str, Any] | None:
        directory = self.root / ("test_sessions" if test else "sessions")
        path = self._session_file(directory, session_key)
        if not path.exists():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def session_messages(
        self, session_key: str, *, limit: int = 60, test: bool = False
    ) -> list[dict[str, Any]]:
        """恢复最近历史（ME-002）；只返回 user/assistant/system 纯文本消息。"""
        record = self.get_session(session_key, test=test)
        if not record:
            return []
        messages = record.get("messages") or []
        return [
            {"role": m.get("role"), "content": m.get("content")}
            for m in messages[-limit:]
            if m.get("role") in {"user", "assistant", "system"} and m.get("content")
        ]

    def reset_session(self, session_key: str, *, test: bool = False) -> dict[str, Any]:
        """``/new``：清空会话历史但保留 Session 记录与恢复标记。"""
        directory = self.root / ("test_sessions" if test else "sessions")
        path = self._session_file(directory, session_key)
        record = {
            "session_key": session_key,
            "messages": [],
            "reset_at": utc_now(),
            "updated_at": utc_now(),
        }
        self._atomic_write(path, record)
        return record

    def session_count(self, *, test: bool = False) -> int:
        directory = self.root / ("test_sessions" if test else "sessions")
        return len(list(directory.glob("*.json")))

    # --- 遥测缓冲 ---
    def record_execution(
        self,
        *,
        model_calls: int,
        tool_rounds: int,
        ttft_ms: int | None,
        ttfv_ms: int | None,
        total_ms: int,
        success: bool,
        recovery_calls: int = 0,
    ) -> None:
        bucket = utc_now()[:16] + ":00Z"  # 分钟桶
        self._metrics_seq += 1
        self.metrics_buffer.append(
            {
                "_seq": self._metrics_seq,
                "bucket_start": bucket,
                "sample_count": 1,
                "success_count": 1 if success else 0,
                "error_count": 0 if success else 1,
                "ttft_p95_ms": ttft_ms,
                "ttfv_p95_ms": ttfv_ms,
                "total_p95_ms": total_ms,
                "model_calls_avg": float(model_calls),
                "tool_rounds_avg": float(tool_rounds),
                "recovery_calls": recovery_calls,
            }
        )
        if len(self.metrics_buffer) > MAX_METRICS_BUFFER:
            overflow = len(self.metrics_buffer) - MAX_METRICS_BUFFER
            del self.metrics_buffer[:overflow]
            self.metrics_dropped += overflow

    def peek_metrics(self, limit: int = 100) -> list[dict[str, Any]]:
        """读取待上报样本但**不出队**（C-03：确认后出队）。

        控制面 NACK/断连时样本仍留在缓冲，下一轮重发；旧实现是"取出即丢弃"，
        一次失败就永久丢数据。
        """
        return [dict(item) for item in self.metrics_buffer[:limit]]

    def ack_metrics(self, samples: list[dict[str, Any]]) -> int:
        """控制面确认后出队；返回移除条数。"""
        seqs = {item.get("_seq") for item in samples if item.get("_seq") is not None}
        if not seqs:
            return 0
        before = len(self.metrics_buffer)
        self.metrics_buffer = [
            item for item in self.metrics_buffer if item.get("_seq") not in seqs
        ]
        return before - len(self.metrics_buffer)

    def drain_metrics(self, limit: int = 100) -> list[dict[str, Any]]:
        """兼容旧调用的「取出即出队」；控制面请用 peek_metrics + ack_metrics。"""
        batch = self.peek_metrics(limit)
        self.ack_metrics(batch)
        return batch

    def metrics_depth(self) -> int:
        return len(self.metrics_buffer)
