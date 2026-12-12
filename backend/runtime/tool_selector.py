"""ToolSelector：按任务/授权筛选 MCP 工具（FR-010）。

安全要求：**未授权工具不得进入模型 Schema**（不是模型调用后再拒绝），
同时执行端再做一次校验，防止模型幻觉捏造未下发的工具名。
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field

from runtime.types import ToolSpec


@dataclass(slots=True)
class SelectionResult:
    specs: list[ToolSpec]
    excluded: dict[str, str] = field(default_factory=dict)

    @property
    def names(self) -> list[str]:
        return [spec.name for spec in self.specs]


class ToolSelector:
    def __init__(
        self,
        *,
        authorized: Iterable[str] | None = None,
        task_allowed: Iterable[str] | None = None,
        denied: Iterable[str] = (),
        max_tools: int = 16,
        read_only_only: bool = False,
    ) -> None:
        """authorized=None 表示「该主体无工具级限制」（仍受 denied/task_allowed 约束）。"""
        self.authorized = None if authorized is None else frozenset(authorized)
        self.task_allowed = None if task_allowed is None else frozenset(task_allowed)
        self.denied = frozenset(denied)
        self.max_tools = max(0, max_tools)
        self.read_only_only = read_only_only
        # select() 时记录每个工具的风险属性，供执行端 guard() 使用
        self._read_only_index: dict[str, bool] = {}

    def is_allowed(self, name: str) -> bool:
        if name in self.denied:
            return False
        if self.authorized is not None and name not in self.authorized:
            return False
        if self.task_allowed is not None and name not in self.task_allowed:
            return False
        if self.read_only_only and self._read_only_index.get(name) is not True:
            return False
        return True

    def select(self, specs: Iterable[ToolSpec]) -> list[ToolSpec]:
        return self.explain(specs).specs

    def explain(self, specs: Iterable[ToolSpec]) -> SelectionResult:
        selected: list[ToolSpec] = []
        excluded: dict[str, str] = {}
        seen: set[str] = set()
        for spec in specs:
            self._read_only_index[spec.name] = spec.read_only
            if spec.name in seen:
                excluded[spec.name] = "duplicate"
                continue
            seen.add(spec.name)
            if spec.name in self.denied:
                excluded[spec.name] = "denied"
                continue
            if self.authorized is not None and spec.name not in self.authorized:
                excluded[spec.name] = "not_authorized"
                continue
            if self.task_allowed is not None and spec.name not in self.task_allowed:
                excluded[spec.name] = "not_in_task_scope"
                continue
            if self.read_only_only and not spec.read_only:
                excluded[spec.name] = "write_tool_blocked"
                continue
            selected.append(spec)

        selected.sort(key=lambda item: item.name)
        if len(selected) > self.max_tools:
            for spec in selected[self.max_tools:]:
                excluded[spec.name] = "over_max_tools"
            selected = selected[: self.max_tools]
        return SelectionResult(specs=selected, excluded=excluded)

    def guard(self, name: str) -> None:
        """执行前校验；未授权直接拒绝（不依赖模型是否遵守 Schema）。"""
        if not self.is_allowed(name):
            raise PermissionError(f"工具未授权: {name}")
