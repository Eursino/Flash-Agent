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
   字段就变成免审批）。**工具定义整体缺失**（``spec is None``，例如 Schema 被上下文
   预算裁掉）一律按 ``privileged`` 处理（MAJOR-N2）。

   **风险级来源 = 服务端权威注册表，不是模型可见的工具 Schema**（MAJOR-N2）：上下文
   预算只决定「模型能看见哪些工具」，审批门控用 :func:`authoritative_risk_level` 解析的
   权威表（内置工具表 + MCP 存储 ``risk_level``），spec 被裁掉不会把 privileged 工具
   降级成免审批；未知工具 ``fail-closed`` 到 ``privileged``。
2. :class:`ToolApprovalPolicy` 决定「本次执行里某个工具是否必须挂起待审批」：
   ``write_authorized=True`` 表示**这一次执行**已经拿到写授权（人已批准整单，或通道显式关闭了
   审批开关），此时不再重复挂起 ``business_write``。**例外（t_a7e0a397 / BLOCKER-1）**：

   - ``privileged``（如内置 ``local_exec``）**每次工具调用都必须人工审批** ——
     既不因「通道关闭审批」直通，也不因「本任务已批准过一次」直通。放行的唯一条件是该
     调用 **在内容上与** ``approved_calls`` 里记录的凭据一致（``call_id`` + 工具名 +
     规范化参数指纹），即「人真正看过并批准的那一次调用」；
   - DryRun（``dry_run``，写被 mock）同样例外：没有真实副作用可审批。

   旧实现用一个**布尔** ``approved_calls`` 表达「人已批准」（该名字如今改指「id → 内容指纹」
   的凭据表），那是**整个 run 的全局开关**：
   一次批准之后，模型在同一次执行的后续轮次里继续发出的新 ``local_exec`` 调用
   （新的 ``call_id``）既不进审批队列也不留回执 —— 实测「1 次批准 → 命令真实执行 3 次」
   （审查报告 BLOCKER-1，P2）。现在收敛为 call_id 集合，审批粒度 = 每次工具调用。

3. :func:`pending_tool_payload` 把待审批的工具调用固化成可持久化/可回执的结构，
   批准后由 Runner 按**原始 call_id 与参数**重放（结果才能回到同一段对话里）。

**审批凭据绑定「那一次调用的内容」，而不是模型可控制的 ``call_id`` 字符串**（R2 MAJOR-N1）：

- 凭据 = ``call_id → approval_digest(工具名, 规范化参数)``（:func:`approval_digest`）。
  ``required_risk`` 只有 ``call_id`` 命中**且本次调用的内容指纹与之相同**时才放行；
  ``call_id`` 相同但参数/工具名变了（典型：已批准的调用在执行前被拒，模型「重试」时复用
  同一个 id 改正参数）→ **重新挂起待审批**，并记一条 WARN（``approved call_id reused
  with different arguments``）。审批人看到的是新参数，实际执行的也只能是新参数。
- **一次性消费**：:meth:`ToolApprovalPolicy.consume_approved` 在重放后把该 ``call_id``
  的凭据标为已消费（Runner 在 ``_replay_approved_calls`` 里对每个重放调用做这件事）。
  语义 = 「一张凭据只换一次执行尝试」：**无论这次执行成功、执行前失败（如 ``workdir``
  非法，属于 ``NO_EFFECT_ERROR_CODES``，效果账本会把条目删掉允许重试）还是被工具拒绝，
  凭据都已被消费**，模型后续再发同一个 ``call_id`` 一律重新挂起，必须再有人批准
  （同参重放记 ``credential was consumed``，换参复用记 ``different arguments``，
  两条 WARN 都可审计）。策略对象是**每请求新建**的，消费不跨请求：下一次批准会带来新凭据。

关键词启发式仍保留，但只作为**无工具场景兜底**（见
``runtime/service.py::_channel_runner`` 与 ``runtime/channels/wecom.py`` 的文档）。
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Iterable, Mapping
from typing import Any

