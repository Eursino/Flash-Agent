"""非幂等工具的一次性效果账本（FR-012 / RT-007 / OPS-006）。

规则：

- 每个写操作必须有稳定的 ``idempotency_key``（工具调用 ID 或业务键）；
- 已成功的效果**只回放结果，不重复执行**；
- 标记为 ``started`` 但未完成（进程崩溃/超时/取消）→ 返回 ``EFFECT_OUTCOME_UNKNOWN``，
  **绝不自动重试**，交由对账/人工确认（reconcile_required）；
- 账本原子写盘，Runtime 重启后仍生效。
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

from runtime.types import ToolCall, ToolResult

STATUS_STARTED = "started"
STATUS_SUCCEEDED = "succeeded"
STATUS_FAILED = "failed"
STATUS_UNKNOWN = "unknown"

#: 只有这些错误码**证明业务效果没有发生**，才允许从账本移除、以新幂等键重试：
#: 工具不存在 / 未授权 / 被服务端审批闸门拒绝 —— 请求都没进业务逻辑。
#: 其余错误（``MCP_ERROR`` 传输超时、``TOOL_EXECUTION_FAILED`` 工具内部异常、
#: 未知错误码）一律按「结果未知」处理：业务系统**可能已经写入**，重试就会重复写
#: （FR-012；实测 MCP 写请求超时后旧实现把账本条目删掉，重试真的写了第二笔）。
NO_EFFECT_ERROR_CODES = frozenset({
    "TOOL_NOT_FOUND",
    "TOOL_NOT_AUTHORIZED",
    "WRITE_APPROVAL_REQUIRED",
    # t_a7e0a397 local_exec：以下错误在执行前就被拒绝（参数非法 / 工作区越界 /
    # 管理员禁用 / 解释器不可用），命令根本没有启动 —— 可以安全地允许重试。
    # 注意 **不含** ``LOCAL_EXEC_TIMEOUT``：超时是「命令已启动并被 SIGKILL」，
    # 可能已经产生了部分副作用，必须按「结果未知」处理（绝不自动重试）。
    "LOCAL_EXEC_DISABLED",
    "LOCAL_EXEC_WORKDIR_INVALID",
    "LOCAL_EXEC_WORKDIR_ESCAPE",
    "LOCAL_EXEC_ARGUMENT_INVALID",
    "LOCAL_EXEC_COMMAND_INVALID",
    "LOCAL_EXEC_UNAVAILABLE",
})

#: N-10：账本容量上限。只有**终态**（succeeded/failed）条目会被淘汰；
#: started/unknown 表示"效果未知"，必须保留（否则重启后会被当成未执行而重复执行）。
MAX_EFFECT_ENTRIES = int(os.environ.get("FA_EFFECT_LEDGER_MAX_ENTRIES", "2000") or 2000)
_PRUNEABLE_STATUSES = frozenset({STATUS_SUCCEEDED, STATUS_FAILED})


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


@dataclass(slots=True)
class EffectEntry:
    key: str
    tool: str
    status: str
    result_content: str | None = None
    is_error: bool = False
    error_code: str | None = None
    updated_at: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "tool": self.tool,
            "status": self.status,
            "result_content": self.result_content,
            "is_error": self.is_error,
            "error_code": self.error_code,
            "updated_at": self.updated_at,
        }


class EffectLedger:
    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path is not None else None
        self._entries: dict[str, EffectEntry] = {}
        self.pruned_entries = 0
        if self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._load()

    def _load(self) -> None:
        if self.path is None or not self.path.exists():
            return
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        for key, raw in (payload.get("entries") or {}).items():
            try:
                self._entries[key] = EffectEntry(**raw)
            except TypeError:
                continue

    def _prune(self) -> None:
        """容量上限（N-10）：只淘汰最旧的**终态**条目，未知/进行中的条目全部保留。"""
        if len(self._entries) <= MAX_EFFECT_ENTRIES:
            return
        candidates = [entry for entry in self._entries.values()
                      if entry.status in _PRUNEABLE_STATUSES]
        overflow = len(self._entries) - MAX_EFFECT_ENTRIES
        if overflow <= 0:
            return
        candidates.sort(key=lambda entry: (entry.updated_at or "", entry.key))
        for entry in candidates[:overflow]:
            self._entries.pop(entry.key, None)
            self.pruned_entries += 1

    def _persist(self) -> None:
        self._prune()
        if self.path is None:
            return
        payload = {"version": 1, "entries": {k: v.as_dict() for k, v in self._entries.items()}}
        fd, tmp_name = tempfile.mkstemp(dir=str(self.path.parent), prefix=f".{self.path.name}.")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, self.path)
        finally:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)

    def get(self, key: str) -> EffectEntry | None:
        return self._entries.get(key)

    def begin(self, key: str, tool: str) -> EffectEntry:
        entry = EffectEntry(key=key, tool=tool, status=STATUS_STARTED, updated_at=utc_now())
        self._entries[key] = entry
        self._persist()
        return entry

    def succeed(self, key: str, *, tool: str, content: str) -> EffectEntry:
        entry = EffectEntry(
            key=key, tool=tool, status=STATUS_SUCCEEDED, result_content=content,
            updated_at=utc_now(),
        )
        self._entries[key] = entry
        self._persist()
        return entry

    def fail(self, key: str, *, tool: str, error_code: str, content: str) -> EffectEntry:
        entry = EffectEntry(
            key=key, tool=tool, status=STATUS_FAILED, result_content=content,
            is_error=True, error_code=error_code, updated_at=utc_now(),
        )
        self._entries[key] = entry
        self._persist()
        return entry

    def mark_unknown(self, key: str, *, tool: str, reason: str = "") -> EffectEntry:
        entry = EffectEntry(
            key=key, tool=tool, status=STATUS_UNKNOWN,
            result_content=reason or "执行结果未知，需对账", is_error=True,
            error_code="EFFECT_OUTCOME_UNKNOWN", updated_at=utc_now(),
        )
        self._entries[key] = entry
        self._persist()
        return entry

    def is_write_committed(self, key: str) -> bool:
        entry = self._entries.get(key)
        return entry is not None and entry.status == STATUS_SUCCEEDED


class NonIdempotentWriteGuard:
    """把「写工具」包成最多成功一次的执行器。"""

    def __init__(
        self,
        ledger: EffectLedger,
        *,
        is_write: Callable[[str], bool] | None = None,
        default_timeout_seconds: float = 30.0,
        idempotency_key: Callable[[ToolCall], str] | None = None,
    ) -> None:
        self.ledger = ledger
        self.is_write = is_write or (lambda _name: True)
        self.default_timeout_seconds = default_timeout_seconds
        self.idempotency_key = idempotency_key or (lambda call: f"{call.name}:{call.id}")

    def key_for(self, call: ToolCall) -> str:
        return self.idempotency_key(call)

    def replay(self, call: ToolCall) -> ToolResult | None:
        """已成功的效果直接回放（幂等）；未确定的效果拒绝重试。"""
        entry = self.ledger.get(self.key_for(call))
        if entry is None:
            return None
        if entry.status == STATUS_SUCCEEDED:
            return ToolResult(
                call_id=call.id, name=call.name, content=entry.result_content or "",
                is_error=False,
            )
        if entry.status in {STATUS_STARTED, STATUS_UNKNOWN}:
            return ToolResult(
                call_id=call.id, name=call.name,
                content="该写操作结果未知，已禁止重复执行；请对账后再决定是否重试。",
                is_error=True, error_code="EFFECT_OUTCOME_UNKNOWN",
            )
        return None

    async def execute_guarded(
        self,
        call: ToolCall,
        handler: Callable[[ToolCall], Awaitable[ToolResult]],
        *,
        timeout_seconds: float | None = None,
    ) -> ToolResult:
        key = self.key_for(call)
        replayed = self.replay(call)
        if replayed is not None:
            return replayed
        if not self.is_write(call.name):
            return await handler(call)
        self.ledger.begin(key, call.name)
        timeout = timeout_seconds or self.default_timeout_seconds
        try:
            result = await asyncio.wait_for(handler(call), timeout=timeout)
        except (asyncio.TimeoutError, TimeoutError):
            self.ledger.mark_unknown(key, tool=call.name, reason="写操作超时，结果未知")
            return ToolResult(
                call_id=call.id, name=call.name,
                content="写操作超时，结果未知；已禁止自动重试。",
                is_error=True, error_code="EFFECT_OUTCOME_UNKNOWN",
            )
        except asyncio.CancelledError:
            self.ledger.mark_unknown(key, tool=call.name, reason="写操作被取消，结果未知")
            raise
        if result.is_error:
            code = result.error_code or "TOOL_EXECUTION_FAILED"
            if code in NO_EFFECT_ERROR_CODES:
                # 明确没有生效（未找到/未授权/被审批拒绝）：可以安全地允许重试
                self.ledger.fail(
                    key, tool=call.name, error_code=code, content=result.content,
                )
                self._entries_allow_retry(key)
                return result
            # 结果不确定（传输超时/MCP 5xx/工具内部异常）：远端可能已经写入。
            # 按「未知」记账并禁止自动重试 —— 这是 FR-012 的唯一安全口径。
            self.ledger.mark_unknown(
                key, tool=call.name, reason=f"写操作失败但结果不确定（{code}）",
            )
            return ToolResult(
                call_id=call.id, name=call.name,
                content=f"写操作未确认成功（{code}，可能已生效），已禁止自动重试；"
                "请对账后再决定是否重试。",
                is_error=True, error_code="EFFECT_OUTCOME_UNKNOWN",
            )
        self.ledger.succeed(key, tool=call.name, content=result.content)
        return result

    def _entries_allow_retry(self, key: str) -> None:
        # 明确失败的效果不再阻止重试：从账本中移除并持久化
        entry = self.ledger._entries.pop(key, None)  # noqa: SLF001 - 同一模块语义
        if entry is not None:
            self.ledger._persist()  # noqa: SLF001
