"""执行模式策略（FR-003/004/005/011）。

需求 §4.2「建议起始策略」（可由配置覆盖，但 direct/fast_tool 的上限是硬约束）：
- direct:    max_model_calls=1, max_tool_rounds=0, 恢复预算 0, tool_choice=none
- fast_tool: max_model_calls=2, max_tool_rounds=1, 恢复预算 0
- complex:   max_model_calls=6, max_tool_rounds=4, 恢复预算 1
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from runtime.types import ExecutionMode
from shared.protocols.runner_policy import MODE_LIMITS


class ModePolicyError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class ModePolicy:
    mode: ExecutionMode
    max_model_calls: int
    max_tool_rounds: int
    max_recovery_calls: int
    allow_tools: bool
    tool_choice: str | dict | None
    # fast_tool：第二轮起禁止新工具（不下发工具 Schema 且 tool_choice=none）
    forbid_tools_after_first_round: bool
    description: str

    def clamp(self) -> "ModePolicy":
        """把配置值夹到模式允许的硬上限内（不能靠配置绕过 Fast 预算）。"""
        hard = HARD_LIMITS[self.mode]
        return replace(
            self,
            max_model_calls=max(0, min(self.max_model_calls, hard["max_model_calls"])),
            max_tool_rounds=max(0, min(self.max_tool_rounds, hard["max_tool_rounds"])),
            max_recovery_calls=max(
                0, min(self.max_recovery_calls, hard["max_recovery_calls"])
            ),
        )


HARD_LIMITS: dict[ExecutionMode, dict[str, int]] = {
    # 单一事实源：``shared.protocols.runner_policy.MODE_LIMITS``（Console 写入侧用
    # 同一份数据做校验，避免「UI 显示 5 次、运行期夹到 1 次」的不一致）。
    # direct 的「恰好一次」是硬约束；fast_tool 最多 2 次模型请求 / 1 个工具批次。
    ExecutionMode(mode): dict(limits) for mode, limits in MODE_LIMITS.items()
}


DEFAULT_POLICIES: dict[ExecutionMode, ModePolicy] = {
    ExecutionMode.DIRECT: ModePolicy(
        mode=ExecutionMode.DIRECT,
        max_model_calls=1,
        max_tool_rounds=0,
        max_recovery_calls=0,
        allow_tools=False,
        tool_choice="none",
        forbid_tools_after_first_round=True,
        description="单次模型调用、无工具",
    ),
    ExecutionMode.FAST_TOOL: ModePolicy(
        mode=ExecutionMode.FAST_TOOL,
        max_model_calls=2,
        max_tool_rounds=1,
        max_recovery_calls=0,
        allow_tools=True,
        tool_choice="auto",
        forbid_tools_after_first_round=True,
        description="最多一个工具批次 + 一次最终作答",
    ),
    ExecutionMode.COMPLEX: ModePolicy(
        mode=ExecutionMode.COMPLEX,
        max_model_calls=6,
        max_tool_rounds=4,
        max_recovery_calls=1,
        allow_tools=True,
        tool_choice="auto",
        forbid_tools_after_first_round=False,
        description="有上限的多批次工具调用",
    ),
}


def resolve_policy(
    mode: ExecutionMode | str,
    *,
    max_model_calls: int | None = None,
    max_tool_rounds: int | None = None,
    max_recovery_calls: int | None = None,
    allow_tools_override: bool | None = None,
) -> ModePolicy:
    try:
        resolved_mode = mode if isinstance(mode, ExecutionMode) else ExecutionMode(mode)
    except ValueError as exc:
        raise ModePolicyError(f"未知执行模式: {mode}") from exc

    base = DEFAULT_POLICIES[resolved_mode]
    policy = replace(
        base,
        max_model_calls=base.max_model_calls if max_model_calls is None else max_model_calls,
        max_tool_rounds=base.max_tool_rounds if max_tool_rounds is None else max_tool_rounds,
        max_recovery_calls=(
            base.max_recovery_calls if max_recovery_calls is None else max_recovery_calls
        ),
    )
    policy = policy.clamp()
    if policy.max_model_calls == 0 or policy.max_tool_rounds == 0:
        policy = replace(policy, allow_tools=False, tool_choice="none")
    if allow_tools_override is not None and not allow_tools_override:
        policy = replace(policy, allow_tools=False, tool_choice="none")
    return policy