logger = logging.getLogger(__name__)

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

    ``spec is None``（工具**完全找不到定义**）→ fail-closed 到**最高风险**
    ``privileged``：调用方要么给出权威注册表，要么按未声明的高危工具处理
    （MAJOR-N2：上下文预算可能裁掉工具 Schema，绝不能让「看不到定义」= 「只读/业务写」）。
    """
    if spec is None:
        return RISK_PRIVILEGED
    if isinstance(spec, Mapping):
        return normalize_risk_level(
            spec.get("risk_level"), read_only=spec.get("read_only")
        )
    level = getattr(spec, "risk_level", None)
    read_only = getattr(spec, "read_only", None)
    return normalize_risk_level(level, read_only=read_only if read_only is not None else False)


def authoritative_risk_level(
    name: Any,
    *,
    registry: Mapping[str, str] | None = None,
    spec: Any | None = None,
) -> str:
    """**服务端权威**风险级：注册表优先，其次工具定义，缺失一律 ``privileged``。

    MAJOR-N2（security）：审批门控**不得**依赖 ``RunRequest.tool_specs`` ——
    那份列表可能被上下文预算裁剪（``runtime.context_budget.fit_context``），
    工具 Schema 被裁掉后如果按「没有 spec = business_write」处理，写授权上下文
    （审批通过后的重放天然 ``write_authorized=True``）里就会直通执行
    （``local_exec`` 这类 privileged 工具免审批）。

    - ``registry``：服务端构造的「工具名 → 风险级」权威表（内置工具表 + MCP 存储
      ``risk_level``），**不受预算裁剪影响**；
    - 注册表命中但取值非法 → ``privileged``（fail-closed，绝不因脏数据降级）；
    - 注册表未命中 → 用工具定义（``spec``）；
    - 两者都没有（工具未声明/未发现）→ ``privileged``（未知工具一律当高危）。
    """
    key = str(name or "")
    if registry and key in registry:
        raw = str(registry.get(key) or "").strip().lower()
        return raw if raw in RISK_LEVELS else RISK_PRIVILEGED
    if spec is not None:
        return tool_risk_level(spec)
    return RISK_PRIVILEGED



def risk_requires_approval(risk_level: str) -> bool:
    return normalize_risk_level(risk_level) in APPROVAL_REQUIRED_RISKS


def _canonical_arguments(value: Any) -> Any:
    """把工具参数归一成**可稳定序列化**的结构（嵌套 Mapping/序列递归处理）。

    模型发出的参数是 JSON 值；非 JSON 值一律 ``str()`` 兜底，保证指纹永远算得出来
    （算不出来就等于「无法校验内容」→ 只能靠调用方，绝不可接受）。
    """
    if isinstance(value, Mapping):
        return {str(key): _canonical_arguments(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_canonical_arguments(item) for item in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def approval_digest(name: Any, arguments: Any) -> str:
    """审批凭据的内容指纹：**工具名 + 规范化参数**（键序/空白无关）。

    同一份参数无论键序怎么排、是否带空白，指纹都相同（``sort_keys`` + 紧凑分隔符）；
    工具名或任一参数值变了 → 指纹必变。审批放行只认「指纹相同」，不认 ``call_id`` 字符串
    （R2 MAJOR-N1：``call_id`` 由模型控制，可被复用换参）。
    """
    payload = {
        "name": str(name or ""),
        "arguments": _canonical_arguments(arguments if arguments is not None else {}),
    }
    canonical = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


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
        approved_calls: Mapping[str, str] | None = None,
        dry_run: bool = False,
        privileged_always: bool = True,
    ) -> None:
        self.write_authorized = bool(write_authorized)
        self.require_for = frozenset(normalize_risk_level(item) for item in require_for)
        # BLOCKER-1：``privileged``（如 local_exec）**每次调用都要人批准**。
        # 放行条件精确到「那一次调用的内容」—— 人批准的是「这一次工具调用」，不是整个 run。
        # MAJOR-N1：凭据 = ``call_id → approval_digest(name, arguments)``；只比 call_id
        # 字符串会被模型「复用已批准的 id 换参数」绕过（已批准调用执行前失败时尤其容易）。
        self.approved_calls: dict[str, str] = {
            str(call_id): str(digest)
            for call_id, digest in (approved_calls or {}).items()
            if str(call_id or "").strip() and str(digest or "").strip()
        }
        #: 已被重放消费掉的凭据（一次性）。保留指纹只为审计可辨识
        #: 「同参重放」与「换参复用」两种后续调用，二者都不再放行。
        self.consumed_call_ids: set[str] = set()
        self.dry_run = bool(dry_run)
        self.privileged_always = bool(privileged_always)

    def required_risk(
        self,
        spec: Any,
        *,
        call_id: str | None = None,
        name: Any = None,
        arguments: Any = None,
        risk_level: str | None = None,
    ) -> str | None:
        """该工具调用是否必须在执行前挂起？返回需要审批的风险级，或 ``None``（直通）。

        ``risk_level``（MAJOR-N2）：调用方给出的**权威风险级**（服务端注册表解析结果）。
        给了就用它，``spec`` 只用来在缺失时兜底 —— 上下文预算裁剪 ``tool_specs`` 不会
        改变审批门控。不给则退回工具定义（旧调用方），定义缺失 → ``privileged``（fail-closed）。

        ``privileged`` 只有在该 ``call_id`` 的**内容指纹**与 ``approved_calls`` 里记录的
        一致、且凭据**尚未被消费**时才直通（人已批准过**这一条内容**，且只批准一次）。
        ``call_id`` 命中但工具名/参数变了 → 记 WARN 并按「未批准」处理（重新挂起）；
        凭据已被重放消费 → 同样重新挂起（并记 WARN，便于审计追查复用行为）。
        """
        if risk_level is not None:
            text_level = str(risk_level).strip().lower()
            # 权威取值非法 → fail-closed 最高风险（不因脏数据降级为 business_write）
            level = text_level if text_level in RISK_LEVELS else RISK_PRIVILEGED
        else:
            level = tool_risk_level(spec)
        if level not in self.require_for:
            return None
        if level == RISK_PRIVILEGED and self.privileged_always:
            if self.dry_run:
                return None
            key = str(call_id or "")
            digest = self.approved_calls.get(key) if key else None
            if digest is not None:
                current = approval_digest(name, arguments)
                if digest != current:
                    logger.warning(
                        "approved call_id reused with different arguments: "
                        "call_id=%s tool=%s approved_digest=%s current_digest=%s "
                        "-> approval required again",
                        key,
                        name,
                        digest[:12],
                        current[:12],
                    )
                elif key in self.consumed_call_ids:
                    logger.warning(
                        "approved call_id reused after its approval credential was "
                        "consumed: call_id=%s tool=%s -> approval required again",
                        key,
                        name,
                    )
                else:
                    return None
            return level
        if self.write_authorized:
            return None
        return level

    def consume_approved(self, call_id: str) -> bool:
        """一次性消费该 ``call_id`` 的审批凭据（重放后调用，返回是否真的消费掉）。

        语义见模块文档：一张凭据只换**一次执行尝试**。无论重放结果如何（成功 / 执行前
        失败 / 被拒），凭据都不再有效 —— 模型后续再发同一个 ``call_id`` 必须重新审批。
        指纹保留在 ``approved_calls`` 里（仅供审计区分「同参重放」与「换参复用」），
        放行判定同时看 ``consumed_call_ids``。
        """
        key = str(call_id or "")
        if not key or key not in self.approved_calls or key in self.consumed_call_ids:
            return False
        self.consumed_call_ids.add(key)
        return True

    def describe(self) -> dict[str, Any]:
        return {
            "write_authorized": self.write_authorized,
            "require_for": sorted(self.require_for),
            "privileged_always": self.privileged_always,
            "approved_call_ids": sorted(self.approved_calls),
            "consumed_call_ids": sorted(self.consumed_call_ids),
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
    "approval_digest",
    "authoritative_risk_level",
    "describe_risk",
    "highest_risk",
    "normalize_risk_level",
    "pending_tool_payload",
    "risk_requires_approval",
    "tool_risk_level",
]
