"""同一任务的 flash / native 对比执行（FR-013）。

需求：「支持 Dry Run（只读工具/模拟工具）与 Native 对比执行」，判据是「同任务可
比较实际调用数、延迟、成功率」。本模块把同一个 ``RunRequest`` 依次喂给不同引擎，
把**实际计数**（来自各引擎自己的 trace/observer，不是估算）与**实际耗时**拉平成
可比结构，并显式给出差异与降级原因。

口径与纪律：

- ``allow_fallback=False``：对比不能拿「native 不可用 → fallback 到 flash」的结果
  冒充 native 成绩。native 不可用就是 ``available=false`` + 原因，如实降级；
- 每个引擎跑之前不共享账本状态：Dry Run（写工具 mock）之外的真实写会被效果账本
  按 call id 记账，同任务真跑两次仍可能各写一次 —— 因此对比默认在 Dry Run 下进行，
  由调用方显式关闭时才允许真实写（见 :class:`runtime.service.CompareRequest`）；
- 结果差异用 ``final_content`` 的 sha256 前 12 位 + 长度表示，避免把整段模型输出
  灌进对比报告（也避免把可能含业务数据的内容外泄到日志）。
"""

from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass, field
from typing import Any

from runtime.compat.nanobot_adapter import RunnerUnavailable
from runtime.types import RunRequest, RunResult

COMPARISON_ENGINES: tuple[str, ...] = ("flash", "native")
BASELINE_ENGINE = "flash"


class ComparisonError(ValueError):
    """对比参数非法（例如引擎名不在可对比集合内）。"""


def normalize_engines(engines: list[str] | tuple[str, ...] | None) -> list[str]:
    """归一对比引擎列表：去重、保序、只接受 flash/native。"""
    if not engines:
        return list(COMPARISON_ENGINES)
    normalized: list[str] = []
    for item in engines:
        name = str(item or "").strip().lower()
        if not name:
            continue
        if name not in COMPARISON_ENGINES:
            raise ComparisonError(f"不可对比的 Runner: {name}（可选 {list(COMPARISON_ENGINES)}）")
        if name not in normalized:
            normalized.append(name)
    if not normalized:
        raise ComparisonError("对比引擎列表为空")
    return normalized


def _digest(text: str | None) -> dict[str, Any]:
    value = text or ""
    return {
        "chars": len(value),
        "sha256_12": hashlib.sha256(value.encode("utf-8")).hexdigest()[:12] if value else None,
    }


@dataclass(slots=True)
class EngineOutcome:
    """单个引擎的一次执行结果（不可用时只有 ``degraded_reason``）。"""

    engine: str
    available: bool = True
    elapsed_ms: int = 0
    state: str | None = None
    stop_reason: str | None = None
    model_calls: int | None = None
    tool_rounds: int | None = None
    tool_exec_ms: int | None = None
    ttft_ms: int | None = None
    tools_used: list[str] = field(default_factory=list)
    #: MAJOR-1：该引擎的工具面是否受保护（同一 DryRun/账本）。None = 未探测。
    #: False 表示"根本没有工具面"，对比时不能把"没写"读成"安全"。
    tools_supported: bool | None = None
    final_content: dict[str, Any] = field(default_factory=dict)
    approval_required: bool = False
    error: str | None = None
    degraded_reason: str | None = None
    result: RunResult | None = field(default=None, repr=False)

    @property
    def succeeded(self) -> bool:
        return self.result is not None and self.result.succeeded

    def as_dict(self) -> dict[str, Any]:
        return {
            "engine": self.engine,
            "available": self.available,
            "succeeded": self.succeeded,
            "state": self.state,
            "stop_reason": self.stop_reason,
            "model_calls": self.model_calls,
            "tool_rounds": self.tool_rounds,
            "tool_exec_ms": self.tool_exec_ms,
            "ttft_ms": self.ttft_ms,
            "elapsed_ms": self.elapsed_ms,
            "tools_used": list(self.tools_used),
            "tools_supported": self.tools_supported,
            "final_content": dict(self.final_content),
            "approval_required": self.approval_required,
            "error": self.error,
            "degraded_reason": self.degraded_reason,
        }


