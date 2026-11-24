"""Runner 策略的单一事实源常量与纯校验（UI-12 / FR-002~007 / 需求 §4.2、§6.4）。

**策略不是独立配置体系**：它就是生效配置 ``body["runner"]`` 的一段，由
``console.services.config_service`` 的三级继承（global → runtime_group → runtime）
解析下发，运行期 ``runtime.service`` / ``runtime.test_executor`` 从同一份 ``runner``
段取值。因此本模块只提供三件事，供 Console 与 Runtime 共用：

1. **字段清单与取值范围**（需求 §6.4：``max_model_calls`` 1~20、
   ``max_tool_rounds`` 0~10 且 direct 必须 0、``max_visible_tools`` 0~50）；
2. **建议起始预设**（需求 §4.2：direct 1；fast_tool 2/1；complex 6/4）；
3. **各执行模式的硬上限** —— 运行期 ``ModePolicy.clamp()`` 会把配置夹到这些上限
   以内（direct 恰好一次、fast_tool 最多一个工具批次）。Console 写入侧若不拒绝
   越界值，UI 上显示的策略与实际执行值就会不一致（「假装生效」），所以校验必须
   与运行期同源。``runtime/modes.py`` 直接从这里取 ``HARD_LIMITS``。

校验函数是纯函数、返回结构化问题列表（不抛 Console 的 ``ApiError``），由调用方
决定映射成什么 HTTP 错误。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from shared.protocols.config_schema import EXECUTION_MODES

#: 面向 UI-12 的策略字段（其余 runner 字段由配置中心原有表单维护）。
RUNNER_POLICY_FIELDS: tuple[str, ...] = (
    "mode",
    "max_model_calls",
    "max_tool_rounds",
    "max_visible_tools",
    "timeout_seconds",
)

#: UI-12 策略模板名（每个 Runtime 至多一条；(name, scope_type, scope_id) 唯一约束保证）。
#: 放在 shared 里而**不是** console 服务里，是因为配置解析（``config_service``）要按
#: 「模板身份」而不是「模板名字典序」决定层序：这份常量是 Console 写入侧与解析侧的唯一
#: 事实源（M-09 审查 MAJOR-2）。
POLICY_TEMPLATE_NAME = "runner-policy"

#: 组织级模型调用上限（需求 §6.4「1~20，不能大于组织策略上限」）。
#: 当前无独立的组织策略表，需求给出的 20 即组织硬上限；集中在此便于以后接入
#: 真实组织策略时只改一处。
ORG_MAX_MODEL_CALLS = 20

#: 各字段的**需求取值范围**（含端点）。
POLICY_RANGES: dict[str, tuple[int, int]] = {
    "max_model_calls": (1, ORG_MAX_MODEL_CALLS),
    "max_tool_rounds": (0, 10),
    "max_visible_tools": (0, 50),
    "timeout_seconds": (1, 600),
}

#: 执行模式硬上限（与 ``runtime.modes.HARD_LIMITS`` 同源）。
MODE_LIMITS: dict[str, dict[str, int]] = {
    # direct 的「恰好一次」是硬约束（FR-004）
    "direct": {"max_model_calls": 1, "max_tool_rounds": 0, "max_recovery_calls": 0},
    # fast_tool 不允许超过 2 次模型请求 / 1 个工具批次（FR-003/005）
    "fast_tool": {"max_model_calls": 2, "max_tool_rounds": 1, "max_recovery_calls": 1},
    "complex": {"max_model_calls": 16, "max_tool_rounds": 8, "max_recovery_calls": 4},
}

#: 需求 §4.2「建议起始策略」。只列需求明文给出的字段：应用到表单时**按字段覆盖**
#: 当前策略，未列出的字段（``max_visible_tools`` / ``timeout_seconds``）保持用户当前值。
POLICY_PRESETS: tuple[dict[str, Any], ...] = (
    {
        "name": "direct",
        "label": "直接回答（无工具）",
        "description": "单次模型调用、无工具；适合确定性问答与分类。",
        "policy": {"mode": "direct", "max_model_calls": 1, "max_tool_rounds": 0},
    },
    {
        "name": "fast_tool",
        "label": "快速工具（单批次）",
        "description": "最多一个工具批次 + 一次最终作答；默认生产模式。",
        "policy": {
            "mode": "fast_tool",
            "max_model_calls": 2,
            "max_tool_rounds": 1,
            "max_recovery_calls": 0,
        },
    },
    {
        "name": "complex",
        "label": "复杂任务（多批次）",
        "description": "有上限的多批次工具调用；需授权后按任务选择。",
        "policy": {"mode": "complex", "max_model_calls": 6, "max_tool_rounds": 4},
    },
)


#: 切换 ``mode`` 时补齐「未提交」预算字段所用的建议值（需求 §4.2 预设）。
#: 只覆盖与模式强相关的两个预算：别的模式的预算对新模式没有意义，且常常直接越界
#: （例如 fast_tool 的 2/1 换到 direct 就必须是 1/0）。
MODE_BUDGET_DEFAULTS: dict[str, dict[str, int]] = {
    preset["policy"]["mode"]: {
        field: preset["policy"][field]
        for field in ("max_model_calls", "max_tool_rounds")
        if field in preset["policy"]
    }
    for preset in POLICY_PRESETS
}


def apply_mode_defaults(
    values: dict[str, Any], current: dict[str, Any]
) -> dict[str, Any]:
    """提交了 ``mode`` 且与当前模式不同 → 未提交的预算字段取该模式建议值。

    显式提交的值一律尊重（越界照样拒绝）：这条规则只补**没提交**的字段，且补齐结果
    会原样出现在响应里，UI 不会看到「以为没改、其实被改了」的静默行为。
    """
    mode = values.get("mode")
    if mode is None or mode == current.get("mode"):
        return dict(values)
    merged = dict(values)
    for field, value in MODE_BUDGET_DEFAULTS.get(mode, {}).items():
        merged.setdefault(field, value)
    return merged


@dataclass(frozen=True, slots=True)
class PolicyIssue:
    """一条策略校验问题：字段 + 稳定错误码 + 人话说明。"""

    field: str
    code: str
    message: str

    def as_dict(self) -> dict[str, str]:
        return {"field": self.field, "code": self.code, "message": self.message}


def mode_ceiling(mode: str) -> dict[str, int]:
    """该执行模式的硬上限；未知模式返回空字典（由调用方先校验 mode）。"""
    return dict(MODE_LIMITS.get(mode, {}))


def limits_document() -> dict[str, Any]:
    """UI 表单用的范围说明（GET /runner-policy 的 ``limits`` 段）。"""
    document: dict[str, Any] = {
        "modes": list(EXECUTION_MODES),
        "org_max_model_calls": ORG_MAX_MODEL_CALLS,
        "mode_limits": {mode: dict(limits) for mode, limits in MODE_LIMITS.items()},
    }
    for field, (minimum, maximum) in POLICY_RANGES.items():
        document[field] = {"min": minimum, "max": maximum}
    return document


def _as_int(value: Any) -> int | None:
    """严格整型（拒绝 bool / 浮点 / 字符串）。"""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def validate_policy_values(
    values: dict[str, Any], *, org_max_model_calls: int = ORG_MAX_MODEL_CALLS
) -> list[PolicyIssue]:
    """校验一份**完整**策略（调用方负责先把继承来的字段补全）。

    返回空列表表示通过。校验顺序固定（字段顺序 → 模式语义），保证同一输入总是
    产出同一组错误，便于前端逐字段展示。
    """
    issues: list[PolicyIssue] = []
    mode = values.get("mode")
    if mode not in EXECUTION_MODES:
        issues.append(
            PolicyIssue(
                "mode",
                "INVALID_MODE",
                f"mode 必须是 {list(EXECUTION_MODES)} 之一，当前 {mode!r}",
            )
        )
        mode = None

    for field in ("max_model_calls", "max_tool_rounds", "max_visible_tools", "timeout_seconds"):
        if field not in values:
            continue
        number = _as_int(values[field])
        if number is None:
            issues.append(PolicyIssue(field, "INVALID_TYPE", f"{field} 必须是整数"))
            continue
        minimum, maximum = POLICY_RANGES[field]
        if field == "max_model_calls":
            maximum = min(maximum, org_max_model_calls)
        if number < minimum or number > maximum:
            code = (
                "ORG_LIMIT_EXCEEDED"
                if field == "max_model_calls" and number > maximum
                else "OUT_OF_RANGE"
            )
            issues.append(
                PolicyIssue(field, code, f"{field} 必须在 {minimum}~{maximum} 之间，当前 {number}")
            )
            continue
        if mode is not None:
            ceiling = MODE_LIMITS[mode]
            if field in ("max_model_calls", "max_tool_rounds") and number > ceiling[field]:
                issues.append(
                    PolicyIssue(
                        field,
                        "MODE_CEILING_EXCEEDED",
                        f"{mode} 模式下 {field} 的硬上限是 {ceiling[field]}，当前 {number}；"
                        "超出部分运行期会被夹到上限，下发会与实际执行不一致",
                    )
                )

    if mode == "direct":
        rounds = _as_int(values.get("max_tool_rounds"))
        if rounds is not None and rounds != 0:
            issues.append(
                PolicyIssue(
                    "max_tool_rounds",
                    "DIRECT_REQUIRES_ZERO_TOOL_ROUNDS",
                    "direct 模式不允许工具批次，max_tool_rounds 必须为 0（需求 §6.4）",
                )
            )
    return issues


#: 未配置 ``max_visible_tools`` 时的默认可见工具上限（与
#: ``default_runtime_config()["runner"]["max_visible_tools"]`` 及
#: ``runtime.tool_selector.ToolSelector.max_tools`` 的历史默认值一致）。
DEFAULT_MAX_VISIBLE_TOOLS = 16


def visible_tools_limit(runner_conf: dict[str, Any] | None) -> int:
    """从配置的 ``runner`` 段解析可见工具上限。

    运行期直接用它构造 ``ToolSelector(max_tools=...)``：配置里有就照办（含 0 = 不
    暴露任何工具），没有/非法才回落到 :data:`DEFAULT_MAX_VISIBLE_TOOLS`。
    """
    value = (runner_conf or {}).get("max_visible_tools")
    if value is None:
        return DEFAULT_MAX_VISIBLE_TOOLS
    try:
        number = int(value)
    except (TypeError, ValueError):
        return DEFAULT_MAX_VISIBLE_TOOLS
    if isinstance(value, bool):
        return DEFAULT_MAX_VISIBLE_TOOLS
    return max(0, min(number, POLICY_RANGES["max_visible_tools"][1]))

