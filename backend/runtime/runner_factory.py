"""RunnerFactory：flash / native 切换与回退（FR-001）。

- 默认 `flash`（生产主路径，预算严格可控）；
- `native` 基于锁定 Commit 的 nanobot AgentRunner（对照与回退）；
- native 不可用（未安装 / 构造失败）时自动回退 flash，并在结果 metadata 标注
  `fallback_from` 与 `fallback_reason`，不隐藏降级事实。
"""

from __future__ import annotations

from typing import Any, Protocol

from runtime.compat.nanobot_adapter import NativeRunnerAdapter, RunnerUnavailable, nanobot_available
from runtime.flash_runner import FlashRunner
from runtime.provider import ChatProvider
from runtime.tool_selector import ToolSelector
from runtime.types import RunRequest, RunResult

VALID_ENGINES = ("flash", "native")


class Runner(Protocol):
    engine: str

    async def run(self, request: RunRequest) -> RunResult: ...


class RunnerFactoryError(ValueError):
    pass


class RunnerFactory:
    def __init__(
        self,
        *,
        provider: ChatProvider | None = None,
        tool_executor: Any = None,
        selector: ToolSelector | None = None,
        engine: str = "flash",
        native_adapter: Runner | None = None,
        native_kwargs: dict[str, Any] | None = None,
        approval_policy: Any = None,
    ) -> None:
        if engine not in VALID_ENGINES:
            raise RunnerFactoryError(f"未知 Runner: {engine}")
        self.provider = provider
        self.tool_executor = tool_executor
        self.selector = selector
        self.default_engine = engine
        self._native_adapter = native_adapter
        self._native_kwargs = native_kwargs or {}
        #: 风险级审批策略（AUD-001/003）；仅 flash 引擎使用（native 适配器自带执行器）。
        self.approval_policy = approval_policy

    # --- 可用性 ---
    def available_engines(self) -> list[str]:
        engines = ["flash"]
        if self._native_adapter is not None or nanobot_available():
            engines.append("native")
        return engines

    def _native(self) -> Runner:
        if self._native_adapter is not None:
            return self._native_adapter
        if not nanobot_available():
            raise RunnerUnavailable("nanobot 未安装，native 模式不可用")
        return NativeRunnerAdapter(provider=self.provider, **self._native_kwargs)

    def tools_supported(self, engine: str) -> bool:
        """该引擎是否带「受保护的工具面」（MAJOR-1：对比报告要能区分"没写"与"没有工具面"）。

        flash 的工具调用走 ``_prepare`` 里同一个 tool_executor（DryRun + 效果账本）；
        native 只有在注册表接入同一份 executor（``tools_protected=True``）时才算支持，
        否则它连"带工具跑"的能力都没有，不能与 flash 比工具面。
        """
        if engine == "flash":
            return True
        adapter = self._native_adapter
        probe = getattr(adapter, "tools_supported", None)
        if callable(probe):
            return bool(probe())
        return False

    def create(self, engine: str | None = None) -> Runner:
        selected = engine or self.default_engine
        if selected == "flash":
            if self.provider is None:
                raise RunnerFactoryError("flash 模式需要 provider")
            return FlashRunner(
                self.provider, tool_executor=self.tool_executor, selector=self.selector,
                approval_policy=self.approval_policy,
            )
        if selected == "native":
            return self._native()
        raise RunnerFactoryError(f"未知 Runner: {selected}")

    async def run(
        self,
        request: RunRequest,
        *,
        engine: str | None = None,
        allow_fallback: bool = True,
    ) -> RunResult:
        selected = engine or self.default_engine
        try:
            runner = self.create(selected)
        except RunnerUnavailable as exc:
            if not allow_fallback:
                raise
            fallback = self.create(self._other(selected))
            result = await fallback.run(request)
            result.metadata = {
                **result.metadata,
                "fallback_from": selected,
                "fallback_reason": str(exc),
                "fallback_to": fallback.engine,
            }
            return result

        try:
            return await runner.run(request)
        except RunnerUnavailable as exc:
            if not allow_fallback:
                raise
            fallback = self.create(self._other(selected))
            result = await fallback.run(request)
            result.metadata = {
                **result.metadata,
                "fallback_from": selected,
                "fallback_reason": str(exc),
                "fallback_to": fallback.engine,
            }
            return result

    @staticmethod
    def _other(engine: str) -> str:
        return "flash" if engine == "native" else "native"