@dataclass(slots=True)
class Comparison:
    """一次对比执行的全部结果；``summary`` 是给 API/测试记录用的可序列化视图。"""

    requested: list[str]
    outcomes: dict[str, EngineOutcome]
    dry_run: bool = False
    task: dict[str, Any] = field(default_factory=dict)
    #: MAJOR-3：非 dry_run 的对比会产生真实写。``real_write_confirmed`` 表示这次
    #: 执行持有二次确认闸（三段式凭据）的放行结论，回执据此自证"双写是被人确认的"。
    real_write_confirmed: bool = False

    @property
    def baseline(self) -> EngineOutcome | None:
        return self.outcomes.get(BASELINE_ENGINE)

    def primary_result(self) -> RunResult | None:
        """主结果：优先 flash，其次任意可用引擎（供调用方继续走原有回执链路）。"""
        ordered = [BASELINE_ENGINE, *self.requested]
        for name in ordered:
            outcome = self.outcomes.get(name)
            if outcome is not None and outcome.result is not None:
                return outcome.result
        return None

    def differences(self) -> dict[str, Any]:
        base = self.baseline
        if base is None or base.result is None:
            return {}
        diffs: dict[str, Any] = {}
        for name, outcome in self.outcomes.items():
            if name == BASELINE_ENGINE:
                continue
            entry: dict[str, Any] = {"baseline": BASELINE_ENGINE}
            if outcome.result is None:
                entry.update({"comparable": False, "degraded_reason": outcome.degraded_reason})
                diffs[name] = entry
                continue
            entry.update(
                {
                    "comparable": True,
                    "model_calls_delta": (outcome.model_calls or 0) - (base.model_calls or 0),
                    "tool_rounds_delta": (outcome.tool_rounds or 0) - (base.tool_rounds or 0),
                    "elapsed_ms_delta": outcome.elapsed_ms - base.elapsed_ms,
                    "same_final_content": (
                        outcome.final_content.get("sha256_12") == base.final_content.get("sha256_12")
                    ),
                    "same_tools_used": sorted(outcome.tools_used) == sorted(base.tools_used),
                    "success_both": outcome.succeeded and base.succeeded,
                }
            )
            diffs[name] = entry
        return diffs

    def summary(self) -> dict[str, Any]:
        degraded = [
            {"engine": name, "reason": outcome.degraded_reason}
            for name, outcome in self.outcomes.items()
            if not outcome.available or outcome.result is None
        ]
        return {
            "dry_run": self.dry_run,
            "engines_requested": list(self.requested),
            "task": dict(self.task),
            "runs": [outcome.as_dict() for outcome in self.outcomes.values()],
            "differences": self.differences(),
            "degraded": degraded,
            # MAJOR-3：非 Dry Run 的多引擎对比会让同一业务写被执行多次，
            # 回执必须显式标注风险，并说明是否已过二次确认闸。
            "duplicate_risk": bool(not self.dry_run and len(self.requested) > 1),
            "real_write_confirmed": bool(self.real_write_confirmed),
            "note": (
                "对比口径：model_calls/tool_rounds 取各引擎实际计数；elapsed_ms 为整次 run 墙钟耗时；"
                "差异以 flash 为基线。native 不可用时如实降级，不回填 flash 成绩。"
            ),
        }


async def compare_engines(
    factory: Any,
    request: RunRequest,
    *,
    engines: list[str] | tuple[str, ...] | None = None,
    dry_run: bool = False,
    real_write_confirmed: bool = False,
) -> Comparison:
    """把同一个 ``RunRequest`` 依次跑过各引擎，返回可比结果。

    ``factory`` 需提供 ``run(request, engine=..., allow_fallback=...)``（见
    :class:`runtime.runner_factory.RunnerFactory`）；测试可注入任意等价替身。
    ``tools_supported(engine)`` 可选：给出"该引擎带的是不是受保护的工具面"
    （MAJOR-1：没有工具面的引擎不能说成"安全地没写"）。
    """
    requested = normalize_engines(engines)
    probe = getattr(factory, "tools_supported", None)
    outcomes: dict[str, EngineOutcome] = {}

    def _tools_supported(engine: str) -> bool | None:
        if not callable(probe):
            return None
        try:
            return bool(probe(engine))
        except Exception:  # noqa: BLE001 - 探测失败不能影响对比本身
            return None

    for engine in requested:
        started = time.monotonic()
        try:
            result = await factory.run(request, engine=engine, allow_fallback=False)
        except RunnerUnavailable as exc:
            outcomes[engine] = EngineOutcome(
                engine=engine,
                available=False,
                elapsed_ms=int((time.monotonic() - started) * 1000),
                tools_supported=_tools_supported(engine),
                degraded_reason=str(exc),
            )
            continue
        except Exception as exc:  # noqa: BLE001 - 对比必须记录失败而不是中断整次对比
            detail = f"{type(exc).__name__}: {exc}"
            outcomes[engine] = EngineOutcome(
                engine=engine,
                available=True,
                elapsed_ms=int((time.monotonic() - started) * 1000),
                tools_supported=_tools_supported(engine),
                error=detail,
                # 降级原因必须带**具体失败信息**：只说"执行异常"等于没说明
                degraded_reason=f"{engine} 执行异常：{detail}",
            )
            continue
        outcomes[engine] = EngineOutcome(
            engine=engine,
            available=True,
            elapsed_ms=int((time.monotonic() - started) * 1000),
            state=result.state.value,
            stop_reason=result.stop_reason.value,
            model_calls=result.trace.model_calls,
            tool_rounds=result.trace.tool_rounds,
            tool_exec_ms=result.trace.tool_exec_ms,
            ttft_ms=result.trace.ttft_ms,
            tools_used=list(result.tools_used),
            tools_supported=_tools_supported(engine),
            final_content=_digest(result.final_content),
            approval_required=result.approval_required,
            error=result.error,
            result=result,
        )
    task = {
        "mode": request.mode.value,
        "tool_specs": len(request.tool_specs),
        "messages": len(request.messages),
        "prompt_sha256_12": _digest(
            str((request.messages[-1] or {}).get("content") or "") if request.messages else ""
        )["sha256_12"],
        "session_key": request.session_key,
    }
    return Comparison(
        requested=requested,
        outcomes=outcomes,
        dry_run=dry_run,
        task=task,
        real_write_confirmed=real_write_confirmed,
    )


__all__ = [
    "BASELINE_ENGINE",
    "COMPARISON_ENGINES",
    "Comparison",
    "ComparisonError",
    "EngineOutcome",
    "compare_engines",
    "normalize_engines",
]
