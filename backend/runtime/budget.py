"""StrictModelBudget — 统一的 Provider 请求边界计数（FR-002 / FR-003 / FR-007）。

语义（与需求 §10.1 一致）：
- `model_calls`：真实发送到 Provider 的请求数，包含重试、流重建与恢复请求；
- `tool_rounds`：Runner 触发的工具执行批次数；
- `recovery_calls`：恢复类请求的**独立**子预算，`fast_tool`/`direct` 默认 0；
  一次恢复请求同时消耗 `model_calls` 与 `recovery_calls`（前者是硬上限，后者是恢复类别上限）。

计数必须发生在请求发出之前（reserve），失败也要 commit —— 因为请求确实已经发出。
`release()` 只允许在「请求根本没有发出」时使用（例如本地参数校验失败）。
"""

from __future__ import annotations

from dataclasses import dataclass

from runtime.types import BudgetKind, BudgetSnapshot


class BudgetExhausted(RuntimeError):
    def __init__(self, kind: BudgetKind, used: int, limit: int) -> None:
        super().__init__(f"{kind.value} 预算耗尽: {used}/{limit}")
        self.kind = kind
        self.used = used
        self.limit = limit


@dataclass(slots=True)
class Reservation:
    """一次模型请求的预占。"""

    kind: BudgetKind
    is_recovery: bool
    committed: bool = False
    released: bool = False


class StrictModelBudget:
    def __init__(
        self,
        *,
        max_model_calls: int,
        max_tool_rounds: int,
        max_recovery_calls: int,
    ) -> None:
        if max_model_calls < 1:
            raise ValueError("max_model_calls 必须 >= 1")
        if max_tool_rounds < 0 or max_recovery_calls < 0:
            raise ValueError("预算上限不能为负数")
        self.max_model_calls = max_model_calls
        self.max_tool_rounds = max_tool_rounds
        self.max_recovery_calls = max_recovery_calls
        self._model_calls = 0
        self._tool_rounds = 0
        self._recovery_calls = 0
        # 用于与 Provider 侧观测值对账（防止隐式越界）
        self._physical_requests = 0

    # --- 查询 ---
    @property
    def model_calls_used(self) -> int:
        return self._model_calls

    @property
    def tool_rounds_used(self) -> int:
        return self._tool_rounds

    @property
    def recovery_calls_used(self) -> int:
        return self._recovery_calls

    @property
    def physical_requests_observed(self) -> int:
        return self._physical_requests

    def can_call_model(self, *, recovery: bool = False) -> bool:
        if self._model_calls >= self.max_model_calls:
            return False
        if recovery and self._recovery_calls >= self.max_recovery_calls:
            return False
        return True

    def can_start_tool_round(self) -> bool:
        return self._tool_rounds < self.max_tool_rounds

    def snapshot(self) -> BudgetSnapshot:
        return BudgetSnapshot(
            model_calls_used=self._model_calls,
            model_calls_limit=self.max_model_calls,
            tool_rounds_used=self._tool_rounds,
            tool_rounds_limit=self.max_tool_rounds,
            recovery_calls_used=self._recovery_calls,
            recovery_calls_limit=self.max_recovery_calls,
        )

    # --- 预占 / 结算 ---
    def reserve_model_call(self, *, recovery: bool = False) -> Reservation:
        if self._model_calls >= self.max_model_calls:
            raise BudgetExhausted(
                BudgetKind.MODEL_CALLS, self._model_calls, self.max_model_calls
            )
        if recovery and self._recovery_calls >= self.max_recovery_calls:
            raise BudgetExhausted(
                BudgetKind.RECOVERY_CALLS, self._recovery_calls, self.max_recovery_calls
            )
        self._model_calls += 1
        if recovery:
            self._recovery_calls += 1
        return Reservation(kind=BudgetKind.MODEL_CALLS, is_recovery=recovery)

    def commit(self, reservation: Reservation) -> None:
        """请求已真实发出（无论成败）。"""
        if reservation.released:
            raise RuntimeError("已释放的预占不能 commit")
        reservation.committed = True

    def release(self, reservation: Reservation) -> None:
        """请求没有发出时归还预算（例如连接前参数校验失败）。"""
        if reservation.committed:
            raise RuntimeError("已 commit 的预占不能释放")
        if reservation.released:
            return
        reservation.released = True
        self._model_calls = max(0, self._model_calls - 1)
        if reservation.is_recovery:
            self._recovery_calls = max(0, self._recovery_calls - 1)

    def start_tool_round(self) -> None:
        if not self.can_start_tool_round():
            raise BudgetExhausted(
                BudgetKind.TOOL_ROUNDS, self._tool_rounds, self.max_tool_rounds
            )
        self._tool_rounds += 1

    # --- 对账 ---
    def record_physical_request(self) -> None:
        """由 Provider 适配器在每次真实 HTTP 请求前调用。"""
        self._physical_requests += 1

    def assert_physical_consistency(self) -> None:
        """真实请求数不得超过已预占的 model_calls（隐式越界检测）。"""
        if self._physical_requests > self._model_calls:
            raise RuntimeError(
                f"Provider 物理请求 {self._physical_requests} 超过预算计数 {self._model_calls}"
            )
