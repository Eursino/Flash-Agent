"""工具风险级审批（审计 AUD-001/002/003 + 需求 §2.4「工具分级」）。

**为什么需要本模块**：旧实现的写审批闸门是**文本关键词启发式**
（``runtime.channels.wecom.is_write_task`` 匹配「创建/修改/删除/write…」），
于是「帮我把合同模板 B 同步到知识库」这种措辞**直接执行、不产生审批**（AUD-003），
而真正的写动作（MCP 工具的副作用）反而没有任何闸门（AUD-001 批准后无工具调用）。
本模块把「是否需要审批」改成工具**元数据驱动**：

1. MCP ``tools/list`` 的 ``_meta.risk_level``（mock-mcp 已返回）经
   :func:`normalize_risk_level` 归一为三档：
   - ``read_only``：只读，直通执行，不产生审批；
   - ``business_write``：业务写，**执行前**必须人工审批；
   - ``privileged``：高危（删除/授权/资金…），同样必须人工审批，且不因审批关闭而直通。
   缺失/未知取值一律按 ``business_write`` 处理（fail-closed，绝不因为 MCP 少写一个
   字段就变成免审批）。
2. :class:`ToolApprovalPolicy` 决定「本次执行里某个工具是否必须挂起待审批」：
   ``write_authorized=True`` 表示**这一次执行**已经拿到写授权（人已批准整单，或通道显式关闭了
   审批开关），此时不再重复挂起 ``business_write``。**例外（t_a7e0a397 / BLOCKER-1）**：

   - ``privileged``（如内置 ``local_exec``）**每次工具调用都必须人工审批** ——
     既不因「通道关闭审批」直通，也不因「本任务已批准过一次」直通。放行的唯一条件是该
     ``call_id`` 本身出现在 ``approved_call_ids`` 里（即「人真正看过并批准的那一次调用」）；
   - DryRun（``dry_run``，写被 mock）同样例外：没有真实副作用可审批。

   旧实现用 ``approved_calls: bool`` 表达「人已批准」，那是**整个 run 的全局开关**：
   一次批准之后，模型在同一次执行的后续轮次里继续发出的新 ``local_exec`` 调用
   （新的 ``call_id``）既不进审批队列也不留回执 —— 实测「1 次批准 → 命令真实执行 3 次」
   （审查报告 BLOCKER-1，P2）。现在收敛为 call_id 集合，审批粒度 = 每次工具调用。

3. :func:`pending_tool_payload` 把待审批的工具调用固化成可持久化/可回执的结构，
   批准后由 Runner 按**原始 call_id 与参数**重放（结果才能回到同一段对话里）。

关键词启发式仍保留，但只作为**无工具场景兜底**（见
``runtime/service.py::_channel_runner`` 与 ``runtime/channels/wecom.py`` 的文档）。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

RISK_READ_ONLY = "read_only"
RISK_BUSINESS_WRITE = "business_write"
RISK_PRIVILEGED = "privileged"

RISK_LEVELS: tuple[str, ...] = (RISK_READ_ONLY, RISK_BUSINESS_WRITE, RISK_PRIVILEGED)

#: 需要人工审批的风险级（需求 §2.4：只读直通，业务写/高危必须人类确认）。
APPROVAL_REQUIRED_RISKS: tuple[str, ...] = (RISK_BUSINESS_WRITE, RISK_PRIVILEGED)

#: 风险级高低序（审批项回执里展示「最高风险级」用）。
RISK_ORDER: dict[str, int] = {RISK_READ_ONLY: 0, RISK_BUSINESS_WRITE: 1, RISK_PRIVILEGED: 2}


def normalize_risk_level(value: Any, *, read_only: bool | None = None) -> str:
    """把 MCP 返回的风险级归一成三档。

    - 显式 ``read_only``/``business_write``/``privileged`` → 原样（大小写/空白容错）；
    - 缺失或未知取值 → 按 ``read_only`` 布尔兜底：只读=true → ``read_only``，
      否则 ``business_write``（**fail-closed**：写工具不会因为缺字段而免审批）。
    """
    text = str(value or "").strip().lower()
    if text in RISK_LEVELS:
        return text
    if read_only is True:
        return RISK_READ_ONLY
    return RISK_BUSINESS_WRITE


def tool_risk_level(spec: Any) -> str:
    """从 ``ToolSpec``（或任何带 ``risk_level``/``read_only`` 的对象）取风险级。

    Mapping（例如 Runner 里没有 spec 时的兜底 ``{"read_only": False}``）同样支持；
    缺失字段一律 fail-closed 到 ``business_write``。
    """
    if isinstance(spec, Mapping):
        return normalize_risk_level(
            spec.get("risk_level"), read_only=spec.get("read_only")
        )
    level = getattr(spec, "risk_level", None)
    read_only = getattr(spec, "read_only", None)
    return normalize_risk_level(level, read_only=read_only if read_only is not None else False)


def risk_requires_approval(risk_level: str) -> bool:
    return normalize_risk_level(risk_level) in APPROVAL_REQUIRED_RISKS


def highest_risk(levels: Iterable[str]) -> str:
    """取一组风险级里最高的那个（空集合 → ``read_only``）。"""
    best = RISK_READ_ONLY
    for level in levels:
        candidate = normalize_risk_level(level)
        if RISK_ORDER.get(candidate, 0) > RISK_ORDER.get(best, 0):
            best = candidate
    return best


class ToolApprovalPolicy:
    """风险级驱动审批策略（替换关键词启发式，AUD-003）。

    ``write_authorized`` 是**本次执行**的写授权（不是一个全局开关）：

    - 通道收到「需审批」结果后挂起，人批准后再以 ``write_authorized=True`` 重放；
    - 通道配置显式关闭审批（``write_approval_required=false``）时直通；
    - 其余情况（``/v1/execute`` 直连、通道未批准）一律挂起。
    """

    def __init__(
        self,
        *,
        write_authorized: bool = False,
        require_for: Iterable[str] = APPROVAL_REQUIRED_RISKS,
        approved_call_ids: Iterable[str] = (),
        dry_run: bool = False,
        privileged_always: bool = True,
    ) -> None:
        self.write_authorized = bool(write_authorized)
        self.require_for = frozenset(normalize_risk_level(item) for item in require_for)
        # BLOCKER-1：``privileged``（如 local_exec）**每次调用都要人批准**。
        # 放行条件精确到 call_id —— 人批准的是「这一次工具调用」，不是整个 run。
        # 于是同一次执行的后续轮次里模型新发出的 privileged 调用（新 call_id）会重新挂起
        # 待审批；通道关闭 ``write_approval_required`` 也不能让它直通。
        self.approved_call_ids = frozenset(
            str(item) for item in approved_call_ids if str(item or "").strip()
        )
        self.dry_run = bool(dry_run)
        self.privileged_always = bool(privileged_always)

    def required_risk(self, spec: Any, *, call_id: str | None = None) -> str | None:
        """该工具调用是否必须在执行前挂起？返回需要审批的风险级，或 ``None``（直通）。

        ``call_id`` 是本次工具调用的 id：``privileged`` 只有在这个 id 出现在
        ``approved_call_ids`` 里时（人已批准过**这一次**调用）才直通。
        """
        level = tool_risk_level(spec)
        if level not in self.require_for:
            return None
        if level == RISK_PRIVILEGED and self.privileged_always:
            if self.dry_run:
                return None
            if call_id and str(call_id) in self.approved_call_ids:
                return None
            return level
        if self.write_authorized:
            return None
        return level

    def describe(self) -> dict[str, Any]:
        return {
            "write_authorized": self.write_authorized,
            "require_for": sorted(self.require_for),
            "privileged_always": self.privileged_always,
            "approved_call_ids": sorted(self.approved_call_ids),
            "dry_run": self.dry_run,
        }


def pending_tool_payload(
    call: Any, risk_level: str, *, spec: Any | None = None
) -> dict[str, Any]:
    """把一次待审批的工具调用固化成可持久化结构（批准后按原样重放）。

    ``id`` 必须保留：Runner 重放时用它把工具结果回填到同一段对话的
    ``tool_call_id`` 上，模型才能把「批准后真实写入的结果」当成工具输出继续作答
    （AUD-001 闭环的关键）。
    """
    name = getattr(call, "name", None) or (call.get("name") if isinstance(call, dict) else "") or ""
    call_id = getattr(call, "id", None) or (call.get("id") if isinstance(call, dict) else "") or ""
    arguments = getattr(call, "arguments", None)
    if arguments is None and isinstance(call, dict):
        arguments = call.get("arguments")
    payload: dict[str, Any] = {
        "id": str(call_id or ""),
        "name": str(name),
        "arguments": dict(arguments or {}),
        "risk_level": normalize_risk_level(risk_level),
    }
    if spec is not None:
        payload["description"] = str(getattr(spec, "description", "") or "")[:500]
    return payload


def describe_risk(level: str) -> str:
    """风险级的中文说明（回执文案用，用户能看懂为什么要审批）。"""
    return {
        RISK_READ_ONLY: "只读",
        RISK_BUSINESS_WRITE: "业务写（会改变业务数据）",
        RISK_PRIVILEGED: "高危（需人工确认）",
    }.get(normalize_risk_level(level), "业务写（会改变业务数据）")


__all__ = [
    "APPROVAL_REQUIRED_RISKS",
    "RISK_BUSINESS_WRITE",
    "RISK_LEVELS",
    "RISK_ORDER",
    "RISK_PRIVILEGED",
    "RISK_READ_ONLY",
    "ToolApprovalPolicy",
    "describe_risk",
    "highest_risk",
    "normalize_risk_level",
    "pending_tool_payload",
    "risk_requires_approval",
    "tool_risk_level",
]
