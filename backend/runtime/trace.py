"""Trace 指标采集（FR-008 / 需求 §10.1）。

口径：
- `ttft_ms`：请求发出 → 首个流 token（可能是 Thinking/推理内容）；
- `ttfv_ms`：请求发出 → 首个用户可见答案 token；
- `first_visible_answer_ms`：整个 run 开始 → 首个用户可见答案 token（§10.1）；
- `total_ms`：run 开始 → 结束；
- `model_calls` / `tool_rounds`：实际计数，由 Runner 在预算边界上报。
"""

from __future__ import annotations

import time
from collections.abc import Callable

from runtime.types import TraceMetrics, Usage


class TraceRecorder:
    def __init__(self, clock: Callable[[], float] | None = None) -> None:
        self._clock = clock or time.monotonic
        self._started_at: float | None = None
        self._request_started_at: float | None = None
        self._first_token_at: float | None = None
        self._first_visible_at: float | None = None
        self._tool_started_at: float | None = None
        self._metrics = TraceMetrics()
        self.model_finish_reasons: list[str | None] = []

    # --- 生命周期 ---
    def start(self) -> None:
        self._started_at = self._clock()

    def begin_request(self) -> None:
        self._request_started_at = self._clock()
        self._first_token_at = None
        self._first_visible_at = None
        self._metrics.model_calls += 1

    def end_request(self) -> None:
        self._request_started_at = None

    def begin_tool_round(self) -> None:
        self._metrics.tool_rounds += 1
        self._tool_started_at = self._clock()

    def end_tool_round(self) -> None:
        if self._tool_started_at is not None:
            self._metrics.tool_exec_ms += int((self._clock() - self._tool_started_at) * 1000)
            self._tool_started_at = None

    def finish(self) -> TraceMetrics:
        if self._started_at is not None:
            self._metrics.total_ms = int((self._clock() - self._started_at) * 1000)
        return self._metrics

    # --- 流式事件 ---
    def on_token(self, text: str, *, visible: bool = True) -> None:
        if not text:
            return
        now = self._clock()
        if self._first_token_at is None and self._request_started_at is not None:
            self._first_token_at = now
            self._metrics.ttft_ms = int((now - self._request_started_at) * 1000)
        if visible and self._first_visible_at is None and self._request_started_at is not None:
            self._first_visible_at = now
            self._metrics.ttfv_ms = int((now - self._request_started_at) * 1000)
            if self._started_at is not None:
                self._metrics.first_visible_answer_ms = int((now - self._started_at) * 1000)

    def on_stream_segment_end(self) -> None:
        self._metrics.stream_segments += 1

    # --- 计量 ---
    def add_usage(self, usage: Usage | None) -> None:
        if usage is None:
            return
        self._metrics.prompt_tokens += usage.prompt_tokens
        self._metrics.completion_tokens += usage.completion_tokens
        self._metrics.usage_estimated = self._metrics.usage_estimated or usage.estimated

    def mark_recovery_call(self) -> None:
        """恢复类请求（重试/流重建/空响应恢复）实际发出后调用。"""
        self._metrics.recovery_calls += 1

    def record_model_finish_reason(self, finish_reason: str | None) -> None:
        """保留每次真实模型请求的原始结束原因，不把缺失改写成 stop。"""
        self.model_finish_reasons.append(finish_reason)
